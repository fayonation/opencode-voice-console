"""speech.cpp Haru dialogue client.

Desktop config from 2026-12-09: haru-4b:q8_0, no reference voice, language
auto, stock sampling. Haru runs on the Intel iGPU so the NVIDIA card can
keep the coding model. The same server's Nemotron recognizer transcribes
the mic and those words are the OpenCode prompt.
"""

from __future__ import annotations

import array
import base64
import json
import os
import queue
import re
import signal
import subprocess
import threading
import time
import urllib.error
import urllib.request
import wave
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from websockets.sync.client import connect

from .voice import PlaybackBuffer, _pcm_level

# Haru Q8 plus the small recognizer, with Vulkan headroom.
HARU_NEED_MIB = 8000


# The server default (~0.5 s) cut "...on our side to | fix this" into two
# OpenCode prompts; people pause ~2 s mid-request while thinking.
TURN_SILENCE_MS = 2000
# The recognizer still splits one request into pieces on its own (each piece
# became a turn and the answer was read back twice), so pieces are held and
# joined: sent USER_PAUSE_S after the last one, or USER_RESUMED_S after the
# user starts again without a new piece arriving (a cough).
USER_PAUSE_S = 1.5
USER_RESUMED_S = 6.0


def realtime_transcription_session(
    sample_rate: int, silence_ms: int = TURN_SILENCE_MS
) -> dict[str, Any]:
    """First frame on /v1/realtime: int16 PCM in, server VAD ends each turn."""
    return {
        "type": "session.update",
        "session": {
            "type": "transcription",
            "audio": {
                "input": {
                    "format": {"type": "audio/pcm", "rate": sample_rate},
                    "turn_detection": {
                        "type": "server_vad",
                        "silence_duration_ms": silence_ms,
                    },
                }
            },
        },
    }


def device_free_mib(device: str) -> int | None:
    """Free memory speech.cpp reports for one device from `speech devices`."""
    try:
        result = subprocess.run(
            ["speech", "devices"],
            capture_output=True,
            text=True,
            timeout=8,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    wanted = device.strip()
    for line in (result.stdout or "").splitlines():
        fields = line.split()
        if len(fields) < 2:
            continue
        name, kind = fields[0], fields[1]
        if wanted not in (name, kind):
            continue
        if wanted == "gpu" and kind != "gpu":
            continue
        match = re.search(r"([\d.]+)\s*(GB|MB)\s+free", line)
        if not match:
            return None
        amount = float(match.group(1))
        if match.group(2) == "GB":
            amount *= 1024
        return int(amount)
    return None


STATE_DIR = Path.home() / ".local" / "state" / "opencode-voice-console"
# Events the client logs for live debugging; meters and deltas are too chatty.
UNTRACED_EVENTS = frozenset({"mic_level", "audio_level", "assistant_delta"})


def haru_log_path() -> Path:
    return STATE_DIR / "haru-serve.log"


def haru_client_log_path() -> Path:
    return STATE_DIR / "haru-client.log"


def haru_log_tail() -> str:
    path = haru_log_path()
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    for line in reversed(lines):
        if line.strip():
            return line.strip()
    return ""


def haru_http_base(url: str) -> str:
    parsed = urlparse(url)
    scheme = "https" if parsed.scheme == "wss" else "http"
    port = parsed.port or 8080
    host = parsed.hostname or "127.0.0.1"
    return f"{scheme}://{host}:{port}"


def haru_dialogue_ready(url: str) -> tuple[bool, str]:
    """True only when this server is serving haru-4b as the dialogue model."""
    base = haru_http_base(url)
    port = urlparse(base).port or 8080
    try:
        with urllib.request.urlopen(f"{base}/health", timeout=2) as response:
            if response.status != 200:
                return False, f"No Haru on :{port}"
        with urllib.request.urlopen(f"{base}/v1/models", timeout=2) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError) as exc:
        return False, f"No Haru on :{port} ({exc})"
    models = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(models, list):
        return False, f"No Haru on :{port}"
    for model in models:
        if not isinstance(model, dict):
            continue
        speech = model.get("speech")
        if not isinstance(speech, dict):
            speech = {}
        name = str(speech.get("name") or model.get("id") or "")
        task = str(speech.get("task") or "")
        if task == "dialogue" and name.startswith("haru-4b"):
            return True, name
    return False, f"No Haru on :{port}"


