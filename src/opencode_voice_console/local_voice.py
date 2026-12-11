"""Native Loki voice loop on the proven CPU pipeline.

Same behavioural contract as the browser client: one utterance in, one
durable turn out, one audible authority. Microphone capture and playback live
in this process; recognition and synthesis run in the CPU engine child.
"""
from __future__ import annotations

import array
import io
import queue
import threading
import time
import uuid
import wave

SAMPLE_RATE = 16000
import os
FRAME = 480  # 30 ms


def _to_float32(pcm16: bytes) -> bytes:
    samples = array.array("h")
    samples.frombytes(pcm16)
    floats = array.array("f", (value / 32768.0 for value in samples))
    return floats.tobytes()


def _rms(pcm16: bytes) -> float:
    samples = array.array("h")
    samples.frombytes(pcm16)
    if not samples:
        return 0.0
    total = sum(value * value for value in samples)
    return (total / len(samples)) ** 0.5 / 32768.0


_SHORT_WORDS = {
    "a", "i", "an", "to", "of", "in", "on", "at", "my", "we", "so", "ok",
    "no", "yes", "is", "it", "me", "us", "up", "out", "new", "two", "one",
    "the", "and", "or", "but", "for", "you", "not", "can", "do", "go", "now",
}

_DANGLING = {
    "uh", "um", "er", "ah", "hmm", "and", "or", "but", "so", "because", "if",
    "when", "while", "with", "without", "for", "to", "of", "at", "in", "on",
    "the", "a", "an", "my", "our", "your", "we", "i", "maybe", "like", "let",
    "lets", "let's", "me", "think", "want", "wanna", "gonna", "is", "are",
    "was", "that", "this", "it", "them", "then", "than", "about", "into",
}


def looks_unfinished(text: str) -> bool:
    """True when the tail shows the speaker has not finished the thought."""
    clean = " ".join(str(text or "").strip().split())
    if not clean:
        return True
    if clean.endswith((",", "—", "-", ":", "…")):
        return True
    words = clean.lower().rstrip(".!?").split()
    if not words:
        return True
    if words[-1] in _DANGLING:
        return True
    tail = set(words[-4:])
    if tail & {"uh", "um", "er", "hmm", "like", "mean"}:
        return True
    # A very short trailing token is usually a clipped word ("...we were ta").
    if len(words[-1]) <= 3 and words[-1] not in _SHORT_WORDS:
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


