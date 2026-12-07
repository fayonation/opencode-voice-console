"""Standalone Kokoro preview worker.

Run with a Python that has kokoro installed (the s2s venv here):

    python preview_worker.py <voice> <lang> <text> <output.wav>
"""

from __future__ import annotations

import sys
import wave
from pathlib import Path

import numpy as np


def main() -> int:
    if len(sys.argv) not in (5, 6):
        print("usage: preview_worker.py VOICE LANG TEXT OUTPUT [SPEED]", file=sys.stderr)
        return 2
    voice, lang, text, output = sys.argv[1:5]
    speed = float(sys.argv[5]) if len(sys.argv) == 6 else 1.0

    import torch
    from kokoro import KPipeline

    torch.set_num_threads(2)
    pipeline = KPipeline(lang_code=lang, device="cpu")
    chunks = []
    for _, _, audio in pipeline(text, voice=voice, speed=speed):
        if hasattr(audio, "detach"):
            audio = audio.detach().cpu().numpy()
        chunks.append(np.asarray(audio, dtype=np.float32))
    if not chunks:
        print("Kokoro produced no audio", file=sys.stderr)
        return 1

    samples = np.concatenate(chunks).reshape(-1)
    pcm = (np.clip(samples, -1.0, 1.0) * 32767).astype("<i2")
    target = Path(output)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_suffix(".tmp.wav")
    with wave.open(str(temporary), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(24000)
        handle.writeframes(pcm.tobytes())
    temporary.replace(target)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
