"""Is Haru fast enough? Stream silence to /v1/dialogue and time the replies.

Haru gives one frame per frame it hears, so the seconds of audio received
over the wall time is its real-time factor. Below 1.0x playback starves.

    .venv/bin/python scripts/haru_speed.py [seconds] [ws-url]
"""

from __future__ import annotations

import json
import sys
import threading
import time

from websockets.sync.client import connect

from opencode_voice_console.config import load_config
from opencode_voice_console.prompts import haru_card

RATE = 24000
FRAME = b"\x00" * int(RATE * 0.02) * 2


def main() -> int:
    seconds = float(sys.argv[1]) if len(sys.argv) > 1 else 25.0
    config = load_config()
    url = sys.argv[2] if len(sys.argv) > 2 else config.haru_url
    start = {"type": "start", "sample_rate": RATE}
    start.update({k: v for k, v in haru_card(None).items() if v != ""})
    received = 0
    first = last = 0.0
    stop = threading.Event()
    with connect(url, max_size=None, open_timeout=10, ping_interval=None) as ws:
        ws.send(json.dumps(start))

        def send() -> None:
            due = time.monotonic()
            while not stop.is_set():
                ws.send(FRAME)
                due += 0.02
                time.sleep(max(0.0, due - time.monotonic()))

        threading.Thread(target=send, daemon=True).start()
        began = time.monotonic()
        while time.monotonic() - began < seconds:
            try:
                message = ws.recv(timeout=0.5)
            except TimeoutError:
                continue
            if isinstance(message, bytes):
                now = time.monotonic()
                first = first or now
                last = now
                received += len(message)
        stop.set()
    audio = received / (RATE * 2)
    span = last - first
    if span <= 0:
        print(f"{url}: no audio frames in {seconds:.0f}s")
        return 1
    factor = audio / span
    verdict = "keeps up" if factor >= 1.0 else "TOO SLOW, playback will stutter"
    print(f"{url}: {audio:.1f}s audio over {span:.1f}s -> {factor:.2f}x realtime ({verdict})")
    return 0 if factor >= 1.0 else 2


if __name__ == "__main__":
    raise SystemExit(main())
