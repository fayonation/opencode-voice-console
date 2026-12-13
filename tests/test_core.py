from __future__ import annotations

import queue
import threading
from pathlib import Path

from opencode_voice_console.mic_handoff import capture_is_active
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


def test_sessions_are_sorted_by_most_recent_activity() -> None:
    client = OpenCodeClient.__new__(OpenCodeClient)
    rows = [
        {"id": "agent", "title": "Recent activity", "time": {"updated": 9000}},
        {"id": "old", "title": "Opened yesterday", "time": {"viewed": 2000, "updated": 100}},
        {"id": "new", "title": "Opened just now", "time": {"viewed": 8000, "updated": 50}},
        {"id": "fresh", "title": "New session", "time": {"created": 9500}},
        {"id": "archived", "title": "Archived", "time": {"viewed": 9999, "archived": True}},
    ]
    client._json = lambda method, path, **kwargs: {"data": rows}  # type: ignore[method-assign]
    sessions = client.list_sessions(limit=10)
    assert [s.title for s in sessions] == [
        "New session",
        "Recent activity",
        "Opened yesterday",
        "Opened just now",
    ]
    assert sessions[-1].viewed == 8000
    assert MainWindow._last_opened_label(0) == "never opened here"


def test_create_session_can_pin_a_worker_model() -> None:
    client = OpenCodeClient.__new__(OpenCodeClient)
    model = {"providerID": "bifrost-local", "id": "local-worker"}

    def create(method, path, *, json):
        assert (method, path) == ("POST", "/api/session")
        assert json == {"title": "New session", "model": model}
        return {"data": {"id": "ses_local", **json}}

    client._json = create  # type: ignore[method-assign]
    session = client.create_session("New session", model=("bifrost-local", "local-worker"))
    assert session.model_label == "bifrost-local/local-worker"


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


def test_hex_watcher_blocks_immediately_and_waits_for_stable_release() -> None:
    from opencode_voice_console.mic_handoff import MicrophoneWatcher

    events: "queue.Queue[dict[str, object]]" = queue.Queue()
    stop = threading.Event()

    class FlappyWatcher(MicrophoneWatcher):
        values = [False, False, True, False, True, True, False, False]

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
    assert [e["busy"] for e in drained] == [False, True, False]


def test_pipewire_capture_finds_microphone_clients_without_counting_monitor_audio() -> None:
    from opencode_voice_console.mic_handoff import microphone_clients

    graph = [
        {"id": 1, "type": ":Node", "info": {"props": {"media.class": "Audio/Source"}}},
        {"id": 2, "type": ":Node", "info": {"props": {"media.class": "Audio/Sink"}}},
        {"id": 3, "type": ":Node", "info": {"props": {"media.class": "Stream/Input/Audio", "client.id": 5}}},
        {"id": 4, "type": ":Node", "info": {"props": {"media.class": "Stream/Input/Audio", "client.id": 6}}},
        {"id": 5, "type": ":Client", "info": {"props": {"pipewire.sec.pid": 101}}},
        {"id": 6, "type": ":Client", "info": {"props": {"pipewire.sec.pid": 102}}},
        {"id": 7, "type": ":Link", "info": {"output-node-id": 1, "input-node-id": 3, "state": "active"}},
        {"id": 8, "type": ":Link", "info": {"output-node-id": 2, "input-node-id": 4, "state": "active"}},
    ]
    assert microphone_clients(graph) == {101}
    graph[4]["info"]["props"].update({"pulse.server.type": "unix", "application.process.id": "303"})
    assert microphone_clients(graph) == {303}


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


def test_parse_metrics_extracts_name_value_pairs() -> None:
    from opencode_voice_console.voice_stats import parse_metrics

    text = (
        "# HELP llamacpp:tokens_predicted_total x\n"
        "# TYPE llamacpp:tokens_predicted_total counter\n"
        "llamacpp:tokens_predicted_total 128\n"
        'llamacpp:requests_processing{slot="0"} 1\n'
        "not-a-metric-line\n"
    )
    metrics = parse_metrics(text)
    assert metrics["llamacpp:tokens_predicted_total"] == 128
    assert metrics["llamacpp:requests_processing"] == 1
    assert len(metrics) == 2


def test_voice_stats_fmt_helpers() -> None:
    from opencode_voice_console.voice_stats import fmt_bytes, fmt_tokens

    assert fmt_bytes(None) == "–"
    assert fmt_bytes(0) == "–"
    assert fmt_bytes(2 * 1024**3) == "2.0 GiB"
    assert fmt_bytes(512 * 1024**2) == "512 MiB"
    assert fmt_tokens(4157) == "4.2K"
    assert fmt_tokens(999) == "999"
    assert fmt_tokens(None) == "–"


