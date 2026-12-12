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
    # Managed Loki plans set VOICE_TALKER=local in scripts/loki-plan.sh; the
    # historical modes stay for rollback and are documented in BRANCH.md.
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
    # speech.cpp Haru dialogue (desktop config 2026-12-09). No reference voice.
    haru_url: str = "ws://127.0.0.1:8080/v1/dialogue"
    haru_model: str = "haru-4b:q8_0"
    haru_device: str = "Vulkan1"
    haru_port: int = 8080
    haru_sample_rate: int = 24000
    haru_language: str = "auto"
    # 0.5 / 2.0: the only A/B pair (scripts/haru_tune.py) that waited for the
    # question to end and did not ramble.
    haru_temperature: float = 0.5
    haru_top_k: int = 25
    haru_top_p: float = 1.0
    haru_guidance_scale: float = 2.0
    haru_user_name: str = ""
    haru_turn_silence_ms: int = 2000
    haru_readback_voice: str = "ryan"
    # Its own CPU server (haru-serve.sh): beside Haru on the NVIDIA card the
    # synthesis model left too little memory, and the iGPU is below realtime.
    haru_readback_url: str = "http://127.0.0.1:8081"
    haru_speak_first: bool = False
    # A call reserves GPU memory for all of max_seconds at start; 3600 no
    # longer fits beside the readback voice. The client reconnects at the end.
    haru_max_seconds: int = 1200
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
        voice_talker=os.environ.get("VOICE_TALKER", "haru").strip().lower() or "haru",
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
        haru_url=os.environ.get(
            "HARU_URL", "ws://127.0.0.1:8080/v1/dialogue"
        ).rstrip("/"),
        haru_model=os.environ.get("HARU_MODEL", "haru-4b:q8_0"),
        haru_device=os.environ.get("HARU_DEVICE", "Vulkan1"),
        haru_port=int(os.environ.get("HARU_PORT", "8080") or 8080),
        haru_sample_rate=int(os.environ.get("HARU_SAMPLE_RATE", "24000") or 24000),
        haru_language=os.environ.get("HARU_LANGUAGE", "en"),
        haru_temperature=float(os.environ.get("HARU_TEMPERATURE", "0.5") or 0.5),
        haru_top_k=int(os.environ.get("HARU_TOP_K", "25") or 25),
        haru_top_p=float(os.environ.get("HARU_TOP_P", "1") or 1),
        haru_guidance_scale=float(os.environ.get("HARU_GUIDANCE_SCALE", "2.0") or 2.0),
        haru_user_name=os.environ.get("HARU_USER_NAME", "").strip(),
        haru_turn_silence_ms=int(os.environ.get("HARU_TURN_SILENCE_MS", "2000") or 2000),
        haru_readback_voice=os.environ.get("HARU_READBACK_VOICE", "ryan").strip() or "ryan",
        haru_readback_url=os.environ.get(
            "HARU_READBACK_URL", "http://127.0.0.1:8081"
        ).rstrip("/"),
        haru_speak_first=os.environ.get("HARU_SPEAK_FIRST", "").strip().lower()
        in ("1", "true", "on", "yes"),
        haru_max_seconds=int(os.environ.get("HARU_MAX_SECONDS", "1200") or 1200),
    )


def service_file_hint() -> str:
    return str(Path.home() / ".config/opencode/service.json")
