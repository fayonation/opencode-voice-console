import threading
import time
from types import SimpleNamespace

import pytest

from opencode_voice_console.web_backend import WebBackend, filesystem_request
from opencode_voice_console.opencode import OpenCodeClient
from opencode_voice_console.pending_prompts import answer_for


class Client:
    def prepare_worker(self, sid):
        return 'test-worker'

    def __init__(self):
        self.calls = []
        self.prompts = []

    def get_session(self, sid):
        return SimpleNamespace(id=sid, provider='bifrost-local')

    def pending_prompts(self, sid):
        return self.prompts

    def prompt(self, sid, text, **kw):
        self.calls.append((sid, text, kw))
        return {'id': kw['message_id']}

    def reply_prompt(self, prompt, body):
        self.calls.append((prompt, body))

    def interrupt(self, sid):
        pass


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
    with pytest.raises(ValueError, match='uncertain'):
        backend.submit('browser', 'A', gen, 'two', 'another task')
    assert client.calls == ['attempt']


@pytest.mark.parametrize('route', ['chat', 'action'])
def test_creative_advice_never_promises_or_dispatches_work(tmp_path, monkeypatch, route):
    _deferred(monkeypatch)
    client = Client()
    client.get_session = lambda sid: SimpleNamespace(id=sid, title='Game', busy=False)
    client.recent_text_messages = lambda sid, limit: []
    conversation = SimpleNamespace(respond=lambda *args: {
        'route': route, 'speech': 'Let me check with the main agent.'})
    backend = WebBackend(client, tmp_path / 'state.sqlite', conversation)
    gen = backend.select('desktop', 'A')
    text = 'What color should the ghost orb be in our game?'
    backend.submit('desktop', 'A', gen, 'orb', text, 'chat')
    backend._converse('desktop', 'A', gen, 'orb', text)
    row, = backend.history('A')
    assert row['route'] == 'chat' and row['state'] == 'done'
    assert 'color' in row['result'] and 'agent' not in row['result']
    assert not client.calls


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


def test_worker_route_failure_is_not_a_missing_or_successful_result():
    client = OpenCodeClient('http://unused', '')
    rows = [
        {'id': 'request', 'type': 'user'},
        {'id': 'end', 'type': 'idle', 'outcome': 'failed',
         'error': {'type': 'provider.no-route', 'message': 'Model unavailable: local/test'}},
    ]
    client._json = lambda *a, **kw: {'data': rows[::-1]}
    assert client.request_result('A', 'request') == {
        'state': 'error', 'text': 'Model unavailable: local/test', 'message_id': 'end'}


def test_worker_result_waits_for_matching_background_findings():
    client = OpenCodeClient('http://unused', '')
    rows = [
        {'id': 'request', 'type': 'user'},
        {'type': 'assistant', 'time': {'completed': 1}, 'content': [
            {'type': 'tool', 'name': 'subagent', 'state': {
                'metadata': {'sessionID': 'child', 'status': 'running'}}},
            {'type': 'text', 'text': 'I started the investigation.'},
        ]},
        {'type': 'idle'},
        {'type': 'synthetic', 'metadata': {'source': 'subagent', 'childID': 'unrelated'}},
        {'type': 'assistant', 'time': {'completed': 1}, 'text': 'An unrelated answer.'},
        {'type': 'idle'},
    ]
    client._json = lambda *a, **k: {'data': list(reversed(rows))}
    assert client.request_result('A', 'request')['state'] == 'running'
    rows.extend([
        {'type': 'synthetic', 'metadata': {'source': 'subagent', 'childID': 'child'}},
        {'id': 'answer', 'type': 'assistant', 'time': {'completed': 1},
         'text': 'Bifrost is installed and running as a local inference gateway.'},
        {'type': 'idle'},
    ])
    assert client.request_result('A', 'request') == {
        'state': 'done', 'message_id': 'answer',
        'text': 'Bifrost is installed and running as a local inference gateway.',
    }