def test_voice_stats_tooltip_content() -> None:
    from opencode_voice_console.voice_stats import stats_tooltip

    failed = stats_tooltip(
        {"ok": False, "error": "URLError: down"}, unit="local-lfm3.service"
    )
    assert "down" in failed
    good = stats_tooltip(
        {
            "ok": True,
            "model": "lfm3-1.7b-heretic",
            "ftype": "Q8_0",
            "decode_tps": 27.9,
            "generating": False,
            "prefill_tps": 195.0,
            "ctx_tokens": 4157,
            "ctx_max": 32768,
            "cached_total": 12000,
            "ram_bytes": int(2.4 * 1024**3),
            "service_active": True,
        },
        unit="local-lfm3.service",
    )
    assert "lfm3-1.7b-heretic" in good
    assert "27.9 tok/s" in good
    assert "4.2K / 32.8K" in good
    assert "2.4 GiB" in good
    assert "active" in good


def test_delta_tps() -> None:
    from opencode_voice_console.voice_stats import delta_tps

    assert delta_tps(None, (10.0, 1.0)) is None
    assert delta_tps((0.0, 0.0), (0.0, 0.0)) is None
    assert abs(delta_tps((100.0, 3.0), (180.0, 6.0)) - 26.67) < 0.1
    assert delta_tps((100.0, 3.0), (100.0, 3.04)) is None


def test_voice_stats_poller_requires_url() -> None:
    import queue
    import threading

    from opencode_voice_console.voice_stats import VoiceStatsPoller

    poller = VoiceStatsPoller(
        queue.Queue(), threading.Event(), llm_url="", unit="x.service"
    )
    stats = poller.sample()
    assert stats["ok"] is False
    assert "VOICE_LLM_URL" in stats["error"]


def test_badge_stylesheet_is_well_formed() -> None:
    from opencode_voice_console.voice_stats import badge_stylesheet

    for kwargs in (
        dict(background="transparent", color="#9ca3af",
             border="rgba(245, 245, 245, 0.45)"),
        dict(background="#f5f5f5", color="#050505", border="#f5f5f5"),
        dict(background="transparent", color="#dc2626", border="#dc2626"),
    ):
        qss = badge_stylesheet(**kwargs)
        # The original bug: a non-f-string fragment left a literal "}}"
        # at the end, which made Qt discard the entire stylesheet.
        assert "}}" not in qss
        assert "{{" not in qss
        assert qss.startswith("QLabel {")
        assert qss.endswith("}")
        assert qss.count("{") == qss.count("}") == 1
        assert "border-radius: 12px" in qss
        assert f"background: {kwargs['background']};" in qss
        assert f"color: {kwargs['color']};" in qss


def _msg(role: str, text: str, idx: int):
    from opencode_voice_console.opencode import Message

    return Message.from_api(
        {
            "id": f"msg_{idx}",
            "type": role,
            "role": role,
            "text": text,
            "time": {"created": 100 + idx},
        }
    )


def test_session_digest_takes_recent_turns_and_truncates() -> None:
    from opencode_voice_console.prompts import session_digest

    msgs = [_msg("user", f"question number {i}", i) for i in range(6)]
    msgs[5] = _msg("assistant", "x" * 500, 5)
    digest = session_digest(msgs)
    lines = digest.splitlines()
    assert len(lines) == 4
    assert lines[0].startswith("user: question number 2")
    assert lines[-1].startswith("assistant: ")
    assert len(lines[-1]) < 250  # truncated with ellipsis


def test_session_digest_empty_when_no_messages() -> None:
    from opencode_voice_console.prompts import session_digest

    assert session_digest([]) == ""


def test_build_instructions_embeds_digest_in_current_context() -> None:
    from opencode_voice_console.prompts import build_instructions

    prompt = build_instructions(None, digest="user: hello there")
    assert "CURRENT CONTEXT" in prompt
    assert "user: hello there" in prompt
    # static contract must stay above the dynamic block (prefix cache)
    assert prompt.index("BEHAVIOUR CONTRACT") < prompt.index("CURRENT CONTEXT")
    plain = build_instructions(None)
    assert "hello there" not in plain


def test_main_session_line_in_context() -> None:
    from opencode_voice_console.prompts import build_instructions

    prompt = build_instructions(None, main_title="Home base")
    assert 'Main session: "Home base"' in prompt
    assert build_instructions(None).count('Main session: "') == 0


