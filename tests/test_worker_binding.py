"""Worker binding preflight: no prompt without a verified local worker.

These tests never touch the live server or the local inference stack. Worker
discovery is replaced with a fixed `WorkerSlot`, and every HTTP primitive on
`OpenCodeClient` is recorded instead of sent.
"""
from types import SimpleNamespace

import pytest

from opencode_voice_console import opencode as opencode_module
from opencode_voice_console.opencode import OpenCodeClient
from opencode_voice_console.web_backend import WebBackend
from opencode_voice_console.worker_slot import (
    PROVIDER,
    UNASSIGNED,
    WorkerSlot,
    WorkerUnavailable,
)

TARGET = "worker-model"
BASE = "http://127.0.0.1:9"
SESSION = "ses_1"


def _session(model=UNASSIGNED, *, provider=PROVIDER, busy=False, title="Plan session"):
    return SimpleNamespace(
        id=SESSION, title=title, model=model, provider=provider, busy=busy,
    )


class BindHarness:
    """Records every read and mutation `prepare_worker` performs."""

    def __init__(self, monkeypatch, slot, sessions, *, inbox=None, pending=None):
        self.client = OpenCodeClient(BASE, "")
        self._gets = list(sessions)
        self._inbox = list(inbox or [])
        self._pending = list(pending or [])
        self.queries = []
        self.requests = []
        self.discovered = []
        monkeypatch.setattr(opencode_module, "discover", self._discover(slot))
        monkeypatch.setattr(self.client, "get_session", self.get_session)
        monkeypatch.setattr(self.client, "_json", self.json)
        monkeypatch.setattr(self.client, "_request", self.request)
        monkeypatch.setattr(self.client, "pending_prompts", self.pending_prompts)

    def _discover(self, slot):
        def discover(client, preferred=""):
            self.discovered.append(preferred)
            return slot
        return discover

    def get_session(self, sid):
        assert sid == SESSION
        assert self._gets, "prepare_worker read more session state than expected"
        return self._gets.pop(0)

    def json(self, method, path, **kwargs):
        self.queries.append((method, path))
        assert (method, path) == ("GET", f"/api/session/{SESSION}/inbox")
        return self._inbox.pop(0) if self._inbox else {"data": []}

    def request(self, method, path, **kwargs):
        self.requests.append((method, path, kwargs.get("json")))
        return SimpleNamespace(ok=True)

    def pending_prompts(self, sid):
        return list(self._pending)

    def model_post(self):
        return [r for r in self.requests if r[1].endswith("/model")]


def test_stale_or_unavailable_slot_is_rejected_before_any_mutation(monkeypatch):
    harness = BindHarness(
        monkeypatch,
        WorkerSlot("unavailable", reason="Local capacity could not be verified."),
        [_session()],
    )
    with pytest.raises(WorkerUnavailable, match="could not be verified"):
        harness.client.prepare_worker(SESSION)
    assert harness.discovered == [UNASSIGNED]
    assert harness.requests == []
    assert harness.queries == []


def test_nonlocal_session_uses_its_own_worker_without_discovery(monkeypatch):
    harness = BindHarness(
        monkeypatch,
        WorkerSlot("ready", TARGET),
        [_session(provider="openai", model=TARGET)],
    )
    assert harness.client.prepare_worker(SESSION) == TARGET
    assert harness.discovered == []
    assert harness.requests == []
    assert harness.queries == [("GET", f"/api/session/{SESSION}/inbox")]


def test_worker_slot_reports_a_remote_session_model(monkeypatch):
    harness = BindHarness(monkeypatch, WorkerSlot("ready", TARGET), [])
    slot = harness.client.worker_slot(
        _session(provider="opencode-go", model="deepseek-v4.1-flash"))
    assert (slot.state, slot.model) == ("ready", "deepseek-v4.1-flash")
    assert harness.discovered == []


def test_busy_session_is_rejected_without_discovery(monkeypatch):
    harness = BindHarness(
        monkeypatch,
        WorkerSlot("ready", TARGET),
        [_session(model=TARGET, busy=True)],
    )
    with pytest.raises(WorkerUnavailable, match="already working"):
        harness.client.prepare_worker(SESSION)
    assert harness.discovered == []
    assert harness.requests == []


@pytest.mark.parametrize("model", [UNASSIGNED, TARGET])
def test_pending_inbox_blocks_dispatch_even_when_already_bound(monkeypatch, model):
    harness = BindHarness(
        monkeypatch,
        WorkerSlot("ready", TARGET),
        [_session(model=model)],
        inbox=[{"data": [{"id": "queued"}]}],
    )
    with pytest.raises(WorkerUnavailable, match="pending work"):
        harness.client.prepare_worker(SESSION)
    assert harness.model_post() == []
    assert harness.requests == []