@pytest.mark.parametrize(("text", "accepted"), [
    ("we were ta", False),
    ("Yes I want you to implement that", True),
])
def test_action_guard_distinguishes_fragments_from_complete_requests(tmp_path, monkeypatch, text, accepted):
    class InlineThread:
        def __init__(self, **kwargs):
            pass

        def start(self):
            pass

    monkeypatch.setattr('opencode_voice_console.web_backend.Thread', InlineThread)

    class Client2(Client):
        def get_session(self, sid):
            return SimpleNamespace(id=sid, title=sid, provider='bifrost-local')

        def recent_text_messages(self, sid, limit):
            return []

    client = Client2()
    conversation = SimpleNamespace(respond=lambda *a: {'route': 'action', 'speech': ''})
    backend = WebBackend(client, tmp_path / 'state.sqlite', conversation=conversation)
    gen = backend.select('browser', 'A')
    backend.submit('browser', 'A', gen, 'frag', text, 'chat')
    backend._converse('browser', 'A', gen, 'frag', text)
    if accepted:
        assert len(client.calls) == 1
        assert backend.history('A')[0]['state'] == 'accepted'
    else:
        assert client.calls == [], 'a clipped fragment must not reach the worker'
        assert 'whole idea' in backend.history('A')[0]['result']


def test_last_task_answers_from_the_record_without_the_model(tmp_path, monkeypatch):
    class InlineThread:
        def __init__(self, **kwargs):
            pass

        def start(self):
            pass

    monkeypatch.setattr('opencode_voice_console.web_backend.Thread', InlineThread)

    class Client2(Client):
        def get_session(self, sid):
            return SimpleNamespace(id=sid, title='Loki conversation', provider='bifrost-local',
                                   busy=False)

    called = []
    backend = WebBackend(Client2(), tmp_path / 'state.sqlite',
                         conversation=SimpleNamespace(
                             respond=lambda *a: called.append(1) or {'route': 'chat', 'speech': 'x'}))
    gen = backend.select('browser', 'A')
    backend.submit('browser', 'A', gen, 'work', 'Keep the orb inside the shrinking court.', 'action')
    backend.update('work', 'done', 'The orb and ice shard now ride the shrinking walls.')
    backend.submit('browser', 'A', gen, 'chat', 'Thanks!', 'chat')
    backend.update('chat', 'done', 'You’re welcome.')
    text = 'Okay, what is the last task that we did?'
    backend.submit('browser', 'A', gen, 'last', text, 'chat')
    backend._converse('browser', 'A', gen, 'last', text)
    result = backend.history('A')[-1]['result']
    assert 'ride the shrinking walls' in result
    assert called == [], 'a last-task question must not wait for the model'

    backend.submit('browser', 'A', gen, 'next', 'Investigate the ice shard freeze.', 'action')
    backend.update('next', 'running', '')
    backend.submit('browser', 'A', gen, 'check', text, 'chat')
    backend._converse('browser', 'A', gen, 'check', text)
    assert backend.history('A')[-1]['result'] == 'Your last task is running. It hasn’t finished yet.'


def test_consult_request_tells_the_worker_to_answer_not_change_code(tmp_path):
    backend = WebBackend(Client(), tmp_path / 'state.sqlite')
    instruction = backend._worker_instruction('A', 'turn', 'Yes, so you should ask the main agent.')
    assert 'not to change code' in instruction