def haru_server_pids() -> list[int]:
    """Process ids of speech.cpp serving haru-4b. The coding model is not one of these."""
    found: list[int] = []
    proc = Path("/proc")
    try:
        entries = list(proc.iterdir())
    except OSError:
        return found
    for entry in entries:
        if not entry.name.isdigit():
            continue
        try:
            raw = (entry / "cmdline").read_bytes()
        except OSError:
            continue
        command = raw.replace(b"\x00", b" ").decode("utf-8", "replace")
        if "speech" in command and "serve" in command and "haru-4b" in command:
            found.append(int(entry.name))
    return found


def process_rss_mib(pids: list[int]) -> int:
    """Resident memory of these processes, from /proc/PID/status."""
    total_kib = 0
    for pid in pids:
        try:
            status = Path(f"/proc/{pid}/status").read_text(encoding="utf-8")
        except OSError:
            continue
        for line in status.splitlines():
            if line.startswith("VmRSS:"):
                total_kib += int(line.split()[1])
                break
    return total_kib // 1024


def stop_haru_server() -> bool:
    """Stop the Haru server and wait until its process is gone."""
    for pid in haru_server_pids():
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    deadline = time.time() + 3
    while time.time() < deadline and haru_server_pids():
        time.sleep(0.1)
    for pid in haru_server_pids():
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
    time.sleep(0.2)
    return not haru_server_pids()


def loki_ready_pcm() -> bytes:
    """The fixed wake line, recorded from Haru seed 11. Empty if the clip is missing."""
    path = Path(__file__).resolve().parent / "assets" / "loki-ready.wav"
    try:
        with wave.open(str(path)) as handle:
            if handle.getnchannels() != 1 or handle.getsampwidth() != 2:
                return b""
            return handle.readframes(handle.getnframes())
    except (OSError, wave.Error):
        return b""


def resample_i16(pcm: bytes, src_rate: int, dst_rate: int) -> bytes:
    """Linear resample of mono int16. Used so playback matches the output device."""
    if src_rate == dst_rate or src_rate <= 0 or dst_rate <= 0 or not pcm:
        return pcm
    samples = array.array("h")
    samples.frombytes(pcm[: len(pcm) - (len(pcm) % 2)])
    src_count = len(samples)
    if src_count == 0:
        return b""
    dst_count = max(1, int(src_count * dst_rate / src_rate))
    if dst_count == 1 or src_count == 1:
        return array.array("h", [samples[0]]).tobytes()
    out = array.array("h", [0]) * dst_count
    span = src_count - 1
    for index in range(dst_count):
        position = index * span / (dst_count - 1)
        left = int(position)
        frac = position - left
        right = samples[min(left + 1, src_count - 1)]
        out[index] = int(samples[left] + (right - samples[left]) * frac)
    return out.tobytes()


def haru_fits_beside_loaded_gpu(device: str = "Vulkan1") -> tuple[bool, str]:
    free = device_free_mib(device)
    if free is None:
        return False, f"Could not read free memory for {device}, so Haru was not started."
    if free < HARU_NEED_MIB:
        return (
            False,
            f"Haru needs about {HARU_NEED_MIB} MiB free on {device}. "
            f"{free} MiB is free there.",
        )
    return True, f"{free} MiB free on {device}"


