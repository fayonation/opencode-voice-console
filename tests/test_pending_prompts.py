from __future__ import annotations

import copy
from typing import Any

from opencode_voice_console.pending_prompts import answer_for, spoken_prompt
from opencode_voice_console.talker import TurnCoordinator
from tests.test_core import _cf_session, _cf_wait, _FakeOpenCode, _FakeTalker

# The form OpenCode raised live (2026-12-10) for "create a second file".
FORM: dict[str, Any] = {
    "_kind": "form",
    "id": "frm_1",
    "sessionID": "ses_target",
    "title": "Questions",
    "metadata": {"kind": "question"},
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
PERMISSION: dict[str, Any] = {
    "_kind": "permission",
    "id": "per_1",
    "sessionID": "ses_target",
    "action": "edit",
    "resources": ["/home/fay/Desktop/pong2.html"],
}


def test_a_question_is_read_with_its_options() -> None:
    assert spoken_prompt(FORM) == (
        "What should the second file contain? "
        "Another Game, Static Page, Config/Script, or Other."
    )
    assert spoken_prompt(PERMISSION) == "OpenCode wants to edit pong2.html. Allow it?"


def test_spoken_replies_pick_options_by_name_or_position() -> None:
    assert answer_for(FORM, "Another game please.") == {"answer": {"q0": "Another Game"}}
    assert answer_for(FORM, "the second one") == {"answer": {"q0": "Static Page"}}
    assert answer_for(FORM, "option 3") == {"answer": {"q0": "Config/Script"}}
    # "another" must not pick "Other"; free text goes through when allowed.
    assert answer_for(FORM, "a simple pong game") == {"answer": {"q0": "a simple pong game"}}
    closed = copy.deepcopy(FORM)
    closed["fields"][0]["custom"] = False
    assert answer_for(closed, "a simple pong game") is None


def test_permission_replies() -> None:
    assert answer_for(PERMISSION, "allow once") == {"decision": "once"}
    assert answer_for(PERMISSION, "always allow that") is None
    assert answer_for(PERMISSION, "no") == {
        "decision": "reject",
        "message": "no",
    }
    assert answer_for(PERMISSION, "hmm") is None


class _AskingOpenCode(_FakeOpenCode):
    def __init__(self, prompts: list[dict[str, Any]]) -> None:
        super().__init__(busy=True)
        self.pending = prompts
        self.replies: list[tuple[str, dict[str, Any]]] = []

    def pending_prompts(self, session_id: str) -> list[dict[str, Any]]:
        return [p for p in self.pending if p["sessionID"] == session_id]

    def reply_prompt(self, prompt: dict[str, Any], body: dict[str, Any]) -> None:
        self.replies.append((prompt["id"], body))
        self.pending = [p for p in self.pending if p["id"] != prompt["id"]]
        self.busy = False


def _coordinator(client: _FakeOpenCode) -> tuple[TurnCoordinator, _FakeTalker]:
    talker = _FakeTalker()
    return TurnCoordinator(client, talker), talker  # type: ignore[arg-type]


def test_the_next_utterance_answers_a_pending_question() -> None:
    client = _AskingOpenCode([FORM])
    coordinator, _ = _coordinator(client)
    turn = coordinator.begin_utterance(_cf_session("ses_target", busy=True))
    assert turn is not None
    coordinator._pending = FORM  # Only an exact question already presented is armed.
    coordinator.on_user_final(turn, "Another game.")
    assert _cf_wait(lambda: client.replies)
    assert client.replies == [("frm_1", {"answer": {"q0": "Another Game"}})]
    assert client.prompts == []  # not sent as a new message


def test_a_new_question_is_read_aloud_once() -> None:
    client = _AskingOpenCode([])
    coordinator, talker = _coordinator(client)
    turn = coordinator.begin_utterance(_cf_session("ses_target", busy=True))
    assert turn is not None
    coordinator.on_user_final(turn, "Make a second file.")
    assert _cf_wait(lambda: client.prompts)
    client.pending = [PERMISSION]
    assert _cf_wait(lambda: any("Allow it?" in t for t in talker.thoughts), timeout=4)
    import time

    time.sleep(1.2)
    assert sum("Allow it?" in t for t in talker.thoughts) == 1
    turn.dead = True