def test_local_installation_question_dispatches_on_the_first_turn(tmp_path, monkeypatch):
    _deferred(monkeypatch)

    class LocalClient(Client):
        def get_session(self, sid):
            return SimpleNamespace(id=sid, title='New session', provider='bifrost-local')

    client = LocalClient()
    backend = WebBackend(client, tmp_path / 'state.sqlite')
    generation = backend.select('desktop', 'A')
    question = 'What is Bifrost on this machine, and is it installed here?'
    backend.submit('desktop', 'A', generation, 'turn', question, 'chat')
    backend._converse('desktop', 'A', generation, 'turn', question)
    assert len(client.calls) == 1
    _, instruction, _ = client.calls[0]
    assert question in instruction and 'read-only' in instruction and 'Do not delegate' in instruction
    assert backend.history('A')[0]['state'] == 'accepted'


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

    monkeypatch.setattr('opencode_voice_console.web_backend.Thread', InlineThread)

    class Client2(Client):
        busy = True

        def get_session(self, sid):
            return SimpleNamespace(id=sid, title='Loki conversation', provider='bifrost-local',
                                   busy=self.busy)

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

    backend.update('work', 'queued', '')
    client.busy = False
    for turn_id, text in [('quick', 'Okay, are you busy now?'), ('details', 'Status report')]:
        backend.submit('browser', 'A', gen, turn_id, text, 'chat')
        backend._converse('browser', 'A', gen, turn_id, text)
    quick, details = backend.history('A')[-2:]
    assert quick['result'] == 'The worker in this session is idle.'
    assert 'idle' in details['result'] and 'still marked queued' in details['result']
    assert called == [], 'neither status route should ask the model'
    backend.update('work', 'done', 'Fixed and verified. Power-ups stay inside the shrinking court.')
    assert 'Power-ups stay inside the shrinking court.' in backend._status_report('A', client.get_session('A'))


def test_repeat_question_returns_the_previous_answer(tmp_path, monkeypatch):
    class InlineThread:
        def __init__(self, **kwargs):
            pass

        def start(self):
            pass

    monkeypatch.setattr('opencode_voice_console.web_backend.Thread', InlineThread)
    client = Client()
    backend = WebBackend(client, tmp_path / 'state.sqlite')
    gen = backend.select('browser', 'A')
    backend.submit('browser', 'A', gen, 'one', 'first question', 'chat')
    backend.update('one', 'done', 'The first answer was about the trail.')
    backend.submit('browser', 'A', gen, 'two', 'repeat that please', 'chat')
    backend._converse('browser', 'A', gen, 'two', 'repeat that please')
    assert 'trail' in backend.history('A')[-1]['result']


def test_identity_uses_the_selected_voice_even_when_the_model_times_out(tmp_path, monkeypatch):
    from opencode_voice_console.local_conversation import BusyError, InvalidConversationResponse

    class InlineThread:
        def __init__(self, target, args, **kwargs):
            self.target, self.args = target, args

        def start(self):
            self.target(*self.args)

    class ConversationClient(Client):
        def get_session(self, sid):
            return SimpleNamespace(id=sid, title='Test')

        def recent_text_messages(self, sid, limit):
            return []

    def time_out(text, *args, **kwargs):
        if text == 'Luna, how are you doing today?':
            raise InvalidConversationResponse('Malformed response')
        assert text in ('Tell me a joke.', 'Who are you? Tell me a joke.')
        raise BusyError()

    monkeypatch.setattr('opencode_voice_console.web_backend.Thread', InlineThread)
    backend = WebBackend(ConversationClient(), tmp_path / 'state.sqlite',
                         conversation=SimpleNamespace(respond=time_out))
    gen = backend.select('desktop', 'A')
    for voice, name, question in [
        ('ff_siwis', 'Luna', 'Who am I talking to? Are you Loki or Luna?'),
        ('bm_fable', 'Loki', 'Are you Luna or Loki?'),
    ]:
        turn = backend.submit('desktop', 'A', gen, voice, question, 'chat', voice=voice)
        assert turn['state'] == 'done'
        assert turn['result'] == f"I'm {name}."
    turn = backend.submit('desktop', 'A', gen, 'ack', 'Okay, okay.', 'chat')
    assert turn['state'] == 'done' and turn['result'] == 'Got it.'
    turn = backend.submit('desktop', 'A', gen, 'wake', 'Luna, are you up?', 'chat', voice='ff_siwis')
    assert turn['state'] == 'done' and turn['result'] == "I'm here. It's Luna."
    turn = backend.submit('desktop', 'A', gen, 'invalid', 'Luna, how are you doing today?', 'chat', voice='ff_siwis')
    assert turn['state'] == 'done'
    assert turn['result'] == "I heard you, but I couldn't get a usable reply. Could you try again?"
    assert backend.client.calls == []
    for turn_id, text in [('timeout', 'Tell me a joke.'), ('mixed', 'Who are you? Tell me a joke.')]:
        turn = backend.submit('desktop', 'A', gen, turn_id, text, 'chat')
        assert turn['state'] == 'done'
        assert turn['result'] == "I couldn't get an answer from the local model in time."


