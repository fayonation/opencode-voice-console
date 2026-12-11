"""Thin HTTP link from the native Qt app to the already-working local backend.

The backend on http://localhost:8791 keeps owning conversation, routing,
history, pending questions and the CPU audio models. This module only carries
the same requests the browser client makes; nothing about it is web-specific.
"""
from __future__ import annotations

import base64
import json
import urllib.error
import urllib.parse
import urllib.request

BASE = "http://localhost:8791"


class BackendError(RuntimeError):
    pass


def _post(path: str, payload: dict) -> dict:
    data = json.dumps(payload).encode()
    request = urllib.request.Request(
        BASE + path, data=data,
        headers={"Content-Type": "application/json", "Origin": BASE, "Host": "localhost:8791"},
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
    request = urllib.request.Request(
        BASE + path,
        headers={"Origin": BASE, "Host": "localhost:8791"},
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.loads(response.read() or b"{}")
    except Exception as exc:
        raise BackendError(f"Local backend unavailable: {exc}") from exc


def healthy() -> bool:
    try:
        return bool(_get("/api/health").get("audio"))
    except BackendError:
        return False


class HttpAudio:
    """Audio endpoints of the same backend the browser client uses."""

    def has_speech(self, pcm: bytes) -> bool:
        reply = _post("/api/vad", {"pcm": base64.b64encode(pcm).decode()})
        return bool(reply.get("speech"))

    def transcribe(self, pcm: bytes, final: bool) -> dict:
        reply = _post("/api/transcribe", {"pcm": base64.b64encode(pcm).decode(),
                                          "final": bool(final)})
        return {"complete": bool(reply.get("complete")), "text": str(reply.get("text") or "")}

    def speech(self, text: str, speed: float, voice: str) -> bytes:
        reply = _post("/api/speech", {"text": text, "speed": speed, "voice": voice})
        return base64.b64decode(reply.get("wav") or "")

    def ack(self, speed: float, voice: str, *, kind: str = "action") -> bytes:
        reply = _post("/api/ack", {"speed": speed, "voice": voice, "kind": kind})
        return base64.b64decode(reply.get("wav") or "")

    def cancel(self) -> None:
        try:
            _post("/api/audio/cancel", {})
        except BackendError:
            pass


class HttpBackend:
    """Durable conversation surface of the same backend."""

    def __init__(self, browser: str = "desktop"):
        self.browser = browser
        self.voices = []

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

    def gist(self, session: str, turn_id: str, result: str) -> str:
        try:
            return str(_post("/api/gist", {"session": session, "turn_id": turn_id})["text"])
        except BackendError:
            return result
