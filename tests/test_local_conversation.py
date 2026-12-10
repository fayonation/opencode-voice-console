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
    monkeypatch.setenv('LOKI_LOCAL_API_KEY', 'test-only')
    monkeypatch.setenv('LOKI_LOCAL_MODEL', 'local-llama/test-model')
    class Response:
        ok = True
        def json(self):
            return {'choices': [{'message': {'content': self.content}}]}
    response = Response()
    monkeypatch.setattr('opencode_voice_console.local_conversation.requests.post', lambda *a, **k: response)
    for content in ['[]', '{"route":"action"}',
                    '{"route":"action","speech":3,"request":"go"}',
                    '{"route":"other","speech":"","request":"go"}',
                    '{"route":"action","speech":"","request":"go","extra":true}']:
        response.content = content
        with pytest.raises(ValueError):
            LocalConversation().respond('Hi', 'Test', [], [])