def test_messenger_rules_replace_investigator_rules() -> None:
    from opencode_voice_console.prompts import build_instructions

    prompt = build_instructions(None)
    assert "messenger, not an investigator" in prompt
    assert "Finding things out, in order" not in prompt


def test_ack_phrase_paths_are_stable() -> None:
    from opencode_voice_console.voice_preview import ACK_PHRASES, phrase_path

    p1 = phrase_path("af_heart", 1.0, ACK_PHRASES["en"][0])
    p2 = phrase_path("af_heart", 1.0, "On it.")
    assert p1 == p2
    assert p1.name.endswith(".wav")
    assert "ack-" in p1.name


# -- ConvFill talker path (VOICE_TALKER=convfill) -------------------------


def _cf_session(sid: str, busy: bool = False) -> Session:
    return Session(
        id=sid,
        title="target session",
        directory="/tmp/target",
        model="some-model",
        provider="p",
        busy=busy,
        updated=0,
        raw={},
        viewed=0,
    )


class _FakeOpenCode:
    def __init__(self, busy: bool = False) -> None:
        self.busy = busy
        self.prompts: list[tuple[str, str, str]] = []
        self.msgs: list[Message] = []

    def get_session(self, session_id: str) -> Session:
        return _cf_session(session_id, busy=self.busy)

    def prompt(self, session_id: str, text: str, delivery: str = "queue") -> dict:
        self.prompts.append((session_id, text, delivery))
        return {"id": "prt_1", "time": {"created": 1_700_000_000_000}}

    def messages(self, session_id: str, limit: int = 20, message_type=None):
        return list(self.msgs)


class _FakeTalker:
    def __init__(self, silent: bool = False) -> None:
        self.silent = silent
        self.thoughts: list[str] = []
        self.committed: list[str] = []
        self.reset_calls: list[str] = []
        self.cancelled: list[str] = []

    def health(self):
        return {"ready": True}

    def iter_thought(self, turn_id, thought, voice, lang, speed):
        self.thoughts.append(thought)
        if self.silent:
            return
        yield {
            "type": "fragment",
            "text": "On it.",
            "pcm_b64": "AQI=",  # b"\x01\x00"
        }
        yield {"type": "done", "sentences": 1}

    def thought(self, turn_id, thought, voice, lang, speed):
        return list(self.iter_thought(turn_id, thought, voice, lang, speed))

    def commit(self, turn_id):
        self.committed.append(turn_id)
        return {"user_turn": "", "response": "All done.", "thoughts": []}

    def cancel(self, turn_id):
        self.cancelled.append(turn_id)
        return True

    def turn_start(self, session_id, user_text):
        return f"side_{user_text[:8]}"

    def session_reset(self, session_id):
        self.reset_calls.append(session_id)
        return True


def _cf_wait(predicate, timeout: float = 3.0) -> bool:
    import time

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


class _SlowReasoner(_FakeOpenCode):
    """W2-C2 slow-reasoner mock.

    The session stays busy for ``duration_s`` after the prompt lands, then
    goes idle carrying exactly one completed assistant message.
    """

    def __init__(self, duration_s: float, final_text: str = "All done here.") -> None:
        super().__init__(busy=True)
        self.duration_s = duration_s
        self.final_text = final_text
        self.prompt_ts = 0.0

    def prompt(self, session_id, text, delivery="queue"):
        import time

        self.prompt_ts = time.monotonic()
        return super().prompt(session_id, text, delivery)

    def get_session(self, session_id):
        import time

        if self.prompt_ts and time.monotonic() - self.prompt_ts >= self.duration_s:
            self.busy = False
        return super().get_session(session_id)

    def messages(self, session_id, limit=20, message_type=None):
        if self.prompt_ts and not self.busy and not self.msgs:
            self.msgs.append(
                Message(
                    id="msg_slow",
                    role="assistant",
                    text=self.final_text,
                    created=1_700_000_000_500,
                    completed=True,
                )
            )
        return super().messages(session_id, limit, message_type)


def test_coordinator_binds_session_and_dispatches_verbatim() -> None:
    from opencode_voice_console.talker import TurnCoordinator

    client = _FakeOpenCode()
    talker = _FakeTalker()
    ui: queue.Queue = queue.Queue()
    coord = TurnCoordinator(client, talker, ack_deadline_ms=1000, ui_events=ui)
    turn = coord.begin_utterance(_cf_session("ses_1"))
    assert turn is not None and turn.session_id == "ses_1"
    coord.on_user_final(turn, "Download it.", voice="bm_george", lang="b", speed=1.15)
    assert _cf_wait(lambda: client.prompts)
    assert client.prompts[0] == ("ses_1", "Download it.", "queue")
    types: list[str] = []
    assert _cf_wait(
        lambda: (
            types.extend(
                ev.get("event", {}).get("type", "")
                for ev in list(ui.queue)
            )
            or {"user.final", "dispatch.pending", "dispatch.accepted"} <= set(types)
        )
    )
    assert {"user.final", "dispatch.pending", "dispatch.accepted"} <= set(types)


