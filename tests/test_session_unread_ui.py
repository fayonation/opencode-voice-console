"""Unread answers and pending questions across sessions, offscreen."""
from __future__ import annotations

import os
import tempfile
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication

from opencode_voice_console import session_notices
from opencode_voice_console.config import load_config
from opencode_voice_console.opencode import Message, Session
from opencode_voice_console.ui import MainWindow

FORM = {
    "_kind": "form",
    "id": "frm_1",
    "sessionID": "ses_a",
    "title": "Questions",
    "fields": [
        {
            "key": "q0",
            "title": "File Content Type",
            "description": "What should the second file contain?",
            "type": "string",
            "options": [
                {"value": "Another Game", "label": "Another Game"},
                {"value": "Static Page", "label": "Static Page"},
                {"value": "Config/Script", "label": "Config/Script"},
                {"value": "Other", "label": "Other"},
            ],
            "custom": True,
        }
    ],
}


def make_session(session_id: str, title: str, *, busy: bool = False, updated: int = 1000) -> Session:
    return Session(
        id=session_id,
        title=title,
        directory="/tmp",
        model="local/model",
        provider="local-llama",
        busy=busy,
        updated=updated,
        raw={},
    )


@pytest.fixture(autouse=True)
def _no_desktop_notifications():
    with patch.object(MainWindow, "_desktop_notify"):
        yield


@pytest.fixture(scope="module")
def ui():
    app = QApplication.instance() or QApplication([])
    with patch.object(MainWindow, "refresh_sessions"), patch.object(MainWindow, "_install_timers"):
        window = MainWindow(replace(load_config(), voice_talker="local"))
    window.settings = QSettings(
        os.path.join(tempfile.mkdtemp(prefix="loki-ui-settings-", dir="/tmp/opencode"),
                     "voice.ini"),
        QSettings.Format.IniFormat)
    window.show()
    app.processEvents()
    yield app, window
    window.hide()
    app.processEvents()


def reset(window: MainWindow) -> None:
    window.settings.clear()
    window.sessions = []
    window.active_id = None
    window._session_notices.clear()
    window._session_updated.clear()
    window._session_busy.clear()
    window._noticed_keys.clear()
    window._local_history_sig = None
    window._conversation_rows = []
    window.voice_view.clear()
    window._pending_prompt = None
    window._pending_prompt_id = None
    window.pending_box.hide()
    window.pending_choices_box.hide()
    window._clear_pending_choices()
    window.next_answer.setEnabled(False)
    window.compact_bell.hide()
    window.voice = None
    window.muted = False
    window._active_messages = []
    window._last_assistant = {}
    window._heard_replies.clear()


def test_an_answer_in_another_session_is_badged_and_switchable(ui) -> None:
    app, window = ui
    reset(window)
    first = make_session("ses_a", "Session A")
    second = make_session("ses_b", "Session B")
    window.sessions = [first, second]
    window.active_id = second.id
    message = Message(id="msg_1", role="assistant", text="The answer is ready.",
                      created=1200, completed=True)
    window._merge_notices([session_notices.answer_notice(first, message)])
    app.processEvents()

    assert window.next_answer.isEnabled()
    assert "1" in window.next_answer.text()
    assert not window.compact_bell.isHidden()
    assert window.compact_bell.toolTip().startswith("✉")
    window._rebuild_list()
    texts = [window.list.item(i).text() for i in range(window.list.count())]
    assert any("✉" in text and "Session A" in text for text in texts)

    window._next_notice()
    app.processEvents()
    assert window.active_id == "ses_a"
    assert not window.next_answer.isEnabled()
    # The bell stays on the card, plain once the inbox is empty.
    assert not window.compact_bell.isHidden()
    assert window.compact_bell.toolTip().startswith("No notifications")


def test_compact_menu_reads_selected_notice_and_keeps_other_sessions(ui):
    app, window = ui
    reset(window)
    window.set_compact(True)
    first = make_session("ses_a", "Session A")
    second = make_session("ses_b", "Session B")
    window.sessions = [first, second]
    window.active_id = "ses_c"
    message = Message(id="msg_2", role="assistant", text="Ready.", created=1200, completed=True)
    window._merge_notices([session_notices.question_notice(first, FORM),
                           session_notices.answer_notice(second, message)])
    window.voice = Mock(running=True)
    try:
        assert " 2 notifications" in window.compact_bell.toolTip()
        window.notice_menu.popup(window.compact_bell.mapToGlobal(window.compact_bell.rect().bottomLeft()))
        app.processEvents()
        question, answer = window.notice_menu.actions()
        assert "Session A" in question.text() and "Session B" in answer.text()
        with patch.object(window, "_speak_text") as speak:
            answer.trigger()
            speak.assert_called_once_with("Answer in Session B: Ready.")
        assert window._compact and window.active_id == second.id
        assert " 1 notification" in window.compact_bell.toolTip()
    finally:
        window.notice_menu.close()
        window.voice = None
        window.set_compact(False)


def test_a_question_is_badged_as_a_question(ui) -> None:
    app, window = ui
    reset(window)
    first = make_session("ses_a", "Session A", busy=True)
    window.sessions = [first]
    window.active_id = "ses_b"
    window._merge_notices([session_notices.question_notice(first, FORM)])
    app.processEvents()
    assert window.next_answer.isEnabled()
    assert window.compact_bell.toolTip().startswith("?")


