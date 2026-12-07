from __future__ import annotations

import queue
import threading
from pathlib import Path

from opencode_voice_console.hex_mic import capture_is_active
from opencode_voice_console.opencode import Message, OpenCodeClient, Session
from opencode_voice_console.prompts import (
    build_instructions,
    looks_like_leaked_reasoning,
    sanitize_for_speech,
)
from opencode_voice_console.tools import TOOL_SCHEMAS, ToolExecutor
from opencode_voice_console.ui import MainWindow
from opencode_voice_console.voice import PlaybackBuffer, VoiceClient
from opencode_voice_console.voice_preview import preview_path, preview_text
from opencode_voice_console.voice_profile import (
    ensure_unit_env,
    unit_speed,
    unit_voice,
    write_voice_env,
)
from opencode_voice_console.voices import VOICE_BY_ID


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


def test_sessions_are_sorted_by_most_recently_opened() -> None:
    client = OpenCodeClient.__new__(OpenCodeClient)
    rows = [
        {"id": "agent", "title": "Agent churn", "time": {"updated": 9000}},
        {"id": "old", "title": "Opened yesterday", "time": {"viewed": 2000, "updated": 100}},
        {"id": "new", "title": "Opened just now", "time": {"viewed": 8000, "updated": 50}},
        {"id": "archived", "title": "Archived", "time": {"viewed": 9999, "archived": True}},
    ]
    client._json = lambda method, path, **kwargs: {"data": rows}  # type: ignore[method-assign]
    sessions = client.list_sessions(limit=10)
    assert [s.title for s in sessions] == [
        "Opened just now",
        "Opened yesterday",
        "Agent churn",
    ]
    assert sessions[0].viewed == 8000
    assert MainWindow._last_opened_label(0) == "never opened here"


def test_concierge_tools_include_search_and_ask() -> None:
    names = {tool["name"] for tool in TOOL_SCHEMAS}
    assert {"search_session", "ask_session", "read_session"} <= names
    read = next(tool for tool in TOOL_SCHEMAS if tool["name"] == "read_session")
    assert read["parameters"]["properties"]["limit"]["maximum"] == 40
    status = next(tool for tool in TOOL_SCHEMAS if tool["name"] == "session_status")
    assert "metadata only" in status["description"].lower()


def test_prompt_bans_narrated_reasoning_and_dead_ends() -> None:
    session = Session(
        id="ses_test",
        title="Demo",
        directory="/tmp/demo",
        model="m",
        provider="p",
        busy=False,
        updated=0,
        raw={},
    )
    text = build_instructions(session)
    assert "NEVER write reasoning" in text
    assert "Thus final answer" in text  # named as a forbidden pattern
    assert "let me check" in text.lower()  # promise rule
    assert "search_session" in text and "ask_session" in text  # escalation ladder
    assert "never address the user as loki" in text.lower()
    assert "the tool result shows" in text.lower()  # named as forbidden phrasing


def test_hex_watcher_debounces_flapping_status() -> None:
    from opencode_voice_console.hex_mic import HexMicWatcher

    events: "queue.Queue[dict[str, object]]" = queue.Queue()
    stop = threading.Event()

    class FlappyWatcher(HexMicWatcher):
        values = [True, False, True, True, True, False, False]

        def probe(self) -> bool:  # type: ignore[override]
            if not FlappyWatcher.values:
                stop.set()
                return False
            return FlappyWatcher.values.pop(0)

    watcher = FlappyWatcher(events, stop, interval=0.01)
    watcher.run()
    drained = []
    while not events.empty():
        drained.append(events.get_nowait())
    assert [e["busy"] for e in drained] == [True, False]


def test_leak_detector_and_captions() -> None:
    assert looks_like_leaked_reasoning(
        "I found the history. I need to respond appropriately. Thus final answer: yes."
    )
    assert not looks_like_leaked_reasoning(
        "Two FDM downloads are running, about half done."
    )
    cleaned = sanitize_for_speech(
        "The latest message was 'How is it going?' at /home/fay/Downloads/x.bin"
    )
    assert "/home/fay" not in cleaned


def test_playback_level_is_sampled_from_output_audio() -> None:
    client = VoiceClient.__new__(VoiceClient)
    client._events = queue.Queue()
    client._speaker_count = 0
    loud = bytearray(b"\xff\x7f" * 64)
    client._sample_playback_level(loud)
    assert client._events.empty()
    client._sample_playback_level(loud)
    event = client._events.get_nowait()
    assert event["type"] == "audio_level"
    assert event["value"] > 0.5


def test_joker_app_icon_is_installed_by_launcher() -> None:
    root = Path(__file__).resolve().parent.parent
    icon = root / "src" / "opencode_voice_console" / "assets" / "icons" / "app-icon.svg"
    markup = icon.read_text(encoding="utf-8")
    assert "<rect" in markup  # the playing card
    assert "Q11 25 13 20" in markup  # the jester cap
    assert markup.count("<circle") == 3  # the three bells
    installer = (root / "scripts" / "install-desktop.sh").read_text(encoding="utf-8")
    assert "install-icon.py" in installer
    assert "Icon=audio-input-microphone" not in installer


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
    assert "Loki" in text
    assert "joker" in text.lower()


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


def test_hex_capture_state_is_interpreted() -> None:
    assert not capture_is_active({"capture": {"state": "idle"}})
    assert capture_is_active({"capture": {"state": "recording"}})
    assert capture_is_active({"capture": {"recording": {"id": "x"}}})
    assert capture_is_active({"meeting": {"state": "recording"}})
    assert not capture_is_active({"capture": {"state": "transcribing"}})


def test_voice_profile_templates_unit_and_env(tmp_path: Path) -> None:
    unit = tmp_path / "s2s-agent.service"
    env = tmp_path / "voice.env"
    unit.write_text(
        "[Service]\n"
        "EnvironmentFile=/home/fay/.config/systemd/user/s2s-agent.env\n"
        "ExecStart=/usr/bin/speech-to-speech serve "
        "--tts kokoro --kokoro_voice bm_george --kokoro_lang_code b\n",
        encoding="utf-8",
    )
    ok, detail = ensure_unit_env(unit, env, reload=False)
    assert ok, detail
    text = unit.read_text(encoding="utf-8")
    assert "${S2S_KOKORO_VOICE}" in text
    assert "${S2S_KOKORO_LANG}" in text
    assert "${S2S_KOKORO_SPEED}" in text
    assert "voice.env" in text
    write_voice_env("ff_siwis", "f", env, speed=1.2)
    assert unit_voice(unit, env) == "ff_siwis"
    assert unit_speed(unit, env) == 1.2


def test_french_voice_adds_language_instruction() -> None:
    session = Session(
        id="ses_test",
        title="Demo",
        directory="/tmp/demo",
        model="m",
        provider="p",
        busy=False,
        updated=0,
        raw={},
    )
    assert "Speak French" in build_instructions(session, language="f")
    assert "ff_siwis" in VOICE_BY_ID
    assert preview_text("f") != preview_text("b")
    assert "1.15" in str(preview_path("bm_george", 1.15))
