"""Native Loki voice loop on the proven CPU pipeline.

Same behavioural contract as the browser client: one utterance in, one
durable turn out, one audible authority. Microphone capture and playback live
in this process; recognition and synthesis run in the CPU engine child.
"""
from __future__ import annotations

import array
import io
import logging
import math
import os
import queue
import re
import sys
import threading
import time
import uuid
import wave
from collections import deque
from pathlib import Path

from .housekeeping import STATE

SAMPLE_RATE = 16000
FRAME = 480  # 30 ms
OUTPUT_RATE = 24000
# Keep the handoff probe ahead of any frames delivered to a recogniser.
MIC_HANDOFF_DELAY = .36
HEARD_PAUSE_BYTES = int(SAMPLE_RATE * 2 * .35)
# The first endpoint check must not fire on a breath inside a sentence. A
# 0.35 s pause is common mid-thought, and every check costs recognition time on
# the whole clip (2.5-3 s for a long turn), which stalls the capture loop and
# delays the submit. Wait for a real pause before transcribing.
FIRST_CHECK_PAUSE_BYTES = int(SAMPLE_RATE * 2 * 1.0)
FINAL_PAUSE_BYTES = SAMPLE_RATE * 2 * 3
# Recognition time grows with clip length, and a turn with a long think-pause
# was re-sent in full (13 s of audio cost ~3 s to transcribe). Only gaps longer
# than this are shortened; normal pacing is kept because cutting short breaths
# changed the transcription.
CONDENSE_GAP_SECONDS = 2.0
CONDENSE_KEEP_SECONDS = 0.6
CHECK_IN_DELAY = 2.0


def _to_float32(pcm16: bytes) -> bytes:
    samples = array.array("h")
    samples.frombytes(pcm16)
    floats = array.array("f", (value / 32768.0 for value in samples))
    return floats.tobytes()


def _quiet_speech_retry(pcm16: bytes) -> bytes:
    """Reduce low-frequency rumble before boosting a quiet recognition miss."""
    samples = array.array("h")
    samples.frombytes(pcm16)
    filtered = array.array("f")
    # One-pole high-pass at about 100 Hz; no noise gate that could cut syllables.
    smoothing = 1 - math.exp(-math.tau * 100 / SAMPLE_RATE)
    low = 0.0
    for sample in samples:
        low += smoothing * (sample - low)
        filtered.append((sample - low) / 32768.0)
    peak = max(map(abs, filtered), default=0.0)
    if not 0 < peak < 0.35:
        return b""
    gain = min(4.0, 0.35 / peak)
    return array.array("f", (sample * gain for sample in filtered)).tobytes()


def _rms(pcm16: bytes) -> float:
    samples = array.array("h")
    samples.frombytes(pcm16)
    if not samples:
        return 0.0
    total = sum(value * value for value in samples)
    return (total / len(samples)) ** 0.5 / 32768.0


def condense_gaps(blocks, *, min_gap: float = CONDENSE_GAP_SECONDS,
                  keep: float = CONDENSE_KEEP_SECONDS) -> bytes:
    """Shorten long silences in the audio sent to recognition.

    The clip is kept whole for the transcript log, but recognition cost grows
    with its length and every endpoint check re-sends the whole turn. A turn
    with an eight-second think-pause was 13 s of audio (~3 s to transcribe) for
    five seconds of speech. Gaps longer than `min_gap` keep only `keep` seconds
    of silence; ordinary breaths are untouched, because cutting those changed
    the transcription.
    """
    min_gap_frames = max(1, int(min_gap * SAMPLE_RATE / FRAME))
    keep_frames = max(1, int(keep * SAMPLE_RATE / FRAME))
    out: list[bytes] = []
    run: list[bytes] = []

    def flush() -> None:
        if run:
            out.extend(run if len(run) <= min_gap_frames else run[:keep_frames])
            run.clear()

    for block in blocks:
        if _rms(block) > .012:
            flush()
            out.append(block)
        else:
            run.append(block)
    flush()
    return b"".join(out)


_SHORT_WORDS = {
    "a", "i", "an", "to", "of", "in", "on", "at", "my", "we", "so", "ok",
    "no", "yes", "is", "it", "me", "us", "up", "out", "new", "two", "one",
    "the", "and", "or", "but", "for", "you", "not", "can", "do", "did", "go", "now",
    "app", "api", "tab", "bug", "web", "run", "fix", "add", "end", "log", "use",
}

_DANGLING = {
    "uh", "um", "er", "ah", "hmm", "and", "or", "but", "so", "because", "if",
    "when", "while", "with", "without", "for", "to", "of", "at", "in", "on",
    "the", "a", "an", "my", "our", "your", "we", "i", "maybe", "like", "let",
    "lets", "let's", "me", "think", "want", "wanna", "gonna", "is", "are",
    "was", "that", "this", "it", "them", "then", "than", "about", "into",
}


_PUNCTUATED_ENDINGS = {"me", "it", "that", "this", "them", "then", "think", "on"}
_REFERENCE_ENDINGS = {"it", "that", "this", "them"}
_REQUEST_WITHOUT_OBJECT = re.compile(
    r"(?:can|could|would|will) you (?:add|build|change|create|edit|fix|make|move|"
    r"open|remove|rename|replace|show|tell|update|use)"
)


def looks_unfinished(text: str, *, allow_unpunctuated_reference: bool = False) -> bool:
    """True when the tail shows the speaker has not finished the thought."""
    clean = " ".join(str(text or "").strip().split())
    if not clean:
        return True
    if clean.endswith((",", "—", "-", ":", "…")):
        return True
    words = clean.lower().rstrip(".!?").split()
    if not words:
        return True
    if _REQUEST_WITHOUT_OBJECT.fullmatch(" ".join(words)):
        return True
    punctuated = clean.endswith((".", "!", "?"))
    complete_ending = (
        (punctuated and words[-1] in _PUNCTUATED_ENDINGS)
        or (allow_unpunctuated_reference and len(words) > 6 and words[-1] in _REFERENCE_ENDINGS)
    )
    if words[-1] in _DANGLING and not complete_ending:
        return True
    # A very short trailing token is usually a clipped word ("...we were ta"),
    # except at the end of a punctuated sentence, where it is a real short word
    # ("...at the top."). A bare one-word utterance like "St." stays a fragment.
    if (len(words[-1]) <= 3 and words[-1] not in _SHORT_WORDS
            and (not punctuated or len(words) == 1)):
        return True
    return False


SENTENCE_END = ("M.", "Mr.", "Mrs.", "Ms.", "Dr.", "vs.", "e.g.", "i.e.", "etc.")


def split_sentences(text: str) -> list[str]:
    """Split spoken text into sentences so audio can start on the first one."""
    import re

    parts = re.split(r"(?<=[.!?])\s+", text.strip())
    merged: list[str] = []
    for part in parts:
        part = part.strip()
        if not part:
            continue
        if merged and (merged[-1].endswith(SENTENCE_END) or len(part) < 3):
            merged[-1] = merged[-1] + " " + part
        else:
            merged.append(part)
    # Long sentences still stream: split on clause boundaries near 180 chars.
    out: list[str] = []
    for sentence in merged:
        while len(sentence) > 220:
            cut = max(sentence.rfind(", ", 80, 200), sentence.rfind("; ", 80, 200))
            if cut < 0:
                cut = sentence.rfind(" ", 80, 200)
            if cut < 80:
                break
            out.append(sentence[:cut + 1].strip())
            sentence = sentence[cut + 1:].strip()
        if sentence:
            out.append(sentence)
    return out


