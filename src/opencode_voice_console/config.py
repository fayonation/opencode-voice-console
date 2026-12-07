from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from .opencode import load_password


@dataclass(frozen=True)
class Config:
    opencode_url: str
    voice_url: str
    opencode_password: str
    voice_service: str
    voice_model: str
    send_rate: int = 16000
    recv_rate: int = 24000
    playback_buffer_ms: int = 300


def load_config() -> Config:
    return Config(
        opencode_url=os.environ.get("OPENCODE_URL", "http://127.0.0.1:49374").rstrip("/"),
        voice_url=os.environ.get("VOICE_URL", "ws://127.0.0.1:8766/v1/realtime"),
        opencode_password=load_password(),
        voice_service=os.environ.get("VOICE_SERVICE", "s2s-agent.service"),
        voice_model=os.environ.get("VOICE_MODEL", "liquid-fusion-2b-pool3"),
    )


def service_file_hint() -> str:
    return str(Path.home() / ".config/opencode/service.json")
