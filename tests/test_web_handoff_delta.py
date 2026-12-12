from test_web_handoff import Client
from opencode_voice_console.web_backend import WebBackend


def test_only_unsent_discussion_after_confirmed_handoff_survives_reload(tmp_path):
    path = tmp_path / 'state.sqlite'
    client = Client()
    backend = WebBackend(client, path)
    gen = backend.select('browser', 'A')
    backend.submit('browser', 'A', gen, 'first', 'Build Pong with arrow keys.')
    backend.update('first', 'done', 'Built Pong.')
    # Seed local-only discussion without launching a model thread.
    with backend.db:
        backend.db.execute(
            "INSERT INTO turns (id,session,text,route,state,message,result,result_id,input_route) VALUES (?,?,?,?,?,?,?,?,?)",
            ('discussion', 'A', 'Could we use mouse controls instead?', 'chat', 'done', '', 'Yes, mouse movement can control the paddle.', '', 'chat'))
    reopened = WebBackend(client, path)
    gen = reopened.select('browser', 'A')
    reopened.submit('browser', 'A', gen, 'second', 'Yes, do that.')
    payload = client.calls[-1][1]
    assert 'mouse controls' in payload
    assert 'Build Pong with arrow keys.' not in payload
    reopened.update('second', 'done', 'Mouse controls added.')
    reopened.submit('browser', 'A', gen, 'third', 'Make it red.')
    assert client.calls[-1][1] == 'Make it red.'


def test_uncertain_handoff_does_not_consume_context(tmp_path):
    client = Client()
    backend = WebBackend(client, tmp_path / 'state.sqlite')
    gen = backend.select('browser', 'A')
    backend.submit('browser', 'A', gen, 'first', 'Build Pong.')
    backend.update('first', 'uncertain', 'Receipt unavailable; not retried.')
    payload = backend._worker_instruction('A', 'next', 'What is the status?')
    assert 'Build Pong.' in payload
    assert len(client.calls) == 1