def test_pending_prompt_rejects_rebind_before_the_model_post(monkeypatch):
    harness = BindHarness(
        monkeypatch,
        WorkerSlot("ready", TARGET),
        [_session(), _session()],
        pending=[{"id": "question", "_kind": "form"}],
    )
    with pytest.raises(WorkerUnavailable, match="pending work"):
        harness.client.prepare_worker(SESSION)
    assert harness.queries == [("GET", f"/api/session/{SESSION}/inbox")]
    assert harness.requests == []


@pytest.mark.parametrize("changed", [
    _session(busy=True),
    _session(provider="openai"),
    _session(model="bifrost-local/other"),
])
def test_session_changing_during_rebind_is_rejected(monkeypatch, changed):
    harness = BindHarness(
        monkeypatch,
        WorkerSlot("ready", TARGET),
        [_session(), changed],
    )
    with pytest.raises(WorkerUnavailable, match="changed or has pending work"):
        harness.client.prepare_worker(SESSION)
    assert harness.model_post() == []


def test_idle_session_rebinds_and_confirms_the_exact_worker_model(monkeypatch):
    harness = BindHarness(
        monkeypatch,
        WorkerSlot("ready", TARGET),
        [_session(), _session(), _session(model=TARGET)],
    )
    assert harness.client.prepare_worker(SESSION) == TARGET
    assert harness.discovered == [UNASSIGNED]
    assert harness.model_post() == [(
        "POST", f"/api/session/{SESSION}/model",
        {"model": {"providerID": PROVIDER, "id": TARGET}},
    )]
    assert harness.requests == harness.model_post()
    assert harness._gets == []


def test_matching_worker_model_needs_no_rebind_post(monkeypatch):
    harness = BindHarness(
        monkeypatch,
        WorkerSlot("ready", TARGET),
        [_session(model=TARGET), _session(model=TARGET)],
    )
    assert harness.client.prepare_worker(SESSION) == TARGET
    assert harness.requests == []


@pytest.mark.parametrize("confirmation", [
    _session(),                    # model change was not applied
    _session(model=TARGET, busy=True),
    _session(model=TARGET, provider="openai"),
])
def test_unconfirmed_rebind_is_rejected(monkeypatch, confirmation):
    harness = BindHarness(
        monkeypatch,
        WorkerSlot("ready", TARGET),
        [_session(), _session(), confirmation],
    )
    with pytest.raises(WorkerUnavailable, match="Couldn't confirm the session's worker"):
        harness.client.prepare_worker(SESSION)
    assert len(harness.model_post()) == 1


class WorkerClient:
    """WebBackend client whose worker preflight is scripted."""

    def __init__(self, *, model=TARGET):
        self.model = model
        self.error = None
        self.prepares = []
        self.prompts = []
        self.renames = []
        self.answers = []
        self.session = _session(model=model, title="Plan session")

    def prepare_worker(self, sid):
        self.prepares.append(sid)
        if self.error is not None:
            raise self.error
        return self.model

    def get_session(self, sid):
        return self.session

    def pending_prompts(self, sid):
        return []

    def prompt(self, sid, text, **kwargs):
        self.prompts.append((sid, text, kwargs))
        return {"id": kwargs["message_id"]}

    def reply_prompt(self, prompt, body):
        self.answers.append((prompt, body))

    def rename_session(self, sid, title):
        self.renames.append((sid, title))

    def recent_text_messages(self, sid, limit):
        return []


class DeferredThread:
    """The chat turn's background conversation is driven explicitly."""

    def __init__(self, **kwargs):
        pass

    def start(self):
        pass


@pytest.mark.parametrize("provider", [None, "", "openai", "opencode-go"])
def test_any_session_provider_can_receive_an_answer(tmp_path, provider):
    prompt = {'id': 'p1', 'sessionID': SESSION, '_kind': 'permission', 'action': 'write'}
    client = WorkerClient()
    client.session.provider = provider
    client.pending_prompts = lambda sid: [prompt]
    backend = WebBackend(client, tmp_path / "state.sqlite")
    generation = backend.select("browser", SESSION)
    fingerprint = backend.fingerprint(prompt)
    turn = backend.submit("browser", SESSION, generation, "reply", "yes", "answer",
                          "p1", fingerprint)
    assert turn["state"] == "answered"
    assert len(client.answers) == 1 and client.answers[0][0] == prompt
    assert client.prompts == []


@pytest.mark.parametrize("provider,model", [
    ("openai", "unknown"), ("", "unknown"),
])
def test_remote_session_without_a_model_is_not_dispatched(monkeypatch, provider, model):
    harness = BindHarness(
        monkeypatch,
        WorkerSlot("ready", TARGET),
        [_session(provider=provider, model=model)],
    )
    with pytest.raises(WorkerUnavailable, match="no model"):
        harness.client.prepare_worker(SESSION)
    assert harness.requests == []


