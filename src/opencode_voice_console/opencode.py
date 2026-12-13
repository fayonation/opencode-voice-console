from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import requests
from requests.auth import HTTPBasicAuth

from .worker_slot import PROVIDER, UNASSIGNED, WorkerSlot, WorkerUnavailable, discover

NEW_VOICE_SESSION = "New session"


def is_new_voice_title(title: str) -> bool:
    return title in (NEW_VOICE_SESSION, "Loki conversation")


class OpenCodeError(RuntimeError):
    """A readable OpenCode HTTP error."""


def _session_has_activity(session: "Session") -> bool:
    """True when the session has real model work, not just metadata bumps."""
    tokens = (session.raw or {}).get("tokens")
    if not isinstance(tokens, dict):
        return False
    for key, value in tokens.items():
        if key == "cache" and isinstance(value, dict):
            if any(isinstance(v, (int, float)) and v > 0 for v in value.values()):
                return True
        elif isinstance(value, (int, float)) and value > 0:
            return True
    return False


def order_sessions(sessions: list["Session"], *,
                   include_children: bool = False) -> list["Session"]:
    """Stable newest-first order, hiding agent child sessions by default.

    Busy sessions come first, then sessions with real model work; empty
    "New session" rows fall to the bottom. Many sessions share the same
    coarse `updated` stamp, so created/viewed/id break ties deterministically.
    """
    rows = [s for s in sessions if include_children or not s.is_subagent]
    rows.sort(key=lambda s: (
        -int(bool(s.busy)),
        -int(_session_has_activity(s)),
        -s.updated,
        -s.created,
        -s.viewed,
        s.id,
    ))
    return rows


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
    parent_id: str = ""
    created: int = 0

    @classmethod
    def from_api(cls, data: dict[str, Any]) -> "Session":
        times = data.get("time") or {}
        busy_at = int(times.get("busy") or 0)
        idle_at = int(times.get("idle") or 0)
        model = data.get("model") or {}
        location = data.get("location") or {}
        parent = data.get("parentID") or data.get("parent") or ""
        if isinstance(parent, dict):
            parent = parent.get("id") or parent.get("sessionID") or ""
        metadata = data.get("metadata")
        if not parent and isinstance(metadata, dict):
            parent = (metadata.get("parentID") or metadata.get("parentSessionID")
                      or metadata.get("parent_session_id") or "")
        return cls(
            id=str(data.get("id") or ""),
            title=str(data.get("title") or data.get("id") or "untitled"),
            directory=str(location.get("directory") or ""),
            model=str(model.get("id") or "unknown"),
            provider=str(model.get("providerID") or "unknown"),
            busy=busy_at > 0 and busy_at > idle_at,
            updated=int(times.get("updated") or times.get("created") or 0),
            raw=data,
            viewed=int(times.get("viewed") or 0),
            parent_id=str(parent or ""),
            created=int(times.get("created") or 0),
        )

    @property
    def is_subagent(self) -> bool:
        """A child session created by an agent, not one the owner started."""
        return bool(self.parent_id)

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

    def list_sessions(self, limit: int = 100, *,
                      include_children: bool = False) -> list[Session]:
        payload = self._json("GET", "/api/session", params={
            "limit": max(1, limit), "order": "desc", "archived": "false",
        })
        rows = payload.get("data") or []
        sessions = [Session.from_api(row) for row in rows if isinstance(row, dict)]
        sessions = [s for s in sessions if not (s.raw.get("time") or {}).get("archived")]
        return order_sessions(sessions, include_children=include_children)

    def get_session(self, session_id: str) -> Session:
        payload = self._json("GET", f"/api/session/{session_id}")
        row = payload.get("data")
        if not isinstance(row, dict):
            raise OpenCodeError(f"Session {session_id} was not returned by OpenCode")
        return Session.from_api(row)

    def create_session(self, title: str = NEW_VOICE_SESSION, *, model: tuple[str, str] | None = None) -> Session:
        body: dict[str, Any] = {"title": title}
        if model is not None:
            provider, model_id = model
            body["model"] = {"providerID": provider, "id": model_id}
        payload = self._json("POST", "/api/session", json=body)
        row = payload.get("data")
        if not isinstance(row, dict):
            raise OpenCodeError("OpenCode did not return a session object")
        return Session.from_api(row)

    def create_local_session(self) -> Session:
        # Never inherit the server's potentially remote default. A local
        # placeholder requires no probe on the Qt thread and cannot run work.
        return self.create_session(model=(PROVIDER, UNASSIGNED))

    def worker_slot(self, info: Session) -> WorkerSlot:
        if info.provider != PROVIDER:
            # A session's own worker is authoritative, local or not. Local
            # discovery must never block a remote or cloud session.
            if info.provider in ("", "unknown") or info.model in ("", "unknown"):
                return WorkerSlot("blocked", reason="This session has no model selected.")
            return WorkerSlot("busy" if info.busy else "ready", info.model,
                              "This session is already working." if info.busy else "")
        if info.busy:
            return WorkerSlot("busy", info.model, "This session is already working.")
        return discover(self, info.model)

    def prepare_worker(self, session_id: str) -> str:
        info = self.get_session(session_id)
        if info.provider != PROVIDER:
            if info.provider in ("", "unknown") or info.model in ("", "unknown"):
                raise WorkerUnavailable("This session has no model selected.")
            if info.busy:
                raise WorkerUnavailable("This session is already working.")
            inbox = self._json("GET", f"/api/session/{session_id}/inbox")
            if inbox.get("data") != [] or self.pending_prompts(session_id):
                raise WorkerUnavailable("The session has pending work. Nothing was sent.")
            return info.model
        slot = self.worker_slot(info)
        if slot.state != "ready":
            raise WorkerUnavailable(slot.reason)
        inbox = self._json("GET", f"/api/session/{session_id}/inbox")
        if inbox.get("data") != [] or self.pending_prompts(session_id):
            raise WorkerUnavailable("The session has pending work. Nothing was sent.")
        if info.model != slot.model:
            # V2 binds models to sessions, not individual prompt payloads.
            current = self.get_session(session_id)
            if current.busy or current.provider != PROVIDER or current.model != info.model:
                raise WorkerUnavailable("The session changed or has pending work. Nothing was sent.")
            self._request("POST", f"/api/session/{session_id}/model",
                          json={"model": {"providerID": PROVIDER, "id": slot.model}})
        current = self.get_session(session_id)
        if current.busy or current.provider != PROVIDER or current.model != slot.model:
            raise WorkerUnavailable("Couldn't confirm the session's worker model. Nothing was sent.")
        return slot.model

    def rename_session(self, session_id: str, title: str) -> None:
        self._request("PATCH", f"/api/session/{session_id}", json={"title": title})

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

    def prompt(
        self, session_id: str, text: str, delivery: str = "queue", *, message_id: str | None = None
    ) -> dict[str, Any]:
        if delivery not in ("queue", "steer"):
            raise OpenCodeError("delivery must be 'queue' or 'steer'")
        payload = self._json(
            "POST",
            f"/api/session/{session_id}/prompt",
            json={"text": text, "delivery": delivery, **({"id": message_id} if message_id else {})},
        )
        return payload.get("data") or {}

    def request_result(self, session_id: str, message_id: str) -> dict[str, Any]:
        """Resolve an exact delivered input's transcript interval, never by time.

        V2 has no assistant parent ID. An intervening input makes attribution
        ambiguous; fail closed instead of assigning another request's result.
        """
        rows: list[dict[str, Any]] = []
        params: dict[str, Any] = {"limit": 100, "order": "desc"}
        for _ in range(20):
            page = self._json("GET", f"/api/session/{session_id}/message", params=params)
            batch = page.get("data") or []
            rows = list(reversed(batch)) + rows
            if any(row.get("id") == message_id for row in batch):
                break
            cursor = (page.get("cursor") or {}).get("next")
            if not cursor:
                return {"state": "queued", "text": ""}
            params = {"limit": 100, "cursor": cursor}
        else:
            return {"state": "unresolved", "text": "Request outside correlation window."}
        start = next((i for i, row in enumerate(rows) if row.get("id") == message_id), None)
        if start is None:
            return {"state": "queued", "text": ""}
        # A prior input in the same window is normal turn adjacency, not proof
        # that this request's result belongs to someone else. Only inputs that
        # arrive *after* this one make the execution combined.
        ambiguous = False
        result = ""
        result_id = ""
        pending_children: set[str] = set()
        waiting_for_child = False
        for row in rows[start + 1:]:
            kind = row.get("type")
            if waiting_for_child:
                if kind == "user":
                    return {"state": "ambiguous", "text":
                            "Another request arrived before I could confirm the background result."}
                metadata = row.get("metadata") or {}
                child = metadata.get("childID")
                if kind == "synthetic" and metadata.get("source") == "subagent" and child in pending_children:
                    pending_children.remove(child)
                    result = result_id = ""
                    waiting_for_child = False
                continue
            if kind == "idle":
                # V2 can reject a route before creating any assistant message.
                # A failed execution must not turn a partial note into success.
                if not ambiguous and row.get("outcome") == "failed":
                    error = row.get("error") or {}
                    reason = error.get("message") if isinstance(error, dict) else str(error)
                    return {"state": "error", "text": reason or "The worker failed before returning a result.",
                            "message_id": str(row.get("id") or "")}
                if ambiguous and result:
                    # Several inputs shared one execution. Never pretend this
                    # was our own isolated reply, but do not discard the work.
                    return {"state": "ambiguous", "text": result, "message_id": result_id}
                if pending_children:
                    waiting_for_child = True
                    continue
                if not result:
                    return {"state": "ambiguous",
                            "text": "The worker finished without a text result. Check the session itself."}
                return {"state": "done", "text": result, "message_id": result_id}
            if kind == "user":
                ambiguous = True  # a second real request joined this execution
                continue
            if kind in ("synthetic", "compaction"):
                metadata = row.get("metadata") or {}
                if metadata.get("source") == "subagent":
                    child = metadata.get("childID")
                    if child in pending_children:
                        pending_children.remove(child)
                    else:
                        ambiguous = True
                continue
            if kind == "assistant":
                for part in row.get("content") or []:
                    if not isinstance(part, dict) or part.get("type") != "tool" or part.get("name") != "subagent":
                        continue
                    metadata = (part.get("state") or {}).get("metadata") or {}
                    child = metadata.get("sessionID")
                    if metadata.get("status") == "running" and isinstance(child, str):
                        pending_children.add(child)
                error = row.get("error")
                if isinstance(error, dict) and error.get("type") == "aborted":
                    return {"state": "cancelled", "text": "Stopped at your request."}
                if error:
                    return {"state": "error", "text": str(error)}
                if (row.get("time") or {}).get("completed") and _message_text(row):
                    result, result_id = _message_text(row), str(row.get("id") or "")
                    # A stop message alone is not an execution boundary: queued
                    # inputs can share one execution. Wait for its durable idle.
        return {"state": "running", "text": ""}

    def interrupt(self, session_id: str) -> None:
        self._request("POST", f"/api/session/{session_id}/interrupt")

    def pending_prompts(self, session_id: str) -> list[dict[str, Any]]:
        """Questions (forms) and permission requests the session waits on.

        Each row carries `_kind` ("form" or "permission") for `reply_prompt`.
        """
        rows: list[dict[str, Any]] = []
        for kind in ("form", "permission"):
            payload = self._json("GET", f"/api/session/{session_id}/{kind}")
            rows += [
                {**row, "_kind": kind}
                for row in payload.get("data") or []
                if isinstance(row, dict) and row.get("id")
            ]
        return rows

    def reply_prompt(self, prompt: dict[str, Any], body: dict[str, Any]) -> None:
        kind = prompt["_kind"]
        self._request(
            "POST",
            f"/api/session/{prompt['sessionID']}/{kind}/{prompt['id']}/reply",
            json=body,
        )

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
