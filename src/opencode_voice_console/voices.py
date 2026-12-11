from __future__ import annotations

from dataclasses import dataclass

DEFAULT_VOICE = "bm_fable"

# The two characters the owner chose. They are local Kokoro voices, not a
# general voice catalogue.
LAURA_VOICE = "ff_siwis"
DEFAULT_SPEED = 1.0
SPEED_OPTIONS: tuple[float, ...] = (1.0, 1.15, 0.9)


def speed_label(speed: float) -> str:
    return f"{speed:g}×"


@dataclass(frozen=True)
class VoiceOption:
    id: str
    label: str
    lang: str
    note: str = ""


VOICE_OPTIONS: tuple[VoiceOption, ...] = (
    VoiceOption("bm_fable", "Loki", "b"),
    VoiceOption(LAURA_VOICE, "Laura", "f"),
)

CHARACTERS = tuple((option.id, option.label) for option in VOICE_OPTIONS)
VOICE_BY_ID = {option.id: option for option in VOICE_OPTIONS}


def voice_option(voice_id: str) -> VoiceOption:
    return VOICE_BY_ID.get(voice_id, VOICE_BY_ID[DEFAULT_VOICE])
