from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import requests
from requests.auth import HTTPBasicAuth


class OpenCodeError(RuntimeError):
    """A readable OpenCode HTTP error."""


@dataclass
class Session:
    id: str
    title: str
    directory: str
    model: str
    provider: str
    busy: bool
    updated: int
    raw: dict[str, Any]
    viewed: int = 0

    @classmethod
    def from_api(cls, data: dict[str, Any]) -> "Session":
        times = data.get("time") or {}
        busy_at = int(times.get("busy") or 0)
        idle_at = int(times.get("idle") or 0)
        model = data.get("model") or {}
        location = data.get("location") or {}
        return cls(
            id=str(data.get("id") or ""),
            title=str(data.get("title") or data.get("id") or "untitled"),
            directory=str(location.get("directory") or ""),
            model=str(model.get("id") or "unknown"),
            provider=str(model.get("providerID") or "unknown"),
            busy=busy_at > 0 and busy_at > idle_at,
            updated=int(times.get("updated") or 0),
            raw=data,
            viewed=int(times.get("viewed") or 0),
        )

    @property
    def model_label(self) -> str:
        if self.provider in ("", "unknown"):
            return self.model
        return f"{self.provider}/{self.model}"

    @property
    def project_name(self) -> str:
        if not self.directory:
            return "unknown project"
        return Path(self.directory).name or self.directory


@dataclass
class Message:
    id: str
    role: str
    text: str
    created: int
    completed: bool

    @classmethod
    def from_api(cls, data: dict[str, Any]) -> "Message | None":
        role = str(data.get("type") or "")
        if role not in ("user", "assistant", "synthetic", "system"):
            return None
        text = _message_text(data)
        if not text:
            return None
        times = data.get("time") or {}
        return cls(
            id=str(data.get("id") or ""),
            role=role,
            text=text,
            created=int(times.get("created") or 0),
            completed=bool(times.get("completed")) or role != "assistant",
        )


def _message_text(data: dict[str, Any]) -> str:
    top = data.get("text")
    if isinstance(top, str) and top.strip():
        return top.strip()
    if data.get("type") == "user":
        payload = data.get("payload") or {}
        text = payload.get("text")
        if isinstance(text, str) and text.strip():
            return text.strip()
    parts = data.get("content") or []
    if isinstance(parts, str):
        return parts.strip()
    chunks: list[str] = []
    for part in parts:
        if not isinstance(part, dict):
            continue
        if part.get("type") == "text":
            value = part.get("text")
            if isinstance(value, str) and value.strip():
                chunks.append(value.strip())
    return "\n".join(chunks).strip()


