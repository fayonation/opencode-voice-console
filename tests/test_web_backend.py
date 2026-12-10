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
    assert client.request_result('A','msg_b')['state'] == 'ambiguous'
    # The boundary must precede B to establish an independent execution.
    rows.insert(2, {'id':'msg_boundary','type':'idle'})
    assert client.request_result('A','msg_b')['text'] == 'B result'
    assert client.request_result('A','msg_missing')['state'] == 'queued'
