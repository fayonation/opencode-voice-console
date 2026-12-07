from __future__ import annotations

from dataclasses import dataclass

DEFAULT_VOICE = "bm_george"
DEFAULT_SPEED = 1.15

SPEED_OPTIONS: tuple[float, ...] = (1.0, 1.05, 1.1, 1.15, 1.2, 1.25, 1.3, 1.4)


def speed_label(speed: float) -> str:
    return f"{speed:.2f}×"


@dataclass(frozen=True)
class VoiceOption:
    id: str
    label: str
    lang: str
    note: str = ""


VOICE_OPTIONS: tuple[VoiceOption, ...] = (
    VoiceOption("bm_george", "George — British male", "b", "approved default"),
    VoiceOption("bf_emma", "Emma — British female", "b", "best British grade"),
    VoiceOption("bm_fable", "Fable — British male", "b"),
    VoiceOption("bf_isabella", "Isabella — British female", "b"),
    VoiceOption("bm_lewis", "Lewis — British male", "b"),
    VoiceOption("bf_alice", "Alice — British female", "b"),
    VoiceOption("bf_lily", "Lily — British female", "b"),
    VoiceOption("bm_daniel", "Daniel — British male", "b"),
    VoiceOption("ff_siwis", "Siwis — French female", "f", "speaks French"),
)

VOICE_BY_ID = {option.id: option for option in VOICE_OPTIONS}


def voice_option(voice_id: str) -> VoiceOption:
    return VOICE_BY_ID.get(voice_id, VOICE_BY_ID[DEFAULT_VOICE])