def _deferred(monkeypatch):
    class DeferredThread:
        calls = []

        def __init__(self, target, args, **kwargs):
            DeferredThread.calls.append((target, args))

        def start(self):
            pass  # Classification is deliberately late, as when the model queues.

    monkeypatch.setattr('opencode_voice_console.web_backend.Thread', DeferredThread)


def test_slow_classification_survives_a_reselection_of_the_same_session(tmp_path, monkeypatch):
    _deferred(monkeypatch)

    class SlowClient(Client):
        def get_session(self, sid):
            return SimpleNamespace(id=sid, title='Pong', provider='bifrost-local', busy=False)

        def recent_text_messages(self, sid, limit):
            return []

    conversation = SimpleNamespace(respond=lambda *a, **k: {
        'route': 'action', 'speech': '', 'request': ''})
    backend = WebBackend(SlowClient(), tmp_path / 'state.sqlite', conversation=conversation)
    first = backend.select('desktop', 'A')
    backend.submit('desktop', 'A', first, 'slow', 'Add a fireball power-up to the ball please.', 'chat')
    backend.select('desktop', 'A')  # refresh mints a new generation for the same session
    backend._converse('desktop', 'A', first, 'slow',
                      'Add a fireball power-up to the ball please.')
    row = backend.history('A')[-1]
    assert row['state'] == 'accepted', row
    assert backend.client.calls, 'the worker must still receive the request'


def test_leaving_the_session_drops_late_work_without_an_error(tmp_path, monkeypatch):
    _deferred(monkeypatch)

    class SlowClient(Client):
        def get_session(self, sid):
            return SimpleNamespace(id=sid, title='Pong', provider='bifrost-local', busy=False)

        def recent_text_messages(self, sid, limit):
            return []

    conversation = SimpleNamespace(respond=lambda *a, **k: {
        'route': 'action', 'speech': '', 'request': ''})
    backend = WebBackend(SlowClient(), tmp_path / 'state.sqlite', conversation=conversation)
    generation = backend.select('desktop', 'A')
    backend.submit('desktop', 'A', generation, 'gone',
                   'Add a fireball power-up to the ball please.', 'chat')
    backend.select('desktop', 'B')
    backend._converse('desktop', 'A', generation, 'gone',
                      'Add a fireball power-up to the ball please.')
    row = next(r for r in backend.history('A') if r['id'] == 'gone')
    assert row['state'] == 'cancelled'
    assert row['result'] == 'Session left before this was sent.'
    assert backend.client.calls == []


def test_stale_queued_request_stops_looking_pending(tmp_path, monkeypatch):
    _deferred(monkeypatch)

    class IdleClient(Client):
        def get_session(self, sid):
            return SimpleNamespace(id=sid, title='Pong', busy=False, provider='bifrost-local')

        def request_result(self, sid, message):
            return {'state': 'queued'}

        def _json(self, method, path, **kwargs):
            return {'data': []}  # never queued any more

    backend = WebBackend(IdleClient(), tmp_path / 'state.sqlite')
    gen = backend.select('desktop', 'A')
    backend.submit('desktop', 'A', gen, 'old', 'Add a fireball power-up to the ball please.', 'action')
    backend.db.execute("UPDATE turns SET created_at='0' WHERE id='old'")
    backend.db.commit()
    backend.reconcile()
    row = next(r for r in backend.history('A') if r['id'] == 'old')
    assert row['state'] == 'ambiguous'
    assert 'cannot confirm' in row['result']


