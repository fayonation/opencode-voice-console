from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

from .voices import DEFAULT_SPEED, VOICE_BY_ID

PREVIEW_DIR = Path.home() / ".local" / "share" / "opencode-voice-console" / "voice-previews"
PREVIEW_TEXT = (
    "Hi, I'm Loki. This is what I sound like when I help you with your sessions."
)
FRENCH_PREVIEW_TEXT = (
    "Bonjour, je suis Loki. Voici ma voix pour vous aider avec vos sessions."
)


def preview_text(lang: str) -> str:
    return FRENCH_PREVIEW_TEXT if lang == "f" else PREVIEW_TEXT


def preview_path(voice_id: str, speed: float = DEFAULT_SPEED) -> Path:
    return PREVIEW_DIR / f"{voice_id}-{speed:.2f}.wav"


def _kokoro_python() -> Path:
    configured = os.environ.get("KOKORO_PYTHON")
    if configured:
        return Path(configured).expanduser()
    candidate = Path.home() / ".venvs" / "s2s" / "bin" / "python"
    if candidate.exists():
        return candidate
    return Path(sys.executable)


# Short acknowledgements Loki plays while the main session works, so the
# user always hears an immediate "on it" instead of silence. Generated
# once per voice/speed and played straight off disk (no model in the loop).
ACK_PHRASES: dict[str, tuple[str, ...]] = {
    "en": ("On it.", "Working on that.", "Mm-hm, I hear you."),
    "f": ("Je m'en occupe.", "C'est noté, je m'en charge.", "Je vous écoute."),
}


def _slug(text: str) -> str:
    slug = "".join(c if c.isalnum() else "-" for c in text.lower()).strip("-")
    return slug[:40] or "phrase"


def phrase_path(voice_id: str, speed: float, text: str) -> Path:
    return PREVIEW_DIR / f"ack-{voice_id}-{speed:.2f}-{_slug(text)}.wav"


def _synthesize(
    voice_id: str, lang: str, speed: float, text: str, target: Path
) -> tuple[bool, str]:
    python = _kokoro_python()
    worker = Path(__file__).with_name("preview_worker.py")
    if not python.exists():
        return False, f"Kokoro Python not found: {python}"
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        result = subprocess.run(
            [
                str(python),
                str(worker),
                voice_id,
                lang,
                text,
                str(target),
                f"{speed:.2f}",
            ],
            capture_output=True,
            text=True,
            timeout=180,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"{type(exc).__name__}: {exc}"
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "preview failed").strip()
        return False, detail[-500:]
    if not target.exists() or target.stat().st_size <= 1000:
        return False, "The preview file was not created."
    return True, str(target)


def generate_preview(
    voice_id: str, lang: str, speed: float = DEFAULT_SPEED
) -> tuple[bool, str]:
    option = VOICE_BY_ID.get(voice_id)
    if option is None:
        return False, f"Unknown voice: {voice_id}"
    target = preview_path(voice_id, speed)
    if target.exists() and target.stat().st_size > 1000:
        return True, str(target)
    return _synthesize(voice_id, lang, speed, preview_text(lang), target)


def ensure_ack_phrases(
    voice_id: str, lang: str, speed: float = DEFAULT_SPEED
) -> list[Path]:
    """Generate the acknowledgement phrases once; return existing paths.

    ``lang`` is the Kokoro letter code ("a", "b", "f", ...); phrase text
    is picked by language family.
    """
    family = "f" if lang == "f" else "en"
    ready: list[Path] = []
    for text in ACK_PHRASES.get(family, ACK_PHRASES["en"]):
        target = phrase_path(voice_id, speed, text)
        if not (target.exists() and target.stat().st_size > 500):
            _synthesize(voice_id, lang, speed, text, target)
        if target.exists() and target.stat().st_size > 500:
            ready.append(target)
    return ready


def play_preview(path: str | Path) -> subprocess.Popen[bytes] | None:
    target = str(path)
    for player in ("paplay", "pw-play", "aplay"):
        executable = shutil.which(player)
        if executable:
            return subprocess.Popen(
                [executable, target],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
    return None
