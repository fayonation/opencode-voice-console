from __future__ import annotations

from opencode_voice_console.opencode import Message, Session
from opencode_voice_console.prompts import sanitize_for_speech
from opencode_voice_console.voice import PlaybackBuffer


def test_user_message_uses_top_level_text() -> None:
    message = Message.from_api(
        {
            "id": "msg_1",
            "type": "user",
            "text": "hello from the user",
            "time": {"created": 100},
        }
    )
    assert message is not None
    assert message.role == "user"
    assert message.text == "hello from the user"
    assert message.completed is True


def test_assistant_message_ignores_reasoning() -> None:
    message = Message.from_api(
        {
            "id": "msg_2",
            "type": "assistant",
            "content": [
                {"type": "reasoning", "text": "private thinking"},
                {"type": "text", "text": "spoken answer"},
            ],
            "time": {"created": 200, "completed": 210},
        }
    )
    assert message is not None
    assert message.role == "assistant"
    assert message.text == "spoken answer"
    assert message.completed is True


def test_session_busy_is_derived_from_timestamps() -> None:
    busy = Session.from_api(
        {
            "id": "ses_1",
            "title": "busy",
            "model": {"id": "m", "providerID": "p"},
            "location": {"directory": "/tmp"},
            "time": {"busy": 200, "idle": 100, "updated": 200},
        }
    )
    idle = Session.from_api(
        {
            "id": "ses_2",
            "title": "idle",
            "model": {"id": "m", "providerID": "p"},
            "location": {"directory": "/tmp"},
            "time": {"busy": 100, "idle": 200, "updated": 200},
        }
    )
    assert busy.busy is True
    assert idle.busy is False


def test_playback_buffer_primes_and_finishes() -> None:
    buffer = PlaybackBuffer(24000, startup_ms=10)
    buffer.append(b"\x01\x00" * 20)
    out = bytearray(40)
    buffer.write(out)
    assert out == b"\x00" * 40
    buffer.append(b"\x01\x00" * 1000)
    out = bytearray(40)
    buffer.write(out)
    assert out != b"\x00" * 40
    buffer.finish()
    out = bytearray(4000)
    buffer.write(out)
    buffer.clear()


def test_sanitize_for_speech_hides_screen_only_material() -> None:
    text = (
        "Done. ```print('secret')``` at /home/fay/projects/demo/file.py "
        "id deadbeefdeadbeefdeadbeef https://example.test/x"
    )
    cleaned = sanitize_for_speech(text)
    assert "print" not in cleaned
    assert "/home/fay" not in cleaned
    assert "deadbeef" not in cleaned
    assert "https://" not in cleaned
    assert "Done." in cleaned