_CANCEL = ("stop the worker", "stop the task", "cancel that", "cancel the task",
           "abort that", "abort the task", "stop working", "stop it now")


def cancel_worker(text: str) -> bool:
    clean = ' '.join(str(text or '').lower().strip(' ?.!').split())
    return any(phrase in clean for phrase in _CANCEL)


def _single(wav: bytes):
    import queue as _queue

    chunks: "_queue.Queue" = _queue.Queue()
    chunks.put(wav)
    chunks.put(None)
    return chunks


def _heard_cue() -> bytes:
    """An input receipt, with a short lead-in for wireless audio devices."""
    frame_count = int(OUTPUT_RATE * .24)
    pcm = array.array("h", (
        int(5800 * math.sin(2 * math.pi * (620 + 90 * i / frame_count) * i / OUTPUT_RATE)
            * math.sin(math.pi * i / frame_count) ** 2)
        for i in range(frame_count)
    ))
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setparams((1, 2, OUTPUT_RATE, 0, "NONE", "not compressed"))
        handle.writeframes(bytes(int(OUTPUT_RATE * .12) * 2) + pcm.tobytes())
    return buffer.getvalue()


HEARD_CUE = _heard_cue()


def _tone(frequency: float, seconds: float, *, fade: bool = True) -> bytes:
    frame_count = int(OUTPUT_RATE * seconds)
    pcm = array.array("h", (
        int(6200 * math.sin(2 * math.pi * frequency * i / OUTPUT_RATE)
            * (math.sin(math.pi * i / frame_count) ** 2 if fade else 1.0))
        for i in range(frame_count)
    ))
    return pcm.tobytes()


# Distinct from the "heard" blip: push to talk announces the open mic and its end.
PUSH_START_CUE = _tone(760, .12) + _tone(1040, .10)
PUSH_STOP_CUE = _tone(1040, .10) + _tone(700, .12)