def test_a_pending_question_is_spoken_and_shows_choices(ui) -> None:
    app, window = ui
    reset(window)
    window.active_id = "ses_a"
    window.voice = SimpleNamespace(running=True)
    spoken = Mock()
    with patch.object(window, "_speak_text", spoken):
        state = {
            "history": [],
            "messages": [],
            "worker": {},
            "pending": [dict(FORM, spoken="What should it contain? Another Game, or Other.",
                             fingerprint="fp_1")],
        }
        window._apply_local_pending(state)
        app.processEvents()
        assert not window.pending_box.isHidden()
        assert "Another Game" in window.pending_label.text()
        assert window.pending_choices.count() == 5  # four choices plus the stretch
        spoken.assert_called_once()
        window._apply_local_pending(state)
        spoken.assert_called_once()

        with patch.object(window, "_answer_pending") as answered:
            button = window.pending_choices.itemAt(0).widget()
            button.click()
            app.processEvents()
            assert window.pending_answer.text() == "Another Game"
            answered.assert_called_once()


def test_a_permission_gets_allow_and_deny_buttons(ui) -> None:
    app, window = ui
    reset(window)
    window.active_id = "ses_a"
    prompt = {
        "_kind": "permission",
        "id": "per_1",
        "sessionID": "ses_a",
        "action": "edit",
        "resources": ["/tmp/example.py"],
        "spoken": "OpenCode wants to edit example.py. Allow it?",
        "fingerprint": "fp_2",
    }
    window._apply_local_pending({"history": [], "messages": [], "worker": {},
                                 "pending": [prompt]})
    app.processEvents()
    labels = [
        window.pending_choices.itemAt(i).widget().text()
        for i in range(window.pending_choices.count())
        if window.pending_choices.itemAt(i).widget() is not None
    ]
    assert labels == ["Allow once", "Deny"]


def test_next_answer_opens_the_active_pending_question(ui) -> None:
    app, window = ui
    reset(window)
    window.active_id = "ses_a"
    window._apply_local_pending({
        "history": [], "messages": [], "worker": {},
        "pending": [dict(FORM, spoken="Choose one.", fingerprint="fp_3")],
    })
    app.processEvents()
    with patch.object(window, "_status") as status:
        window._next_notice()
        status.assert_not_called()
    assert not window.pending_box.isHidden()


def test_switching_shows_existing_session_history(ui) -> None:
    app, window = ui
    reset(window)
    window.active_id = "ses_a"
    window._apply_local_pending({
        "history": [],
        "pending": [],
        "worker": {},
        "messages": [
            {"role": "user", "text": "Build the timer"},
            {"role": "assistant", "text": "The timer is built."},
        ],
    })
    app.processEvents()
    text = window.voice_view.toPlainText()
    assert "Build the timer" in text
    assert "The timer is built." in text
    assert "Start voice and talk" not in text


def test_switching_reads_an_unheard_answer_once(ui) -> None:
    app, window = ui
    reset(window)
    session = make_session("ses_a", "Session A")
    message = Message(id="msg_new", role="assistant",
                      text="The timer is built and ready.", created=1200, completed=True)
    window._active_messages = [message]
    window.voice = SimpleNamespace(running=True)
    spoken = Mock()
    with patch.object(window, "_speak_text", spoken),             patch.object(window, "_session_has_pending", return_value=False):
        window._speak_latest_unheard(session)
        spoken.assert_called_once()
        assert "The timer is built and ready." in spoken.call_args[0][0]
        window._speak_latest_unheard(session)
        assert spoken.call_count == 1
        newer = Message(id="msg_newer", role="assistant",
                        text="The timer now has a pause button.", created=1300,
                        completed=True)
        window._active_messages = [newer]
        window._speak_latest_unheard(session)
        assert spoken.call_count == 2


def test_a_heard_answer_is_not_replayed(ui) -> None:
    app, window = ui
    reset(window)
    session = make_session("ses_a", "Session A")
    message = Message(id="msg_new", role="assistant",
                      text="The timer is built and ready.", created=1200, completed=True)
    window._active_messages = [message]
    window.voice = SimpleNamespace(running=True)
    window._remember_heard_text("ses_a", message.text)
    spoken = Mock()
    with patch.object(window, "_speak_text", spoken),             patch.object(window, "_session_has_pending", return_value=False):
        window._speak_latest_unheard(session)
        spoken.assert_not_called()


def test_no_voice_or_pending_question_does_not_consume_the_answer(ui) -> None:
    app, window = ui
    reset(window)
    session = make_session("ses_a", "Session A")
    message = Message(id="msg_new", role="assistant",
                      text="The timer is built and ready.", created=1200, completed=True)
    window._active_messages = [message]
    spoken = Mock()
    with patch.object(window, "_speak_text", spoken),             patch.object(window, "_session_has_pending", return_value=False):
        window._speak_latest_unheard(session)
        spoken.assert_not_called()
        assert "ses_a" not in window._heard_replies
    window.voice = SimpleNamespace(running=True)
    with patch.object(window, "_speak_text", spoken),             patch.object(window, "_session_has_pending", return_value=True):
        window._speak_latest_unheard(session)
        spoken.assert_not_called()
        assert "ses_a" not in window._heard_replies


def test_switching_calls_the_unheard_answer_reader(ui) -> None:
    app, window = ui
    reset(window)
    first = make_session("ses_a", "Session A")
    second = make_session("ses_b", "Session B")
    window.sessions = [first, second]
    window.active_id = "ses_b"
    with patch.object(window, "_prime_active_messages"), \
            patch.object(window, "_bind_local_session"), \
            patch.object(window, "_refresh_local_pending"), \
            patch.object(window, "_speak_latest_unheard") as speak:
        window.select_session(first)
        speak.assert_called_once_with(first)