def test_coordinator_dedups_duplicate_finals() -> None:
    from opencode_voice_console.talker import TurnCoordinator

    client = _FakeOpenCode()
    talker = _FakeTalker()
    coord = TurnCoordinator(client, talker, ack_deadline_ms=500)
    turn = coord.begin_utterance(_cf_session("ses_1"))
    coord.on_user_final(turn, "Make it work on mobile.", voice="bm_george")
    assert _cf_wait(lambda: client.prompts)
    coord.on_user_final(turn, "Make it work on mobile.", voice="bm_george")
    import time

    time.sleep(0.2)
    assert len(client.prompts) == 1


def test_coordinator_ack_uses_talker_when_fast() -> None:
    from opencode_voice_console.talker import TurnCoordinator

    client = _FakeOpenCode()
    talker = _FakeTalker()
    coord = TurnCoordinator(client, talker, ack_deadline_ms=2000)
    turn = coord.begin_utterance(_cf_session("ses_1"))
    pcms: list[bytes] = []
    coord.on_user_final(
        turn,
        "Hello.",
        voice="bm_george",
        play_pcm=lambda pcm: pcms.append(pcm),
    )
    assert _cf_wait(lambda: turn.ack_source == "talker")
    assert _cf_wait(lambda: pcms)
    assert pcms[0] == b"\x01\x02"
    assert turn.stats.get("sentences") == 1


def test_coordinator_ack_falls_back_to_cache_when_silent() -> None:
    from opencode_voice_console.talker import TurnCoordinator

    client = _FakeOpenCode()
    talker = _FakeTalker(silent=True)
    coord = TurnCoordinator(client, talker, ack_deadline_ms=100)
    turn = coord.begin_utterance(_cf_session("ses_1"))
    cache_calls: list[int] = []
    coord.on_user_final(
        turn,
        "Hello.",
        voice="bm_george",
        play_cache=lambda: cache_calls.append(1),
    )
    assert _cf_wait(lambda: turn.ack_source == "cache")
    assert _cf_wait(lambda: cache_calls)
    assert _cf_wait(lambda: client.prompts)


def test_coordinator_watch_feeds_knowledge_and_commits() -> None:
    from opencode_voice_console.opencode import Message
    from opencode_voice_console.talker import TurnCoordinator

    client = _FakeOpenCode(busy=True)
    talker = _FakeTalker()
    coord = TurnCoordinator(
        client, talker, first_filler_ms=1000, repeat_filler_ms=1000
    )
    turn = coord.begin_utterance(_cf_session("ses_1"))
    coord.on_user_final(turn, "Do the thing.", voice="bm_george")
    assert _cf_wait(lambda: client.prompts)
    # The session finishes: one assistant message, then idle.
    client.msgs.append(
        Message(id="msg_1", role="assistant", text="All done here.", created=1_700_000_000_500, completed=True)
    )
    client.busy = False
    assert _cf_wait(lambda: talker.committed)
    assert turn.filler_count >= 0


def test_coordinator_session_switch_resets_sidecar_state() -> None:
    """W2-B2: switching sessions resets the outgoing session's dialogue."""
    from opencode_voice_console.talker import TurnCoordinator

    client = _FakeOpenCode(busy=True)
    talker = _FakeTalker()
    coord = TurnCoordinator(client, talker, ack_deadline_ms=500)
    turn_a = coord.begin_utterance(_cf_session("ses_1"))
    assert turn_a is not None
    coord.on_user_final(turn_a, "First task.", voice="bm_george")
    assert _cf_wait(lambda: client.prompts)
    # Switch away: the coordinator invalidates the old turn and resets the
    # sidecar state for the session being left.
    coord.reset_session(turn_a.session_id)
    assert talker.reset_calls == ["ses_1"]
    assert turn_a.dead is False  # reset alone does not kill the turn
    # A new utterance binds a fresh turn and cancels the previous one.
    turn_b = coord.begin_utterance(_cf_session("ses_2"))
    assert turn_b is not None and turn_b.session_id == "ses_2"


