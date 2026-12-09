from __future__ import annotations

import time
from typing import Any, Callable

from .opencode import Message, OpenCodeClient, OpenCodeError, Session
from .prompts import sanitize_for_speech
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
            "Send a work request to the active (or named) OpenCode session so the real "
            "coding agent acts. Use delivery 'queue' unless the user explicitly says to "
            "interrupt current work. If the user wants an ANSWER back right away, use "
            "ask_session instead of send_message."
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
            "Read the latest user and assistant messages from a session's conversation. "
            "Use this whenever the user asks what happened, what was said, what was "
            "decided, or what the agent did. Start with the default; call it again with "
            "a larger limit if the first read did not answer the question."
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
                    "maximum": 40,
                    "description": (
                        "How many recent messages to return. Default 12; go up to 40 "
                        "for older history."
                    ),
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "type": "function",
        "name": "search_session",
        "description": (
            "Search a session's whole recent conversation for a keyword. Use this when "
            "the user asks about something specific (a file, a download, an error, a "
            "decision, a name) or when a read_session already failed to find it. This "
            "reaches much older history than read_session."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "The keyword or phrase to look for, e.g. 'FDM', 'download'.",
                },
                "title": {
                    "type": "string",
                    "description": "The session title, or a unique part of it.",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 12,
                    "description": "Maximum matching messages to return. Default 6.",
                },
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "type": "function",
        "name": "ask_session",
        "description": (
            "Ask the session's agent a short question and wait (up to 25 s) for its "
            "reply. Use this when the user says 'ask the agent', or when the "
            "conversation history does not answer their question. Returns the agent's "
            "reply text."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "The question for the agent."},
                "title": {
                    "type": "string",
                    "description": "The session title, or a unique part of it.",
                },
                "timeout_s": {
                    "type": "number",
                    "minimum": 5,
                    "maximum": 25,
                    "description": "Seconds to wait for the reply. Default 20.",
                },
            },
            "required": ["text"],
            "additionalProperties": False,
        },
    },
    {
        "type": "function",
        "name": "session_status",
        "description": (
            "Return a session's METADATA ONLY: working or idle, its model and project. "
            "This does NOT contain the conversation. If the user asks what happened or "
            "what is being downloaded, use read_session or search_session instead."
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

# Tools that act on one selected session; every such call is validated against
# the authoritative routing key server-side, not only by the prompt.
_SESSION_SCOPE_TOOLS = frozenset(
    {
        "send_message",
        "read_session",
        "search_session",
        "ask_session",
        "wait_for_session",
        "interrupt_session",
        "session_status",
    }
)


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
        # The selected session ID is the authoritative routing key, captured
        # here at dispatch time and validated server-side on every call.
        dispatch_id = getattr(self.state, "id", None)
        try:
            if name == "list_sessions":
                result = self._list_sessions(arguments)
            elif name == "select_session":
                result = self._select_session(arguments)
            elif name == "send_message":
                result = self._send_message(arguments)
            elif name == "read_session":
                result = self._read_session(arguments)
            elif name == "search_session":
                result = self._search_session(arguments)
            elif name == "ask_session":
                result = self._ask_session(arguments)
            elif name == "session_status":
                result = self._session_status(arguments)
            elif name == "wait_for_session":
                result = self._wait_for_session(arguments)
            elif name == "interrupt_session":
                result = self._interrupt_session(arguments)
            elif name == "set_microphone":
                result = self._set_microphone(arguments)
            else:
                result = {"error": f"Unknown tool: {name}"}
        except (OpenCodeError, ValueError) as exc:
            result = {"error": str(exc)}
        except Exception as exc:  # keep the voice loop alive
            result = {"error": f"{type(exc).__name__}: {exc}"}
        # Server-side routing enforcement: validate the immutable session ID
        # on every session-scoped call. A selection change mid-execution marks
        # the request stale; its completion belongs to the session it was
        # dispatched in and is never redirected into the newly selected
        # conversation.
        if name in _SESSION_SCOPE_TOOLS:
            current = getattr(self.state, "id", None)
            if current != dispatch_id:
                result["stale"] = True
                result["note"] = (
                    "The selection changed while this call ran; this result "
                    "belongs to the session it was dispatched in."
                )
        return result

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
        limit = int(arguments.get("limit") or 12)
        limit = max(1, min(limit, 40))
        messages = self.client.recent_text_messages(session.id, limit=limit)
        users = [m for m in messages if m.role == "user" and m.text]
        replies = [m for m in messages if m.role == "assistant" and m.text]

        def clean(text: str, size: int) -> str:
            return sanitize_for_speech(_truncate(text, size * 3), limit=size)

        digest = {
            "title": session.title,
            "status": "working" if session.busy else "idle",
            "summary": {
                "last_user_request": clean(users[-1].text, 160) if users else "",
                "agent_last_reply": clean(replies[-1].text, 240) if replies else "",
                "earlier_user_requests": [clean(u.text, 90) for u in users[-4:-1]],
            },
            "note": (
                "Digest of the conversation. Summarize it in your own words; "
                "never read messages verbatim. Use search_session for specific "
                "details such as files, downloads or errors."
            ),
        }
        return digest

    def _search_session(self, arguments: dict[str, Any]) -> dict[str, Any]:
        session = self._resolve(arguments)
        query = str(arguments.get("query") or "").strip()
        if not query:
            raise ValueError("query is required for search_session.")
        limit = int(arguments.get("limit") or 6)
        limit = max(1, min(limit, 12))
        messages = self.client.search_messages(session.id, query, limit=limit)
        rows = [
            {
                "role": message.role,
                "text": sanitize_for_speech(_truncate(message.text, 400), limit=150),
                "when": _iso_time(message.created),
            }
            for message in messages
        ]
        return {
            "title": session.title,
            "query": query,
            "matches": rows,
            "note": (
                "No match in the recent 400 messages."
                if not rows
                else "Matches are oldest first."
            ),
        }

    def _ask_session(self, arguments: dict[str, Any]) -> dict[str, Any]:
        session = self._resolve(arguments)
        question = str(arguments.get("text") or "").strip()
        if not question:
            raise ValueError("text is required for ask_session.")
        timeout_s = float(arguments.get("timeout_s") or 20)
        timeout_s = max(5.0, min(timeout_s, 25.0))
        sent_at = int(time.time() * 1000)
        self.client.prompt(session.id, question, delivery="queue")
        idle = self.client.wait_until_idle(session.id, timeout_s=timeout_s)
        if idle and self.on_answered:
            self.on_answered(session.id)
        reply = self.client.latest_assistant_reply(session.id, after_ms=sent_at)
        return {
            "title": session.title,
            "question": question,
            "reply": (
                sanitize_for_speech(_truncate(reply.text, 600), limit=400)
                if reply
                else ""
            ),
            "status": "idle" if idle else "working",
            "note": (
                "The agent replied."
                if reply
                else (
                    "No reply yet; the agent is still working and the app will "
                    "announce when it finishes."
                )
            ),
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
