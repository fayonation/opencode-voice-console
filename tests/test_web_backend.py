from types import SimpleNamespace

import pytest

from opencode_voice_console.web_backend import WebBackend
from opencode_voice_console.opencode import OpenCodeClient
from opencode_voice_console.pending_prompts import answer_for


class Client:
    def __init__(self):
        self.calls = []
        self.prompts = []

    def get_session(self, sid):
        return SimpleNamespace(id=sid)

    def pending_prompts(self, sid):
        return self.prompts

    def prompt(self, sid, text, **kw):
        self.calls.append((sid, text, kw))
        return {'id': kw['message_id']}

    def reply_prompt(self, prompt, body):
        self.calls.append((prompt, body))


def test_reload_duplicate_and_session_binding(tmp_path):
    client = Client()
    backend = WebBackend(client, tmp_path / 'state.sqlite')
    gen = backend.select('browser', 'A')
    first = backend.submit('browser', 'A', gen, 'one', 'create fixture')
    backend.select('browser', 'B')
    assert backend.submit('browser', 'A', gen, 'one', 'create fixture') == first
    with pytest.raises(ValueError):
        backend.submit('browser', 'A', gen, 'two', 'stale turn')
    reopened = WebBackend(client, tmp_path / 'state.sqlite')
    assert reopened.history('A')[0]['state'] == 'accepted'
    assert reopened.history('B') == []
    assert len(client.calls) == 1


def test_uncertain_mutation_never_replayed(tmp_path):
    client = Client()
    def timeout(*a, **k):
        client.calls.append('attempt')
        raise TimeoutError('receipt lost')
    client.prompt = timeout
    backend = WebBackend(client, tmp_path / 'state.sqlite')
    gen = backend.select('browser', 'A')
    assert backend.submit('browser', 'A', gen, 'one', 'task')['state'] == 'uncertain'
    backend.submit('browser', 'A', gen, 'one', 'task')
    assert client.calls == ['attempt']


def test_exact_pending_identity_and_no_implicit_permission(tmp_path):
    client = Client()
    backend = WebBackend(client, tmp_path / 'state.sqlite')
    gen = backend.select('browser', 'A')
    prompt = {'id': 'p1', 'sessionID': 'A', '_kind': 'permission', 'action': 'write'}
    client.prompts = [prompt]
    fingerprint = backend.fingerprint(prompt)
    prompt['action'] = 'delete'
    with pytest.raises(ValueError):
        backend.submit('browser', 'A', gen, 'one', 'yes', 'answer', 'p1', fingerprint)
    for text in ['not always', 'always', 'is it okay', 'yes but do not delete', 'please explain allow']:
        assert answer_for(prompt, text) is None
    assert client.calls == []


def test_answer_retry_binds_exact_question(tmp_path):
    client = Client()
    backend = WebBackend(client, tmp_path / 'state.sqlite')
    gen = backend.select('browser', 'A')
    prompt = {'id': 'p1', 'sessionID': 'A', '_kind': 'form',
              'fields': [{'key': 'shape', 'type': 'select', 'label': 'Which shape?',
                         'options': [{'label': 'square', 'value': 'square'}]}]}
    client.prompts = [prompt]
    fingerprint = backend.fingerprint(prompt)
    backend.submit('browser', 'A', gen, 'answer', 'square', 'answer', 'p1', fingerprint)
    count = len(client.calls)
    with pytest.raises(ValueError):
        backend.submit('browser', 'A', gen, 'answer', 'square', 'answer', 'p2', fingerprint)
    assert len(client.calls) == count
    with pytest.raises(ValueError):
        backend.submit('browser', 'A', gen, 'new-answer-id', 'square', 'answer', 'p1', fingerprint)
    assert len(client.calls) == count


def test_boolean_question_does_not_infer_assent():
    prompt = {'_kind': 'form', 'fields': [{'key': 'approve', 'type': 'boolean'}]}
    for text in ['is that okay?', 'yes but wait', 'I do not know', 'no wait yes']:
        assert answer_for(prompt, text) is None
    assert answer_for(prompt, 'yes') == {'answer': {'approve': True}}
    assert answer_for(prompt, 'no') == {'answer': {'approve': False}}


def test_restart_does_not_leave_conversation_running(tmp_path):
    client = Client()
    backend = WebBackend(client, tmp_path / 'state.sqlite')
    gen = backend.select('browser', 'A')
    backend.submit('browser', 'A', gen, 'turn', 'test')
    backend.update('turn', 'conversing', '')
    reopened = WebBackend(client, tmp_path / 'state.sqlite')
    assert reopened.history('A')[0]['state'] == 'error'
    assert len(client.calls) == 1