def test_coordinator_events_carry_session_label() -> None:
    from opencode_voice_console.talker import TurnCoordinator

    client = _FakeOpenCode()
    talker = _FakeTalker()
    coord = TurnCoordinator(client, talker, ack_deadline_ms=500)
    ui_events: queue.Queue = queue.Queue()
    coord.ui_events = ui_events
    turn = coord.begin_utterance(_cf_session("ses_9"))
    assert turn is not None
    coord.on_user_final(turn, "Labelled.", voice="bm_george")
    assert _cf_wait(lambda: client.prompts)
    events = [
        item.get("event", {})
        for item in list(ui_events.queue)
        if item.get("type") == "voice_event"
    ]
    assert events
    assert all(ev.get("sessionTitle") == "target session" for ev in events)
    assert all(ev.get("sessionId") == "ses_9" for ev in events)


def test_coordinator_watch_replay_dedup_by_text() -> None:
    from opencode_voice_console.opencode import Message
    from opencode_voice_console.talker import TurnCoordinator

    client = _FakeOpenCode(busy=True)
    talker = _FakeTalker()
    coord = TurnCoordinator(
        client, talker, first_filler_ms=1000, repeat_filler_ms=60000,
        progress_relay=True,
    )
    turn = coord.begin_utterance(_cf_session("ses_1"))
    assert turn is not None
    coord.on_user_final(turn, "Dedup me.", voice="bm_george")
    assert _cf_wait(lambda: client.prompts)
    # First announcement under id msg_1.
    client.msgs.append(
        Message(
            id="msg_1",
            role="assistant",
            text="All done here.",
            created=1_700_000_000_500,
            completed=True,
        )
    )
    assert _cf_wait(lambda: any("All done here." in t for t in talker.thoughts))
    # Replay: same text, fresh id — must not be announced again.
    client.msgs.append(
        Message(
            id="msg_2",
            role="assistant",
            text="All done here.",
            created=1_700_000_001_500,
            completed=True,
        )
    )
    import time

    time.sleep(2.5)  # let at least one more watch poll run
    feeds = [t for t in talker.thoughts if "All done here." in t]
    assert len(feeds) == 1


def test_sidecar_turn_ttl_reap() -> None:
    import time as _time

    from opencode_voice_console import talker_sidecar as ts

    ts._TURNS.clear()
    old = ts.TurnState("ses_1", "stale task")
    old.last_activity = _time.monotonic() - (ts.TURN_TTL_S + 60)
    fresh = ts.TurnState("ses_1", "fresh task")
    with ts._TURN_LOCK:
        ts._TURNS[old.turn_id] = old
        ts._TURNS[fresh.turn_id] = fresh
    reaped = ts.reap_turns()
    assert reaped == 1
    assert old.turn_id not in ts._TURNS
    assert fresh.turn_id in ts._TURNS
    ts._TURNS.clear()


def test_coordinator_latency_report_p50_p95() -> None:
    from opencode_voice_console.opencode import Message
    from opencode_voice_console.talker import TurnCoordinator

    client = _FakeOpenCode(busy=True)
    talker = _FakeTalker()
    coord = TurnCoordinator(
        client, talker, first_filler_ms=1000, repeat_filler_ms=1000
    )
    assert coord.latency_report() == {"turns": 0}
    # Three completed turns: busy first (fillers), then idle commits.
    for i in range(3):
        turn = coord.begin_utterance(_cf_session(f"ses_{i}"))
        assert turn is not None
        coord.on_user_final(turn, f"Task number {i}.", voice="bm_george")
        assert _cf_wait(lambda: client.prompts)
        client.msgs.append(
            Message(
                id=f"msg_{i}",
                role="assistant",
                text=f"Done with task {i}.",
                created=1_700_000_000_500 + i * 1000,
                completed=True,
            )
        )
        client.busy = False
        assert _cf_wait(lambda: len(talker.committed) >= i + 1)
        client.busy = True  # keep later turns busy for filler coverage
        import time as _time

        _time.sleep(0.05)
    report = coord.latency_report()
    assert report["turns"] == 3
    assert report["dispatch_ms_p50"] >= 0
    assert report["dispatch_ms_p95"] >= report["dispatch_ms_p50"]
    assert report["ack_ms_p50"] >= 0
    assert report["total_ms_p95"] >= report["total_ms_p50"]
    assert report["ack_cache_rate"] == 0.0


