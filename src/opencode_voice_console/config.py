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
    # Systemd unit that serves the voice LLM (e.g. the CPU-only LFM service).
    # When set, wake checks/starts this unit instead of loading a
    # local-model@ GPU unit for `voice_model`.
    voice_model_unit: str = ""
    # Base URL of the voice LLM server, used by the status badge telemetry.
    voice_llm_url: str = ""
    # Session work gets forwarded to (id or title substring); empty means
    # "the active session".
    voice_main_session: str = ""
    # Talker role: "legacy" = the LFM responses-API concierge, "convfill" =
    # the Qwen-0.6B-ConvFill sidecar (ack/filler/knowledge Talker).
    # Default flipped to convfill in Wave 4 once the REQ-7 gates passed
    # (see specs/baseline.md §6); `VOICE_TALKER=legacy` rolls back.
    voice_talker: str = "convfill"
    # Base URL of the convfill-talker sidecar (HTTP, JSON + NDJSON).
    convfill_url: str = ""
    convfill_ack_deadline_ms: int = 250
    convfill_first_filler_ms: int = 5000
    convfill_repeat_filler_ms: int = 20000
    # Speak intermediate assistant messages while the session works. Default
    # off: every status line the agent prints would otherwise be paraphrased
    # aloud mid-turn ("let me check this…"). Ack + fillers + the final
    # result are still spoken.
    convfill_progress_relay: bool = False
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
        voice_model_unit=os.environ.get("VOICE_MODEL_UNIT", ""),
        voice_llm_url=os.environ.get("VOICE_LLM_URL", "http://127.0.0.1:18088"),
        voice_main_session=os.environ.get("VOICE_MAIN_SESSION", ""),
        voice_talker=os.environ.get("VOICE_TALKER", "convfill").strip().lower() or "convfill",
        convfill_url=os.environ.get("CONVFILL_URL", "http://127.0.0.1:18090").rstrip("/"),
        convfill_ack_deadline_ms=int(
            os.environ.get("CONVFILL_ACK_DEADLINE_MS", "250") or 250
        ),
        convfill_first_filler_ms=int(
            os.environ.get("CONVFILL_FIRST_FILLER_MS", "5000") or 5000
        ),
        convfill_repeat_filler_ms=int(
            os.environ.get("CONVFILL_REPEAT_FILLER_MS", "20000") or 20000
        ),
        convfill_progress_relay=(
            os.environ.get("CONVFILL_PROGRESS_RELAY", "").strip().lower()
            in ("1", "true", "on", "yes")
        ),
    )


def service_file_hint() -> str:
    return str(Path.home() / ".config/opencode/service.json")
