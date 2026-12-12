"""Thin HTTP link from the native Qt app to the already-working local backend.

The backend on http://localhost:8791 keeps owning conversation, routing,
history, pending questions and the CPU audio models. This module only carries
the same requests the browser client makes; nothing about it is web-specific.
"""
from __future__ import annotations

import array
import base64
import io
import json
import os
import subprocess
import threading
import urllib.error
import urllib.parse
import urllib.request
import wave

import requests

from .voices import ACK_TEXT, DEFAULT_SPEED, LFM3_DEFAULT_VOICE, LUNA_VOICE

def _base() -> str:
    """Plan D's backend unless `loki-plan.sh` selected another plan."""
    return os.environ.get("LOKI_BACKEND_URL", "http://127.0.0.1:8794").rstrip("/")


BASE = _base()


class BackendError(RuntimeError):
    pass


def _post(path: str, payload: dict, *, base: str | None = None) -> dict:
    base = base or _base()
    data = json.dumps(payload).encode()
    request = urllib.request.Request(
        base + path, data=data,
        headers={"Content-Type": "application/json", "Origin": base,
                 "Host": base.split("//", 1)[1]},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            return json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:
        try:
            detail = json.loads(exc.read() or b"{}").get("error")
        except Exception:
            detail = None
        raise BackendError(detail or f"backend returned HTTP {exc.code}") from exc
    except Exception as exc:
        raise BackendError(f"Local backend unavailable: {exc}") from exc


def _get(path: str) -> dict:
    base = _base()
    request = urllib.request.Request(
        base + path,
        headers={"Origin": base, "Host": base.split("//", 1)[1]},
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.loads(response.read() or b"{}")
    except Exception as exc:
        raise BackendError(f"Local backend unavailable: {exc}") from exc


def healthy() -> bool:
    """Is the backend answering? Its audio models are a separate capability.

    Plan B runs the backend without Kokoro (speech comes from LFM3), so the
    old check on `audio` reported a healthy backend as down.
    """
    try:
        _get("/api/health")
        return True
    except BackendError:
        return False


class HttpAudio:
    """Audio endpoints of the same backend the browser client uses."""

    base: str | None = None

    def voices(self) -> list:
        from .voices import CHARACTERS
        return [{"id": voice_id} for voice_id, _ in CHARACTERS]

    def has_speech(self, pcm: bytes) -> bool:
        reply = _post("/api/vad", {"pcm": base64.b64encode(pcm).decode()}, base=self.base)
        return bool(reply.get("speech"))

    def transcribe(self, pcm: bytes, final: bool) -> dict:
        reply = _post("/api/transcribe", {"pcm": base64.b64encode(pcm).decode(),
                                           "final": bool(final)}, base=self.base)
        return {"complete": bool(reply.get("complete")), "text": str(reply.get("text") or "")}

    def speech(self, text: str, speed: float, voice: str) -> bytes:
        reply = _post("/api/speech", {"text": text, "speed": speed, "voice": voice}, base=self.base)
        return base64.b64decode(reply.get("wav") or "")

    def ack(self, speed: float, voice: str, *, kind: str = "action") -> bytes:
        reply = _post("/api/ack", {"speed": speed, "voice": voice, "kind": kind}, base=self.base)
        return base64.b64decode(reply.get("wav") or "")

    def cancel(self) -> None:
        try:
            _post("/api/audio/cancel", {})
        except BackendError:
            pass


class KokoroAudio(HttpAudio):
    """Reuse an already-warm audio service without cancelling another client's speech."""

    keyword_barge = False  # Silero onset already interrupts; don't run repeated batch ASR over playback.

    def __init__(self, base: str) -> None:
        self.base = base.rstrip("/")

    def cancel(self) -> None:
        # LocalVoice discards stale playback by epoch; server cancellation is shared.
        pass


class QwenAudio(HttpAudio):
    """Plan C: keep V1 recognition and use the local speech.cpp synthesizer."""

    def __init__(self) -> None:
        self._acks: dict[tuple[float, str, str], bytes] = {}

    def speech(self, text: str, speed: float, voice: str) -> bytes:
        request = urllib.request.Request(
            "http://127.0.0.1:8081/v1/audio/speech",
            data=json.dumps({
                "model": "Qwen3-TTS-12Hz-0.6B-CustomVoice",
                "input": text,
                "voice": "serena" if voice == LUNA_VOICE else "ryan",
                "language": "en",
                "response_format": "pcm",
            }).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                pcm = response.read()
        except OSError as exc:
            raise BackendError(f"Qwen speech unavailable: {exc}") from exc
        if speed != DEFAULT_SPEED and pcm:
            # Qwen has no native speed setting; preserve the app's rate
            # control without changing the voice's pitch.
            pcm = subprocess.run(
                ["ffmpeg", "-v", "error", "-f", "s16le", "-ar", "24000", "-ac", "1",
                 "-i", "pipe:0", "-af", f"atempo={speed}", "-f", "s16le", "pipe:1"],
                input=pcm, capture_output=True, check=True, timeout=10,
            ).stdout
        buffer = io.BytesIO()
        with wave.open(buffer, "wb") as wav:
            wav.setparams((1, 2, 24000, 0, "NONE", "not compressed"))
            wav.writeframes(pcm)
        return buffer.getvalue()

    def ack(self, speed: float, voice: str, *, kind: str = "action") -> bytes:
        key = (speed, voice, kind)
        if key not in self._acks:
            self._acks[key] = self.speech(ACK_TEXT[kind], speed, voice)
        return self._acks[key]

    def cancel(self) -> None:
        # LocalVoice stops playback by epoch. Don't cancel V1's Kokoro audio.
        pass


class Lfm3Audio(HttpAudio):
    """Plan B: LFM3-Audio on llama.cpp, with its British English voices.

    Live uses Nemotron's streaming recogniser; a held recording uses the
    same engine's batch transcription endpoint after release.
    """

    URL = "http://127.0.0.1:8082/v1/audio/speech"
    RATE = 24000

    def __init__(self, voice: str = LFM3_DEFAULT_VOICE) -> None:
        self.voice = voice
        self._acks: dict[tuple[float, str, str], bytes] = {}

    def transcribe(self, pcm: bytes, final: bool) -> dict:
        samples = array.array("f")
        samples.frombytes(pcm)
        wav = io.BytesIO()
        with wave.open(wav, "wb") as handle:
            handle.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
            handle.writeframes(array.array("h", (
                max(-32768, min(32767, round(sample * 32768))) for sample in samples
            )).tobytes())
        stream_url = os.environ.get("LOKI_STREAMING_ASR_URL", "ws://127.0.0.1:8083/v1/realtime")
        origin = stream_url.replace("ws", "http", 1).split("/v1/")[0]
        response = requests.post(f"{origin}/v1/audio/transcriptions",
                                 files={"file": ("hold.wav", wav.getvalue(), "audio/wav")},
                                 timeout=120)
        response.raise_for_status()
        return {"complete": True, "text": str(response.json().get("text") or "")}

    def _payload(self, text: str, *, stream: bool = False) -> bytes:
        language, _, gender = self.voice.partition(":")
        return json.dumps({
            "input": text,
            "voice": gender or "female",
            "lang": language or "en-gb",
            "response_format": "pcm",
            "stream": stream,
        }).encode()

    def _open(self, text: str, stream: bool):
        request = urllib.request.Request(
            self.URL,
            data=self._payload(text, stream=stream),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            return urllib.request.urlopen(request, timeout=120)
        except OSError as exc:
            raise BackendError(f"LFM3 speech unavailable: {exc}") from exc

    def speech_chunks(self, text: str, speed: float = DEFAULT_SPEED):
        """Yield 24 kHz PCM as the engine produces it (first frame ~0.7 s).

        The rate control stays usable: at any speed but 1× the stream passes
        through ffmpeg's atempo, which also preserves the voice's pitch.
        """
        response = self._open(text, stream=True)
        block = self.RATE // 2 * 2  # 0.5 s of audio
        if speed == DEFAULT_SPEED:
            with response:
                while True:
                    chunk = response.read(block)
                    if not chunk:
                        return
                    yield chunk
            return
        process = subprocess.Popen(
            ["ffmpeg", "-v", "error", "-f", "s16le", "-ar", str(self.RATE), "-ac", "1",
             "-i", "pipe:0", "-af", f"atempo={speed}", "-f", "s16le", "pipe:1"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            bufsize=0,
        )

        def feed() -> None:
            try:
                with response:
                    while True:
                        chunk = response.read(block)
                        if not chunk:
                            break
                        process.stdin.write(chunk)
            except Exception:
                pass
            finally:
                try:
                    process.stdin.close()
                except Exception:
                    pass

        threading.Thread(target=feed, daemon=True).start()
        try:
            while True:
                chunk = process.stdout.read(block)
                if not chunk:
                    return
                yield chunk
        finally:
            try:
                process.terminate()
            except OSError:
                pass

    def speech(self, text: str, speed: float, voice: str) -> bytes:
        with self._open(text, stream=False) as response:
            pcm = response.read()
        rate = 24000
        if speed != DEFAULT_SPEED and pcm:
            pcm = subprocess.run(
                ["ffmpeg", "-v", "error", "-f", "s16le", "-ar", str(rate), "-ac", "1",
                 "-i", "pipe:0", "-af", f"atempo={speed}", "-f", "s16le", "pipe:1"],
                input=pcm, capture_output=True, check=True, timeout=30,
            ).stdout
        buffer = io.BytesIO()
        with wave.open(buffer, "wb") as wav:
            wav.setparams((1, 2, rate, 0, "NONE", "not compressed"))
            wav.writeframes(pcm)
        return buffer.getvalue()

    def ack(self, speed: float, voice: str, *, kind: str = "action") -> bytes:
        key = (speed, voice, kind)
        if key not in self._acks:
            self._acks[key] = self.speech(ACK_TEXT[kind], speed, voice)
        return self._acks[key]

    def cancel(self) -> None:
        # Playback stops by epoch; V1's Kokoro audio is not cancelled here.
        pass


class BrowserLfm3Audio(Lfm3Audio):
    """Browser onset checks use the shared Silero endpoint, not this server."""
    base = "http://127.0.0.1:8791"

    def speech(self, text: str, speed: float, voice: str) -> bytes:
        from .voices import LFM3_VOICES, lfm3_persona
        engine = next((v for v, _ in LFM3_VOICES if lfm3_persona(v) == voice), LFM3_DEFAULT_VOICE)
        return Lfm3Audio(engine).speech(text, speed, voice)


class HttpBackend:
    """Durable conversation surface of the same backend."""

    def __init__(self, browser: str = "desktop", *, fast_readback: bool = False):
        self.browser = browser
        self.voices = []
        self.fast_readback = fast_readback

    # -- session binding ------------------------------------------
    def select(self, browser: str, session: str) -> str:
        return str(_post("/api/select", {"browser": browser, "session": session})["generation"])

    # -- state -----------------------------------------------------
    def history(self, session: str) -> list[dict]:
        return list(_get("/api/state?" + urllib.parse.urlencode({"session": session})).get("history") or [])

    def pending(self, session: str) -> list[dict]:
        return list(_get("/api/state?" + urllib.parse.urlencode({"session": session})).get("pending") or [])

    def title(self, session: str) -> str:
        return str(_get("/api/state?" + urllib.parse.urlencode({"session": session})).get("title") or "")

    def state(self, session: str) -> dict:
        return _get("/api/state?" + urllib.parse.urlencode({"session": session}))

    # -- mutation --------------------------------------------------
    def submit(self, **payload) -> dict:
        return _post("/api/turn", payload)

    def interrupt(self, session: str) -> None:
        _post("/api/interrupt", {"session": session})

    def endpoint(self, session: str, text: str) -> dict:
        return _post("/api/endpoint", {"session": session, "text": text})

    def gist(self, session: str, turn_id: str, result: str) -> str:
        if self.fast_readback:
            from .prompts import spoken_gist

            return spoken_gist(result, limit=180)
        try:
            return str(_post("/api/gist", {"session": session, "turn_id": turn_id})["text"])
        except BackendError:
            return result