def test_first_voice_topic_names_the_session_without_opening_a_worker_turn(tmp_path, monkeypatch):
    _deferred(monkeypatch)

    class NewClient(Client):
        title = 'New session'

        def get_session(self, sid):
            return SimpleNamespace(id=sid, title=self.title, busy=False, provider='bifrost-local')

        def prompt(self, sid, text, **kw):
            pytest.fail('A conversational turn must not prompt the worker.')

        def recent_text_messages(self, sid, limit):
            return []

        def rename_session(self, sid, title):
            self.title = title

    def respond(text, title, history, context, *, voice='bm_fable'):
        return {'route': 'chat', 'speech': 'ok', 'request': '', 'title': 'Pong power-up ideas'}

    client = NewClient()
    backend = WebBackend(client, tmp_path / 'state.sqlite',
                         conversation=SimpleNamespace(respond=respond))
    gen = backend.select('desktop', 'A')
    backend.submit('desktop', 'A', gen, 'q', 'Any more ideas for our game?', 'chat')
    backend._converse('desktop', 'A', gen, 'q', 'Any more ideas for our game?')
    assert client.title == 'Pong power-up ideas'
    client.title = 'My manually edited title'
    backend.submit('desktop', 'A', gen, 'r', 'What about a timer?', 'chat')
    backend._converse('desktop', 'A', gen, 'r', 'What about a timer?')
    assert client.title == 'My manually edited title'


def test_second_work_request_is_not_sent_while_one_is_running(tmp_path, monkeypatch):
    _deferred(monkeypatch)

    class OneClient(Client):
        def get_session(self, sid):
            return SimpleNamespace(id=sid, title='Pong', busy=True, provider='bifrost-local')

        def recent_text_messages(self, sid, limit):
            return []

    backend = WebBackend(OneClient(), tmp_path / 'state.sqlite',
                         conversation=SimpleNamespace(respond=lambda *a, **k: {
                             'route': 'action', 'speech': '', 'request': ''}))
    gen = backend.select('desktop', 'A')
    backend.submit('desktop', 'A', gen, 'first', 'Add a jump sound to the game.', 'action')
    backend.db.execute("UPDATE turns SET state='running' WHERE id='first'")
    backend.db.commit()
    backend.submit('desktop', 'A', gen, 'second', 'Make the ball glow when it is on fire.', 'chat')
    backend._converse('desktop', 'A', gen, 'second', 'Make the ball glow when it is on fire.')
    row = next(r for r in backend.history('A') if r['id'] == 'second')
    assert row['state'] == 'done'
    assert 'already on' in row['result']
    assert len(backend.client.calls) == 1, 'only the first task may reach the worker'


def test_late_reconcile_does_not_overwrite_cancelled(tmp_path):
    class SlowClient(Client):
        def __init__(self):
            super().__init__()
            self.started = threading.Event()
            self.release = threading.Event()

        def request_result(self, sid, mid):
            self.started.set()
            self.release.wait(5)
            return {'state': 'done', 'text': 'Late answer.', 'message_id': 'm2'}

    client = SlowClient()
    backend = WebBackend(client, tmp_path / 'state.sqlite')
    gen = backend.select('browser', 'A')
    backend.submit('browser', 'A', gen, 'turn', 'add a jump sound to the game.')
    worker = threading.Thread(target=backend.reconcile)
    worker.start()
    assert client.started.wait(5)
    backend.interrupt('A')
    client.release.set()
    worker.join(5)
    assert not worker.is_alive()
    row = backend.history('A')[0]
    assert row['state'] == 'cancelled'
    assert 'Cancelled' in row['result']


