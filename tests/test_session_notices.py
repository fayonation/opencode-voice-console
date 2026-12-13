from __future__ import annotations

from typing import Any

from opencode_voice_console.opencode import Message, Session
from opencode_voice_console.session_notices import (
    answer_notice,
    detect,
    marker,
    merge,
    next_session_id,
    question_notice,
)

FORM: dict[str, Any] = {
    "_kind": "form",
    "id": "frm_1",
    "sessionID": "ses_2",
    "fields": [
        {
            "key": "q0",
            "title": "File Content Type",
            "description": "What should the file contain?",
            "type": "string",
            "options": [{"value": "Game", "label": "Game"}],
        }
    ],
}


def _session(
    session_id: str = "ses_1",
    title: str = "Build one",
    busy: bool = False,
    updated: int = 1000,
) -> Session:
    return Session(
        id=session_id,
        title=title,
        directory="/tmp/project",
        model="m",
        provider="p",
        busy=busy,
        updated=updated,
        raw={},
    )


def _message(
    text: str = "All done.",
    *,
    message_id: str = "msg_1",
    role: str = "assistant",
    created: int = 1000,
    completed: bool = True,
) -> Message:
    return Message(id=message_id, role=role, text=text, created=created, completed=completed)


def test_answer_notice_has_the_spoken_shape() -> None:
    notice = answer_notice(_session(), _message("  Built\n the  page. "), now=1234)
    assert notice == {
        "session_id": "ses_1",
        "title": "Build one",
        "kind": "answer",
        "fingerprint": "msg_1",
        "text": "Built the page.",
        "spoken": "Session Build one has an answer.",
        "at": 1234,
    }


def test_answer_notice_fingerprint_falls_back_to_the_message_text() -> None:
    notice = answer_notice(_session(), _message("Done.", message_id="", created=77), now=1)
    assert notice["fingerprint"] == "answer:77:Done."


def test_question_notice_reads_the_prompt() -> None:
    notice = question_notice(_session("ses_2", "Second"), FORM, now=22)
    assert notice["session_id"] == "ses_2"
    assert notice["kind"] == "question"
    assert notice["fingerprint"] == "frm_1"
    assert notice["text"] == "What should the file contain? Game."
    assert notice["spoken"] == "Session Second is asking: What should the file contain? Game."
    assert notice["at"] == 22


def test_question_notice_fingerprint_falls_back_to_spoken_text() -> None:
    prompt = {key: value for key, value in FORM.items() if key != "id"}
    notice = question_notice(_session(), prompt, now=1)
    assert notice["fingerprint"] == "question:0:What should the file contain? Game."


def test_detect_skips_the_active_session() -> None:
    notice = detect(
        _session(busy=True, updated=2000),
        previous_updated={"ses_1": 0},
        previous_busy={"ses_1": False},
        pending=None,
        last_message=_message(created=2000),
        active_id="ses_1",
    )
    assert notice is None


def test_detect_skips_the_first_snapshot() -> None:
    notice = detect(
        _session(busy=True, updated=2000),
        previous_updated={},
        previous_busy={},
        pending=FORM,
        last_message=_message(created=2000),
        first=True,
    )
    assert notice is None


def test_detect_ignores_a_message_older_than_the_baseline() -> None:
    notice = detect(
        _session(busy=True, updated=3000),
        previous_updated={"ses_1": 2000},
        previous_busy={"ses_1": True},
        pending=None,
        last_message=_message(created=1999),
    )
    assert notice is None


def test_detect_reports_a_new_completed_message_at_the_baseline() -> None:
    notice = detect(
        _session(busy=True, updated=3000),
        previous_updated={"ses_1": 2000},
        previous_busy={"ses_1": True},
        pending=None,
        last_message=_message("New reply.", created=2000),
        first=False,
    )
    assert notice is not None
    assert notice["kind"] == "answer"
    assert notice["text"] == "New reply."


def test_detect_does_not_notice_busy_alone() -> None:
    notice = detect(
        _session(busy=True, updated=3000),
        previous_updated={"ses_1": 2000},
        previous_busy={"ses_1": True},
        pending=None,
        last_message=None,
    )
    assert notice is None


def test_detect_ignores_a_running_or_partial_message() -> None:
    for message in (
        _message(created=2000, completed=False),
        _message(created=2000, role="user"),
        _message("", created=2000),
    ):
        notice = detect(
            _session(busy=True, updated=3000),
            previous_updated={"ses_1": 2000},
            previous_busy={"ses_1": False},
            pending=None,
            last_message=message,
        )
        assert notice is None


def test_detect_pending_question_wins_over_a_new_answer() -> None:
    notice = detect(
        _session("ses_2", "Second", busy=True, updated=3000),
        previous_updated={"ses_2": 0},
        previous_busy={"ses_2": True},
        pending=FORM,
        last_message=_message(created=3000),
    )
    assert notice is not None
    assert notice["kind"] == "question"
    assert notice["fingerprint"] == "frm_1"


def test_merge_replaces_only_that_session() -> None:
    first = answer_notice(_session("ses_1"), _message("Old.", message_id="m1"), now=10)
    other = answer_notice(_session("ses_2", "Second"), _message("Other.", message_id="m2"), now=11)
    replacement = answer_notice(_session("ses_1"), _message("New.", message_id="m3"), now=12)
    notices = merge(merge({}, first), other)
    notices = merge(notices, replacement)
    assert set(notices) == {"ses_1", "ses_2"}
    assert notices["ses_1"]["fingerprint"] == "m3"
    assert notices["ses_2"]["fingerprint"] == "m2"
    assert first["fingerprint"] == "m1"  # merge is pure


def test_next_session_id_prefers_a_question_even_when_older() -> None:
    sessions = [_session("ses_1"), _session("ses_2", "Second")]
    notices = {
        "ses_1": answer_notice(_session("ses_1"), _message("New.", message_id="m1"), now=900),
        "ses_2": question_notice(_session("ses_2", "Second"), FORM, now=100),
    }
    assert next_session_id(sessions, notices) == "ses_2"


def test_next_session_id_falls_back_to_the_newest_notice() -> None:
    sessions = [_session("ses_1"), _session("ses_2", "Second")]
    notices = {
        "ses_1": answer_notice(_session("ses_1"), _message("Old.", message_id="m1"), now=100),
        "ses_2": answer_notice(_session("ses_2", "Second"), _message("New.", message_id="m2"), now=200),
    }
    assert next_session_id(sessions, notices) == "ses_2"


def test_next_session_id_skips_active_and_missing_sessions() -> None:
    sessions = [_session("ses_1"), _session("ses_2", "Second")]
    notices = {
        "ses_1": answer_notice(_session("ses_1"), _message("Active.", message_id="m1"), now=300),
        "ses_gone": question_notice(_session("ses_gone", "Gone"), FORM, now=400),
        "ses_2": answer_notice(_session("ses_2", "Second"), _message("Kept.", message_id="m2"), now=100),
    }
    assert next_session_id(sessions, notices, active_id="ses_1") == "ses_2"
    assert next_session_id([], notices) == ""


def test_markers() -> None:
    assert marker(None) == ""
    assert marker({}) == ""
    assert marker({"kind": "question"}) == "?"
    assert marker({"kind": "answer"}) == "✉"
    assert marker({"kind": "other"}) == ""


def test_a_title_that_already_says_session_is_not_doubled():
    session = _session("ses_a", "Session Alpha")
    message = _message("Done.", message_id="msg_1", created=1200)
    assert answer_notice(session, message)["spoken"] == "Session Alpha has an answer."