def test_coordinator_slow_reasoner_sparse_fillers() -> None:
    """W2-C2: 2/15/60 s reasoners → 0/1/3 fillers at production cadence."""
    import threading as _threading

    from opencode_voice_console.talker import TurnCoordinator

    def run(duration: float) -> dict:
        client = _SlowReasoner(duration)
        talker = _FakeTalker()
        ui: queue.Queue = queue.Queue()
        coord = TurnCoordinator(
            client,
            talker,
            first_filler_ms=5000,
            repeat_filler_ms=20000,
            ack_deadline_ms=1000,
            ui_events=ui,
        )
        turn = coord.begin_utterance(_cf_session("ses_slow"))
        assert turn is not None
        coord.on_user_final(turn, "Take your time.", voice="bm_george")
        assert _cf_wait(lambda: client.prompts)
        assert _cf_wait(lambda: talker.committed, timeout=duration + 30)
        return {"turn": turn, "talker": talker, "ui": ui}

    threads = []
    results: dict[float, dict] = {}
    errors: dict[float, BaseException] = {}

    def worker(duration: float) -> None:
        try:
            results[duration] = run(duration)
        except BaseException as exc:  # noqa: BLE001 - surfaced on the main thread
            errors[duration] = exc

    for duration in (2.0, 15.0, 60.0):
        th = _threading.Thread(target=worker, args=(duration,), daemon=True)
        threads.append(th)
        th.start()
    for th in threads:
        th.join(timeout=120)
        assert not th.is_alive(), "slow-reasoner scenario hung"
    assert not errors, errors

    expected = {2.0: 0, 15.0: 1, 60.0: 3}
    for duration, exp in expected.items():
        res = results[duration]
        turn = res["turn"]
        talker = res["talker"]
        # Sparse, natural filler count at the production cadence (5 s first,
        # ≥20 s repeats): the short reasoner never fills, the medium one
        # fills once, the long one fills at ~5/25/45 s.
        assert turn.filler_count == exp, (duration, turn.filler_count)
        # Every filler is a <sil> knowledge call; the ack pump adds exactly
        # one more, so the count is deterministic.
        assert talker.thoughts.count("<sil>") == 1 + exp
        events = [
            item.get("event", {})
            for item in list(res["ui"].queue)
            if item.get("type") == "voice_event"
        ]
        types = [ev.get("type") for ev in events]
        # Verified progress + completion, nothing fabricated.
        assert "user.final" in types
        assert "dispatch.accepted" in types
        assert "reasoner.progress" in types
        assert "reasoner.completed" in types
        progress = [ev for ev in events if ev.get("type") == "reasoner.progress"]
        assert all("All done here." in ev.get("text", "") for ev in progress)
        completed = [ev for ev in events if ev.get("type") == "reasoner.completed"]
        assert completed and completed[-1].get("text") == "All done here."
        # No raw boundary tokens leak into spoken text.
        assert all("<|" not in ev.get("text", "") for ev in events)


def test_coordinator_sidecar_dies_mid_turn() -> None:
    """W3-2: sidecar goes silent after the ack — dispatch and commit survive."""
    from opencode_voice_console.opencode import Message
    from opencode_voice_console.talker import TurnCoordinator

    class _DyingTalker(_FakeTalker):
        def __init__(self) -> None:
            super().__init__()
            self.thought_calls = 0

        def iter_thought(self, turn_id, thought, voice, lang, speed):
            self.thought_calls += 1
            if self.thought_calls > 1:
                return  # sidecar gone: no fragments, no done event
            yield from super().iter_thought(turn_id, thought, voice, lang, speed)

    client = _FakeOpenCode(busy=True)
    talker = _DyingTalker()
    coord = TurnCoordinator(client, talker, ack_deadline_ms=2000)
    turn = coord.begin_utterance(_cf_session("ses_1"))
    assert turn is not None
    coord.on_user_final(turn, "Keep going.", voice="bm_george")
    assert _cf_wait(lambda: client.prompts)
    # The ack still arrived from the live talker before it died.
    assert _cf_wait(lambda: turn.ack_source == "talker")
    client.msgs.append(
        Message(
            id="msg_d1",
            role="assistant",
            text="Wrapping up the last step.",
            created=1_700_000_000_600,
            completed=True,
        )
    )
    client.busy = False
    # Knowledge calls after the death yield nothing, but the turn still
    # commits honestly.
    assert _cf_wait(lambda: talker.committed, timeout=10)
    assert turn.dead is False
    assert talker.thought_calls >= 2