class HaruVoiceClient:
    """Mic and speakers for one speech.cpp dialogue session."""

    def __init__(
        self,
        url: str,
        event_queue: "queue.Queue[dict[str, Any]]",
        *,
        session_label: str = "",
        sample_rate: int = 24000,
        temperature: float = 0.5,
        top_k: int = 25,
        top_p: float = 1.0,
        guidance_scale: float = 2.0,
        speak_first: bool = False,
        max_seconds: int = 3600,
        language: str = "en",
        card: dict[str, Any] | None = None,
        greet: bool = True,
        turn_silence_ms: int = TURN_SILENCE_MS,
    ) -> None:
        self.url = url
        self._greet_on_start = greet
        self._turn_silence_ms = turn_silence_ms
        self._words: list[str] = []
        self._words_lock = threading.Lock()
        self._words_timer: threading.Timer | None = None
        self._realtime_url = url.replace("/v1/dialogue", "/v1/realtime")
        self._events = event_queue
        self._session_label = session_label
        self._sample_rate = sample_rate
        self._start_body = {
            "type": "start",
            "sample_rate": sample_rate,
            "language": language or "en",
            "seed": 11,
            "temperature": temperature,
            "top_k": top_k,
            "top_p": top_p,
            "guidance_scale": guidance_scale,
            "speak_first": speak_first,
            "max_seconds": max_seconds,
            "eop_bias": 0,
        }
        self._restart = threading.Event()
        self._running = False
        # Haru answers silence too. Its audio is played only once the
        # recognizer has heard the user, and again after the next speech
        # once hush() closes this.
        self._user_gate = False
        self._greeted = False
        self._output_rate = sample_rate
        self.set_card(card or {})
        self._playback = PlaybackBuffer(sample_rate, startup_ms=300)
        self._mic: "queue.Queue[bytes]" = queue.Queue(maxsize=64)
        self._asr_mic: "queue.Queue[bytes]" = queue.Queue(maxsize=64)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._input_stream: Any = None
        self._output_stream: Any = None
        self._muted = False
        self._log_lock = threading.Lock()
        self._reply_lock = threading.Lock()
        self._assistant_text = ""
        self._started_reply = False

    @property
    def running(self) -> bool:
        return self._running

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._running = True
        self._greeted = not self._greet_on_start
        self._thread = threading.Thread(target=self._run, name="haru-voice", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        with self._words_lock:
            if self._words_timer is not None:
                self._words_timer.cancel()
            self._words.clear()
        self._end_reply()
        self._stop.set()
        self._running = False
        self._playback.clear()
        self._close_audio()
        thread = self._thread
        if thread and thread.is_alive():
            thread.join(timeout=3.5)
        self._thread = None

    def set_instructions(self, instructions: str) -> None:
        self.set_card({"situation": instructions})

    def set_card(self, card: dict[str, Any]) -> None:
        """Lock English, one voice, and the selected session into the call."""
        for key in (
            "language",
            "seed",
            "name",
            "persona",
            "situation",
            "relationship",
            "other_name",
            "gender",
        ):
            if key not in card:
                continue
            if card[key] in (None, ""):
                self._start_body.pop(key, None)
            else:
                self._start_body[key] = card[key]
        if not self._start_body.get("language") or self._start_body["language"] == "auto":
            self._start_body["language"] = "en"
        # A text frame after the call has started is not a new card. speech.cpp
        # accepts one start, then binary audio only, and closes if it sees more
        # JSON. A session change opens a new dialogue instead.
        if self._running:
            self._restart.set()

    def set_session_label(self, label: str) -> None:
        self._session_label = label

    def set_muted(self, muted: bool) -> None:
        self._muted = bool(muted)

    def cancel_response(self) -> None:
        self._playback.clear()

    def hush(self) -> None:
        """Drop the current reply and stay quiet until the user speaks again."""
        self._user_gate = False
        self._playback.clear()
        self._end_reply()

    def send_text(self, text: str) -> bool:
        del text
        return False

    def announce(self, text: str) -> bool:
        del text
        return False

    def clear_playback(self) -> None:
        self._playback.clear()

    def _greet(self, label: str) -> None:
        """Wake line and routing note, once; restarts and Hex pauses stay quiet."""
        if self._greeted:
            return
        self._greeted = True
        if self.play_pcm(loki_ready_pcm()):
            self._emit({"type": "assistant", "text": "Loki ready"})
        self._emit(
            {
                "type": "system",
                "text": f"What you say is sent to OpenCode session: {label}.",
            }
        )

    def play_pcm(self, pcm: bytes) -> bool:
        """Console speech (greeting, readback); it cuts Haru off, not queues behind it."""
        if not pcm:
            return False
        if self._user_gate:
            self.hush()
        self._playback.append(resample_i16(pcm, self._sample_rate, self._output_rate))
        return True

    def playback_active(self) -> bool:
        return self._playback.is_active()

    def _run(self) -> None:
        failed = ""
        try:
            while not self._stop.is_set():
                self._restart.clear()
                try:
                    self._one_dialogue()
                except Exception as exc:
                    failed = f"Haru voice: {type(exc).__name__}: {exc}"
                    self._emit({"type": "error", "text": failed})
                    break
                if not self._restart.is_set():
                    break
        finally:
            self._close_audio()
            self._running = False
            if failed:
                self._emit({"type": "status", "text": failed, "error": True})
            else:
                self._emit({"type": "status", "text": "Voice stopped"})

    def _one_dialogue(self) -> None:
        self._emit({"type": "status", "text": "Connecting…"})
        with connect(
            self.url,
            max_size=None,
            open_timeout=10,
            ping_interval=None,
        ) as ws:
            ws.send(json.dumps(self._start_body))
            self._user_gate = False
            self._end_reply()
            self._open_audio()
            label = self._session_label or "no OpenCode session selected"
            self._greet(label)
            self._emit({"type": "status", "text": f"Listening · {label}"})
            sender = threading.Thread(
                target=self._send_audio, args=(ws,), name="haru-mic", daemon=True
            )
            asr = threading.Thread(target=self._run_asr, name="haru-asr", daemon=True)
            sender.start()
            asr.start()
            self._recv(ws)
            if not self._restart.is_set():
                self._stop.set()
            sender.join(timeout=1.5)
            asr.join(timeout=1.5)
            self._close_audio()

    def _recv(self, ws: Any) -> None:
        window_start = time.monotonic()
        window_bytes = 0
        while not self._stop.is_set() and not self._restart.is_set():
            try:
                message = ws.recv(timeout=0.5)
            except TimeoutError:
                continue
            except Exception:
                if self._stop.is_set() or self._restart.is_set():
                    return
                raise
            if isinstance(message, bytes):
                if self._user_gate:
                    self.play_pcm(message)
                window_bytes += len(message)
                elapsed = time.monotonic() - window_start
                if elapsed >= 5.0:
                    speed = window_bytes / (self._sample_rate * 2) / elapsed
                    self.log(
                        f"speed {speed:.2f}x realtime, "
                        f"underruns {self._playback.underruns}"
                    )
                    window_start += elapsed
                    window_bytes = 0
                continue
            try:
                event = json.loads(message)
            except (TypeError, ValueError):
                continue
            self._handle(event)

    def _handle(self, event: dict[str, Any]) -> None:
        kind = str(event.get("type") or "")
        if kind == "text":
            if not self._user_gate:
                return
            piece = str(event.get("text") or "")
            if not piece:
                return
            with self._reply_lock:
                first = not self._started_reply
                self._started_reply = True
                self._assistant_text += piece
                text = self._assistant_text
            if first:
                self._emit({"type": "assistant_start"})
            self._emit({"type": "assistant_delta", "text": text})
            return
        if kind == "end":
            self._end_reply()
            if not self._stop.is_set():
                # The call hit max_seconds; open the next one so listening never lapses.
                self.log("call reached max_seconds; reconnecting")
                self._restart.set()
                return
            self._playback.finish()
            self._emit({"type": "done"})
            return
        if kind == "error":
            error = event.get("error") or {}
            self._emit(
                {
                    "type": "error",
                    "text": str(error.get("message") or "Haru dialogue error"),
                }
            )
            self._stop.set()

    def _end_reply(self) -> None:
        """Close Haru's current line.

        A full-duplex call has no per-reply end event, so the user speaking
        again is what closes it.
        """
        with self._reply_lock:
            text = self._assistant_text.strip()
            started = self._started_reply
            self._assistant_text = ""
            self._started_reply = False
        if started and text:
            self._emit({"type": "assistant", "text": text})

    def _send_audio(self, ws: Any) -> None:
        while not self._stop.is_set() and not self._restart.is_set():
            try:
                chunk = self._mic.get(timeout=0.2)
            except queue.Empty:
                continue
            try:
                ws.send(chunk)
            except Exception:
                if not self._restart.is_set():
                    self._stop.set()
                return

    def _open_audio(self) -> None:
        import sounddevice as sd

        rate = self._sample_rate

        def on_input(indata: Any, frames: int, time_info: Any, status: Any) -> None:
            del frames, time_info, status
            self._take_mic(bytes(indata))

        def on_output(outdata: Any, frames: int, time_info: Any, status: Any) -> None:
            del frames, time_info, status
            self._playback.write(outdata)
            self._emit({"type": "audio_level", "value": _pcm_level(bytes(outdata))})

        try:
            device_rate = int(sd.query_devices(kind="output")["default_samplerate"])
        except Exception:
            device_rate = rate
        if device_rate <= 0:
            device_rate = rate
        self._output_rate = device_rate
        self._playback = PlaybackBuffer(device_rate, startup_ms=300)
        self._input_stream = sd.RawInputStream(
            samplerate=rate,
            channels=1,
            dtype="int16",
            blocksize=int(rate * 0.02),
            callback=on_input,
        )
        self._output_stream = sd.RawOutputStream(
            samplerate=device_rate,
            channels=1,
            dtype="int16",
            blocksize=int(device_rate * 0.02),
            callback=on_output,
        )
        self._input_stream.start()
        self._output_stream.start()

    def _close_audio(self) -> None:
        for stream in (self._input_stream, self._output_stream):
            if stream is None:
                continue
            try:
                stream.stop()
                stream.close()
            except Exception:
                pass
        self._input_stream = None
        self._output_stream = None

    def _take_mic(self, heard: bytes) -> None:
        """Queue every mic frame to both sockets, silence when muted.

        The stream must never stop: Haru produces one frame per frame it
        hears, and server VAD closes a turn only on the silence after it.
        There is no echo gate; this assumes headphones. On open speakers,
        use a PipeWire echo-cancel source as the input instead.
        """
        self._emit({"type": "mic_level", "value": _pcm_level(heard)})
        frame = b"\x00" * len(heard) if self._muted else heard
        for mic in (self._mic, self._asr_mic):
            try:
                mic.put_nowait(frame)
            except queue.Full:
                pass

    def _run_asr(self) -> None:
        """Same mic, recognizer socket. Completed lines become the session prompt."""
        session = realtime_transcription_session(self._sample_rate, self._turn_silence_ms)
        try:
            with connect(
                self._realtime_url,
                max_size=None,
                open_timeout=10,
                ping_interval=None,
            ) as ws:
                ws.send(json.dumps(session))
                sender = threading.Thread(
                    target=self._send_asr, args=(ws,), name="haru-asr-mic", daemon=True
                )
                sender.start()
                while not self._stop.is_set() and not self._restart.is_set():
                    try:
                        message = ws.recv(timeout=0.5)
                    except TimeoutError:
                        continue
                    except Exception:
                        break
                    if isinstance(message, bytes):
                        continue
                    try:
                        event = json.loads(message)
                    except (TypeError, ValueError):
                        continue
                    self._handle_asr(event)
                sender.join(timeout=1.0)
        except Exception as exc:
            self._emit(
                {
                    "type": "system",
                    "text": (
                        "Haru is talking. The recognizer did not connect, so this "
                        f"call is not sent to OpenCode ({type(exc).__name__}: {exc})."
                    ),
                }
            )

    def _send_asr(self, ws: Any) -> None:
        while not self._stop.is_set() and not self._restart.is_set():
            try:
                chunk = self._asr_mic.get(timeout=0.2)
            except queue.Empty:
                continue
            if not chunk:
                continue
            try:
                ws.send(
                    json.dumps(
                        {
                            "type": "input_audio_buffer.append",
                            "audio": base64.b64encode(chunk).decode("ascii"),
                        }
                    )
                )
            except Exception:
                return

    def _handle_asr(self, event: dict[str, Any]) -> None:
        kind = str(event.get("type") or "")
        if kind == "input_audio_buffer.speech_started":
            # Barge-in: the user's turn closes Haru's line and cuts playback.
            self._end_reply()
            self._playback.clear()
            self._user_gate = True
            self._emit({"type": "speech_started"})
            with self._words_lock:
                if self._words:
                    self._schedule_words(USER_RESUMED_S)
            return
        if kind == "conversation.item.input_audio_transcription.completed":
            text = str(event.get("transcript") or event.get("text") or "").strip()
            if text:
                with self._words_lock:
                    self._words.append(text)
                    self._schedule_words(USER_PAUSE_S)
            return
        if kind == "error":
            error = event.get("error") or {}
            self._emit(
                {
                    "type": "system",
                    "text": str(error.get("message") or "Recognizer error"),
                }
            )

    def _schedule_words(self, delay: float) -> None:
        """(Re)arm the flush of the held words; caller holds `_words_lock`."""
        if self._words_timer is not None:
            self._words_timer.cancel()
        self._words_timer = threading.Timer(delay, self._flush_words)
        self._words_timer.daemon = True
        self._words_timer.start()

    def _flush_words(self) -> None:
        """Send the held pieces as one utterance."""
        with self._words_lock:
            text = " ".join(self._words)
            self._words.clear()
            self._words_timer = None
        if text:
            self._emit({"type": "user", "text": text})

    def log(self, line: str) -> None:
        """One timestamped line in haru-client.log, for watching a live call."""
        stamp = time.strftime("%H:%M:%S") + f".{int(time.time() * 1000) % 1000:03d}"
        try:
            with self._log_lock:
                STATE_DIR.mkdir(parents=True, exist_ok=True)
                with haru_client_log_path().open("a", encoding="utf-8") as handle:
                    handle.write(f"{stamp} {line}\n")
        except OSError:
            pass

    def _emit(self, event: dict[str, Any]) -> None:
        kind = str(event.get("type") or "")
        if kind not in UNTRACED_EVENTS:
            detail = event.get("text", event.get("value", ""))
            self.log(f"{kind} {detail}".rstrip())
        event.setdefault("_t_recv", time.monotonic())
        try:
            self._events.put_nowait(event)
        except queue.Full:
            pass
