"""Streaming recognition client for speech.cpp (Nemotron + Silero VAD).

The engine hears 24 kHz PCM16 and reports, over one WebSocket:

  input_audio_buffer.speech_started / .speech_stopped / .committed
  conversation.item.input_audio_transcription.delta / .completed

Nothing here decides what a turn means; it only turns microphone frames into
those events. `LocalVoice` keeps the session binding, barge-in and dispatch.
"""
from __future__ import annotations

import array
import base64
import json
import queue
import threading
import time


class StreamingAsr:
    """One conversation-scoped connection; feed 16 kHz PCM as it arrives."""

    def __init__(self, url: str, events: "queue.Queue[dict]", *,
                 silence_ms: int = 1000, sample_rate: int = 16000) -> None:
        self.url = url
        self.events = events
        self.silence_ms = silence_ms
        self.sample_rate = sample_rate
        self._queue: queue.Queue = queue.Queue()
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._ws = None
        self.partial = ""
        self._rate_ratio = 24000 / sample_rate

    # -- lifecycle -------------------------------------------------
    def start(self) -> None:
        self._threads = [
            threading.Thread(target=self._run, name="loki-asr", daemon=True),
            threading.Thread(target=self._read, name="loki-asr-read", daemon=True),
        ]
        for thread in self._threads:
            thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._queue.put(None)
        ws = self._ws
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass

    # -- audio -----------------------------------------------------
    def feed(self, pcm16: bytes) -> None:
        """Queue 16 kHz mono PCM; resampling happens in the sender thread."""
        if not self._stop.is_set():
            self._queue.put(pcm16)

    def commit(self) -> None:
        """Finalize after all frames already queued by the capture loop."""
        if not self._stop.is_set():
            self._queue.put(b"")

    def _resample(self, pcm16: bytes) -> bytes:
        samples = array.array("h")
        samples.frombytes(pcm16)
        if not samples:
            return b""
        count = max(1, int(len(samples) * self._rate_ratio))
        out = array.array("h", bytes(count * 2))
        last = len(samples) - 1
        for index in range(count):
            position = index / self._rate_ratio
            left = int(position)
            right = min(left + 1, last)
            weight = position - left
            out[index] = int(samples[left] * (1 - weight) + samples[right] * weight)
        return out.tobytes()

    # -- threads ---------------------------------------------------
    def _run(self) -> None:
        from websockets.sync.client import connect

        try:
            with connect(self.url, open_timeout=5, ping_interval=None, max_size=None) as ws:
                self._ws = ws
                ws.recv(timeout=5)  # session.created
                ws.send(json.dumps({"type": "session.update", "session": {
                    "type": "transcription",
                    "audio": {"input": {
                        "format": {"type": "audio/pcm", "rate": 24000},
                        "turn_detection": {"type": "server_vad",
                                           "silence_duration_ms": self.silence_ms},
                    }},
                }}))
                # Announce readiness: before this point audio is only queued.
                self.events.put({"type": "asr_ready"})
                while not self._stop.is_set():
                    pcm = self._queue.get()
                    if pcm is None:
                        break
                    if not pcm:
                        ws.send(json.dumps({"type": "input_audio_buffer.commit"}))
                        continue
                    ws.send(json.dumps({
                        "type": "input_audio_buffer.append",
                        "audio": base64.b64encode(self._resample(pcm)).decode(),
                    }))
        except Exception as exc:
            self.events.put({"type": "asr_error", "text": f"{type(exc).__name__}: {exc}"})
        finally:
            self._ws = None

    def _read(self) -> None:
        ws = None
        deadline = time.monotonic() + 10
        while ws is None and time.monotonic() < deadline and not self._stop.is_set():
            ws = self._ws
            if ws is None:
                time.sleep(0.02)
        if ws is None:
            return
        try:
            for message in ws:
                if self._stop.is_set():
                    return
                event = json.loads(message)
                kind = str(event.get("type") or "")
                if kind == "conversation.item.input_audio_transcription.delta":
                    self.partial += str(event.get("delta") or "")
                    self.events.put({"type": "asr_partial", "text": self.partial.strip()})
                elif kind == "conversation.item.input_audio_transcription.completed":
                    text = str(event.get("transcript") or self.partial).strip()
                    self.partial = ""
                    self.events.put({"type": "asr_final", "text": text})
                elif kind == "input_audio_buffer.speech_started":
                    self.events.put({"type": "asr_speech_started"})
                elif kind == "input_audio_buffer.speech_stopped":
                    self.events.put({"type": "asr_speech_stopped"})
                elif kind == "error":
                    detail = event.get("error") or {}
                    self.events.put({"type": "asr_error",
                                     "text": str(detail.get("message") or detail)[:200]})
        except Exception:
            return
