from types import SimpleNamespace

from opencode_voice_console.web_backend import WebBackend


class Client:
    def prepare_worker(self, sid):
        return 'test-worker'

    def __init__(self):
        self.calls = []

    def get_session(self, sid):
        return SimpleNamespace(id=sid, title=sid, provider='bifrost-local')

    def pending_prompts(self, sid):
        return []

    def recent_text_messages(self, sid, limit):
        return []

    def prompt(self, sid, text, **kwargs):
        self.calls.append((sid, text, kwargs))
        return {'id': kwargs['message_id']}


def test_conversational_approval_hands_off_same_session_context_once(tmp_path, monkeypatch):
    class InlineThread:
        def __init__(self, target, args, **kwargs):
            self.target, self.args = target, args

        def start(self):
            self.target(*self.args)

    monkeypatch.setattr('opencode_voice_console.web_backend.Thread', InlineThread)
    client = Client()
    conversation = SimpleNamespace(respond=lambda text, *args: {
        'route': 'action' if text == "Yes, let's kick it off." else 'chat',
        'speech': 'We can keep it simple.', 'request': 'UNTRUSTED MODEL REWRITE'})
    backend = WebBackend(client, tmp_path / 'state.sqlite', conversation=conversation)
    gen_b = backend.select('other-browser', 'B')
    backend.submit('other-browser', 'B', gen_b, 'secret', 'OTHER SESSION SECRET', 'chat')
    gen = backend.select('browser', 'A')
    requirement = 'Simple Pong, player versus computer, arrow keys, one HTML file on the desktop.'
    backend.submit('browser', 'A', gen, 'discussion', requirement, 'chat')
    text = "Yes, let's kick it off."
    backend.submit('browser', 'A', gen, 'approval', text, 'chat')
    assert len(client.calls) == 1
    session, instruction, kwargs = client.calls[0]
    assert session == 'A'
    assert instruction.startswith('Latest user instruction (verbatim):\n' + text)
    assert requirement in instruction
    assert 'OTHER SESSION SECRET' not in instruction
    assert 'UNTRUSTED MODEL REWRITE' not in instruction
    assert backend.history('A')[-1]['state'] == 'accepted'
    backend.submit('browser', 'A', gen, 'approval', text, 'chat')
    assert len(client.calls) == 1


def test_auto_action_timeout_keeps_uncertain_receipt(tmp_path, monkeypatch):
    class DeferredThread:
        def __init__(self, **kwargs):
            pass
        def start(self):
            pass
    monkeypatch.setattr('opencode_voice_console.web_backend.Thread', DeferredThread)
    client = Client()
    def timeout(*args, **kwargs):
        client.calls.append(kwargs)
        raise TimeoutError('receipt lost')
    client.prompt = timeout
    conversation = SimpleNamespace(respond=lambda *args: {'route': 'action'})
    backend = WebBackend(client, tmp_path / 'state.sqlite', conversation=conversation)
    gen = backend.select('browser', 'A')
    backend.submit('browser', 'A', gen, 'turn', 'make a test fixture file', 'chat')
    backend.update('turn', 'conversing', '')
    backend._converse('browser', 'A', gen, 'turn', 'make a test fixture file')
    assert backend.history('A')[0]['state'] == 'uncertain'
    backend.submit('browser', 'A', gen, 'turn', 'make a test fixture file', 'chat')
    assert len(client.calls) == 1


def test_delayed_conversation_excludes_future_turns(tmp_path, monkeypatch):
    class DeferredThread:
        def __init__(self, **kwargs):
            pass
        def start(self):
            pass
    monkeypatch.setattr('opencode_voice_console.web_backend.Thread', DeferredThread)
    client = Client()
    seen = []
    conversation = SimpleNamespace(respond=lambda text, title, history, context: (
        seen.append(history) or {'route': 'chat', 'speech': 'hello'}))
    backend = WebBackend(client, tmp_path / 'state.sqlite', conversation=conversation)
    gen = backend.select('browser', 'A')
    backend.submit('browser', 'A', gen, 'first', 'earlier', 'chat')
    backend.submit('browser', 'A', gen, 'second', 'FUTURE', 'chat')
    backend._converse('browser', 'A', gen, 'first', 'earlier')
    assert seen == [[]]


def test_explicit_action_uses_context_but_first_action_stays_verbatim(tmp_path):
    client = Client()
    backend = WebBackend(client, tmp_path / 'state.sqlite')
    gen = backend.select('browser', 'A')
    backend.submit('browser', 'A', gen, 'first', 'Make a simple Pong game.')
    assert client.calls[0][1] == 'Make a simple Pong game.'
    backend.update('first', 'done', 'Built.')
    backend.submit('browser', 'A', gen, 'second', 'Use arrow keys too.')
    assert client.calls[1][1] == 'Use arrow keys too.'
    assert 'Make a simple Pong game.' not in client.calls[1][1]
