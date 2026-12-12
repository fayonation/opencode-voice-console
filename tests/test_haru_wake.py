from __future__ import annotations

import json
import queue
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from opencode_voice_console.haru_voice import (
    HaruVoiceClient,
    haru_dialogue_ready,
    loki_ready_pcm,
    resample_i16,
)
from opencode_voice_console.opencode import Session
from opencode_voice_console.prompts import haru_card
from opencode_voice_console.ui import MainWindow


def test_haru_start_card_is_english_loki() -> None:
    session = Session(
        id="ses_test",
        title="Blue Heron Ledger",
        directory="/work/blue-heron",
        model="qwen4",
        provider="local",
        busy=True,
        updated=0,
        raw={},
    )
    client = HaruVoiceClient(
        "ws://127.0.0.1:8080/v1/dialogue",
        queue.Queue(),
        card=haru_card(session),
    )
    body = client._start_body
    assert body["type"] == "start"
    assert body["language"] == "en"
    assert body["seed"] == 11
    assert body["name"] == "Loki"
    assert "Blue Heron Ledger" in str(body["situation"])
    assert "other_name" not in body
    named = HaruVoiceClient(
        "ws://127.0.0.1:8080/v1/dialogue", queue.Queue(), card=haru_card(session, user_name="Fay")
    )
    assert named._start_body["other_name"] == "Fay"
    assert client._restart.is_set() is False


def test_a_closed_haru_port_stays_an_error() -> None:
    events: queue.Queue[dict] = queue.Queue()
    client = HaruVoiceClient("ws://127.0.0.1:9/v1/dialogue", events, card=haru_card(None))
    client.start()
    assert client._thread is not None
    client._thread.join(timeout=5)
    seen = []
    while True:
        try:
            seen.append(events.get_nowait())
        except queue.Empty:
            break
    statuses = [event for event in seen if event.get("type") == "status"]
    assert statuses
    last = statuses[-1]
    assert last.get("error") is True
    assert last.get("text") != "Voice stopped"
    assert "Voice off" not in MainWindow._compact_status_text(str(last["text"]), error=True)


def test_ready_requires_the_haru_dialogue_model() -> None:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/health":
                body = b'{"status":"ok"}'
            else:
                body = json.dumps(
                    {
                        "data": [
                            {
                                "id": "other",
                                "speech": {"task": "recognition", "name": "other"},
                            }
                        ]
                    }
                ).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        ok, detail = haru_dialogue_ready(f"ws://127.0.0.1:{port}/v1/dialogue")
        assert ok is False
        assert detail == f"No Haru on :{port}"
    finally:
        server.shutdown()


def test_resample_keeps_duration() -> None:
    pcm = (b"\x00\x10" * 240)
    out = resample_i16(pcm, 24000, 48000)
    assert len(out) == len(pcm) * 2
    assert resample_i16(pcm, 24000, 24000) == pcm


@pytest.mark.skipif(
    not (Path(__file__).resolve().parents[1] / "src/opencode_voice_console/assets/loki-ready.wav").exists(),
    reason="wake clip is a local asset; *.wav is not committed",
)
def test_ready_clip_is_a_short_line() -> None:
    pcm = loki_ready_pcm()
    assert pcm
    seconds = len(pcm) / (24000 * 2)
    assert 0.3 < seconds < 3.0
    peak = max(abs(int.from_bytes(pcm[i : i + 2], "little", signed=True)) for i in range(0, len(pcm), 2))
    assert peak < 32767


def test_haru_gender_is_a_real_voice_change() -> None:
    male = haru_card(None, gender="male")
    female = haru_card(None, gender="female")
    default = haru_card(None)
    assert male["gender"] == "male"
    assert female["gender"] == "female"
    assert default["gender"] == ""
    events: queue.Queue[dict] = queue.Queue()
    client = HaruVoiceClient("ws://127.0.0.1:9/v1/dialogue", events, card=male)
    assert client._start_body["gender"] == "male"
    client.set_card(default)
    assert "gender" not in client._start_body


