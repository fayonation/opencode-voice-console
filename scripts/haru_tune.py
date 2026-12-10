"""A/B Haru's start settings on one recorded question.

Each variant opens a fresh dialogue with the app's card plus overrides, plays
the question in real time, then silence, and prints what Haru said and when.
Run with the Loki window stopped so the calls do not share the GPU.

    .venv/bin/python scripts/haru_tune.py QUESTION.wav [seconds-after]
"""

from __future__ import annotations

import json
import sys
import threading
import time
import wave
from typing import Any

from websockets.sync.client import connect

from opencode_voice_console.config import load_config
from opencode_voice_console.prompts import haru_card

RATE = 24000
STEP = int(RATE * 0.02) * 2
# Overrides on top of the app's own card and config. Results on 2026-12-10:
# instruction-style personas were read aloud; descriptive cards were not;
# only temperature 0.5 + guidance 2.0 waited for the question to end.
VARIANTS: dict[str, dict[str, Any]] = {
    "app": {},
    "hot": {"temperature": 0.7, "guidance_scale": 1.5},
    "short-turns": {"eop_bias": 3, "backchannel": "low"},
}


def read_question(path: str) -> bytes:
    with wave.open(path) as handle:
        if (handle.getframerate(), handle.getnchannels(), handle.getsampwidth()) != (RATE, 1, 2):
            raise SystemExit(f"{path}: need 24 kHz mono int16")
        return handle.readframes(handle.getnframes())


def run(url: str, overrides: dict[str, Any], question: bytes, after: float) -> tuple[str, float]:
    config = load_config()
    start: dict[str, Any] = {
        "type": "start",
        "sample_rate": RATE,
        "temperature": config.haru_temperature,
        "top_k": config.haru_top_k,
        "top_p": config.haru_top_p,
        "guidance_scale": config.haru_guidance_scale,
        "eop_bias": 0,
    }
    card = haru_card(None, user_name=config.haru_user_name)
    start.update({k: v for k, v in card.items() if v != ""})
    start.update(overrides)
    audio = b"\x00" * RATE * 2 + question + b"\x00" * int(RATE * 2 * after)
    words: list[str] = []
    first = 0.0
    with connect(url, max_size=None, open_timeout=10, ping_interval=None) as ws:
        ws.send(json.dumps(start))
        question_end = time.monotonic() + 1 + len(question) / (RATE * 2)

        def send() -> None:
            due = time.monotonic()
            for index in range(0, len(audio), STEP):
                ws.send(audio[index : index + STEP])
                due += 0.02
                time.sleep(max(0.0, due - time.monotonic()))

        sender = threading.Thread(target=send, daemon=True)
        sender.start()
        while sender.is_alive():
            try:
                message = ws.recv(timeout=0.5)
            except TimeoutError:
                continue
            if isinstance(message, str):
                event = json.loads(message)
                if event.get("type") == "text" and str(event.get("text") or "").strip():
                    first = first or time.monotonic()
                    words.append(str(event["text"]))
    delay = first - question_end if first else -1.0
    return " ".join("".join(words).split()), delay


def main() -> int:
    if len(sys.argv) < 2:
        raise SystemExit(__doc__)
    question = read_question(sys.argv[1])
    after = float(sys.argv[2]) if len(sys.argv) > 2 else 12.0
    url = load_config().haru_url
    for name, overrides in VARIANTS.items():
        text, delay = run(url, overrides, question, after)
        lag = f"{delay:+.1f}s" if delay != -1.0 else "never"
        print(f"[{name}] first words {lag} after the question, {len(text.split())} words")
        print(f"    {text or '(silent)'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
