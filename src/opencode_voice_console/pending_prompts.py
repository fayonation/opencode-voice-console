"""OpenCode questions and permission requests, by voice.

A session that asks the user something (the `question` tool becomes a form;
a guarded tool becomes a permission request) stays busy until it is
answered on screen. These helpers say the question aloud and turn the
user's next spoken reply into the API answer.
"""

from __future__ import annotations

import re
from pathlib import PurePosixPath
from typing import Any

_ORDINALS = {
    "first": 0,
    "second": 1,
    "third": 2,
    "fourth": 3,
    "fifth": 4,
    "last": -1,
}
_NUMBERS = {"one": 0, "two": 1, "three": 2, "four": 3, "five": 4}
_YES = re.compile(
    r"\b(yes|yeah|yep|sure|okay|ok|allow|go ahead|do it|correct|fine|approve)\b"
)
_NO = re.compile(r"\b(no|nope|don'?t|deny|reject|stop|cancel|never)\b")


def _norm(text: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9 ]+", " ", text.lower()).split())


def _visible_fields(form: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        f
        for f in form.get("fields") or []
        if isinstance(f, dict) and not f.get("hidden") and f.get("type") != "external"
    ]


def is_voice_answerable(prompt: dict[str, Any]) -> bool:
    """One question or a permission; longer forms stay on screen."""
    if prompt.get("_kind") == "permission":
        return True
    return len(_visible_fields(prompt)) == 1


def _or_list(labels: list[str]) -> str:
    if len(labels) < 2:
        return "".join(labels)
    return ", ".join(labels[:-1]) + ", or " + labels[-1]


def spoken_prompt(prompt: dict[str, Any]) -> str:
    """What Loki says for a pending question or permission request."""
    if prompt.get("_kind") == "permission":
        names = [PurePosixPath(str(r)).name or str(r) for r in prompt.get("resources") or []]
        target = f" {_or_list(names[:2])}" if names else ""
        reason = str(prompt.get("message") or "").strip()
        lead = reason or f"OpenCode wants to {prompt.get('action') or 'do something'}{target}."
        return f"{lead.rstrip('.')}. Allow it?"
    fields = _visible_fields(prompt)
    if len(fields) != 1:
        return f"OpenCode is asking {len(fields)} questions on screen."
    field = fields[0]
    question = str(field.get("description") or field.get("title") or "OpenCode asks").strip()
    question = question if question.endswith("?") else question.rstrip(".") + "?"
    labels = [str(o.get("label") or o.get("value")) for o in field.get("options") or []]
    if field.get("type") == "boolean":
        return f"{question} Yes or no?"
    if labels:
        return f"{question} {_or_list(labels)}."
    return question


def choices_for(prompt: dict[str, Any]) -> list[tuple[str, str]]:
    """Clickable answers for one prompt, as (label, value) pairs.

    Permission prompts get allow/deny. A one-field form gets its option
    labels; boolean fields get yes/no. Multi-field forms return nothing and
    stay on screen.
    """
    if prompt.get("_kind") == "permission":
        return [("Allow once", "allow once"), ("Deny", "deny")]
    fields = _visible_fields(prompt)
    if len(fields) != 1:
        return []
    field = fields[0]
    if field.get("type") == "boolean":
        return [("Yes", "yes"), ("No", "no")]
    rows: list[tuple[str, str]] = []
    for option in field.get("options") or []:
        if not isinstance(option, dict):
            continue
        label = str(option.get("label") or option.get("value") or "").strip()
        value = str(option.get("value") or label).strip()
        if label and value:
            rows.append((label, value))
    return rows[:6]


def _pick_options(field: dict[str, Any], said: str) -> list[str]:
    options = [o for o in field.get("options") or [] if isinstance(o, dict)]

    def says(name: str) -> bool:
        name = _norm(name)
        return bool(name) and re.search(rf"\b{re.escape(name)}\b", said) is not None

    picked = [
        str(o["value"])
        for o in options
        if says(str(o.get("label") or "")) or says(str(o.get("value") or ""))
    ]
    if picked:
        return picked
    for word, index in _ORDINALS.items():
        if re.search(rf"\b{word}\b", said) and options and -len(options) <= index < len(options):
            return [str(options[index]["value"])]
    match = re.search(r"\b(?:option|number)\s+(\d|one|two|three|four|five)\b", said)
    if match and options:
        token = match.group(1)
        index = int(token) - 1 if token.isdigit() else _NUMBERS[token]
        if 0 <= index < len(options):
            return [str(options[index]["value"])]
    return []


def answer_for(prompt: dict[str, Any], text: str) -> dict[str, Any] | None:
    """The reply body for `text`, or None when it does not answer the prompt."""
    said = _norm(text)
    if not said:
        return None
    if prompt.get("_kind") == "permission":
        # Speech cannot install a durable permission or infer assent from a
        # sentence mentioning yes/allow ("is it okay?", "not always").
        if said in {"no", "nope", "deny", "reject", "cancel", "do not allow"}:
            return {"decision": "reject", "message": text.strip()}
        if said in {"yes", "allow", "allow once", "approve once", "yes allow once"}:
            return {"decision": "once"}
        return None
    fields = _visible_fields(prompt)
    if len(fields) != 1:
        return None
    field = fields[0]
    key = str(field["key"])
    kind = field.get("type")
    if kind == "boolean":
        if said in {'no', 'nope', 'false', 'reject', 'cancel'}:
            return {"answer": {key: False}}
        if said in {'yes', 'yeah', 'yep', 'true', 'okay', 'ok', 'correct'}:
            return {"answer": {key: True}}
        return None
    picked = _pick_options(field, said)
    if kind == "multiselect":
        if picked:
            return {"answer": {key: picked}}
        return {"answer": {key: [text.strip()]}} if field.get("custom") else None
    if picked:
        return {"answer": {key: picked[0]}}
    if field.get("custom") or not field.get("options"):
        if kind in ("number", "integer"):
            number = re.search(r"-?\d+(?:\.\d+)?", said)
            if not number:
                return None
            value = float(number.group())
            return {"answer": {key: int(value) if kind == "integer" else value}}
        return {"answer": {key: text.strip()}}
    return None