def test_coordinator_target_session_vanishes() -> None:
    """W3-2: target session vanished → dispatch.failed, honest failure."""
    from opencode_voice_console.opencode import OpenCodeError
    from opencode_voice_console.talker import TurnCoordinator

    class _VanishingClient(_FakeOpenCode):
        def __init__(self) -> None:
            super().__init__()
            self.gone = False

        def get_session(self, session_id):
            if self.gone:
                raise OpenCodeError(
                    f"Session {session_id} was not returned by OpenCode"
                )
            return super().get_session(session_id)

    client = _VanishingClient()
    talker = _FakeTalker()
    ui: queue.Queue = queue.Queue()
    coord = TurnCoordinator(client, talker, ack_deadline_ms=500, ui_events=ui)
    turn = coord.begin_utterance(_cf_session("ses_gone"))
    assert turn is not None
    client.gone = True
    coord.on_user_final(turn, "Where did it go?", voice="bm_george")
    types: list[str] = []
    assert _cf_wait(
        lambda: (
            types.extend(ev.get("event", {}).get("type", "") for ev in list(ui.queue))
            or "dispatch.failed" in types
        )
    )
    assert turn.dispatch_failed is True
    assert client.prompts == []  # no redirect to another session


def test_coordinator_duplicate_message_ids_announced_once() -> None:
    """W3-2: the same message id polled twice is announced once."""
    import time as _time

    from opencode_voice_console.opencode import Message
    from opencode_voice_console.talker import TurnCoordinator

    client = _FakeOpenCode(busy=True)
    talker = _FakeTalker()
    coord = TurnCoordinator(
        client, talker, first_filler_ms=60000, repeat_filler_ms=60000,
        progress_relay=True,
    )
    turn = coord.begin_utterance(_cf_session("ses_1"))
    assert turn is not None
    coord.on_user_final(turn, "Poll me.", voice="bm_george")
    assert _cf_wait(lambda: client.prompts)
    msg = Message(
        id="msg_dup",
        role="assistant",
        text="Same line twice.",
        created=1_700_000_000_700,
        completed=True,
    )
    client.msgs.extend([msg, msg])  # same stable id delivered twice
    assert _cf_wait(lambda: any("Same line twice." in t for t in talker.thoughts))
    _time.sleep(2.2)  # let at least two more watch polls run
    assert sum(1 for t in talker.thoughts if "Same line twice." in t) == 1
    client.busy = False
    # No fresh messages remain: the watcher commits after 3 idle strikes.
    assert _cf_wait(lambda: talker.committed, timeout=10)


def test_coordinator_late_completion_labelled_original_session() -> None:
    """Matrix row: selection changed mid-turn — results stay tagged with the
    original sessionId; a late completion is still announced."""
    from opencode_voice_console.opencode import Message
    from opencode_voice_console.talker import TurnCoordinator

    client = _FakeOpenCode(busy=True)
    talker = _FakeTalker()
    ui: queue.Queue = queue.Queue()
    coord = TurnCoordinator(client, talker, ack_deadline_ms=500, ui_events=ui)
    turn_a = coord.begin_utterance(_cf_session("ses_a"))
    assert turn_a is not None
    coord.on_user_final(turn_a, "Start the long task.", voice="bm_george")
    assert _cf_wait(lambda: client.prompts)
    # Selection switches while ses_a is still working: the sidecar state for
    # the session being left is reset, but the in-flight turn lives on.
    assert coord.reset_session("ses_a") is True
    assert talker.reset_calls == ["ses_a"]
    # ses_a completes late and its watch thread commits it.
    client.msgs.append(
        Message(
            id="msg_late",
            role="assistant",
            text="The long task finished.",
            created=1_700_000_000_900,
            completed=True,
        )
    )
    client.busy = False
    assert _cf_wait(lambda: talker.committed)
    # Now the user speaks on the newly selected session.
    turn_b = coord.begin_utterance(_cf_session("ses_b"))
    assert turn_b is not None and turn_b.session_id == "ses_b"
    coord.on_user_final(turn_b, "Open the other task.", voice="bm_george")
    assert _cf_wait(lambda: len(client.prompts) >= 2)

    events = [
        item.get("event", {})
        for item in list(ui.queue)
        if item.get("type") == "voice_event"
    ]
    a_events = [ev for ev in events if ev.get("sessionId") == "ses_a"]
    b_events = [ev for ev in events if ev.get("sessionId") == "ses_b"]
    assert a_events and b_events
    # Every ses_a event (including the late completion) carries ses_a.
    assert all(ev.get("sessionId") == "ses_a" for ev in a_events)
    assert all(ev.get("sessionId") == "ses_b" for ev in b_events)
    completed_a = [ev for ev in a_events if ev.get("type") == "reasoner.completed"]
    assert completed_a and completed_a[-1].get("text") == "The long task finished."


