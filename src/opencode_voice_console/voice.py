from __future__ import annotations

import base64
import json
import queue
import sys
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any, Callable

from websockets.exceptions import ConnectionClosed
from websockets.sync.client import connect

from .tools import TOOL_SCHEMAS

ToolExecutorFn = Callable[[str, dict[str, Any]], dict[str, Any]]

SEND_RATE = 16000
RECV_RATE = 24000
CHUNK = 1024


class PlaybackBuffer:
    """Thread-safe PCM buffer with a small startup cushion against underruns."""

    def __init__(self, rate: int, startup_ms: int = 300) -> None:
        self.rate = rate
        self._startup_bytes = int(rate * 2 * max(0, startup_ms) / 1000)
        self._startup_bytes -= self._startup_bytes % 2
        self._audio = bytearray()
        self._lock = threading.Lock()
        self._playing = False
        self._finished = False
        # Times playback ran dry mid-stream: audible as clipping.
        self.underruns = 0

    def append(self, audio: bytes) -> None:
        if not audio:
            return
        with self._lock:
            self._audio.extend(audio)
            self._finished = False

    def finish(self) -> None:
        with self._lock:
            self._finished = True

    def clear(self) -> None:
        with self._lock:
            self._audio.clear()
            self._playing = False
            self._finished = False

    def is_active(self) -> bool:
        with self._lock:
            return bool(self._audio)

    def write(self, outdata: Any) -> None:
        needed = len(outdata)
        with self._lock:
            if not self._playing:
                ready = len(self._audio) >= self._startup_bytes
                if not ready and not (self._finished and self._audio):
                    outdata[:] = b"\x00" * needed
                    return
                self._playing = True
            available = min(needed, len(self._audio))
            if available:
                outdata[:available] = self._audio[:available]
                del self._audio[:available]
            if available < needed:
                outdata[available:] = b"\x00" * (needed - available)
                self._playing = False
                if not self._finished:
                    self.underruns += 1
            if not self._audio and self._finished:
                self._playing = False