def test_investigation_request_goes_to_the_worker_with_read_only_intent(tmp_path, monkeypatch):
    _deferred(monkeypatch)

    class LocalClient(Client):
        def get_session(self, sid):
            return SimpleNamespace(id=sid, title='Voice', provider='bifrost-local')

        def recent_text_messages(self, sid, limit):
            return []

    client = LocalClient()
    backend = WebBackend(client, tmp_path / 'state.sqlite',
                         conversation=SimpleNamespace(respond=lambda *a, **k: {
                             'route': 'chat', 'speech': 'Old summary.', 'request': ''}))
    generation = backend.select('desktop', 'A')
    question = ("Okay, that's good insights, but I want to investigate the first calls, "
                'like the first twenty requests. Where did they come from?')
    backend.submit('desktop', 'A', generation, 'turn', question, 'chat')
    backend._converse('desktop', 'A', generation, 'turn', question)
    assert len(client.calls) == 1
    _, instruction, _ = client.calls[0]
    assert question in instruction
    assert 'fresh evidence' in instruction and 'read-only' in instruction
    assert backend.history('A')[0]['state'] == 'accepted'


def test_investigation_negation_stays_conversational(tmp_path, monkeypatch):
    _deferred(monkeypatch)
    seen = []

    class LocalClient(Client):
        def get_session(self, sid):
            return SimpleNamespace(id=sid, title='Voice', provider='bifrost-local')

        def recent_text_messages(self, sid, limit):
            return []

    def respond(*args, **kwargs):
        seen.append(args[0])
        return {'route': 'chat', 'speech': 'Understood.', 'request': ''}

    client = LocalClient()
    backend = WebBackend(client, tmp_path / 'state.sqlite',
                         conversation=SimpleNamespace(respond=respond))
    generation = backend.select('desktop', 'A')
    text = "I don't want to investigate that again, just summarize it."
    backend.submit('desktop', 'A', generation, 'turn', text, 'chat')
    backend._converse('desktop', 'A', generation, 'turn', text)
    assert seen == [text]
    assert client.calls == []


def test_consult_instruction_never_reads_later_turns(tmp_path):
    client = Client()
    backend = WebBackend(client, tmp_path / 'state.sqlite')
    gen = backend.select('browser', 'A')
    backend.submit('browser', 'A', gen, 'first', 'Build Pong with arrow keys.')
    backend.update('first', 'done', 'Built Pong.')
    backend.submit('browser', 'A', gen, 'ask', 'Ask the worker about the controls.', 'chat')
    backend.submit('browser', 'A', gen, 'future', 'FUTURE SECRET', 'chat')
    payload = backend._worker_instruction('A', 'ask', 'Ask the worker about the controls.')
    assert 'fresh evidence' in payload or 'session record' in payload
    assert 'FUTURE SECRET' not in payload


def test_assistant_name_is_not_used_as_a_session_title(tmp_path, monkeypatch):
    _deferred(monkeypatch)

    class NewClient(Client):
        title = 'New session'

        def get_session(self, sid):
            return SimpleNamespace(id=sid, title=self.title, busy=False, provider='bifrost-local')

        def recent_text_messages(self, sid, limit):
            return []

        def rename_session(self, sid, title):
            self.title = title

    def respond(text, title, history, context, *, voice='bm_fable'):
        return {'route': 'chat', 'speech': 'ok', 'request': '', 'title': "Luna's Chat"}

    client = NewClient()
    backend = WebBackend(client, tmp_path / 'state.sqlite',
                         conversation=SimpleNamespace(respond=respond))
    gen = backend.select('desktop', 'A')
    text = 'How should the ghost orb behave in the game?'
    backend.submit('desktop', 'A', gen, 'q', text, 'chat')
    backend._converse('desktop', 'A', gen, 'q', text)
    assert client.title == text.rstrip('?')


