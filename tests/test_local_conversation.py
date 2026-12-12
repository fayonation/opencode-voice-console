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
        {'text': 'Recent greeting', 'state': 'done', 'voice': 'ff_siwis', 'result': "I'm Luna."},
    ], [], voice='ff_siwis')
    assert messages[0]['content'].startswith('You are Luna,')
    assert not any(m['role'] == 'assistant' and 'Loki' in m['content'] for m in messages)
    assert any(m['role'] == 'assistant' and 'Luna' in m['content'] for m in messages)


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


def test_truncated_reply_is_retried_with_room_instead_of_lost(monkeypatch):
    from types import SimpleNamespace

    import opencode_voice_console.local_conversation as conversation

    monkeypatch.setattr(conversation, 'CHAT_URL', 'http://127.0.0.1:8084')
    monkeypatch.setenv('LOKI_LOCAL_API_KEY', 'test-only')
    monkeypatch.setenv('LOKI_LOCAL_MODEL', 'local-llama/test-model')
    budgets = []

    def post(*args, **kwargs):
        budgets.append(kwargs['json']['max_tokens'])
        if len(budgets) == 1:
            content = '{"route":"chat","speech":"The first twenty calls came from'
            finish = 'length'
        else:
            content = '{"route":"chat","speech":"The first twenty calls came from OpenCode.","request":""}'
            finish = 'stop'
        return SimpleNamespace(ok=True, json=lambda: {'choices': [
            {'message': {'content': content}, 'finish_reason': finish}]})

    monkeypatch.setattr('opencode_voice_console.local_conversation.requests.post', post)
    result = LocalConversation().respond('Where did the first calls come from?', 'Test', [], [])
    assert result['speech'] == 'The first twenty calls came from OpenCode.'
    assert budgets == [160, 480]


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


def test_shared_qwen_voice_sends_a_short_no_thinking_request(monkeypatch):
    from types import SimpleNamespace

    import opencode_voice_console.local_conversation as conversation

    monkeypatch.setattr(conversation, "CHAT_URL", "http://127.0.0.1:18081")
    monkeypatch.setenv("LOKI_SHARED_QWEN", "1")
    monkeypatch.setenv("LOKI_LOCAL_MODEL", "local-llama/test-qwen")
    monkeypatch.setenv("LOKI_LOCAL_API_KEY", "test-only")
    monkeypatch.setenv("LOKI_CHAT_TIMEOUT", "12")

    def post(url, *, headers, json, timeout):
        assert url == "http://127.0.0.1:18081/v1/chat/completions"
        assert headers["x-local-priority"] == "lead"
        assert headers["x-local-deadline-s"] == "12.0"
        assert json["model"] == "local-llama/test-qwen"
        assert json["reasoning_effort"] == "none"
        assert json["chat_template_kwargs"]["enable_thinking"] is False
        assert json["max_tokens"] == 160
        assert "response_format" not in json
        return SimpleNamespace(ok=True, json=lambda: {"choices": [{"message": {
            "content": '{"route":"chat","speech":"Yes.","request":""}'
        }}]})

    monkeypatch.setattr(conversation.requests, "post", post)
    assert conversation.LocalConversation().respond("Can you hear this?", "Test", [], [])["speech"] == "Yes."


def test_private_chat_never_receives_the_gateway_key(monkeypatch):
    from types import SimpleNamespace

    import opencode_voice_console.local_conversation as conversation

    monkeypatch.setattr(conversation, 'CHAT_URL', 'http://127.0.0.1:8084')
    monkeypatch.setenv('LOKI_LOCAL_API_KEY', 'gateway-secret')
    seen = {}

    def post(url, *, headers, json, timeout):
        seen.update(headers)
        return SimpleNamespace(ok=True, json=lambda: {'choices': [{
            'message': {'content': '{"route":"chat","speech":"Yes.","request":""}'},
            'finish_reason': 'stop'}]})

    monkeypatch.setattr(conversation.requests, 'post', post)
    conversation.LocalConversation().respond('Hi', 'Test', [], [])
    assert 'Authorization' not in seen
    assert seen['x-local-client'] == 'loki'


def test_shared_qwen_does_not_retry_a_truncated_reply(monkeypatch):
    import pytest
    from types import SimpleNamespace

    import opencode_voice_console.local_conversation as conversation

    monkeypatch.setattr(conversation, 'CHAT_URL', 'http://127.0.0.1:18081')
    monkeypatch.setenv('LOKI_SHARED_QWEN', '1')
    monkeypatch.setenv('LOKI_LOCAL_MODEL', 'local-llama/test-qwen')
    monkeypatch.setenv('LOKI_LOCAL_API_KEY', 'test-only')
    budgets = []

    def post(*args, **kwargs):
        budgets.append(kwargs['json']['max_tokens'])
        return SimpleNamespace(ok=True, json=lambda: {'choices': [{
            'message': {'content': '{"route":"chat","speech":"cut'}, 'finish_reason': 'length'}]})

    monkeypatch.setattr(conversation.requests, 'post', post)
    with pytest.raises(conversation.InvalidConversationResponse):
        conversation.LocalConversation().respond('Where did the calls come from?', 'Test', [], [])
    assert budgets == [160]
