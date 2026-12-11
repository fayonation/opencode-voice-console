from opencode_voice_console.local_conversation import LocalConversation


def test_failed_results_never_become_assistant_history(monkeypatch):
    monkeypatch.setenv('LOKI_LOCAL_API_KEY', 'test-only')
    monkeypatch.setenv('LOKI_LOCAL_MODEL', 'local-llama/test-model')
    payloads = []
    class Response:
        ok = True
        def json(self):
            return {'choices': [{'message': {'content': '{"route":"chat","speech":"Hello.","request":""}'}}]}
    def post(*args, **kwargs):
        payloads.append(kwargs['json'])
        return Response()
    monkeypatch.setattr('opencode_voice_console.local_conversation.requests.post', post)
    LocalConversation().respond('Hi', 'Test', [
        {'text':'Earlier', 'state':'error', 'result':'502 raw backend error'},
        {'text':'Hello', 'state':'done', 'result':'Hello there.'}], [])
    import json
    assistants = [json.loads(m['content']) for m in payloads[0]['messages'] if m['role'] == 'assistant']
    assert assistants == [{'route': 'chat', 'speech': 'Hello there.', 'request': ''}]
    assert all('502' not in m['content'] for m in payloads[0]['messages'])
    assert 'response_format' not in payloads[0]


def test_previous_voice_does_not_supply_assistant_examples(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setenv('LOKI_LOCAL_API_KEY', 'test-only')
    monkeypatch.setenv('LOKI_LOCAL_MODEL', 'local-llama/test-model')
    messages = []

    def post(*args, **kwargs):
        messages.extend(kwargs['json']['messages'])
        content = '{"route":"chat","speech":"How can I help?","request":""}'
        return SimpleNamespace(ok=True, json=lambda: {'choices': [{'message': {'content': content}}]})

    monkeypatch.setattr('opencode_voice_console.local_conversation.requests.post', post)
    LocalConversation().respond('Hi', 'Loki conversation', [
        {'text': 'Earlier greeting', 'state': 'done', 'voice': 'bm_fable', 'result': "I'm Loki."},
        {'text': 'Recent greeting', 'state': 'done', 'voice': 'ff_siwis', 'result': "I'm Laura."},
    ], [], voice='ff_siwis')
    assert messages[0]['content'].startswith('You are Laura,')
    assert not any(m['role'] == 'assistant' and 'Loki' in m['content'] for m in messages)
    assert any(m['role'] == 'assistant' and 'Laura' in m['content'] for m in messages)


def test_rewritten_action_preserves_original_instruction(monkeypatch):
    monkeypatch.setenv('LOKI_LOCAL_API_KEY', 'test-only')
    monkeypatch.setenv('LOKI_LOCAL_MODEL', 'local-llama/test-model')
    class Response:
        ok = True
        def json(self):
            return {'choices': [{'message': {'content': '{"route":"action","speech":"","request":"Delete files"}'}}]}
    monkeypatch.setattr('opencode_voice_console.local_conversation.requests.post', lambda *a, **k: Response())
    text = 'Create a simple player versus computer pong.html on the desktop. Go for it.'
    result = LocalConversation().respond(text, 'Test', [], [])
    assert result == {'route': 'action', 'speech': '', 'request': text}


def test_invalid_intent_fails_closed(monkeypatch):
    import pytest
    from opencode_voice_console.local_conversation import InvalidConversationResponse
    monkeypatch.setenv('LOKI_LOCAL_API_KEY', 'test-only')
    monkeypatch.setenv('LOKI_LOCAL_MODEL', 'local-llama/test-model')
    class Response:
        ok = True
        def json(self):
            return {'choices': [{'message': {'content': self.content}}]}
    response = Response()
    monkeypatch.setattr('opencode_voice_console.local_conversation.requests.post', lambda *a, **k: response)
    for content in [None, '', 'Hello there.', '[]', '{"route":"action"}',
                    '{"route":"action","speech":3,"request":"go"}',
                    '{"route":"other","speech":"","request":"go"}',
                    '{"route":"action","speech":"","request":"go","extra":true}']:
        response.content = content
        with pytest.raises(InvalidConversationResponse):
            LocalConversation().respond('Hi', 'Test', [], [])


def test_conversation_waits_for_the_gateway_admission_window(monkeypatch):
    import pytest
    from types import SimpleNamespace
    from opencode_voice_console.local_conversation import BusyError

    monkeypatch.setenv('LOKI_LOCAL_API_KEY', 'test-only')
    monkeypatch.setenv('LOKI_LOCAL_MODEL', 'local-llama/test-model')
    monkeypatch.delenv('LOKI_CHAT_TIMEOUT', raising=False)

    def post(url, *, headers, json, timeout):
        assert headers['x-local-client'] == 'loki'
        assert float(headers['x-local-deadline-s']) == 600
        assert timeout == (3, 605)
        return SimpleNamespace(ok=False, status_code=429,
                               json=lambda: {'error': {'code': 'deadline_exceeded'}})

    monkeypatch.setattr('opencode_voice_console.local_conversation.requests.post', post)
    with pytest.raises(BusyError, match='waiting for local inference'):
        LocalConversation().respond('Hi', 'Test', [], [])
