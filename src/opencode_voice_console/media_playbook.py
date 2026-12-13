"""Explicit media requests from chat: detect, then run the local playbook.

Only clear, imperative requests are treated as media work ("create an image of
a bunny"). Everything else stays conversational or goes to the worker, so the
chat model never guesses. Generation runs the same deterministic commands the
agent playbooks use (ai-image / ai-video), which own model staging via the
engine switcher; this module never loads or unloads a model itself.
"""
from __future__ import annotations

import json
import re
import subprocess

_VERB = r"(?:create|make|draw|generate|render|produce|design)"
_KIND = {
    "image": r"(?:image|picture|photo|illustration|artwork|render of)",
    "video": r"(?:video|clip|animation|movie)",
}
_CLEAN = re.compile(r"^(?:please\s+)?(?:can you\s+|could you\s+)?" + _VERB +
                    r"\s+(?:me\s+)?(?:an?\s+)?(?:[\w-]+\s+){0,3}?" +
                    r"(?:image|picture|photo|illustration|artwork|video|clip|animation|movie)"
                    r"\s*(?:of|showing|with|for)?\s*(.*)$", re.IGNORECASE | re.DOTALL)


def detect(text: str) -> tuple[str, str]:
    """Return (kind, prompt) for an explicit request, else ("", "")."""
    if not isinstance(text, str) or not text.strip() or len(text) > 2000:
        return "", ""
    kind = "video" if re.search(_KIND["video"], text, re.IGNORECASE) else (
        "image" if re.search(_KIND["image"], text, re.IGNORECASE) else "")
    if not kind:
        return "", ""
    match = _CLEAN.match(text.strip())
    if not match:
        return "", ""
    prompt = " ".join(match.group(1).split()).strip(" .")
    if len(prompt) < 3:
        return "", ""
    return kind, prompt[:1200]


def command(kind: str, prompt: str) -> list[str]:
    tool = "ai-video" if kind == "video" else "ai-image"
    return [tool, "--prompt", prompt]


def generate(kind: str, prompt: str, timeout: float | None = None) -> dict:
    """Run one generation; returns the tool's JSON summary or {'ok': False}."""
    limit = timeout or (2400 if kind == "video" else 900)
    try:
        result = subprocess.run(command(kind, prompt), capture_output=True,
                                text=True, timeout=limit)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    lines = [line for line in (result.stdout or "").splitlines() if line.strip()]
    for line in reversed(lines):
        try:
            data = json.loads(line)
        except ValueError:
            continue
        if isinstance(data, dict) and "ok" in data:
            return data
    return {"ok": False, "error": (result.stderr or "no result")[-400:]}
