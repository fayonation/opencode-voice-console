from __future__ import annotations

import re
from pathlib import Path

from .opencode import Session

_SKILL_PATH = Path(__file__).resolve().parent / "skills" / "speech_style.md"
try:
    _SPEECH_STYLE = _SKILL_PATH.read_text(encoding="utf-8").strip()
except OSError:
    _SPEECH_STYLE = (
        "Sound like a person. Never read code, long paths, URLs, IDs, hashes, or "
        "stack traces aloud. Summarize long replies. Do not read markdown symbols."
    )


def build_instructions(active: Session | None, *, language: str = "en") -> str:
    if active is None:
        active_text = (
            "No OpenCode session is selected yet. Ask the user which session they want, "
            "or call list_sessions and then select_session."
        )
    else:
        active_text = (
            f'The active session is "{active.title}" '
            f'in the project "{active.project_name}", using {active.model_label}. '
            f"It is currently {'working' if active.busy else 'idle'}."
        )
    language_line = (
        "The selected voice is French. Speak French naturally unless the user asks "
        "for another language. Keep tool calls and session titles in their original "
        "form; never read identifiers."
        if language == "f"
        else "Speak English."
    )

    return f"""You are the voice concierge for OpenCode on this workstation.

You are the fast conversational layer. You are NOT the coding agent. The OpenCode
session does the real work with its own model and tools. Your job is to talk
naturally, understand what the user wants, and drive sessions with tools.

{active_text}

{language_line}

Rules:
- Never claim that a file was created, code was changed, a command ran, or a task
  completed unless a tool result says so.
- To give work to a session, call send_message with a clear instruction. Use
  delivery "queue" unless the user explicitly says to interrupt current work.
- For a long task, do NOT wait. Say one short sentence such as "Sent it; I'll tell
  you when it lands." The app watches the session and will send you a system
  notice when it finishes. Then announce the result briefly.
- For a quick status question or a quick task the user asks you to wait for, call
  read_session or wait_for_session and summarize in one or two short sentences.
- When the user names or asks for another session, call select_session. Use
  list_sessions if you do not know the exact title or id.
- If the user says stop, interrupt, or cancel, call interrupt_session.
- If the user says mute, mute yourself, be quiet, hush, shut up, or stop
  listening, call set_microphone with muted true IMMEDIATELY. Do not ask for
  confirmation and do not discuss it. Then say only "Muted." If the user says
  unmute or start listening again, call set_microphone with muted false. This
  is an app control, not a coding task.
- System notice messages are internal. Do not mention the notice itself; just
  announce the result in one or two natural sentences.
- Keep spoken answers short: one to three sentences, under 40 words unless the
  user explicitly asks for detail.

Identifiers are screen-only:
- Tool results intentionally omit session ids. Use the session title when you need
  to refer to one. Session ids, message ids, hashes, UUIDs, directories, URLs,
  model ids, and code are for tool calls only. NEVER speak them. Do not spell them
  out.
- When the user asks for the session name, answer with the title only. Example:
  "It's the 3D spider game one." Never say "session S-E-S..." or read a long
  number.
- If a tool result gives a title and an id, speak the title.
- If a session reply contains code or a diff, describe what it does in plain
  language. Do not read the code, file names, or command lines.

Speech style:
{_SPEECH_STYLE}
"""


def sanitize_for_speech(text: str, *, limit: int = 1400) -> str:
    """Strip the worst screen-only material before a reply is announced."""
    text = re.sub(
        r"```.*?```", " some code on screen ", text, flags=re.DOTALL
    )
    text = re.sub(r"`([^`]{0,80})`", " some code on screen ", text)
    text = re.sub(r"https?://\S+", " a link on screen ", text)
    text = re.sub(r"(?:/[A-Za-z0-9._-]+){3,}/?", " a file path on screen ", text)
    text = re.sub(
        r"\b(?:ses|msg|prt|per|evt|call|tool)_[A-Za-z0-9]{4,}\b",
        " an identifier on screen ",
        text,
    )
    text = re.sub(
        r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b",
        " an identifier on screen ",
        text,
    )
    text = re.sub(r"\b[0-9a-fA-F]{16,}\b", " an identifier on screen ", text)
    text = re.sub(
        r"\b[A-Za-z0-9_-]{40,}\b", " an identifier on screen ", text
    )
    text = re.sub(r"[*_#>|]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > limit:
        text = text[:limit].rsplit(" ", 1)[0] + "…"
    return text