def test_direct_action_stores_the_verified_worker_model(tmp_path):
    client = WorkerClient()
    backend = WebBackend(client, tmp_path / "state.sqlite")
    generation = backend.select("browser", SESSION)
    row = backend.submit("browser", SESSION, generation, "turn-1",
                         "Create the fixture file now.")
    assert row["state"] == "accepted"
    assert row["worker_model"] == TARGET
    assert client.prepares == [SESSION]
    assert len(client.prompts) == 1
    assert backend.history(SESSION)[0]["worker_model"] == TARGET
    reopened = WebBackend(client, tmp_path / "state.sqlite")
    assert reopened.history(SESSION)[0]["worker_model"] == TARGET


def test_asking_about_worker_availability_never_dispatches(tmp_path, monkeypatch):
    monkeypatch.setattr("opencode_voice_console.web_backend.Thread", DeferredThread)
    client = WorkerClient()
    client.worker_slot = lambda info: WorkerSlot("unavailable", reason="No model loaded.")
    backend = WebBackend(client, tmp_path / "state.sqlite")
    generation = backend.select("browser", SESSION)
    question = "Is the worker available?"
    backend.submit("browser", SESSION, generation, "status", question, "chat")
    backend._converse("browser", SESSION, generation, "status", question)
    assert backend.history(SESSION)[0]["result"] == "No model loaded."
    assert not client.prepares and not client.prompts


def test_duplicate_turn_is_dispatched_only_once(tmp_path):
    client = WorkerClient()
    backend = WebBackend(client, tmp_path / "state.sqlite")
    generation = backend.select("browser", SESSION)
    first = backend.submit("browser", SESSION, generation, "turn-1",
                           "Create the fixture file now.")
    again = backend.submit("browser", SESSION, generation, "turn-1",
                           "Create the fixture file now.")
    assert again == first
    assert client.prepares == [SESSION]
    assert len(client.prompts) == 1
    with pytest.raises(ValueError, match="still on"):
        backend.submit("browser", SESSION, generation, "turn-2",
                       "Create a second fixture now.")


def test_direct_worker_rejection_is_error_not_uncertain_and_retryable(tmp_path):
    client = WorkerClient()
    client.error = WorkerUnavailable("Local inference is busy. Try again when it is free.")
    backend = WebBackend(client, tmp_path / "state.sqlite")
    generation = backend.select("browser", SESSION)
    rejected = backend.submit("browser", SESSION, generation, "turn-1",
                              "Create the fixture file now.")
    assert rejected["state"] == "error"
    assert rejected["state"] != "uncertain"
    assert "busy" in rejected["result"]
    assert client.prompts == []

    client.error = None
    accepted = backend.submit("browser", SESSION, generation, "turn-2",
                              "Create the fixture file now.")
    assert accepted["state"] == "accepted"
    assert len(client.prompts) == 1


def test_auto_action_rejection_is_error_not_uncertain_and_retryable(tmp_path, monkeypatch):
    monkeypatch.setattr("opencode_voice_console.web_backend.Thread", DeferredThread)
    client = WorkerClient()
    client.error = WorkerUnavailable("Local inference is busy. Try again when it is free.")
    conversation = SimpleNamespace(respond=lambda *args: {"route": "action"})
    backend = WebBackend(client, tmp_path / "state.sqlite", conversation)
    generation = backend.select("browser", SESSION)
    backend.submit("browser", SESSION, generation, "turn-1",
                   "Please create the fixture file now.", "chat")
    backend._converse("browser", SESSION, generation, "turn-1",
                      "Please create the fixture file now.")
    assert backend.history(SESSION)[0]["state"] == "error"
    assert client.prepares == [SESSION]
    assert client.prompts == []

    client.error = None
    backend.submit("browser", SESSION, generation, "turn-2",
                   "Please create the fixture file now.", "chat")
    backend._converse("browser", SESSION, generation, "turn-2",
                      "Please create the fixture file now.")
    rows = backend.history(SESSION)
    assert rows[-1]["state"] == "accepted"
    assert rows[-1]["worker_model"] == TARGET
    assert len(client.prompts) == 1


def test_auto_classification_never_dispatches_a_second_action(tmp_path, monkeypatch):
    monkeypatch.setattr("opencode_voice_console.web_backend.Thread", DeferredThread)
    client = WorkerClient()
    conversation = SimpleNamespace(respond=lambda *args: {"route": "action"})
    backend = WebBackend(client, tmp_path / "state.sqlite", conversation)
    generation = backend.select("browser", SESSION)
    for turn, text in (
        ("turn-1", "Please create the fixture file now."),
        ("turn-2", "Also create another fixture now."),
    ):
        backend.submit("browser", SESSION, generation, turn, text, "chat")
        backend._converse("browser", SESSION, generation, turn, text)
    rows = {row["id"]: row for row in backend.history(SESSION)}
    assert rows["turn-1"]["state"] == "accepted"
    assert rows["turn-2"]["state"] == "done"
    assert "already on" in rows["turn-2"]["result"]
    assert client.prepares == [SESSION]
    assert len(client.prompts) == 1