class LocalVoice:
    def __init__(self, audio, backend, browser: str, events, session_getter,
                 voice: str = "bm_fable", speed: float = 1.0):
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
        self._out_rate = 24000
        self._epoch = 0
        self._muted = False
        self._hex_busy = False
        self._stream = None
        self._inflight = 0.0
        self._speech_cache: dict[tuple[str, str, float], bytes] = {}
        self._silence_needed = int(SAMPLE_RATE * 0.7)
        self._hold = None
        # How long to wait after a finished-sounding sentence before acting.
        try:
            self.hold_seconds = max(0.6, float(os.environ.get('LOKI_HOLD_SECONDS', '3.0')))
        except ValueError:
            self.hold_seconds = 3.0
        self._speech_seconds = 0.0
        self._dispatching = False
        self._finish_now = False
        self._playing = False
        self._recent: list[bytes] = []
        self._recent_bytes = 0
        self._partial_at = 0.0
        self._debug_path = None

    # -- lifecycle -------------------------------------------------
    @property
    def running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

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
        for row in rows[-6:]:
            if row.get('route') != 'action':
                continue
            if row['state'] not in ('submitting', 'accepted', 'queued', 'running', 'awaiting_user'):
                continue
            self._trace(f'adopting in-flight turn {row["id"]}')
            threading.Thread(target=self._watch, args=(current[0], row['id'], False),
                             daemon=True).start()

    def stop(self) -> None:
        self._stop.set()
        self.hush()
        thread = self._thread
        if thread and thread.is_alive():
            thread.join(timeout=3)
        self._thread = None

    def set_muted(self, muted: bool) -> None:
        self._muted = bool(muted)

    def set_hex_busy(self, busy: bool) -> None:
        # Hex owns the microphone; stop speaking and stop capturing.
        self._hex_busy = bool(busy)
        if busy:
            self.hush()

    def finish_now(self) -> None:
        """User says the thought is complete: stop waiting and act on it."""
        self._finish_now = True

    def hush(self) -> None:
        self._trace('hush called')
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
    def _trace(self, message: str) -> None:
        try:
            import os
            from pathlib import Path

            if self._debug_path is None:
                path = Path.home() / '.local/state/opencode-voice-console/voice-debug.log'
                path.parent.mkdir(parents=True, exist_ok=True)
                self._debug_path = path
            with self._debug_path.open('a') as handle:
                handle.write(f'{time.strftime("%H:%M:%S")} {message}\n')
        except OSError:
            pass

    def _emit(self, kind: str, **fields) -> None:
        self.events.put({"type": kind, **fields})

    def _capturing(self) -> bool:
        return not self._muted and not self._hex_busy

    def _say(self, text: str) -> None:
        text = " ".join(str(text or "").split())
        if not text or not self._capturing():
            return
        sentences = split_sentences(text[:1200])
        if not sentences:
            return
        epoch = self._epoch
        chunks: queue.Queue = queue.Queue()

        def produce() -> None:
            for sentence in sentences:
                if epoch != self._epoch or self._stop.is_set():
                    break
                try:
                    key = (sentence, self.voice, self.speed)
                    wav = self._speech_cache.get(key)
                    if wav is None:
                        wav = self.audio.speech(sentence, self.speed, self.voice)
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
        self._emit("status", text="Speaking…")
        self._play.put(("stream", chunks, epoch))
        self._play.join()
        self._emit("done")
        if self.running:
            self._emit("status", text="Listening")

    def _ack(self) -> None:
        if not self._capturing():
            return
        epoch = self._epoch
        try:
            wav = self.audio.ack(self.speed, self.voice)
        except Exception:
            wav = b""
        if not wav or epoch != self._epoch:
            return
        self._emit("assistant_start")
        self._emit("assistant", text="On it.")
        self._emit("status", text="Speaking…")
        self._play.put(("stream", _single(wav), epoch))
        self._play.join()
        self._emit("done")
        if self.running:
            self._emit("status", text="Listening")

    def _play_loop(self) -> None:
        import sounddevice as sd
        while not self._stop.is_set():
            try:
                job = self._play.get(timeout=.1)
            except queue.Empty:
                continue
            try:
                chunks, epoch = job[1], job[2]
                self._playing = True
                self._trace('playback start')
                with sd.RawOutputStream(samplerate=self._out_rate, channels=1,
                                        dtype="int16") as out:
                    while True:
                        wav = chunks.get()
                        if wav is None:
                            break
                        if epoch != self._epoch or self._stop.is_set():
                            break
                        with wave.open(io.BytesIO(wav), "rb") as handle:
                            raw = handle.readframes(handle.getnframes())
                            rate = handle.getframerate()
                        if rate != self._out_rate:
                            self._out_rate = rate
                        for offset in range(0, len(raw), 960):
                            if epoch != self._epoch or self._stop.is_set():
                                break
                            out.write(raw[offset:offset + 960])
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
        frames: queue.Queue = queue.Queue()
        try:
            def callback(indata, count, time_info, status):
                frames.put(bytes(indata))
            self._stream = sd.RawInputStream(samplerate=SAMPLE_RATE, channels=1,
                                             dtype="int16", blocksize=FRAME,
                                             callback=callback)
            with self._stream:
                if self._stop.is_set():
                    return
                self._emit("status", text="Listening")
                self._loop(frames)
        except Exception as exc:
            self._emit("status", text=f"Microphone unavailable: {exc}", error=True)
        finally:
            self._stream = None

    def _loop(self, frames: queue.Queue) -> None:
        preroll: list[bytes] = []
        preroll_bytes = 0
        clip: list[bytes] = []
        clip_bytes = 0
        silence = 0
        bound = None
        while not self._stop.is_set():
            try:
                block = frames.get(timeout=.2)
            except queue.Empty:
                continue
            if not self._capturing():
                preroll.clear(); preroll_bytes = 0
                clip.clear(); clip_bytes = 0
                bound = None
                continue
            self._recent.append(block)
            self._recent_bytes += len(block)
            while self._recent_bytes > SAMPLE_RATE * 2 * 2 and len(self._recent) > 1:
                self._recent_bytes -= len(self._recent.pop(0))
            if self._playing:
                self._check_barge_words()
            voiced = _rms(block) > .012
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
                         "pending": self._one_pending(current[0])}
                clip = list(preroll)
                clip_bytes = preroll_bytes
                preroll = []
                preroll_bytes = 0
                silence = 0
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
                self._speech_seconds = clip_bytes / (SAMPLE_RATE * 2)
            silence = 0 if voiced else silence + len(block)
            if voiced and self._hold is not None:
                # They carried on: the "finished" guess was wrong.
                self._hold = None
            if (
                self._hold is not None
                and not voiced
                and time.monotonic() >= self._hold["until"]
            ):
                self._dispatch(bound, self._hold["text"])
                self._hold = None
                clip.clear(); clip_bytes = 0; bound = None
                silence = 0
                self._silence_needed = int(SAMPLE_RATE * 0.7)
                continue
            if self._finish_now and clip_bytes >= 8000:
                self._finish_now = False
                self._hold = None
                text = self._examine(bound, clip, force=True)
                if text:
                    self._dispatch(bound, text)
                clip.clear(); clip_bytes = 0; bound = None
                silence = 0
                continue
            if silence >= self._silence_needed and clip_bytes >= 8000:
                outcome = self._examine(bound, clip, force=False)
                if outcome is None:
                    # Not a finished thought: keep the audio and keep listening.
                    silence = 0
                    self._emit("status", text="Hearing you…")
                elif self._hold is None:
                    # Sounds finished, but confirm they have not paused to think.
                    hold = self.hold_seconds + (1.0 if self._speech_seconds > 4 else 0.0)
                    self._hold = {"text": outcome, "until": time.monotonic() + hold}
                    self._emit("status", text="Hearing you…")
                    silence = 0
            elif clip_bytes >= SAMPLE_RATE * 2 * 55:
                text = self._examine(bound, clip, force=True)
                if text:
                    self._dispatch(bound, text)
                self._hold = None
                clip.clear(); clip_bytes = 0; bound = None
                self._silence_needed = int(SAMPLE_RATE * 0.7)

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

    def _examine(self, bound, clip, force=False):
        """Return the finished text, or None when the thought is incomplete."""
        self._emit("status", text="Thinking…")
        try:
            result = self.audio.transcribe(_to_float32(b"".join(clip)), final=force)
        except Exception as exc:
            self._emit("status", text=f"Recognition failed: {exc}")
            self._emit("done")
            return ""
        text = str(result.get("text") or "").strip()
        if not result.get("complete") or looks_unfinished(text):
            self._silence_needed = int(SAMPLE_RATE * 6.0)
            return None
        if not text or not self._capturing():
            self._emit("done")
            if self.running:
                self._emit("status", text="Listening")
            return ""
        return text

    def _dispatch(self, bound, text: str) -> None:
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
        words = text.split()
        if route == "action" and (len(words) < 5 or looks_unfinished(text)):
            # Half-finished fragments must not become worker instructions.
            route = "chat"
        payload = {"browser": self.browser, "session": bound["session"],
                   "generation": bound["generation"],
                   "turn_id": "dsk-" + uuid.uuid4().hex, "text": text, "route": route}
        if prompt:
            payload["prompt_id"] = prompt["id"]
            payload["fingerprint"] = prompt["fingerprint"]
        if route == "action":
            # Never block the capture loop on a busy worker: the person keeps
            # talking while this waits, submits, and reports.
            if getattr(self, "_dispatching", False):
                self._emit("status", text="Still finishing the last task.")
                return
            self._dispatching = True
            threading.Thread(target=self._dispatch_action, args=(payload,),
                             daemon=True).start()
            return
        self._emit("user", text=text)
        try:
            turn = self.backend.submit(**payload)
        except Exception as exc:
            self._emit("system", text=str(exc))
            self._emit("status", text=str(exc))
            self._emit("done")
            return
        self._silence_needed = int(SAMPLE_RATE * 0.7)
        threading.Thread(target=self._watch, args=(bound["session"], turn["id"]),
                         daemon=True).start()

    def _dispatch_action(self, payload: dict) -> None:
        try:
            deadline = time.monotonic() + 180
            while not self._stop.is_set() and time.monotonic() < deadline:
                try:
                    if not self.backend.state(payload["session"]).get("busy"):
                        break
                except Exception:
                    break
                self._emit("status", text="Waiting for the worker to finish…")
                time.sleep(2)
            self._emit("user", text=payload["text"])
            turn = self.backend.submit(**payload)
            self._silence_needed = int(SAMPLE_RATE * 0.7)
            threading.Thread(target=self._ack, daemon=True).start()
            threading.Thread(target=self._watch, args=(payload["session"], turn["id"]),
                             daemon=True).start()
        except Exception as exc:
            self._emit("system", text=str(exc))
            self._emit("status", text=str(exc))
            self._emit("done")
        finally:
            self._dispatching = False

    def _watch(self, session: str, turn_id: str, ack: bool = True) -> None:
        spoken = False
        self._acked_turn = False
        deadline = time.monotonic() + 900
        self._inflight = deadline
        first = True
        try:
            while not self._stop.is_set() and time.monotonic() < deadline:
                time.sleep(.1 if first else .8)
                first = False
                try:
                    row = next((r for r in self.backend.history(session) if r["id"] == turn_id), None)
                except Exception:
                    continue
                if row is None:
                    continue
                state = row["state"]
                if state == "cancelled" and not spoken:
                    spoken = True
                    self._emit("status", text="Stopped")
                    return
                if state in ("error", "uncertain") and not spoken:
                    spoken = True
                    self._emit("status", text=row.get("result") or state)
                    return
                if state in ("done", "answered", "ambiguous") and row.get("result") and not spoken:
                    text = row["result"]
                    if row.get("route") == "action" and state in ("done", "ambiguous"):
                        gist = getattr(self.backend, "gist", None)
                        if gist is not None:
                            text = gist(session, turn_id, text)
                    spoken = True
                    self._say(text)
                    return
        finally:
            self._inflight = 0.0
