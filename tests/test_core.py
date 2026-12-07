from __future__ import annotations

from opencode_voice_console.opencode import Message, Session
from opencode_voice_console.prompts import build_instructions, sanitize_for_speech
from opencode_voice_console.tools import TOOL_SCHEMAS, ToolExecutor
from opencode_voice_console.ui import MainWindow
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


def test_sanitize_for_speech_hides_session_ids() -> None:
    cleaned = sanitize_for_speech(
        "It is session ses_2f9c1a7b4d and message msg_9c2e71ab."
    )
    assert "ses_" not in cleaned
    assert "msg_" not in cleaned
    assert "identifier" in cleaned


def test_mute_command_detection() -> None:
    assert MainWindow._looks_like_mute_command("Mute.")
    assert MainWindow._looks_like_mute_command("Loki, be quiet please")
    assert MainWindow._looks_like_mute_command("hey loki stop listening")
    assert not MainWindow._looks_like_mute_command("Don't mute, keep listening")
    assert not MainWindow._looks_like_mute_command("mute the music")
    assert not MainWindow._looks_like_mute_command("what is the session name")


def test_set_microphone_tool_calls_app_control() -> None:
    calls: list[tuple[str, bool]] = []
    executor = ToolExecutor(
        None,  # type: ignore[arg-type]
        None,  # type: ignore[arg-type]
        on_app_control=lambda action, value: calls.append((action, value)),
    )
    result = executor.execute("set_microphone", {"muted": True})
    assert result["muted"] is True
    assert calls == [("muted", True)]
    assert any(tool["name"] == "set_microphone" for tool in TOOL_SCHEMAS)


def test_compact_status_states() -> None:
    assert MainWindow._compact_status_text("Voice off") == "○ Voice off"
    assert MainWindow._compact_status_text("Listening") == "● Listening..."
    assert MainWindow._compact_status_text("Hearing you…") == "● Hearing you..."
    assert MainWindow._compact_status_text("Microphone muted") == "○ Muted"
    assert MainWindow._compact_status_text("Waking up…") == "○ Waking up..."


def test_instructions_do_not_inject_session_ids_or_paths() -> None:
    session = Session(
        id="ses_2f9c1a7b4d",
        title="3D spider game in HTML",
        directory="/home/fay/opencode-workspaces/General",
        model="liquid-fusion-2b-pool3",
        provider="bifrost-local",
        busy=False,
        updated=0,
        raw={},
    )
    text = build_instructions(session)
    assert "3D spider game in HTML" in text
    assert "ses_" not in text
    assert "/home/fay" not in text
    assert "session S-E-S" in text  # only the explicit negative example


def test_list_sessions_tool_hides_ids() -> None:
    session = Session(
        id="ses_2f9c1a7b4d",
        title="3D spider game in HTML",
        directory="/home/fay/opencode-workspaces/General",
        model="liquid-fusion-2b-pool3",
        provider="bifrost-local",
        busy=False,
        updated=0,
        raw={},
    )

    class FakeClient:
        def list_sessions(self, limit: int = 60) -> list[Session]:
            return [session]

    class FakeState:
        def snapshot(self) -> Session:
            return session

    executor = ToolExecutor(FakeClient(), FakeState())  # type: ignore[arg-type]
    result = executor.execute("list_sessions", {})
    assert result["sessions"][0]["title"] == "3D spider game in HTML"
    assert "id" not in result["sessions"][0]
    assert "ses_" not in str(result)


def test_voice_tool_schemas_do_not_expose_session_ids() -> None:
    for tool in TOOL_SCHEMAS:
        properties = tool.get("parameters", {}).get("properties", {})
        assert "session_id" not in properties, tool["name"]
