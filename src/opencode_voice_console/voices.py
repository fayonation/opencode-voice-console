from __future__ import annotations

from dataclasses import dataclass

DEFAULT_VOICE = "bm_fable"

# The two characters the owner chose. They are local Kokoro voices, not a
# general voice catalogue.
LUNA_VOICE = "ff_siwis"
DEFAULT_SPEED = 1.0
SPEED_OPTIONS: tuple[float, ...] = (1.0, 1.15, 0.9)
ACK_TEXT = {
    "action": "On it.",
    "receipt": "Check in.",
    "repeat": "I didn't catch that. Please try again.",
    "continue": "I only caught part of that. Please continue.",
}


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
    VoiceOption(LUNA_VOICE, "Luna", "f"),
)

# Temporary Plan B catalogue: accents LFM3-Audio can actually produce through
# llama.cpp (one female and one male per language). The engine's own presets are
# Mandarin/Japanese/Korean speakers, which is why they sounded wrong in English.
_LFM3_ALL_LANGUAGES: tuple[tuple[str, str], ...] = (
    ("en-gb", "British"),
    ("en-us", "American"),
    ("fr", "French"),
    ("de", "German"),
    ("es", "Spanish"),
    ("it", "Italian"),
    ("pt", "Portuguese"),
    ("nl", "Dutch"),
    ("pl", "Polish"),
    ("sv", "Swedish"),
    ("da", "Danish"),
    ("fi", "Finnish"),
    ("el", "Greek"),
    ("he", "Hebrew"),
    ("ar", "Arabic"),
    ("tr", "Turkish"),
    ("ja", "Japanese"),
    ("ko", "Korean"),
    ("zh", "Chinese"),
)
# Plan B voices chosen by the owner. LFM3 has one female and one male timbre per
# language; English text carries that language's accent. The full list is kept
# above so widening the picker again is a one-line change.
LFM3_VOICES: tuple[tuple[str, str], ...] = (
    ("da:male", "Loki · Danish"),
    ("fr:female", "Luna · French"),
)
LFM3_DEFAULT_VOICE = "da:male"


def lfm3_persona(voice: str) -> str:
    """The selected engine voice decides whose personality answers."""
    return LUNA_VOICE if voice.endswith(":female") else DEFAULT_VOICE


CHARACTERS = tuple((option.id, option.label) for option in VOICE_OPTIONS)
VOICE_BY_ID = {option.id: option for option in VOICE_OPTIONS}


def voice_option(voice_id: str) -> VoiceOption:
    return VOICE_BY_ID.get(voice_id, VOICE_BY_ID[DEFAULT_VOICE])