class VoiceClient:
    """A small Realtime WebSocket + sounddevice client for the local voice server."""

    def __init__(
        self,
        url: str,
        instructions: str,
        tool_executor: ToolExecutorFn,
        event_queue: "queue.Queue[dict[str, Any]]",
        *,
        send_rate: int = SEND_RATE,
        recv_rate: int = RECV_RATE,
        playback_buffer_ms: int = 300,
        mic_enabled: bool = True,
    ) -> None:
        self.url = url
        self._instructions = instructions
        self._tool_executor = tool_executor
        self._events = event_queue
        self._send_rate = send_rate
        self._recv_rate = recv_rate
        self._playback_buffer_ms = playback_buffer_ms
        self._mic_enabled = mic_enabled
        self._playback = PlaybackBuffer(recv_rate, playback_buffer_ms)
        self._out: "queue.Queue[dict[str, Any]]" = queue.Queue()
        self._mic: "queue.Queue[bytes]" = queue.Queue(maxsize=96)
        self._tool_results: "queue.Queue[tuple[str, str, Future[dict[str, Any]]]]" = queue.Queue()
        self._pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="voice-tool")
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._input_stream: Any = None
        self._connected = threading.Event()
        self._assistant_text = ""
        self._running = False
        self._muted = False
        self._mic_count = 0
        self._speaker_count = 0

    # -- public API -------------------------------------------------

    @property
    def running(self) -> bool:
        return self._running

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._running = True
        self._thread = threading.Thread(target=self._run, name="voice-client", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._running = False
        self._playback.clear()
        thread = self._thread
        if thread and thread.is_alive():
            thread.join(timeout=3.5)
        self._thread = None
        try:
            self._pool.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass

    def set_instructions(self, instructions: str) -> None:
        self._instructions = instructions
        if self._connected.is_set():
            self._out.put({"__control": "update_instructions"})

    def set_muted(self, muted: bool) -> None:
        self._muted = bool(muted)
        if self._muted:
            while True:
                try:
                    self._mic.get_nowait()
                except queue.Empty:
                    break

    def cancel_response(self) -> None:
        """Stop the current spoken reply, for example when Hex takes the mic."""
        self._playback.clear()
        if self._running:
            self._out.put({"type": "response.cancel"})

    def _sync_input_stream(self) -> None:
        stream = self._input_stream
        if stream is None:
            return
        try:
            active = bool(stream.active)
            if self._muted and active:
                stream.stop()
            elif not self._muted and not active:
                stream.start()
        except Exception as exc:
            self._emit(
                {
                    "type": "warning",
                    "text": f"Microphone stream: {type(exc).__name__}: {exc}",
                }
            )

    def send_text(self, text: str) -> bool:
        if not self._running:
            return False
        self._out.put(
            {
                "type": "conversation.item.create",
                "item": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": text}],
                },
            }
        )
        self._out.put({"type": "response.create"})
        return True

    def announce(self, text: str) -> bool:
        return self.send_text(
            "System notice (internal, do not mention this notice): " + text
        )

    def clear_playback(self) -> None:
        self._playback.clear()

    def play_pcm(self, pcm: bytes) -> bool:
        """Queue Talker-side audio (24 kHz mono int16) into the playback buffer.

        Acknowledgements and fillers produced by the convfill sidecar go
        through the same single playback owner as the s2s response audio.
        """
        if not pcm:
            return False
        self._playback.append(pcm)
        return True

    def playback_active(self) -> bool:
        return self._playback.is_active()

    # -- session update --------------------------------------------

    def _session_update(self) -> dict[str, Any]:
        return {
            "type": "session.update",
            "session": {
                "type": "realtime",
                "extensions": ["speech_to_speech.input_audio_transcription.snapshot"],
                "instructions": self._instructions,
                "tools": TOOL_SCHEMAS,
                "tool_choice": "auto",
                "audio": {
                    "input": {
                        "turn_detection": {
                            "type": "server_vad",
                            "interrupt_response": True,
                        }
                    },
                    "output": {
                        "format": {"type": "audio/pcm", "rate": self._recv_rate}
                    },
                },
            },
        }

    # -- main loop -------------------------------------------------

    def _run(self) -> None:
        import sounddevice as sd
        from contextlib import ExitStack

        try:
            with connect(self.url, open_timeout=10, close_timeout=2) as ws:
                ws.send(json.dumps(self._session_update()))
                self._connected.set()
                self._emit({"type": "status", "text": "Voice connected"})

                def mic_callback(indata: Any, _frames: int, _time: Any, status: Any) -> None:
                    if status:
                        self._emit({"type": "warning", "text": f"Microphone: {status}"})
                    if not self._running or self._muted:
                        return
                    data = bytes(indata)
                    self._mic_count += 1
                    if self._mic_count % 4 == 0:
                        self._emit({"type": "mic_level", "value": _pcm_level(data)})
                    try:
                        self._mic.put_nowait(data)
                    except queue.Full:
                        pass

                def speaker_callback(outdata: Any, _frames: int, _time: Any, status: Any) -> None:
                    if status:
                        self._emit({"type": "warning", "text": f"Speaker: {status}"})
                    self._playback.write(outdata)
                    self._sample_playback_level(outdata)

                with ExitStack() as stack:
                    output_stream = stack.enter_context(
                        sd.RawOutputStream(
                            samplerate=self._recv_rate,
                            channels=1,
                            dtype="int16",
                            blocksize=CHUNK,
                            callback=speaker_callback,
                        )
                    )
                    input_stream = None
                    if self._mic_enabled:
                        input_stream = stack.enter_context(
                            sd.RawInputStream(
                                samplerate=self._send_rate,
                                channels=1,
                                dtype="int16",
                                blocksize=CHUNK,
                                callback=mic_callback,
                            )
                        )
                    self._input_stream = input_stream
                    output_stream.start()
                    if input_stream is not None and not self._muted:
                        input_stream.start()
                    self._emit({"type": "status", "text": "Listening"})

                    _t_prev = time.monotonic()
                    while not self._stop.is_set():
                        _t_sync_start = time.monotonic()
                        self._sync_input_stream()
                        _t_sync = time.monotonic() - _t_sync_start
                        _t_ctrl_start = time.monotonic()
                        self._drain_controls(ws)
                        _t_ctrl = time.monotonic() - _t_ctrl_start
                        _t_mic_start = time.monotonic()
                        if self._mic_enabled:
                            self._drain_mic(ws)
                        _t_mic = time.monotonic() - _t_mic_start
                        _t_tools_start = time.monotonic()
                        self._drain_tool_results(ws)
                        _t_tools = time.monotonic() - _t_tools_start
                        if _t_sync + _t_ctrl + _t_mic + _t_tools > 0.3:
                            print(
                                f"[voice-recv] slow steps: sync={_t_sync:.2f}s "
                                f"ctrl={_t_ctrl:.2f}s mic={_t_mic:.2f}s tools={_t_tools:.2f}s",
                                file=sys.stderr,
                                flush=True,
                            )
                        try:
                            raw = ws.recv(timeout=0.1)
                        except TimeoutError:
                            continue
                        except ConnectionClosed as exc:
                            self._emit(
                                {
                                    "type": "error",
                                    "text": f"Voice connection closed: {exc}",
                                }
                            )
                            break
                        try:
                            event = json.loads(raw)
                        except (TypeError, ValueError):
                            continue
                        _t_now = time.monotonic()
                        if _t_now - _t_prev > 0.5:
                            print(
                                f"[voice-recv] gap {_t_now - _t_prev:.2f}s "
                                f"before {event.get('type')}",
                                file=sys.stderr,
                                flush=True,
                            )
                        _t_prev = _t_now
                        self._handle_event(event)
        except Exception as exc:
            self._emit(
                {
                    "type": "error",
                    "text": f"Voice connection failed: {type(exc).__name__}: {exc}",
                }
            )
        finally:
            self._connected.clear()
            self._running = False
            self._input_stream = None
            self._playback.clear()
            self._emit({"type": "status", "text": "Voice stopped"})

    def _drain_controls(self, ws: Any) -> None:
        while True:
            try:
                item = self._out.get_nowait()
            except queue.Empty:
                return
            if item.get("__control") == "update_instructions":
                ws.send(json.dumps(self._session_update()))
            else:
                ws.send(json.dumps(item))

    def _drain_mic(self, ws: Any) -> None:
        while True:
            try:
                chunk = self._mic.get_nowait()
            except queue.Empty:
                return
            if self._muted:
                continue
            ws.send(
                json.dumps(
                    {
                        "type": "input_audio_buffer.append",
                        "audio": base64.b64encode(chunk).decode("ascii"),
                    }
                )
            )

    def _drain_tool_results(self, ws: Any) -> None:
        while True:
            try:
                call_id, name, future = self._tool_results.get_nowait()
            except queue.Empty:
                return
            try:
                output = future.result()
            except Exception as exc:
                output = {"error": f"{type(exc).__name__}: {exc}"}
            ws.send(
                json.dumps(
                    {
                        "type": "conversation.item.create",
                        "item": {
                            "type": "function_call_output",
                            "call_id": call_id,
                            "output": json.dumps(output, ensure_ascii=False),
                        },
                    }
                )
            )
            ws.send(json.dumps({"type": "response.create"}))
            self._emit({"type": "tool_result", "name": name, "output": output})

    def _handle_event(self, event: dict[str, Any]) -> None:
        kind = event.get("type")

        if kind == "session.updated":
            self._emit({"type": "status", "text": "Listening"})
            return

        if kind == "input_audio_buffer.speech_started":
            self._playback.clear()
            self._emit({"type": "speech_started"})
            return

        if kind == "conversation.item.input_audio_transcription.completed":
            text = str(event.get("transcript") or "").strip()
            if text:
                self._emit({"type": "user", "text": text, "_t_recv": time.monotonic()})
            return

        if kind == "response.created":
            self._assistant_text = ""
            self._emit({"type": "assistant_start"})
            return

        if kind in ("response.output_audio_transcript.delta", "response.output_text.delta"):
            delta = str(event.get("delta") or "")
            if not delta:
                return
            self._assistant_text += delta
            self._emit({"type": "assistant_delta", "text": self._assistant_text})
            return

        if kind in ("response.output_audio_transcript.done", "response.output_text.done"):
            text = str(event.get("transcript") or event.get("text") or self._assistant_text).strip()
            if text:
                self._assistant_text = text
                self._emit({"type": "assistant", "text": text})
            return

        if kind == "response.output_audio.delta":
            delta = event.get("delta")
            if isinstance(delta, str) and delta:
                try:
                    audio = base64.b64decode(delta)
                except ValueError:
                    self._emit({"type": "warning", "text": "Bad audio chunk from voice server"})
                    return
                self._playback.append(audio)
            return

        if kind == "response.output_audio.done":
            return

        if kind == "response.function_call_arguments.done":
            call_id = str(event.get("call_id") or "")
            name = str(event.get("name") or "")
            raw_args = event.get("arguments") or "{}"
            try:
                arguments = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
            except (TypeError, ValueError):
                arguments = {}
            self._emit({"type": "tool_call", "name": name})
            future = self._pool.submit(self._tool_executor, name, arguments)
            future.add_done_callback(
                lambda done, cid=call_id, tool_name=name: self._tool_results.put(
                    (cid, tool_name, done)
                )
            )
            return

        if kind == "response.done":
            self._playback.finish()
            response = event.get("response") or {}
            status = str(response.get("status") or "")
            if status == "failed":
                self._emit({"type": "error", "text": "Voice response failed"})
            else:
                self._emit({"type": "done"})
            return

        if kind == "error":
            error = event.get("error") or {}
            self._emit(
                {
                    "type": "error",
                    "text": str(error.get("message") or "Voice server error"),
                }
            )
            return

    def _sample_playback_level(self, outdata: Any) -> None:
        """Feed the orb the level of audio actually reaching the speakers.

        Socket chunks arrive in a burst at the start of a reply, so sampling
        them makes the sphere jump once and then go quiet while the sentence is
        still playing. The output callback runs for the whole sentence instead.
        """
        self._speaker_count += 1
        if self._speaker_count % 2 == 0:
            self._emit(
                {"type": "audio_level", "value": _pcm_level(bytes(outdata))}
            )

    def _emit(self, event: dict[str, Any]) -> None:
        try:
            self._events.put_nowait(event)
        except queue.Full:
            pass


def _pcm_level(data: bytes) -> float:
    """A cheap 0..1 loudness estimate for the compact waveform."""
    if len(data) < 2:
        return 0.0
    usable = len(data) - (len(data) % 2)
    samples = memoryview(data[:usable]).cast("h")
    if not samples:
        return 0.0
    total = 0
    for sample in samples:
        total += sample if sample >= 0 else -sample
    return min(1.0, (total / len(samples)) / 12000.0)
