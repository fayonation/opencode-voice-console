"""Background-session notices.

A session that is not the one on screen can still finish an answer or ask a
question. These pure helpers turn that state into one small dict per session
so the caller can badge a list and speak the notice without parsing the
OpenCode payload again.
"""

from __future__ import annotations

import time
from typing import Any, Iterable

from .pending_prompts import spoken_prompt

QUESTION = "?"
ANSWER = "✉"


def _now_ms(now: int | float | None) -> int:
    return int(time.time() * 1000) if now is None else int(now)


def _title(session: Any) -> str:
    return str(getattr(session, "title", "") or getattr(session, "id", "") or "Untitled")


def _label(title: str) -> str:
    """Avoid "Session Session A" when the title already starts with Session."""
    return title if title.lower().startswith("session ") else f"Session {title}"


def _norm_text(text: Any) -> str:
    return " ".join(str(text or "").split())


def _fingerprint(kind: str, ident: Any, text: str, stamp: Any = 0) -> str:
    """The API id when there is one, otherwise a stable content fallback."""
    value = str(ident or "").strip()
    if value:
        return value
    return f"{kind}:{stamp}:{text}"


def answer_notice(session: Any, message: Any, now: int | None = None) -> dict[str, Any]:
    """A finished assistant reply from a session that is not on screen."""
    text = _norm_text(getattr(message, "text", ""))
    title = _title(session)
    return {
        "session_id": str(getattr(session, "id", "") or ""),
        "title": title,
        "kind": "answer",
        "fingerprint": _fingerprint("answer", getattr(message, "id", ""), text, getattr(message, "created", 0)),
        "text": text,
        "spoken": f"{_label(title)} has an answer.",
        "at": _now_ms(now),
    }


def question_notice(session: Any, prompt: dict[str, Any], now: int | None = None) -> dict[str, Any]:
    """A pending question or permission request from another session."""
    text = spoken_prompt(prompt)
    title = _title(session)
    return {
        "session_id": str(getattr(session, "id", "") or ""),
        "title": title,
        "kind": "question",
        "fingerprint": _fingerprint("question", prompt.get("id"), text),
        "text": text,
        "spoken": f"{_label(title)} is asking: {text}",
        "at": _now_ms(now),
    }


def merge(notices: dict[str, dict[str, Any]], notice: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Copy `notices` with `notice` replacing the one for its session."""
    merged = dict(notices)
    merged[str(notice["session_id"])] = notice
    return merged


def marker(notice: dict[str, Any] | None) -> str:
    """The list badge: a question, an answer, or nothing."""
    if not notice:
        return ""
    if notice.get("kind") == "question":
        return QUESTION
    if notice.get("kind") == "answer":
        return ANSWER
    return ""


def _newest(rows: Iterable[dict[str, Any]]) -> dict[str, Any] | None:
    best: dict[str, Any] | None = None
    for row in rows:
        if best is None or int(row.get("at") or 0) > int(best.get("at") or 0):
            best = row
    return best


def next_session_id(
    sessions: Iterable[Any],
    notices: dict[str, dict[str, Any]],
    active_id: str = "",
) -> str:
    """The session a badge should point at: questions first, then newest.

    Sessions that are no longer listed and the active session are skipped, so
    the caller never offers a notice it cannot show or one already on screen.
    """
    known = {str(getattr(session, "id", "") or "") for session in sessions}
    known.discard("")
    candidates = [
        notice
        for session_id, notice in notices.items()
        if session_id in known and session_id != active_id
    ]
    questions = [notice for notice in candidates if notice.get("kind") == "question"]
    chosen = _newest(questions) or _newest(candidates)
    return str(chosen["session_id"]) if chosen else ""


def detect(
    session: Any,
    *,
    previous_updated: dict[str, int],
    previous_busy: dict[str, bool],
    pending: dict[str, Any] | list[dict[str, Any]] | None,
    last_message: Any,
    active_id: str = "",
    first: bool = False,
) -> dict[str, Any] | None:
    """One notice for `session`, or None when there is nothing new.

    `first` is the baseline snapshot: it only records state. Busy alone is
    never an answer; only a completed assistant message created at or after
    the session's previous `updated` stamp counts. `previous_busy` is kept in
    the signature because callers already track it, but it never decides a
    notice on its own.
    """
    del previous_busy
    session_id = str(getattr(session, "id", "") or "")
    if first or not session_id or session_id == active_id:
        return None
    if pending:
        prompt = pending[0] if isinstance(pending, (list, tuple)) else pending
        if isinstance(prompt, dict) and prompt:
            return question_notice(session, prompt)
    message = last_message
    if (
        message is not None
        and getattr(message, "role", "") == "assistant"
        and bool(getattr(message, "completed", False))
        and int(getattr(message, "created", 0) or 0) >= int(previous_updated.get(session_id, 0))
        and _norm_text(getattr(message, "text", ""))
    ):
        return answer_notice(session, message)
    return None
