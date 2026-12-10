"""Live check: a known recording is transcribed, then Haru answers it.

Skips when nothing is listening on the Haru port. The suite run that claims
the mic works has to execute this against the real server.
"""

from __future__ import annotations

import json
import socket
import time
import wave
from pathlib import Path

import pytest
from websockets.sync.client import connect

import queue

from opencode_voice_console.haru_voice import HaruVoiceClient, realtime_transcription_session
from opencode_voice_console.prompts import haru_card

ASK = Path("/tmp/loki-ask.wav")
URL = "ws://127.0.0.1:8080/v1/dialogue"
REALTIME = "ws://127.0.0.1:8080/v1/realtime"


def _port_open() -> bool:
    try:
        with socket.create_connection(("127.0.0.1", 8080), timeout=0.3):
            return True
    except OSError:
        return False


pytestmark = pytest.mark.skipif(not _port_open(), reason="Haru is not listening on :8080")


def _frames(path: Path) -> list[bytes]:
    with wave.open(str(path)) as handle:
        assert handle.getframerate() == 24000
        assert handle.getnchannels() == 1
        assert handle.getsampwidth() == 2
        pcm = handle.readframes(handle.getnframes())
    step = 24000 * 2 // 50  # 20 ms
    frames = [pcm[i : i + step] for i in range(0, len(pcm), step)]
    frames.append(b"\x00\x00" * (step // 2) * 40)  # 0.8 s of silence, one chunk
    return [frame for frame in frames if frame]


def test_known_question_is_transcribed() -> None:
    assert ASK.exists()
    transcript = ""
    with connect(REALTIME, max_size=None, open_timeout=10, ping_interval=None) as ws:
        ws.send(json.dumps(realtime_transcription_session(24000)))
        for frame in _frames(ASK):
            ws.send(
                json.dumps(
                    {
                        "type": "input_audio_buffer.append",
                        "audio": __import__("base64").b64encode(frame).decode("ascii"),
                    }
                )
            )
            time.sleep(0.02)
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline and not transcript:
            try:
                message = ws.recv(timeout=1)
            except TimeoutError:
                continue
            if isinstance(message, bytes):
                continue
            event = json.loads(message)
            if event.get("type") == "conversation.item.input_audio_transcription.completed":
                transcript = str(event.get("transcript") or event.get("text") or "")
            elif event.get("type") == "error":
                pytest.fail(str(event))
    lowered = transcript.lower()
    assert "session" in lowered or "about" in lowered, transcript


def test_known_question_gets_a_spoken_answer() -> None:
    assert ASK.exists()
    spoken = 0
    client = HaruVoiceClient(URL, queue.Queue(), card=haru_card(None))
    assert "gender" not in client._start_body
    with connect(URL, max_size=None, open_timeout=10, ping_interval=None) as ws:
        ws.send(json.dumps(client._start_body))
        pending = _frames(ASK)
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and (pending or spoken < 24000):
            if pending:
                ws.send(pending.pop(0))
                time.sleep(0.02)
            try:
                message = ws.recv(timeout=0.3)
            except TimeoutError:
                continue
            if isinstance(message, bytes):
                spoken += len(message)
                continue
            event = json.loads(message)
            if event.get("type") == "error":
                pytest.fail(str(event))
    assert spoken >= 24000, f"Haru spoke {spoken} bytes"
