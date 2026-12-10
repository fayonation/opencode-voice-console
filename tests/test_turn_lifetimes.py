"""Offline regressions for independent input, audio and worker lifetimes."""
import base64
import queue
import threading

from opencode_voice_console.opencode import Message
from opencode_voice_console.talker import HaruReadbackTalker, TurnCoordinator, _Ctx
from tests.test_core import _cf_session, _cf_wait, _FakeOpenCode, _FakeTalker


def context(played):
    return _Ctx("voice", "en", 1.0, lambda: False, played.append, lambda: played.append(b"ack"))


def test_accepted_worker_survives_barge_in_and_switch():
    client = _FakeOpenCode(busy=True)
    talker = _FakeTalker()
    events = queue.Queue()
    coord = TurnCoordinator(client, talker, ui_events=events)
    turn = coord.begin_utterance(_cf_session("ses_a"))
    coord.on_user_final(turn, "Do the task")
    assert _cf_wait(lambda: turn.t_dispatch_accept)
    coord.begin_utterance(_cf_session("ses_a"))
    coord.on_session_change()
    assert turn.audio_cancelled
    client.msgs.append(Message("result", "assistant", "Actual worker result", 1_700_000_000_900, True))
    client.busy = False
    assert _cf_wait(lambda: any(
        e.get("event", {}).get("type") == "reasoner.completed" for e in list(events.queue)
    ), timeout=5)
    completed = [e["event"] for e in list(events.queue) if e.get("event", {}).get("type") == "reasoner.completed"]
    assert completed[0]["sessionId"] == "ses_a"
    assert completed[0]["text"] == "Actual worker result"
    assert "Actual worker result" not in talker.thoughts


def test_stale_final_never_dispatches_and_dedup_is_session_scoped():
    client = _FakeOpenCode()
    coord = TurnCoordinator(client, _FakeTalker())
    stale = coord.begin_utterance(_cf_session("ses_a"))
    coord.on_session_change()
    coord.on_user_final(stale, "Continue")
    assert client.prompts == []
    for sid in ("ses_a", "ses_b"):
        turn = coord.begin_utterance(_cf_session(sid))
        coord.on_user_final(turn, "Continue")
        coord.on_user_final(turn, "Different duplicate final")
        assert _cf_wait(lambda: any(p[0] == sid for p in client.prompts))
    assert len(client.prompts) == 2


def test_cancelled_turn_drops_late_pcm_and_cache_ack():
    coord = TurnCoordinator(_FakeOpenCode(), _FakeTalker())
    turn = coord.begin_utterance(_cf_session("ses_a"))
    coord.on_session_change()
    played = []
    coord._play_item({"pcm_b64": base64.b64encode(b"late").decode()}, turn, context(played))
    coord._run_ack(turn, context(played))
    assert played == []


def test_no_ack_before_acceptance_or_after_failure():
    coord = TurnCoordinator(_FakeOpenCode(), _FakeTalker())
    turn = coord.begin_utterance(_cf_session("ses_a"))
    played = []
    thread = threading.Thread(target=coord._run_ack, args=(turn, context(played)))
    thread.start()
    assert not played
    turn.dispatch_failed = True
    thread.join(timeout=1)
    assert not thread.is_alive()
    assert played == []


def test_readback_cancellation_stops_producer_and_discards_late_chunk():
    talker = HaruReadbackTalker("http://unused", "ryan")
    closed = threading.Event()

    class Response:
        ok = True

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.close()

        def close(self):
            closed.set()

        def iter_content(self, size):
            yield b"aa"
            yield b"bb"

    talker._http.post = lambda *a, **k: Response()
    stream = talker.iter_thought("turn", "The real result.", "", "", 1)
    assert next(stream)["pcm_b64"] == base64.b64encode(b"aa").decode()
    talker.cancel("turn")
    assert closed.wait(1)
    assert list(stream) == []
    assert not talker._responses


def test_late_result_is_persisted_only_in_origin_history():
    from types import SimpleNamespace
    from opencode_voice_console.ui import MainWindow

    class Settings:
        def __init__(self):
            self.values = {}

        def value(self, key, default):
            return self.values.get(key, default)

        def setValue(self, key, value):
            self.values[key] = value

    rendered = []
    window = SimpleNamespace(active_id="ses_b", voice_histories={}, settings=Settings())
    window._history_key = lambda: MainWindow._history_key(window)
    window._current_history = lambda key=None: MainWindow._current_history(window, key)
    window._persist_history = lambda key=None: MainWindow._persist_history(window, key)
    window._render_voice = lambda: rendered.append(True)
    MainWindow._append_voice(window, "system", "A finished", "ses_a")
    assert window.voice_histories == {"ses_a": [{"role": "system", "text": "A finished"}]}
    assert "voice_history_ses_a" in window.settings.values
    assert rendered == []