def test_exact_transcript_interval_not_timestamp():
    client = OpenCodeClient('http://unused', '')
    rows = [
        {'id':'msg_a','type':'user'},
        {'id':'msg_x','type':'assistant','time':{'completed':1},'content':[{'type':'text','text':'progress'}]},
        {'id':'msg_b','type':'user'},
        {'id':'msg_y','type':'assistant','finish':'stop','time':{'completed':1},'text':'B result'},
        {'id':'msg_idle','type':'idle'},
    ]
    client._json = lambda *a, **k: {'data':list(reversed(rows))}
    assert client.request_result('A','msg_a')['state'] == 'ambiguous'
    # B is the last user input in its execution: its own result, no ambiguity.
    assert client.request_result('A','msg_b')['state'] == 'done'
    assert client.request_result('A','msg_b')['text'] == 'B result'
    # The boundary must precede B to establish an independent execution.
    rows.insert(2, {'id':'msg_boundary','type':'idle'})
    assert client.request_result('A','msg_b')['text'] == 'B result'
    assert client.request_result('A','msg_missing')['state'] == 'queued'


def test_fragment_is_not_dispatched_as_work(tmp_path, monkeypatch):
    class InlineThread:
        def __init__(self, **kwargs):
            pass

        def start(self):
            pass

    monkeypatch.setattr('opencode_voice_console.web_backend.threading.Thread', InlineThread)

    class Client2(Client):
        def get_session(self, sid):
            return SimpleNamespace(id=sid, title=sid, provider='bifrost-local')

        def recent_text_messages(self, sid, limit):
            return []

    client = Client2()
    conversation = SimpleNamespace(respond=lambda *a: {'route': 'action', 'speech': ''})
    backend = WebBackend(client, tmp_path / 'state.sqlite', conversation=conversation)
    gen = backend.select('browser', 'A')
    turn = backend.submit('browser', 'A', gen, 'frag', 'we were ta', 'chat')
    backend._converse('browser', 'A', gen, 'frag', 'we were ta')
    assert client.calls == [], 'a clipped fragment must not reach the worker'
    assert 'whole idea' in backend.history('A')[0]['result']


def test_second_action_is_refused_while_one_is_in_flight(tmp_path):
    client = Client()
    backend = WebBackend(client, tmp_path / 'state.sqlite')
    gen = backend.select('browser', 'A')
    backend.submit('browser', 'A', gen, 'first', 'Add a fire power-up to the ball please.')
    with pytest.raises(ValueError):
        backend.submit('browser', 'A', gen, 'second', 'Now add a shrinking arena as well.')
    assert len(client.calls) == 1


def test_status_question_uses_real_state_not_the_model(tmp_path, monkeypatch):
    class InlineThread:
        def __init__(self, **kwargs):
            pass

        def start(self):
            pass

    monkeypatch.setattr('opencode_voice_console.web_backend.threading.Thread', InlineThread)

    class Client2(Client):
        def get_session(self, sid):
            return SimpleNamespace(id=sid, title='Loki conversation', provider='bifrost-local', busy=True)

        def recent_text_messages(self, sid, limit):
            return []

    client = Client2()
    called = []
    conversation = SimpleNamespace(respond=lambda *a: called.append(1) or {'route': 'chat', 'speech': 'x'})
    backend = WebBackend(client, tmp_path / 'state.sqlite', conversation=conversation)
    gen = backend.select('browser', 'A')
    backend.submit('browser', 'A', gen, 'work', 'Add a fire power-up to the ball please.')
    turn = backend.submit('browser', 'A', gen, 'status', 'So give me a status report, what is happening?', 'chat')
    backend._converse('browser', 'A', gen, 'status', 'So give me a status report, what is happening?')
    result = backend.history('A')[-1]['result']
    assert called == [], 'status must not ask the model'
    assert 'worker is still busy' in result.lower()
    assert 'fire power-up' in result


def test_repeat_question_returns_the_previous_answer(tmp_path, monkeypatch):
    class InlineThread:
        def __init__(self, **kwargs):
            pass

        def start(self):
            pass

    monkeypatch.setattr('opencode_voice_console.web_backend.threading.Thread', InlineThread)
    client = Client()
    backend = WebBackend(client, tmp_path / 'state.sqlite')
    gen = backend.select('browser', 'A')
    backend.submit('browser', 'A', gen, 'one', 'first question', 'chat')
    backend.update('one', 'done', 'The first answer was about the trail.')
    backend.submit('browser', 'A', gen, 'two', 'repeat that please', 'chat')
    backend._converse('browser', 'A', gen, 'two', 'repeat that please')
    assert 'trail' in backend.history('A')[-1]['result']