def _drain(events: queue.Queue[dict]) -> list[dict]:
    seen = []
    while True:
        try:
            seen.append(events.get_nowait())
        except queue.Empty:
            return seen


def _client() -> HaruVoiceClient:
    return HaruVoiceClient("ws://127.0.0.1:9/v1/dialogue", queue.Queue(), card=haru_card(None))


def test_every_mic_frame_reaches_both_sockets() -> None:
    """Haru's clock and the recognizer's turn end both need an unbroken stream."""
    client = _client()
    soft = (60).to_bytes(2, "little", signed=True) * 960
    client._take_mic(soft)
    assert client._mic.get_nowait() == soft
    assert client._asr_mic.get_nowait() == soft
    client.set_muted(True)
    client._take_mic(soft)
    assert client._mic.get_nowait() == b"\x00" * len(soft)
    assert client._asr_mic.get_nowait() == b"\x00" * len(soft)


def test_haru_is_silent_until_the_user_speaks_and_after_hush() -> None:
    client = _client()
    frame = b"\x01\x00" * 3200
    client._handle({"type": "text", "text": "Hello"})
    assert not client._user_gate
    assert not [e for e in _drain(client._events) if e["type"].startswith("assistant")]
    client._handle_asr({"type": "input_audio_buffer.speech_started"})
    assert client._user_gate
    client.play_pcm(frame)
    client.hush()
    assert not client._user_gate
    assert not client._playback.is_active()


def test_each_reply_is_its_own_line() -> None:
    """The user's next turn closes Haru's line; text never accumulates."""
    client = _client()
    client._handle_asr({"type": "input_audio_buffer.speech_started"})
    client._handle({"type": "text", "text": "First answer."})
    client._handle_asr({"type": "input_audio_buffer.speech_started"})
    client._handle({"type": "text", "text": "Second."})
    client._handle({"type": "end"})
    lines = [e["text"] for e in _drain(client._events) if e["type"] == "assistant"]
    assert lines == ["First answer.", "Second."]


def test_split_pieces_of_one_request_become_one_utterance(monkeypatch) -> None:
    import time

    from opencode_voice_console import haru_voice

    monkeypatch.setattr(haru_voice, "USER_PAUSE_S", 0.15)
    monkeypatch.setattr(haru_voice, "USER_RESUMED_S", 0.4)
    client = _client()
    done = "conversation.item.input_audio_transcription.completed"
    client._handle_asr({"type": done, "transcript": "What is the status of this uh."})
    client._handle_asr({"type": "input_audio_buffer.speech_started"})
    time.sleep(0.25)  # past the pause: the user resumed, so it still waits
    client._handle_asr({"type": done, "transcript": "session?"})
    time.sleep(0.3)
    users = [e["text"] for e in _drain(client._events) if e["type"] == "user"]
    assert users == ["What is the status of this uh. session?"]


def test_a_call_at_max_seconds_reconnects_instead_of_stopping() -> None:
    client = _client()
    client._handle({"type": "end"})
    assert client._restart.is_set()
    assert not [e for e in _drain(client._events) if e["type"] == "done"]
    client._restart.clear()
    client._stop.set()
    client._handle({"type": "end"})
    assert not client._restart.is_set()
    assert [e for e in _drain(client._events) if e["type"] == "done"]


def test_readback_cuts_haru_off() -> None:
    client = _client()
    client._handle_asr({"type": "input_audio_buffer.speech_started"})
    client._handle({"type": "text", "text": "Made-up answer"})
    assert client.play_pcm(b"\x01\x00" * 3200)
    assert not client._user_gate
    lines = [e["text"] for e in _drain(client._events) if e["type"] == "assistant"]
    assert lines == ["Made-up answer"]