class LocalVoice:
    def __init__(self, audio, backend, browser: str, events, session_getter,
                 voice: str = "bm_fable", speed: float = 1.0, microphone_state=None):
        self.audio = audio
        self.backend = backend
        self.browser = browser
        self.events = events
        self.session_getter = session_getter  # () -> (session_id, generation) | None
        self.voice = voice
        self.speed = speed
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._play: queue.Queue = queue.Queue()
        self._out_rate = OUTPUT_RATE
        self._epoch = 0
        self._muted = False
        self._hex_busy = False
        self._microphone_state = microphone_state or (lambda: (self._hex_busy, 0))
        self._stream_epoch = None
        self._stream = None
        self._inflight = 0.0
        self._speech_cache: dict[tuple[str, str, float], bytes] = {}
        self._hold = None
        self._push = False
        self._ptt_flush = False
        self._mode = "live"
        # How long to wait after a finished-sounding sentence before acting.
        try:
            self.hold_seconds = max(0.6, float(os.environ.get('LOKI_HOLD_SECONDS', '3.0')))
        except ValueError:
            self.hold_seconds = 3.0
        self._speech_seconds = 0.0
        self._finish_now = False
        self._playing = False
        self._live_open = False
        self._foreground = set()
        self._recent: list[bytes] = []
        self._recent_bytes = 0
        self._partial_at = 0.0
        self._debug_path = None
        self.streaming_asr_url = os.environ.get(
            "LOKI_STREAMING_ASR_URL",
            "ws://127.0.0.1:8083/v1/realtime" if os.environ.get("LOKI_STREAMING_ASR") == "1" else "",
        )
        self.streaming = None

    # -- lifecycle -------------------------------------------------
    @property
    def running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    @property
    def playing(self) -> bool:
        return self._playing

    @property
    def can_finish(self) -> bool:
        return self._mode == "live" and self._live_open and not self._finish_now and self._audible()

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="loki-local-voice", daemon=True)
        self._thread.start()
        threading.Thread(target=self._adopt, name="loki-adopt", daemon=True).start()

    def _adopt(self) -> None:
        """Announce work accepted before this app started (restart/reconnect)."""
        current = self.session_getter()
        if current is None:
            return
        try:
            rows = self.backend.state(current[0]).get('history') or []
        except Exception:
            return
        for row in rows:
            if row.get('route') != 'action':
                continue
            if row['state'] not in ('submitting', 'accepted', 'queued', 'running', 'awaiting_user'):
                continue
            self._trace(f'adopting in-flight turn {row["id"]}')
            threading.Thread(target=self._watch, args=(current[0], row['id']),
                             daemon=True).start()

    def stop(self) -> None:
        self._stop.set()
        if self.streaming is not None:
            self.streaming.stop()
        self.hush()
        thread = self._thread
        if thread and thread.is_alive():
            thread.join(timeout=3)
        self._thread = None

    def set_muted(self, muted: bool) -> None:
        self._muted = bool(muted)
        if muted:
            self._live_open = False

    def set_hex_busy(self, busy: bool) -> None:
        # Hex owns the microphone; stop speaking and stop capturing.
        self._hex_busy = bool(busy)
        if busy:
            self._live_open = False
            self._push = self._ptt_flush = self._finish_now = False
            self._hold = None

    def finish_now(self) -> None:
        """User says the thought is complete: stop waiting and act on it."""
        if self._mode != "ptt":
            self._finish_now = True

    # -- push to talk ---------------------------------------------
    def push_start(self) -> None:
        """Super is held: say so audibly and start a fresh utterance."""
        if not self._mic_available():
            return
        self._push = True
        self._ptt_flush = False
        self._finish_now = False
        self._hold = None
        self._trace("push to talk: start")
        self._emit("status", text="Listening (push to talk)")
        self._play.put(("heard", _single((PUSH_START_CUE, OUTPUT_RATE)), self._epoch, None))

    def push_stop(self) -> None:
        """Super released: end the turn now instead of waiting for silence."""
        if self._mode == "ptt" and not self._push:
            return
        self._released_at = time.monotonic()
        self._finish_now = True
        self._ptt_flush = self._mode == "ptt"
        self._push = False
        self._trace("push to talk: stop")
        self._emit("status", text="Transcribing…" if self._ptt_flush else "Hearing you…")
        self._play.put(("heard", _single((PUSH_STOP_CUE, OUTPUT_RATE)), self._epoch, None))


    def hush(self) -> None:
        self._trace(f'hush called from {sys._getframe(1).f_code.co_name}')
        self._epoch += 1
        self._hold = None
        while True:
            try:
                self._play.get_nowait()
            except queue.Empty:
                break
            else:
                try:
                    self._play.task_done()
                except Exception:
                    pass
        self.audio.cancel()

    cancel_response = hush

    def set_voice(self, voice: str) -> None:
        self.voice = voice
        self.hush()

    def send_text(self, text: str) -> None:  # parity with socket talkers
        self.hush()

    # Session switches update the socket talkers' prompt; the local loop reads
    # the selected session live, so these are accepted and ignored.
    def set_instructions(self, text: str) -> None:
        self._instructions = text

    def set_card(self, card: str) -> None:
        self._card = card

    def log(self, message: str) -> None:
        pass

    # -- helpers ---------------------------------------------------
    def _audio_path(self) -> Path:
        root = STATE / 'audio'
        day = root / time.strftime('%Y%m%d')
        day.mkdir(parents=True, exist_ok=True)
        return day

    def _write_wav(self, pcm: bytes, label: str) -> str:
        """Keep the microphone audio behind each utterance, for debugging."""
        if not pcm:
            return ""
        folder = self._audio_path()
        name = f'{time.strftime("%H%M%S")}-{label}.wav'
        path = folder / name
        try:
            with wave.open(str(path), 'wb') as handle:
                handle.setparams((1, 2, SAMPLE_RATE, 0, 'NONE', 'not compressed'))
                handle.writeframes(pcm)
        except OSError:
            return ""
        return str(path)

    def _prune_audio(self, keep_days: int = 2) -> None:
        root = STATE / 'audio'
        cutoff = time.time() - keep_days * 86400
        for folder in root.glob('*'):
            if folder.is_dir() and folder.stat().st_mtime < cutoff:
                for item in folder.glob('*.wav'):
                    try:
                        item.unlink()
                    except OSError:
                        pass
                try:
                    folder.rmdir()
                except OSError:
                    pass

    def _transcript(self, text: str, decision: str, audio: str = '') -> None:
        try:
            path = STATE / 'transcripts.log'
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open('a') as handle:
                extra = f'\t{audio}' if audio else ''
                handle.write(f'{time.strftime("%H:%M:%S")}\t{decision}\t{text}{extra}\n')
        except OSError:
            pass
        if audio:
            self._last_audio = audio
        else:
            audio = getattr(self, "_last_audio", "")
        self._emit("utterance", text=text, decision=decision, audio=audio)

    def _trace(self, message: str) -> None:
        try:
            if self._debug_path is None:
                path = STATE / 'voice-debug.log'
                path.parent.mkdir(parents=True, exist_ok=True)
                self._debug_path = path
            with self._debug_path.open('a') as handle:
                handle.write(f'{time.strftime("%H:%M:%S")} {message}\n')
        except OSError:
            pass

    def _emit(self, kind: str, **fields) -> None:
        self.events.put({"type": kind, **fields})

    def set_mode(self, mode: str) -> None:
        """'live' listens continuously; 'ptt' listens only while the key is held."""
        mode = "ptt" if str(mode).lower() == "ptt" else "live"
        if mode != self._mode:
            self._live_open = False
            self._push = False
            self._ptt_flush = False
            self._finish_now = False
            self._hold = None
            self._mode = mode

    def _mic_available(self) -> bool:
        busy, epoch = self._microphone_state()
        return not busy and (self._stream_epoch is None or self._stream_epoch == epoch)

    def _capturing(self) -> bool:
        """Whether the microphone is open. Independent of whether Loki may speak."""
        if self._muted or not self._mic_available():
            return False
        if getattr(self, "_mode", "live") == "ptt":
            # Only while the key is held, and until the turn it started is sent.
            return bool(self._push or self._ptt_flush)
        return True

    def _audible(self) -> bool:
        """Whether Loki may speak. A closed microphone must never silence a reply.

        In push-to-talk the microphone is shut after release, but the answer
        still has to be spoken; only mute (or Hex owning the mic) should stop it.
        """
        return not self._muted and self._mic_available()

    def _idle_status(self) -> str:
        if getattr(self, "_mode", "live") == "ptt":
            return "Push to talk · hold Meta+Alt"
        return "Listening"

    def _say(self, text: str, *, timing: tuple[str, float] | None = None) -> None:
        text = " ".join(str(text or "").split())
        if not text or not self._audible():
            return
        text = text[:1200]
        sentences = split_sentences(text)
        if not sentences:
            return
        epoch = self._epoch
        voice = self.voice
        chunks: queue.Queue = queue.Queue()

        def produce() -> None:
            streamer = getattr(self.audio, "speech_chunks", None)
            if streamer is not None:
                # Start with a cushion on faster-than-real-time synthesis.
                # Keep buffering slow generation rather than starving playback.
                reply = bytearray()
                started = time.monotonic()
                bytes_per_second = OUTPUT_RATE * 2
                streaming = False
                try:
                    for pcm in streamer(text[:1200], self.speed):
                        if epoch != self._epoch or self._stop.is_set():
                            break
                        reply.extend(pcm)
                        if not streaming and len(reply) >= bytes_per_second * 1.5:
                            streaming = time.monotonic() - started <= len(reply) / bytes_per_second
                        if streaming and len(reply) >= bytes_per_second // 2:
                            chunks.put((bytes(reply),))
                            reply.clear()
                    else:
                        if reply and epoch == self._epoch and not self._stop.is_set():
                            chunks.put((bytes(reply),))
                except Exception as exc:
                    self._emit("status", text=f"Speech unavailable: {exc}")
                chunks.put(None)
                return
            for sentence in sentences:
                if epoch != self._epoch or self._stop.is_set():
                    break
                try:
                    key = (sentence, voice, self.speed)
                    wav = self._speech_cache.get(key)
                    if wav is None:
                        wav = self.audio.speech(sentence, self.speed, voice)
                        if wav and len(sentence) <= 60:
                            self._speech_cache[key] = wav
                except Exception as exc:
                    self._emit("status", text=f"Speech unavailable: {exc}")
                    break
                if wav and epoch == self._epoch:
                    chunks.put(wav)
            chunks.put(None)

        threading.Thread(target=produce, name="loki-tts", daemon=True).start()
        self._emit("assistant_start")
        self._emit("assistant", text=text)
        self._emit("status", text="Preparing audio…")
        self._play.put(("stream", chunks, epoch, timing))
        self._play.join()
        # A newer turn or Hex already owns the status after a cancellation.
        if epoch == self._epoch:
            self._emit("done")
            if self.running:
                self._emit("status", text=self._idle_status())

    def _queue_feedback(self, kind: str, epoch: int, timing: tuple[str, float] | None = None,
                        pending=None) -> None:
        if epoch != self._epoch or not self._audible() or self._stop.is_set():
            return
        try:
            wav = self.audio.ack(self.speed, self.voice, kind=kind)
        except Exception as exc:
            self._trace(f'spoken feedback unavailable: {exc}')
            return
        if (wav and epoch == self._epoch and self._audible() and not self._stop.is_set()
                and (not pending or pending())):
            self._play.put((kind, _single(wav), epoch, timing, pending))

    def _wait_for_release(self, epoch: int) -> None:
        """Do not start or continue speech while push to talk is held."""
        while ((self._push or not self._audible()) and epoch == self._epoch
               and not self._stop.is_set()):
            time.sleep(0.05)

    def _play_loop(self) -> None:
        import sounddevice as sd
        while not self._stop.is_set():
            try:
                job = self._play.get(timeout=.1)
            except queue.Empty:
                continue
            try:
                kind, chunks, epoch, timing, *guards = job
                while epoch == self._epoch and not self._stop.is_set():
                    try:
                        first = chunks.get(timeout=.1)
                        break
                    except queue.Empty:
                        continue
                else:
                    continue
                if first is None or epoch != self._epoch or self._stop.is_set():
                    continue
                if kind != 'stream' and not self._audible():
                    continue
                if kind != 'heard':
                    self._wait_for_release(epoch)
                if epoch != self._epoch or self._stop.is_set():
                    continue
                if guards and guards[0] and not guards[0]():
                    continue
                note = kind not in ('stream', 'heard')
                self._playing = kind != 'heard'
                announce = kind == "stream"
                self._trace('playback start')
                with sd.RawOutputStream(samplerate=self._out_rate, channels=1,
                                        dtype="int16") as out:
                    underruns = 0
                    item = first
                    warm_up = kind == "stream"
                    while item is not None:
                        if epoch != self._epoch or self._stop.is_set():
                            break
                        if isinstance(item, tuple):
                            # Already-decoded PCM from a streaming engine.
                            raw, rate = item[0], 24000
                        else:
                            with wave.open(io.BytesIO(item), "rb") as handle:
                                raw = handle.readframes(handle.getnframes())
                                rate = handle.getframerate()
                        # Wake a suspended output device once per reply, never
                        # between streamed chunks or before push-to-talk cues.
                        if warm_up:
                            raw = bytes(int(rate * .24) * 2) + raw
                            warm_up = False
                        elif kind in ('receipt', 'continue', 'repeat'):
                            raw = bytes(int(rate * .15) * 2) + raw
                        if rate != self._out_rate:
                            self._out_rate = rate
                        for offset in range(0, len(raw), 960):
                            # Keep the open device fed while a hold pauses a
                            # reply. The speech cursor stays on the same block.
                            while (kind != 'heard' and (self._push or not self._audible())
                                   and epoch == self._epoch
                                   and not self._stop.is_set()):
                                underruns += bool(out.write(bytes(960)))
                            if kind == 'heard' and not self._audible():
                                break
                            if epoch != self._epoch or self._stop.is_set():
                                break
                            block = raw[offset:offset + 960]
                            if note and _rms(block) > .003:
                                if guards and guards[0] and not guards[0]():
                                    break
                                from .voices import ACK_TEXT
                                self._emit("spoken_note", text=ACK_TEXT.get(kind, ""))
                                note = False
                            now = time.monotonic()
                            if now - getattr(self, "_out_level_at", 0.0) > .05:
                                self._out_level_at = now
                                self._emit("audio_level", value=_rms(block))
                            output_at = (now if timing is not None
                                         and _rms(block) > .003 else None)
                            underruns += bool(out.write(block))
                            if announce and _rms(block) > .003:
                                self._emit("status", text="Speaking…")
                                announce = False
                            if output_at is not None:
                                turn_id, speech_end = timing
                                metric = ('pause_to_cue_output' if kind == 'heard' else
                                          f'speech_end_to_first_{"reply" if kind == "stream" else kind}_output')
                                self._trace(f'turn={turn_id} {metric}='
                                            f'{output_at - speech_end:.3f}s (PCM submitted)')
                                timing = None
                        waiting_since = time.monotonic()
                        buffering = False
                        item = None
                        while epoch == self._epoch and not self._stop.is_set():
                            try:
                                item = chunks.get_nowait()
                                break
                            except queue.Empty:
                                if not buffering and time.monotonic() - waiting_since > .35:
                                    buffering = True
                                    self._emit("status", text="Buffering audio…")
                                underruns += bool(out.write(bytes(960)))
                        if buffering and item is not None:
                            self._trace(f'playback gap {time.monotonic() - waiting_since:.2f}s')
                            announce = kind == "stream"
                    if underruns:
                        self._trace(f'playback device underruns: {underruns}')
            except Exception as exc:
                self._emit("status", text=f"Playback failed: {exc}")
            finally:
                self._playing = False
                self._trace('playback end')
                self._play.task_done()

    # -- main loop -------------------------------------------------
    def _run(self) -> None:
        import sounddevice as sd
        threading.Thread(target=self._play_loop, daemon=True).start()
        started = False
        try:
            while not self._stop.is_set():
                busy, self._stream_epoch = self._microphone_state()
                if busy:
                    self._stop.wait(.05)
                    continue
                frames: queue.Queue = queue.Queue()
                buffered = deque()

                def callback(indata, count, time_info, status):
                    if not self._mic_available():
                        buffered.clear()
                        raise sd.CallbackAbort
                    if not self._capturing():
                        buffered.clear()
                        return
                    now = time.monotonic()
                    # Preserve the ADC clock while each frame waits for the handoff probe.
                    age = (time_info.currentTime - time_info.inputBufferAdcTime
                           if time_info.inputBufferAdcTime else count / SAMPLE_RATE)
                    frame_end = now - max(0.0, age - count / SAMPLE_RATE)
                    buffered.append((bytes(indata), frame_end))
                    while buffered and now - buffered[0][1] >= MIC_HANDOFF_DELAY:
                        frames.put(buffered.popleft())

                self._stream = sd.RawInputStream(samplerate=SAMPLE_RATE, channels=1,
                                                 dtype="int16", blocksize=FRAME,
                                                 callback=callback)
                with self._stream:
                    started = True
                    if not self._stop.is_set():
                        self._emit("status", text=self._idle_status())
                        self._listen(frames)
                self._stream = None
                self._live_open = False
                self._recent.clear()
                self._recent_bytes = 0
                if not self._mic_available():
                    self._push = self._ptt_flush = self._finish_now = False
        except Exception as exc:
            logging.getLogger(__name__).exception("Voice capture stopped")
            message = "Voice capture stopped" if started else "Microphone unavailable"
            self._emit("status", text=f"{message}: {exc}", error=True)
        finally:
            if not self._stop.is_set():
                self._stop.set()
                if self.streaming is not None:
                    self.streaming.stop()
            self._stream = None

    def _listen(self, frames: queue.Queue) -> None:
        while not self._stop.is_set() and self._mic_available():
            if not self.streaming_asr_url:
                self._loop(frames)
            elif self._mode == "ptt":
                # Only Live feeds the recogniser frame by frame. A hold is
                # recorded locally and recognised as a single clip on release.
                self._loop(frames, ptt_only=True)
            elif not self._streaming_ready():
                self._emit("status", text="Streaming recogniser is offline; using the local one.")
                self.streaming_asr_url = ""
            elif self._mode == "live":
                try:
                    self._loop_streaming(frames)
                finally:
                    if self.streaming is not None:
                        self.streaming.stop()
                        self.streaming = None

    def _loop(self, frames: queue.Queue, *, ptt_only: bool = False) -> None:
        preroll: list[bytes] = []
        preroll_bytes = 0
        clip: list[bytes] = []
        clip_bytes = 0
        silence = 0
        needs_final_check = False
        final_check_done = False
        bound = None
        while (not self._stop.is_set() and self._mic_available()
               and (not ptt_only or self._mode == "ptt")):
            self._live_open = bound is not None and self._mode == "live"
            try:
                block, frame_end = frames.get(timeout=.2)
            except queue.Empty:
                if self._finish_now:
                    if (self._ptt_flush and self._stream_epoch is not None
                            and time.monotonic() - self._released_at < MIC_HANDOFF_DELAY):
                        continue
                    # The release must still close the turn if the microphone
                    # has gone quiet (device hiccup, sleep, unplugged).
                    block, frame_end = bytes(FRAME * 2), time.monotonic()
                else:
                    continue
            if ptt_only and self._mode != "ptt":
                return
            if not self._capturing():
                preroll.clear(); preroll_bytes = 0
                clip.clear(); clip_bytes = 0
                bound = None
                continue

            # Push to talk does not need a speech detector to know that a turn
            # is happening: the key says so. Collect every frame while it is
            # held, so a quiet VAD decision can never swallow the turn.
            if self._mode == "ptt":
                if self._ptt_flush and not self._push and frame_end >= self._released_at:
                    self._finish_now = False
                    # The last PortAudio frame can straddle the key release.
                    # Keep its in-hold samples without recording after release.
                    held_bytes = len(block) - 2 * math.ceil((frame_end - self._released_at) * SAMPLE_RATE)
                    if held_bytes > 0 and bound is not None:
                        clip.append(block[:held_bytes])
                        clip_bytes += held_bytes
                    if bound is not None and clip_bytes >= 8000:
                        bound["released_at"] = self._released_at
                        text = self._examine(bound, clip, force=True, trust_release=True)
                        if text:
                            self._dispatch(bound, text)
                        else:
                            self._report_unsubmitted(bound, keep_listening=False)
                    else:
                        self._emit("status", text="Didn't hear anything")
                        self._trace('push to talk: no speech in the held turn')
                    self._ptt_flush = False
                    clip.clear(); clip_bytes = 0; bound = None
                    continue
                level = _rms(block)
                # The live loop feeds the level meter and the rolling buffer;
                # push to talk should look and behave the same while held.
                if time.monotonic() - getattr(self, "_level_at", 0.0) > .05:
                    self._level_at = time.monotonic()
                    self._emit("mic_level", value=level)
                self._recent.append(block)
                self._recent_bytes += len(block)
                while self._recent_bytes > SAMPLE_RATE * 2 * 2 and len(self._recent) > 1:
                    self._recent_bytes -= len(self._recent.pop(0))
                if bound is None:
                    current = self.session_getter()
                    if current is None:
                        continue
                    bound = {"session": current[0], "generation": current[1],
                             "pending": self._one_pending(current[0]),
                             "speech_end": frame_end,
                             "turn_id": "dsk-" + uuid.uuid4().hex}
                    clip = list(preroll)
                    clip_bytes = len(b"".join(clip))
                    preroll.clear(); preroll_bytes = 0
                    self._ptt_frames = 0
                    self._ptt_peak = 0.0
                    # Same signals as a live onset: the wave reacts and any
                    # coordinator binds its utterance to the current session.
                    self._emit("speech_started")
                    self._emit("status", text="Hearing you…")
                clip.append(block)
                clip_bytes += len(block)
                if level > .012:
                    bound["speech_end"] = frame_end
                self._ptt_frames = getattr(self, "_ptt_frames", 0) + 1
                self._ptt_peak = max(getattr(self, "_ptt_peak", 0.0), level)
                if self._ptt_frames % 30 == 0:
                    self._trace(f'hold frames={self._ptt_frames} '
                                f'peak={self._ptt_peak:.3f} bytes={clip_bytes}')
                continue

            if self._finish_now and bound is None:
                self._finish_now = False
                self._hold = None
                preroll.clear(); preroll_bytes = 0
                self._emit("status", text="Didn't hear anything")
                continue
            self._recent.append(block)
            self._recent_bytes += len(block)
            while self._recent_bytes > SAMPLE_RATE * 2 * 2 and len(self._recent) > 1:
                self._recent_bytes -= len(self._recent.pop(0))
            if self._playing and getattr(self.audio, "keyword_barge", True):
                self._check_barge_words()
            level = _rms(block)
            if time.monotonic() - getattr(self, "_level_at", 0.0) > .05:
                self._level_at = time.monotonic()
                self._emit("mic_level", value=level)
            voiced = level > .012
            if bound is None:
                preroll.append(block)
                preroll_bytes += len(block)
                while preroll_bytes > 8000 and len(preroll) > 1:
                    preroll_bytes -= len(preroll.pop(0))
                if not voiced or preroll_bytes < 4096:
                    continue
                try:
                    speech = self.audio.has_speech(_to_float32(b"".join(preroll)))
                except Exception as exc:
                    self._emit("status", text=f"Speech check failed: {exc}")
                    preroll.clear(); preroll_bytes = 0
                    continue
                if not speech:
                    continue
                self._trace('speech onset confirmed -> barge-in')
                self.hush()  # barge-in: Loki stops when the person starts
                self._hold = None
                current = self.session_getter()
                if current is None:
                    continue
                bound = {"session": current[0], "generation": current[1],
                         "pending": self._one_pending(current[0]), "speech_end": frame_end,
                         "turn_id": "dsk-" + uuid.uuid4().hex}
                clip = list(preroll)
                clip_bytes = preroll_bytes
                preroll = []
                preroll_bytes = 0
                silence = 0
                needs_final_check = final_check_done = False
                self._speech_seconds = clip_bytes / (SAMPLE_RATE * 2)
                self._emit("speech_started")
                self._emit("status", text="Hearing you…")
                continue
            current = self.session_getter()
            if current is None or current[1] != bound["generation"]:
                clip.clear(); clip_bytes = 0; bound = None
                self._hold = None
                continue
            clip.append(block)
            clip_bytes += len(block)
            if voiced:
                if final_check_done or self._hold is not None:
                    self._emit("status", text="Hearing you…")
                bound["speech_end"] = frame_end
                self._speech_seconds = clip_bytes / (SAMPLE_RATE * 2)
                needs_final_check = final_check_done = False
            silence = 0 if voiced else silence + len(block)
            if silence >= HEARD_PAUSE_BYTES and clip_bytes >= 8000 and not bound.get("heard"):
                self._queue_heard_cue(bound)
            if voiced and self._hold is not None:
                # They carried on: keep the text in case the rest is noise.
                bound["heard_text"] = self._hold["text"]
                self._hold = None
            if (
                self._hold is not None
                and not voiced
                and frame_end >= self._hold["until"]
            ):
                self._dispatch(bound, self._hold["text"])
                self._hold = None
                clip.clear(); clip_bytes = 0; bound = None
                silence = 0
                continue
            if self._finish_now:
                self._finish_now = False
                self._hold = None
                if clip_bytes >= 8000 and bound is not None:
                    text = self._examine(bound, clip, force=True, trust_release=True)
                    if text:
                        self._dispatch(bound, text)
                    else:
                        self._report_unsubmitted(bound, keep_listening=False)
                else:
                    self._emit("status", text="Didn't hear anything")
                clip.clear(); clip_bytes = 0; bound = None
                silence = 0
                continue
            endpoint_pause = FINAL_PAUSE_BYTES if needs_final_check else FIRST_CHECK_PAUSE_BYTES
            # Only Live reaches this endpoint check. A hold closes on release.
            if (self._hold is None and not final_check_done
                    and silence >= endpoint_pause and clip_bytes >= 8000):
                outcome = self._examine(bound, clip, force=needs_final_check)
                if bound["endpoint_issue"] == "error":
                    clip.clear(); clip_bytes = 0; bound = None
                elif outcome:
                    bound["heard_text"] = outcome
                    # Measure silence in captured audio: recognition may return
                    # after a continuation is already waiting in the input queue.
                    # A question or finished sentence gets a short grace period;
                    # only an open ending waits the full continuation window.
                    settled = outcome.rstrip().endswith(('.', '!', '?'))
                    hold = (1.2 if settled else self.hold_seconds)
                    hold += (1.0 if self._speech_seconds > 4 else 0.0)
                    self._hold = {"text": outcome, "until": bound["speech_end"] + hold}
                    self._emit("status", text="Checking if you're done…")
                elif bound.get("heard_text"):
                    # A finished word was heard, then only noise followed and the
                    # recogniser returned nothing. Send what was heard instead of
                    # dropping it with "didn't catch that".
                    self._trace(f'using earlier text after empty pass: {bound["heard_text"][:60]!r}')
                    self._dispatch(bound, bound["heard_text"])
                    clip.clear(); clip_bytes = 0; bound = None
                    silence = 0
                    continue
                elif needs_final_check:
                    keep_listening = bound["endpoint_issue"] == "fragment"
                    self._report_unsubmitted(bound, keep_listening=keep_listening)
                    if not keep_listening:
                        clip.clear(); clip_bytes = 0; bound = None
                    final_check_done = True
                else:
                    # Check once more after a longer pause.
                    needs_final_check = True
                    self._emit("status", text="Checking if you're done…")
            elif clip_bytes >= SAMPLE_RATE * 2 * 55:
                text = None if final_check_done else self._examine(bound, clip, force=True)
                text = text or bound.get("heard_text")
                if text:
                    self._dispatch(bound, text)
                else:
                    self._report_unsubmitted(bound, keep_listening=False)
                self._hold = None
                clip.clear(); clip_bytes = 0; bound = None

    @staticmethod
    def _streaming_complete(text: str) -> bool:
        """Fallback when the endpoint model is unavailable."""
        words = text.split()
        if not words:
            return False
        if text.endswith((".", "!", "?")):
            return not looks_unfinished(text)
        # ASR may omit punctuation after a reference like "implement that".
        # Let the conversation resolve the reference once speech has ended.
        return len(words) > 6 and not looks_unfinished(text, allow_unpunctuated_reference=True)

    def _judge(self, verdict: dict) -> None:
        """Ask the conversation model whether the thought is finished."""
        text = verdict["text"]
        try:
            if self.backend is None or not hasattr(self.backend, "endpoint"):
                raise RuntimeError("no endpoint judge")
            answer = self.backend.endpoint(verdict["bound"]["session"], text)
            verdict["complete"] = bool(answer.get("complete"))
            verdict["prompt"] = str(answer.get("prompt") or "")
        except Exception:
            # The model is unavailable or unsure: use the text shape instead of
            # blocking the turn.
            verdict["complete"] = self._streaming_complete(text)
            verdict["prompt"] = ""
        verdict["done"] = True

    def _streaming_ready(self) -> bool:
        """A missing recogniser must not silence the app; fall back to V1's."""
        import urllib.request

        url = self.streaming_asr_url.replace("ws://", "http://").split("/v1/")[0] + "/health"
        try:
            with urllib.request.urlopen(url, timeout=2) as response:
                return response.status == 200
        except Exception:
            return False

    def _loop_streaming(self, frames: queue.Queue) -> None:
        """Recognition as you speak; the engine decides when the turn ends."""
        from .streaming_asr import StreamingAsr

        self._emit("status", text="Connecting hearing…")
        asr_events: queue.Queue = queue.Queue()
        self.streaming = StreamingAsr(self.streaming_asr_url, asr_events)
        self.streaming.start()
        bound = None
        speech_end = 0.0
        held: dict | None = None  # a thought paused mid-sentence
        verdicts: list[dict] = []  # every final gets its own judgement
        rolling: list[bytes] = []   # last ~40 s, for evidence
        rolling_bytes = 0
        segment: list[bytes] | None = None
        pending_audio: list[str] = []
        self._prune_audio()
        while not self._stop.is_set() and self._mic_available() and self._mode == "live":
            # Microphone first: the engine hears every frame, silence included.
            try:
                block, frame_end = frames.get(timeout=.05)
            except queue.Empty:
                block = None
            if self._mode != "live" or not self._mic_available():
                return
            if self._finish_now:
                self._finish_now = False
                if segment is not None:
                    self.streaming.commit()
                    self._live_open = False
                    self._emit("status", text="Transcribing…")
            if block is not None:
                level = _rms(block)
                rolling.append(block)
                rolling_bytes += len(block)
                while rolling_bytes > SAMPLE_RATE * 2 * 40 and len(rolling) > 1:
                    rolling_bytes -= len(rolling.pop(0))
                if segment is not None:
                    segment.append(block)
                if not getattr(self, "_first_frame", False):
                    self._first_frame = True
                    self._trace('first microphone frame')
                if not self._capturing():
                    continue
                if time.monotonic() - getattr(self, "_level_at", 0.0) > .05:
                    self._level_at = time.monotonic()
                    self._emit("mic_level", value=level)
                voiced = level > .012
                if voiced:
                    speech_end = frame_end
                    if bound is None:
                        current = self.session_getter()
                        if current is not None:
                            bound = {"session": current[0], "generation": current[1],
                                     "pending": self._one_pending(current[0]),
                                     "speech_end": frame_end,
                                     "turn_id": "dsk-" + uuid.uuid4().hex}
                self.streaming.feed(block)
            for verdict in list(verdicts):
                if not verdict.get("done") and time.monotonic() >= verdict.get("deadline", 1e18):
                    # The model is busy: do not hold the turn hostage. Decide
                    # from the text now.
                    verdicts.remove(verdict)
                    if self._streaming_complete(verdict["text"]):
                        if self._capturing():
                            verdict_bound = verdict["bound"]
                            verdict_bound["speech_end"] = verdict["speech_end"]
                            self._dispatch(verdict_bound, verdict["text"])
                    else:
                        held = {**verdict, "complete": False, "until": time.monotonic() + 4.0}
                elif verdict.get("done"):
                    verdicts.remove(verdict)
                    if verdict.get("complete"):
                        held = None
                        if self._capturing():
                            verdict_bound = verdict["bound"]
                            verdict_bound["speech_end"] = verdict["speech_end"]
                            self._trace_submission((verdict_bound["turn_id"], verdict["speech_end"]))
                            self._dispatch(verdict_bound, verdict["text"])
                    else:
                        verdict["until"] = time.monotonic() + 4.0
                        held = verdict
            if held is not None and time.monotonic() >= held.get("until", 1e18):
                if held.get("complete") is False:
                    if not held.get("text"):
                        bound, held = None, None
                        continue
                    if held.get("prompt"):
                        self._say(held["prompt"])
                    else:
                        self._say("Go on…")
                    self._emit("status", text="Hearing you…")
                else:
                    self._dispatch(held["bound"], held["text"])
                bound, held = None, None
            # Then whatever the engine reported since the last frame.
            while self._mic_available():
                try:
                    event = asr_events.get_nowait()
                except queue.Empty:
                    break
                kind = event.get("type")
                if kind == "asr_ready":
                    self._trace('hearing session ready')
                    self._emit("status", text="Listening")
                elif kind == "asr_speech_started":
                    self._live_open = True
                    # Keep a little audio from before the onset as well; the
                    # engine heard that too, and it is where words get lost.
                    segment = list(rolling[-int(1.5 * SAMPLE_RATE / FRAME):])
                    self.hush()  # barge-in: the person is talking
                    self._emit("speech_started")
                    self._emit("status", text="Hearing you…")
                    if bound is None:
                        current = self.session_getter()
                        if current is not None:
                            bound = {"session": current[0], "generation": current[1],
                                     "pending": self._one_pending(current[0]),
                                     "speech_end": time.monotonic(),
                                     "heard": True,
                                     "turn_id": "dsk-" + uuid.uuid4().hex}
                elif kind == "asr_partial":
                    text = str(event.get("text") or "")
                    if text:
                        self._emit("status", text=f"Hearing: {text[-70:]}")
                elif kind == "asr_speech_stopped":
                    self._live_open = False
                    if segment:
                        path = self._write_wav(b"".join(segment), 'utt')
                        if path:
                            pending_audio.append(path)
                    segment = None
                    if bound is not None:
                        bound["heard"] = True  # partial text already acknowledged
                elif kind == "asr_final":
                    self._live_open = False
                    text = str(event.get("text") or "").strip()
                    if not text:
                        held = None
                        continue
                    if bound is None:
                        # The engine can start a new item without us seeing an
                        # onset (a short pause, or a reconnect). Recover the
                        # binding instead of dropping what was said.
                        current = self.session_getter()
                        if current is None:
                            held = None
                            continue
                        bound = {"session": current[0], "generation": current[1],
                                 "pending": self._one_pending(current[0]),
                                 "speech_end": time.monotonic(),
                                 "turn_id": "dsk-" + uuid.uuid4().hex}
                        self._trace('final without onset; rebound')
                    audio_path = pending_audio.pop(0) if pending_audio else self._write_wav(
                        b"".join(rolling[-int(10 * SAMPLE_RATE / FRAME):]), 'unbound')
                    filler = {"um", "uh", "er", "ah", "hmm", "erm", "mm", "eh"}
                    if all(word.strip(".,!?") in filler for word in text.split()):
                        self._transcript(text, 'heard', audio_path)
                        # A noise, not a thought: wait for the real words and
                        # never spend a model turn on it.
                        held = {"text": "", "bound": bound,
                                "speech_end": speech_end or time.monotonic(),
                                "until": time.monotonic() + 6.0, "complete": False}
                        self._emit("status", text="Hearing you…")
                        continue
                    # The recogniser can return the continuation before the
                    # endpoint judge answers for the first half.
                    if held is None and verdicts:
                        previous = verdicts[-1]
                        if ((not previous["done"] or not previous["complete"])
                                and looks_unfinished(previous["text"], allow_unpunctuated_reference=True)
                                and all(previous["bound"][key] == bound[key] for key in ("session", "generation"))):
                            held = verdicts.pop()
                    if held is not None and any(
                        held["bound"][key] != bound[key] for key in ("session", "generation")
                    ):
                        held = None
                    self._transcript(text, 'combined' if held is not None else 'heard', audio_path)
                    if held is not None:
                        # The speaker paused, then carried the same thought on.
                        text = (held["text"] + " " + text).strip()
                        bound = held["bound"]
                        held = None
                        self._trace(f'combined continuation: {text[:60]!r}')
                    else:
                        # Ask the model whether this is a whole thought. The
                        # heuristic only decides what to do if it cannot answer.
                        self._trace(f'final: {text[:70]!r}')
                        words = text.split()
                        closed = text.rstrip().endswith((".", "!", "?"))
                        if closed and len(words) > 3 and not looks_unfinished(text):
                            # Nothing to judge: it ends like a finished thought.
                            # The audio was already paired when it was heard.
                            self._transcript(text, 'sent')
                            bound["speech_end"] = speech_end or time.monotonic()
                            self._trace_submission((bound["turn_id"], bound["speech_end"]))
                            if self._capturing():
                                self._dispatch(bound, text)
                            bound = None
                            continue
                        verdict = {"text": text, "bound": bound,
                                   "speech_end": speech_end or time.monotonic(),
                                   "done": False, "complete": True, "prompt": "",
                                   "deadline": time.monotonic() + 1.5}
                        verdicts.append(verdict)
                        # The verdict owns this utterance now; the next speech
                        # starts its own turn instead of joining a stale one.
                        bound = None
                        threading.Thread(target=self._judge,
                                         args=(verdict,),
                                         daemon=True).start()
                        self._emit("status", text="Thinking…")
                        continue
                    bound["speech_end"] = speech_end or time.monotonic()
                    # Streaming turns need the same latency trail as the old loop.
                    self._trace_submission((bound["turn_id"], bound["speech_end"]))
                    if not self._capturing():
                        bound = None
                        continue
                    self._dispatch(bound, text)
                    bound = None
                elif kind == "asr_error":
                    self._live_open = False
                    self._emit("status", text=f"Recognition problem: {event.get('text')}")

    def _check_barge_words(self) -> None:
        now = time.monotonic()
        if now - self._partial_at < .5:
            return
        self._partial_at = now
        window = self._recent[-int(SAMPLE_RATE * 1.6 / FRAME):]
        if not window:
            return
        try:
            heard = self.audio.transcribe(_to_float32(b"".join(window)), final=True)
        except Exception:
            return
        text = str(heard.get('text') or '').strip().lower()
        if not text:
            return
        words = set(text.replace(',', ' ').replace('.', ' ').split())
        if words & {'stop', 'stop talking', 'quiet', 'hush', 'shut', 'enough', 'silence'}:
            self._trace(f'keyword barge-in: {text!r}')
            self.hush()

    def _one_pending(self, session_id: str):
        try:
            pending = self.backend.pending(session_id)
        except Exception:
            return None
        return pending[0] if len(pending) == 1 else None

    def _examine(self, bound, clip, force=False, *, trust_release=False):
        """Return the finished text, or None when the thought is incomplete.

        `trust_release` is push to talk: releasing the key is the explicit
        "I have finished" signal, so any non-empty transcription is sent even
        if its wording looks clipped. Only silence is refused.
        """
        self._emit("status", text="Transcribing…" if trust_release else "Thinking…")
        try:
            pcm = b"".join(clip) if trust_release else condense_gaps(clip)
            result = self.audio.transcribe(_to_float32(pcm), final=force)
            if trust_release and not str(result.get("text") or "").strip() and self._capturing():
                enhanced = _quiet_speech_retry(pcm)
                if enhanced:
                    self._trace(f'turn={bound.get("turn_id", "")} retrying quiet speech')
                    result = self.audio.transcribe(enhanced, final=True)
        except Exception as exc:
            bound["endpoint_issue"] = "error"
            self._emit("status", text=f"Recognition failed: {exc}")
            self._emit("done")
            return ""
        if not self._mic_available():
            return ""
        text = str(result.get("text") or "").strip()
        complete = bool(result.get("complete"))
        unfinished = looks_unfinished(text, allow_unpunctuated_reference=True)
        if complete and text and bound.get("transcribed") != text:
            bound["transcribed"] = text
            # A clipped fragment was heard but deliberately not sent; logging it
            # as "heard" made the monitor call it a lost utterance.
            decision = "fragment" if unfinished else "heard"
            self._transcript(text, decision, self._write_wav(b"".join(clip), "utt"))
        if not text:
            bound["endpoint_issue"] = "empty"
        elif unfinished:
            bound["endpoint_issue"] = None if trust_release else "fragment"
        else:
            bound["endpoint_issue"] = None
        if bound.get("turn_id"):
            self._trace(f'turn={bound["turn_id"]} endpoint_check '
                        f'final={force} complete={complete} issue={bound["endpoint_issue"]}')
        if not text:
            return None
        if unfinished and not trust_release:
            return None
        if not complete and not trust_release:
            return None
        if not text or not self._capturing():
            self._emit("done")
            if self.running:
                self._emit("status", text="Listening")
            return ""
        return text

    def _report_unsubmitted(self, bound: dict, *, keep_listening: bool) -> None:
        if not self._capturing() or bound.get("endpoint_issue") == "error":
            return
        if keep_listening:
            self._emit("status", text="Only caught part of that. Please continue…")
        elif self._ptt_flush:
            self._emit("status", text="No speech recognized. Hold Meta+Alt and try again.")
            return
        else:
            self._emit("status", text="Didn't catch that. Please try again.")
        kind = "continue" if keep_listening else "repeat"
        threading.Thread(target=self._queue_feedback, args=(kind, self._epoch), daemon=True).start()

    def _queue_heard_cue(self, bound: dict) -> None:
        speech_end = bound.get("speech_end")
        timing = (bound["turn_id"], speech_end) if speech_end is not None else None
        bound["heard"] = True
        self._play.put(("heard", _single(HEARD_CUE), self._epoch, timing))

    def _dispatch(self, bound, text: str) -> None:
        self._live_open = False
        self._finish_now = False
        if not self._capturing() or (self._mode == "ptt" and not bound.get("released_at")):
            return
        if getattr(self, "_mode", "live") == "ptt":
            # The held turn is a barge-in: drop whatever answer was paused while
            # the key was down, so it cannot talk over the new reply.
            self.hush()
        if "turn_id" not in bound:
            bound["turn_id"] = "dsk-" + uuid.uuid4().hex
        turn_id = bound["turn_id"]
        speech_end = bound.get("speech_end")
        timing = (turn_id, speech_end) if speech_end is not None else None
        released_at = bound.get("released_at")
        if not bound.get("heard"):
            self._queue_heard_cue(bound)
        self._emit("status", text="Got it. Preparing a reply…")
        prompt = bound.get("pending")
        route = "answer" if prompt else "chat"
        if cancel_worker(text):
            try:
                self.backend.interrupt(bound["session"])
                self._emit("user", text=text)
                self._emit("status", text="Stopped the worker")
                self._say("Stopped.")
            except Exception as exc:
                self._emit("status", text=f"Could not stop the worker: {exc}")
            return
        payload = {"browser": self.browser, "session": bound["session"],
                   "generation": bound["generation"],
                   "turn_id": turn_id, "text": text, "route": route,
                   "voice": self.voice}
        if prompt:
            payload["prompt_id"] = prompt["id"]
            payload["fingerprint"] = prompt["fingerprint"]
        self._emit("user", text=text)
        try:
            if timing is not None:
                self._trace_submission(timing, released_at)
            turn = self.backend.submit(**payload)
        except Exception as exc:
            self._emit("system", text=str(exc))
            self._emit("status", text=str(exc))
            self._emit("done")
            return
        if bound.get("transcribed") == text:
            self._transcript(text, "sent")
        self.watch_turn(bound["session"], turn, timing)

    def watch_turn(self, session: str, turn: dict, timing=None) -> None:
        """Use the same playback ordering for typed and spoken submissions."""
        receipt_epoch = self._epoch if turn["state"] == "conversing" else None
        if receipt_epoch is not None:
            self._foreground.add((session, turn["id"]))
            self._emit("status", text="Waiting for shared model…" if os.environ.get("LOKI_SHARED_QWEN") == "1"
                       else "Waiting for a reply…")
        threading.Thread(target=self._watch,
                         args=(session, turn["id"], timing, receipt_epoch),
                         daemon=True).start()

    def _trace_submission(self, timing: tuple[str, float], released_at: float | None = None) -> None:
        turn_id, speech_end = timing
        now = time.monotonic()
        delay = now - speech_end
        wall_end = time.time() - delay
        wall_label = time.strftime('%H:%M:%S', time.localtime(wall_end))
        milliseconds = int(wall_end % 1 * 1000)
        release_delay = '' if released_at is None else f' release_to_submit={now - released_at:.3f}s'
        self._trace(f'turn={turn_id} last_voiced_frame={wall_label}.{milliseconds:03d} '
                    f'speech_end_to_submit={delay:.3f}s{release_delay}')

    def _watch(self, session: str, turn_id: str,
               timing: tuple[str, float] | None = None, receipt_epoch: int | None = None) -> None:
        uncertainty_announced = False
        deadline = time.monotonic() + 900
        check_in_at = time.monotonic() + CHECK_IN_DELAY
        self._inflight = deadline
        interval = .1
        finished = threading.Event()
        summary = None

        def still_waiting():
            current = self.session_getter()
            return (not finished.is_set() and current and current[0] == session
                    and not self._live_open and not self._push)

        try:
            while not self._stop.is_set() and time.monotonic() < deadline:
                time.sleep(interval)
                interval = .8
                try:
                    row = next((r for r in self.backend.history(session) if r["id"] == turn_id), None)
                except Exception:
                    continue
                if row is None:
                    continue
                state = row["state"]
                if row.get("route") == "action":
                    self._foreground.discard((session, turn_id))
                if state == "conversing":
                    interval = .2
                if state in ("done", "answered", "ambiguous", "cancelled", "uncertain", "error"):
                    finished.set()
                current = self.session_getter()
                if not current or current[0] != session:
                    return
                if state == "cancelled":
                    self._emit("status", text="Stopped")
                    return
                # Only read a local preflight refusal, never arbitrary backend errors.
                if (state == "error" and row.get("route") == "action" and not row.get("worker_model")
                        and str(row.get("result")).startswith("Worker unavailable.")):
                    state = "blocked"
                elif state == "error":
                    self._emit("status", text=row.get("result") or state)
                    return
                if state == "uncertain":
                    if uncertainty_announced:
                        continue  # Poll only for a correlated result, never resend.
                    self._emit("status", text="Worker receipt uncertain. Not retried.")
                    row = {**row, "result": "I can't confirm delivery. I haven't retried it."}
                if state in ("done", "answered", "ambiguous", "uncertain", "blocked") and row.get("result"):
                    binding = self.session_getter()
                    if binding is None or binding[0] != session:
                        return  # The result remains in its own session's history.
                    if not self._audible() or self._live_open or self._push or self._ptt_flush:
                        continue  # Play when the mic handoff or mute ends.
                    if row.get("route") == "chat" and row.get("voice", self.voice) != self.voice:
                        return  # Keep the prior character's reply in history, without reading it in the new voice.
                    text = row["result"]
                    if row.get("route") == "action":
                        if self._playing or any(s == session for s, _ in self._foreground.copy()):
                            continue
                        gist = getattr(self.backend, "gist", None)
                        if gist is not None and state == "done":
                            if summary is None:
                                summary = gist(session, turn_id, text)
                            text = summary
                            binding = self.session_getter()
                            if binding is None or binding[0] != session:
                                return
                            if (not self._audible() or self._live_open or self._push or self._ptt_flush
                                    or self._playing or any(s == session for s, _ in self._foreground.copy())):
                                continue
                    if timing is None:
                        self._say(text)
                    else:
                        self._trace(f'turn={turn_id} speech_end_to_reply_observed='
                                    f'{time.monotonic() - timing[1]:.3f}s')
                        self._say(text, timing=timing)
                    if state == "uncertain":
                        uncertainty_announced = True
                        continue
                    return
                if (receipt_epoch is not None and time.monotonic() >= check_in_at
                        and time.monotonic() - check_in_at < 8
                        and state in ("conversing", "submitting", "accepted", "queued", "running")):
                    threading.Thread(target=self._queue_feedback,
                                     args=("receipt", receipt_epoch, timing, still_waiting),
                                     daemon=True).start()
                    receipt_epoch = None
        finally:
            finished.set()
            self._foreground.discard((session, turn_id))
            self._inflight = 0.0