def test_coordinator_barge_in_cancels_previous_generation() -> None:
    """REQ-3.7: a new utterance cancels the in-flight generation promptly."""
    import time as _time

    from opencode_voice_console.talker import TurnCoordinator

    client = _FakeOpenCode(busy=True)
    talker = _FakeTalker()
    coord = TurnCoordinator(client, talker, ack_deadline_ms=2000)
    turn_a = coord.begin_utterance(_cf_session("ses_1"))
    assert turn_a is not None
    coord.on_user_final(turn_a, "First thought.", voice="bm_george")
    assert _cf_wait(lambda: client.prompts)
    t0 = _time.monotonic()
    turn_b = coord.begin_utterance(_cf_session("ses_1"))
    cancel_latency_s = _time.monotonic() - t0
    assert turn_b is not None
    assert turn_a.dead is True
    assert talker.cancelled == [turn_a.turn_id]
    # The cancel round-trip happens inside begin_utterance: well under the
    # 200 ms interruption budget even against a real sidecar.
    assert cancel_latency_s < 0.2


def test_sidecar_prompt_matches_upstream_format() -> None:
    from opencode_voice_console.talker_sidecar import build_prompt

    prompt = build_prompt(
        [("hello there", "Hi! What can I do?")],
        "download it",
        ["On it."],
        "<sil>",
    )
    assert prompt == (
        "<|im_start|>user\nhello there<|im_end|>\n"
        "<|im_start|>assistant\nHi! What can I do?<|im_end|>\n"
        "<|im_start|>user\ndownload it<|im_end|>\n"
        "<|im_start|>assistant\nOn it. <|im_end|>\n"
        "<|im_start|>knowledge\n<sil><|im_end|>\n"
        "<|im_start|>assistant\n"
    )


def test_session_dialogue_history_and_thoughts() -> None:
    from opencode_voice_console.talker_sidecar import SessionDialogue

    dlg = SessionDialogue()
    dlg.update_user_state("first")
    assert dlg.get_history() == []
    dlg.update_response_state("Hi!")
    dlg.update_thoughts_state(["<sil>"])
    dlg.update_user_state("second")
    assert dlg.get_history() == [("first", "Hi!")]
    dlg.update_response_state("Done.")
    assert dlg.get_history() == [("first", "Hi!"), ("second", "Done.")]
    assert dlg.thoughts == [[]]


def test_voice_play_pcm_appends_to_playback() -> None:
    events: queue.Queue = queue.Queue()
    voice = VoiceClient("ws://127.0.0.1:1", "instructions", lambda n, a: {}, events)
    assert voice.play_pcm(b"\x01\x00" * 100) is True
    assert voice.playback_active() is True
    assert voice.play_pcm(b"") is False


def test_instructions_auto_relay_line() -> None:
    prompt = build_instructions(None, main_title="Home base", auto_relay=True)
    assert "forwards your last user message verbatim" in prompt
    plain = build_instructions(None, main_title="Home base", auto_relay=False)
    assert "forwards your last user message verbatim" not in plain


def test_subagent_sessions_are_hidden_and_ties_are_stable() -> None:
    client = OpenCodeClient.__new__(OpenCodeClient)
    rows = [
        {"id": "b_child", "title": "Child", "parentID": "parent",
         "time": {"updated": 900}},
        {"id": "b", "title": "B", "time": {"updated": 900, "created": 100}},
        {"id": "c", "title": "C", "time": {"updated": 900, "created": 200}},
        {"id": "parent", "title": "Parent", "time": {"updated": 1000}},
    ]
    client._json = lambda method, path, **kwargs: {"data": rows}  # type: ignore[method-assign]
    visible = client.list_sessions(limit=10)
    assert [s.title for s in visible] == ["Parent", "C", "B"]
    assert all(not s.is_subagent for s in visible)
    every = client.list_sessions(limit=10, include_children=True)
    assert [s.title for s in every] == ["Parent", "C", "B", "Child"]
    assert every[-1].parent_id == "parent"


def test_empty_sessions_sort_below_conversations_and_busy_work() -> None:
    client = OpenCodeClient.__new__(OpenCodeClient)
    rows = [
        {"id": "empty", "title": "New session",
         "time": {"updated": 1000, "created": 1000},
         "tokens": {"input": 0, "output": 0}},
        {"id": "talked", "title": "Talked", "time": {"updated": 900},
         "tokens": {"input": 12, "output": 3}},
        {"id": "busy", "title": "Busy now",
         "time": {"updated": 800, "busy": 850, "idle": 700}},
    ]
    client._json = lambda method, path, **kwargs: {"data": rows}  # type: ignore[method-assign]
    assert [s.title for s in client.list_sessions(limit=10)] == [
        "Busy now", "Talked", "New session",
    ]