def test_haru_mode_relays_words_to_the_session() -> None:
    from opencode_voice_console.talker import SilentTalker, TurnCoordinator
    from tests.test_core import _cf_session, _cf_wait, _FakeOpenCode

    client = _FakeOpenCode()
    coordinator = TurnCoordinator(client, SilentTalker())
    turn = coordinator.begin_utterance(_cf_session("ses_1"))
    assert turn is not None
    coordinator.on_user_final(turn, "rename the file to notes.md")
    assert _cf_wait(lambda: bool(client.prompts))
    assert client.prompts[0] == ("ses_1", "rename the file to notes.md", "queue")
    turn.dead = True


def test_transcript_matchers_are_static() -> None:
    """Called as self._looks_like_…(text); a lost decorator crashed every turn."""
    for name in ("_looks_like_mute_command", "_looks_like_stop_talking"):
        assert isinstance(MainWindow.__dict__[name], staticmethod)


def test_stop_talking_is_not_an_acknowledgement() -> None:
    assert MainWindow._looks_like_stop_talking("Okay, stop talking.")
    assert not MainWindow._looks_like_stop_talking("What are we working on?")


def test_compact_pill_shows_haru_unloaded() -> None:
    assert MainWindow._compact_status_text("Haru unloaded") == "○ Haru unloaded"


def test_compact_pill_does_not_hide_a_haru_exception() -> None:
    detail = "Haru voice: Connection refused"
    text = MainWindow._compact_status_text(detail, error=True)
    assert "Voice off" not in text
    assert text.startswith("○ ")
    assert MainWindow._compact_status_text("Waking Haru…") == "○ Waking Haru…"
    assert (
        MainWindow._compact_status_text("No Haru on :8080", error=True)
        == "○ No Haru on :8080"
    )


def test_readback_speaks_only_the_gist_of_a_reply() -> None:
    import base64

    from opencode_voice_console.prompts import spoken_gist
    from opencode_voice_console.talker import HaruReadbackTalker

    reply = (
        "Yes, it is. The file is at `/home/fay/Desktop/pong.html`. "
        "```js\nconst x = 1;\n``` Want changes? Session ses_ABCDEF123456."
    )
    assert spoken_gist(reply) == "Yes, it is. The file is at a file path on screen ."
    assert spoken_gist("Edit `pong.html` now. Done.", 1) == "Edit pong.html now."
    long_gist = spoken_gist("word " * 100 + ".")
    assert len(long_gist) <= 201 and long_gist.endswith("word…")

    sent: list[dict] = []

    class _Response:
        ok = True
        status_code = 200
        content = b"\x01\x00" * 4
        text = ""

        def __enter__(self) -> "_Response":
            return self

        def __exit__(self, *exc: object) -> None:
            return None

        def iter_content(self, size: int):
            del size
            yield self.content[:3]  # odd split: a sample must not be torn
            yield self.content[3:]

    class _Http:
        def post(self, url: str, json: dict, stream: bool, timeout: float) -> _Response:
            del timeout
            assert stream
            sent.append({"url": url, **json})
            return _Response()

    talker = HaruReadbackTalker("http://127.0.0.1:8081/", "ryan")
    talker._http = _Http()  # type: ignore[assignment]
    assert list(talker.iter_thought("t", "<sil>", "", "", 1.0)) == []
    items = list(talker.iter_thought("t", reply, "", "", 1.0))
    assert sent == [
        {
            "url": "http://127.0.0.1:8081/v1/audio/speech",
            "input": "Yes, it is. The file is at a file path on screen .",
            "voice": "ryan",
            "language": "en",
            "response_format": "pcm",
        }
    ]
    chunks = [base64.b64decode(item["pcm_b64"]) for item in items]
    assert all(len(c) % 2 == 0 for c in chunks)
    assert b"".join(chunks) == _Response.content
    assert [item["text"] for item in items][1:] == [""] * (len(items) - 1)
