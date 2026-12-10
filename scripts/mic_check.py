"""Record the default input and ask the Haru server's recognizer what it heard.

Talk normally for the whole run. Separates "the device is too quiet" from
"the recognizer does not hear me" without opening the Qt window.

    .venv/bin/python scripts/mic_check.py [seconds]

Needs speech serve on :8080 for the transcript; levels print regardless.
"""

from __future__ import annotations

import base64
import json
import sys
import time

import sounddevice as sd
from websockets.sync.client import connect

from opencode_voice_console.haru_voice import realtime_transcription_session
from opencode_voice_console.voice import _pcm_level

RATE = 24000
FRAME_BYTES = int(RATE * 0.02) * 2
REALTIME_URL = "ws://127.0.0.1:8080/v1/realtime"


def record(seconds: float) -> bytes:
    device = sd.query_devices(kind="input")
    print(f"input: {device['name']} (default rate {device['default_samplerate']:.0f})")
    captured = bytearray()
    with sd.RawInputStream(
        samplerate=RATE,
        channels=1,
        dtype="int16",
        blocksize=FRAME_BYTES // 2,
        callback=lambda data, *_: captured.extend(bytes(data)),
    ):
        print(f"recording {seconds:.0f}s, speak now…")
        time.sleep(seconds)
    return bytes(captured)


def transcribe(pcm: bytes) -> list[str]:
    lines: list[str] = []
    tail = b"\x00" * RATE * 2
    with connect(REALTIME_URL, max_size=None, open_timeout=5, ping_interval=None) as ws:
        ws.send(json.dumps(realtime_transcription_session(RATE)))
        audio = pcm + tail
        for start in range(0, len(audio), FRAME_BYTES):
            chunk = audio[start : start + FRAME_BYTES]
            ws.send(
                json.dumps(
                    {
                        "type": "input_audio_buffer.append",
                        "audio": base64.b64encode(chunk).decode("ascii"),
                    }
                )
            )
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            try:
                event = json.loads(ws.recv(timeout=0.5))
            except TimeoutError:
                continue
            if event.get("type") == "conversation.item.input_audio_transcription.completed":
                lines.append(str(event.get("transcript") or "").strip())
                deadline = time.monotonic() + 1.5
    return lines


def main() -> int:
    seconds = float(sys.argv[1]) if len(sys.argv) > 1 else 5.0
    pcm = record(seconds)
    levels = sorted(
        _pcm_level(pcm[i : i + FRAME_BYTES])
        for i in range(0, len(pcm) - FRAME_BYTES + 1, FRAME_BYTES)
    )
    if not levels:
        print("no audio captured")
        return 1
    print(
        f"level median {levels[len(levels) // 2]:.4f}  "
        f"p95 {levels[int(len(levels) * 0.95)]:.4f}  max {levels[-1]:.4f}"
    )
    try:
        lines = transcribe(pcm)
    except OSError as exc:
        print(f"recognizer not reachable at {REALTIME_URL}: {exc}")
        return 1
    print("heard:", " | ".join(lines) if lines else "(nothing)")
    return 0 if lines else 2


if __name__ == "__main__":
    raise SystemExit(main())