class OpenCodeClient:
    """Small synchronous client for the local OpenCode server."""

    def __init__(
        self,
        base_url: str,
        password: str,
        *,
        timeout: float = 15.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._timeout = timeout
        self._http = requests.Session()
        if password:
            self._http.auth = HTTPBasicAuth("opencode", password)
        self._http.headers.update({"Accept": "application/json"})
        self._http.headers.update({"User-Agent": "opencode-voice-console/0.1"})

    def close(self) -> None:
        self._http.close()

    # -- primitives -------------------------------------------------

    def _request(self, method: str, path: str, **kwargs: Any) -> requests.Response:
        kwargs.setdefault("timeout", self._timeout)
        try:
            response = self._http.request(method, f"{self.base_url}{path}", **kwargs)
        except requests.RequestException as exc:
            raise OpenCodeError(f"OpenCode is unreachable at {self.base_url}: {exc}") from exc
        if not response.ok:
            detail = response.text.strip()
            if len(detail) > 400:
                detail = detail[:400] + "…"
            raise OpenCodeError(
                f"OpenCode {method} {path} returned {response.status_code}: {detail}"
            )
        return response

    def _json(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        response = self._request(method, path, **kwargs)
        if not response.content:
            return {}
        return response.json()

    # -- sessions ---------------------------------------------------

    def list_sessions(self, limit: int = 100) -> list[Session]:
        payload = self._json("GET", "/api/session", params={"limit": max(1, limit)})
        rows = payload.get("data") or []
        sessions = [Session.from_api(row) for row in rows if isinstance(row, dict)]
        sessions = [s for s in sessions if not (s.raw.get("time") or {}).get("archived")]
        # Most recently opened first. Sessions created by background agents
        # have no viewed timestamp, so they fall below the ones actually used;
        # their last activity breaks ties.
        sessions.sort(key=lambda s: (s.viewed, s.updated), reverse=True)
        return sessions

    def get_session(self, session_id: str) -> Session:
        payload = self._json("GET", f"/api/session/{session_id}")
        row = payload.get("data")
        if not isinstance(row, dict):
            raise OpenCodeError(f"Session {session_id} was not returned by OpenCode")
        return Session.from_api(row)

    def create_session(self, title: str) -> Session:
        payload = self._json("POST", "/api/session", json={"title": title})
        row = payload.get("data")
        if not isinstance(row, dict):
            raise OpenCodeError("OpenCode did not return a session object")
        return Session.from_api(row)

    def messages(
        self,
        session_id: str,
        limit: int = 20,
        *,
        message_type: str | None = None,
    ) -> list[Message]:
        params: dict[str, Any] = {
            "limit": max(1, limit),
            "order": "desc",
        }
        if message_type:
            params["type"] = message_type
        payload = self._json(
            "GET",
            f"/api/session/{session_id}/message",
            params=params,
        )
        rows = payload.get("data") or []
        messages: list[Message] = []
        for row in reversed(rows):
            if not isinstance(row, dict):
                continue
            message = Message.from_api(row)
            if message is not None:
                messages.append(message)
        return messages

    def search_messages(
        self,
        session_id: str,
        query: str,
        *,
        limit: int = 6,
        scan: int = 200,
    ) -> list[Message]:
        """Text-bearing messages whose text contains the query (case-insensitive).

        Scans a wider window than ``recent_text_messages`` so older turns —
        for example a download that was started an hour ago — are found.
        """
        needle = query.strip().lower()
        if not needle:
            return []
        found: list[Message] = []
        for message_type in ("user", "assistant"):
            for message in self.messages(
                session_id,
                limit=scan,
                message_type=message_type,
            ):
                if needle not in message.text.lower():
                    continue
                if any(existing.id == message.id for existing in found):
                    continue
                found.append(message)
        found.sort(key=lambda message: message.created)
        return found[-max(1, limit) :]

    def recent_text_messages(
        self,
        session_id: str,
        limit: int = 12,
        *,
        assistant_scan: int = 120,
    ) -> list[Message]:
        """Return a readable mix of the latest user and assistant turns.

        A long tool loop can produce many assistant reasoning/tool steps between
        the last user prompt and the next spoken answer, so fetch user and
        assistant messages separately and keep text-bearing messages from both.
        """
        limit = max(1, limit)
        user_limit = max(2, limit // 2)
        assistant_limit = max(2, limit - user_limit)
        users = self.messages(
            session_id,
            limit=max(user_limit, 8),
            message_type="user",
        )
        assistants = self.messages(
            session_id,
            limit=max(2, min(200, assistant_scan)),
            message_type="assistant",
        )
        assistant_texts = [message for message in assistants if message.text][-assistant_limit:]
        merged = sorted(users + assistant_texts, key=lambda message: message.created)
        return merged[-max(limit, 2):]

    def prompt(self, session_id: str, text: str, delivery: str = "queue") -> dict[str, Any]:
        if delivery not in ("queue", "steer"):
            raise OpenCodeError("delivery must be 'queue' or 'steer'")
        payload = self._json(
            "POST",
            f"/api/session/{session_id}/prompt",
            json={"text": text, "delivery": delivery},
        )
        return payload.get("data") or {}

    def interrupt(self, session_id: str) -> None:
        self._request("POST", f"/api/session/{session_id}/interrupt")

    def wait_until_idle(self, session_id: str, timeout_s: float = 20.0) -> bool:
        deadline = time.monotonic() + max(0.5, timeout_s)
        while time.monotonic() < deadline:
            if not self.get_session(session_id).busy:
                return True
            time.sleep(0.4)
        return False

    def latest_assistant_reply(
        self,
        session_id: str,
        after_ms: int,
        *,
        limit: int = 30,
    ) -> Message | None:
        messages = self.messages(
            session_id,
            limit=max(limit, 60),
            message_type="assistant",
        )
        for message in reversed(messages):
            if message.completed and message.created >= after_ms and message.text:
                return message
        return None

    def active_session(self) -> Session | None:
        """Return a useful default: the newest non-archived session."""
        sessions = self.list_sessions(limit=30)
        return sessions[0] if sessions else None


def load_password() -> str:
    env = os.environ.get("OPENCODE_PASSWORD")
    if env:
        return env
    path = Path(
        os.environ.get(
            "OPENCODE_SERVICE_FILE",
            str(Path.home() / ".config/opencode/service.json"),
        )
    ).expanduser()
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return ""
    password = data.get("password")
    return str(password) if password else ""