def test_greeting_does_not_title_the_session(tmp_path, monkeypatch):
    _deferred(monkeypatch)

    class NewClient(Client):
        title = 'New session'

        def get_session(self, sid):
            return SimpleNamespace(id=sid, title=self.title, busy=False, provider='bifrost-local')

        def recent_text_messages(self, sid, limit):
            return []

        def rename_session(self, sid, title):
            self.title = title

    client = NewClient()
    backend = WebBackend(client, tmp_path / 'state.sqlite',
                         conversation=SimpleNamespace(respond=lambda *a, **k: {
                             'route': 'chat', 'speech': 'I can help.', 'request': '',
                             'title': "Luna's Chat"}))
    gen = backend.select('desktop', 'A')
    backend.submit('desktop', 'A', gen, 'q', 'Hello, what can you do for me?', 'chat')
    backend._converse('desktop', 'A', gen, 'q', 'Hello, what can you do for me?')
    assert client.title == 'New session'


@pytest.mark.parametrize('text', [
    'Search the file system for the timer implementation.',
    'Find the config file.',
    'Look through the logs.',
    'Where is the timer code?',
    'Grep for TODO.',
    'Run the tests.',
    'Read the readme.',
    'List the files in the project.',
    'What files changed?',
    'Search my machine for the model.',
])
def test_filesystem_request_detects_tool_work(text):
    assert filesystem_request(text)


@pytest.mark.parametrize('text', [
    'Search the web for a good name.',
    'Read me the latest answer.',
    'Find a good name for the game.',
    "I don't want you to search the files.",
    'We talked about the file system.',
    "I don't have access to the file system.",
    'Check the time.',
    'What is the best file format?',
    'Open the session.',
    'Search for a restaurant.',
    'Run a marathon.',
])
def test_filesystem_request_ignores_chat(text):
    assert not filesystem_request(text)


def test_filesystem_request_goes_to_the_worker_with_tool_intent(tmp_path, monkeypatch):
    _deferred(monkeypatch)

    class LocalClient(Client):
        def get_session(self, sid):
            return SimpleNamespace(id=sid, title='Voice', provider='bifrost-local')

        def recent_text_messages(self, sid, limit):
            return []

    client = LocalClient()
    backend = WebBackend(client, tmp_path / 'state.sqlite',
                         conversation=SimpleNamespace(respond=lambda *a, **k: {
                             'route': 'chat', 'speech': "I don't have access.",
                             'request': ''}))
    generation = backend.select('desktop', 'A')
    question = 'Search the file system for where the timer is implemented.'
    backend.submit('desktop', 'A', generation, 'turn', question, 'chat')
    backend._converse('desktop', 'A', generation, 'turn', question)
    assert len(client.calls) == 1
    _, instruction, _ = client.calls[0]
    assert question in instruction
    assert 'filesystem or terminal access' in instruction
    assert 'Never reply that you lack access' in instruction
    assert backend.history('A')[0]['state'] == 'accepted'


def test_chat_about_files_without_a_tool_request_stays_chat(tmp_path, monkeypatch):
    _deferred(monkeypatch)
    seen = []

    class LocalClient(Client):
        def get_session(self, sid):
            return SimpleNamespace(id=sid, title='Voice', provider='bifrost-local')

        def recent_text_messages(self, sid, limit):
            return []

    def respond(*args, **kwargs):
        seen.append(args[0])
        return {'route': 'chat', 'speech': 'Good question.', 'request': ''}

    client = LocalClient()
    backend = WebBackend(client, tmp_path / 'state.sqlite',
                         conversation=SimpleNamespace(respond=respond))
    generation = backend.select('desktop', 'A')
    text = 'What is the best file format for a game save?'
    backend.submit('desktop', 'A', generation, 'turn', text, 'chat')
    backend._converse('desktop', 'A', generation, 'turn', text)
    assert seen == [text]
    assert client.calls == []
