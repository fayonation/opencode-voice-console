from __future__ import annotations

import time
from typing import Any, Callable

from .opencode import Message, OpenCodeClient, OpenCodeError, Session
from .state import SessionState

ToolCallback = Callable[[Session], None]
SentCallback = Callable[[Session, int, str], None]
AnsweredCallback = Callable[[str], None]
AppControlCallback = Callable[[str, bool], None]


TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "name": "list_sessions",
        "description": (
            "List the OpenCode sessions on this machine, most recently opened first. "
            "Use this when the user asks what sessions exist, or before selecting one by name."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 25,
                    "description": "Maximum sessions to return. Default 15.",
                }
            },
            "additionalProperties": False,
        },
    },
    {
        "type": "function",
        "name": "select_session",
        "description": (
            "Switch the active OpenCode session. Use the session title, or a unique part "
            "of it. The UI and the voice context switch with it."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "title": {
                    "type": "string",
                    "description": "The session title, or a unique part of it.",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "type": "function",
        "name": "send_message",
        "description": (
            "Send a work request or question to the active (or named) OpenCode session. "
            "This is how you make the real coding agent act. Use delivery 'queue' unless "
            "the user explicitly says to interrupt current work."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "The instruction for the session."},
                "title": {
                    "type": "string",
                    "description": "The session title, or a unique part of it.",
                },
                "delivery": {"type": "string", "enum": ["queue", "steer"]},
            },
            "required": ["text"],
            "additionalProperties": False,
        },
    },
    {
        "type": "function",
        "name": "read_session",
        "description": (
            "Read the latest user and assistant messages from a session. Use for status, "
            "what the agent said, or to summarize a finished task."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "title": {
                    "type": "string",
                    "description": "The session title, or a unique part of it.",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 20,
                    "description": "How many recent messages to return. Default 8.",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "type": "function",
        "name": "session_status",
        "description": "Return whether a session is working or idle, plus its model and project.",
        "parameters": {
            "type": "object",
            "properties": {
                "title": {
                    "type": "string",
                    "description": "The session title, or a unique part of it.",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "type": "function",
        "name": "wait_for_session",
        "description": (
            "Wait briefly for a session to become idle, then report. Only use this for a "
            "quick task the user asked you to wait for; never for long work. The app will "
            "announce long work when it finishes."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "title": {
                    "type": "string",
                    "description": "The session title, or a unique part of it.",
                },
                "timeout_s": {
                    "type": "number",
                    "minimum": 1,
                    "maximum": 30,
                    "description": "Seconds to wait. Default 15.",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "type": "function",
        "name": "interrupt_session",
        "description": "Stop the current run in a session. Use only when the user says stop or interrupt.",
        "parameters": {
            "type": "object",
            "properties": {
                "title": {
                    "type": "string",
                    "description": "The session title, or a unique part of it.",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "type": "function",
        "name": "set_microphone",
        "description": (
            "Mute or unmute the console microphone immediately. Use this the moment the "
            "user says mute, mute yourself, be quiet, hush, shut up, or stop listening. "
            "Use muted false when the user says unmute or start listening. This is an app "
            "control, not a session change; do not ask for confirmation."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "muted": {
                    "type": "boolean",
                    "description": "true mutes the microphone, false unmutes it.",
                }
            },
            "required": ["muted"],
            "additionalProperties": False,
        },
    },
]


class ToolExecutor:
    """Executes the voice model's OpenCode tools in the client process."""

    def __init__(
        self,
        client: OpenCodeClient,
        state: SessionState,
        *,
        on_select: ToolCallback | None = None,
        on_sent: SentCallback | None = None,
        on_answered: AnsweredCallback | None = None,
        on_app_control: AppControlCallback | None = None,
    ) -> None:
        self.client = client
        self.state = state
        self.on_select = on_select
        self.on_sent = on_sent
        self.on_answered = on_answered
        self.on_app_control = on_app_control

    def execute(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        try:
            if name == "list_sessions":
                return self._list_sessions(arguments)
            if name == "select_session":
                return self._select_session(arguments)
            if name == "send_message":
                return self._send_message(arguments)
            if name == "read_session":
                return self._read_session(arguments)
            if name == "session_status":
                return self._session_status(arguments)
            if name == "wait_for_session":
                return self._wait_for_session(arguments)
            if name == "interrupt_session":
                return self._interrupt_session(arguments)
            if name == "set_microphone":
                return self._set_microphone(arguments)
            return {"error": f"Unknown tool: {name}"}
        except (OpenCodeError, ValueError) as exc:
            return {"error": str(exc)}
        except Exception as exc:  # keep the voice loop alive
            return {"error": f"{type(exc).__name__}: {exc}"}

    # -- session resolution ----------------------------------------

    def _resolve(self, arguments: dict[str, Any]) -> Session:
        session_id = str(arguments.get("session_id") or "").strip()
        if session_id:
            return self.client.get_session(session_id)

        title = str(arguments.get("title") or "").strip()
        if title:
            sessions = self.client.list_sessions(limit=100)
            lowered = title.lower()
            exact = [s for s in sessions if s.title.lower() == lowered]
            if len(exact) == 1:
                return exact[0]
            partial = [s for s in sessions if lowered in s.title.lower()]
            if len(partial) == 1:
                return partial[0]
            if len(partial) > 1:
                names = "; ".join(s.title for s in partial[:5])
                raise ValueError(f"Multiple sessions match '{title}': {names}. Use a session id.")
            raise ValueError(f"No session matches '{title}'. Use list_sessions first.")

        active_id = self.state.id
        if not active_id:
            raise ValueError("No active session. Use list_sessions and select_session first.")
        return self.client.get_session(active_id)

    # -- tools ------------------------------------------------------

    def _list_sessions(self, arguments: dict[str, Any]) -> dict[str, Any]:
        limit = int(arguments.get("limit") or 15)
        limit = max(1, min(limit, 25))
        sessions = self.client.list_sessions(limit=60)
        active = self.state.snapshot()
        return {
            "active_session": active.title if active else None,
            "sessions": [
                {
                    "title": session.title,
                    "project": session.project_name,
                    "model": session.model_label,
                    "status": "working" if session.busy else "idle",
                    "last_updated": _iso_time(session.updated),
                    "last_opened": _iso_time(session.viewed),
                    "active": bool(active and active.id == session.id),
                }
                for session in sessions[:limit]
            ],
        }

    def _select_session(self, arguments: dict[str, Any]) -> dict[str, Any]:
        session = self._resolve(arguments)
        self.state.set(session)
        if self.on_select:
            self.on_select(session)
        return {
            "selected": True,
            "title": session.title,
            "project": session.project_name,
            "model": session.model_label,
            "status": "working" if session.busy else "idle",
        }

    def _send_message(self, arguments: dict[str, Any]) -> dict[str, Any]:
        text = str(arguments.get("text") or "").strip()
        if not text:
            raise ValueError("send_message needs non-empty text")
        delivery = str(arguments.get("delivery") or "queue")
        if delivery not in ("queue", "steer"):
            raise ValueError("delivery must be 'queue' or 'steer'")
        session = self._resolve(arguments)
        was_busy = session.busy
        sent = self.client.prompt(session.id, text, delivery=delivery)
        prompt_id = str(sent.get("id") or "")
        sent_ms = int((sent.get("time") or {}).get("created") or (time.time() * 1000))
        if self.on_sent:
            self.on_sent(session, sent_ms, prompt_id)
        return {
            "sent": True,
            "title": session.title,
            "delivery": delivery,
            "was_busy": was_busy,
            "note": (
                "Queued behind the session's current work."
                if was_busy and delivery == "queue"
                else "Sent to the session."
            ),
        }

    def _read_session(self, arguments: dict[str, Any]) -> dict[str, Any]:
        session = self._resolve(arguments)
        limit = int(arguments.get("limit") or 8)
        limit = max(1, min(limit, 20))
        messages = self.client.recent_text_messages(session.id, limit=limit)
        rows: list[dict[str, str]] = []
        total = 0
        for message in messages:
            if message.role not in ("user", "assistant", "synthetic", "system"):
                continue
            text = _truncate(message.text, 1500)
            total += len(text)
            rows.append({"role": message.role, "text": text})
            if total >= 5000:
                break
        return {
            "title": session.title,
            "status": "working" if session.busy else "idle",
            "messages": rows,
        }

    def _session_status(self, arguments: dict[str, Any]) -> dict[str, Any]:
        session = self._resolve(arguments)
        return {
            "title": session.title,
            "project": session.project_name,
            "model": session.model_label,
            "status": "working" if session.busy else "idle",
            "last_updated": _iso_time(session.updated),
        }

    def _wait_for_session(self, arguments: dict[str, Any]) -> dict[str, Any]:
        session = self._resolve(arguments)
        timeout_s = float(arguments.get("timeout_s") or 15)
        timeout_s = max(1.0, min(timeout_s, 30.0))
        idle = self.client.wait_until_idle(session.id, timeout_s=timeout_s)
        if idle and self.on_answered:
            self.on_answered(session.id)
        return {
            "title": session.title,
            "status": "idle" if idle else "working",
            "waited_s": timeout_s,
            "note": (
                "The session is idle."
                if idle
                else "Still working; the app will announce when it finishes."
            ),
        }

    def _interrupt_session(self, arguments: dict[str, Any]) -> dict[str, Any]:
        session = self._resolve(arguments)
        self.client.interrupt(session.id)
        return {
            "interrupted": True,
            "title": session.title,
        }

    def _set_microphone(self, arguments: dict[str, Any]) -> dict[str, Any]:
        if "muted" not in arguments:
            raise ValueError("set_microphone needs a muted boolean")
        muted = bool(arguments.get("muted"))
        if self.on_app_control:
            self.on_app_control("muted", muted)
        return {
            "muted": muted,
            "note": "Microphone muted." if muted else "Microphone live.",
        }


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + "…"


def _iso_time(ms: int) -> str:
    if ms <= 0:
        return "unknown"
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ms / 1000))
