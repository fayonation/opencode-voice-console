from copy import deepcopy

import pytest

from opencode_voice_console.worker_slot import choose, discover


CAPACITY = {
    'ok': True, 'stale': False, 'gateway_reachable': True,
    'gate': {'paused': False, 'slots_available': 1, 'queued': 0},
    'residents': [{'id': 'bolt', 'served': 'nemotron-bolt', 'port': 18080,
                   'state': 'active', 'health': True}],
}
REGISTRY = {'bolt': {'enabled': True, 'validation': {'status': 'pass'}}}
MODEL = {
    'providerID': 'bifrost-local', 'modelID': 'local-llama/nemotron-bolt', 'id': 'bolt-e4b',
    'settings': {'baseURL': 'http://127.0.0.1:18081/v1', 'apiKey': 'private'},
    'capabilities': {'tools': True, 'input': ['text'], 'output': ['text']},
}


def test_selects_live_alias_not_stale_picker_and_preserves_resident_preference():
    capacity = deepcopy(CAPACITY)
    capacity['residents'].append(dict(capacity['residents'][0], id='extra', served='extra', port=18300))
    models = [MODEL, dict(MODEL, id='other', modelID='local-llama-18300/extra')]
    registry = dict(REGISTRY, extra={'enabled': True, 'qualified': True})
    slot = choose(capacity, models, registry, 'stale')
    assert slot.public() == {'state': 'ready', 'model': 'bolt-e4b', 'reason': ''}
    assert slot.gateway_id == MODEL['modelID']
    assert choose(capacity, models, registry, 'other').model == 'other'


@pytest.mark.parametrize('change', [
    {'providerID': 'remote'}, {'disabled': True}, {'modelID': 'local-llama/gone'},
    {'modelID': 'local-llama-9999/nemotron-bolt'}, {'modelID': 'cloud/nemotron-bolt'},
    {'settings': {'baseURL': 'https://other.invalid/v1'}},
    {'capabilities': dict(MODEL['capabilities'], tools=False)},
    {'capabilities': dict(MODEL['capabilities'], output=['image'])},
])
def test_rejects_incompatible_or_untrusted_routes(change):
    assert choose(CAPACITY, [dict(MODEL, **change)], REGISTRY).state == 'unavailable'


def test_no_fallback_to_unqualified_model_or_failed_tool_validation():
    for validation in ({}, {'status': 'fail'}, {'status': 'pass', 'tool_calls': 'failed'}):
        registry = {'bolt': {'enabled': True, 'validation': validation}}
        assert choose(CAPACITY, [MODEL], registry).state == 'unavailable'


def test_capacity_transitions_recover_without_cached_selection():
    for change in ({'stale': True}, {'gateway_reachable': False}, {'residents': []}):
        assert choose(dict(CAPACITY, **change), [MODEL], REGISTRY).state == 'unavailable'
    for change, state in [({'paused': True}, 'blocked'), ({'blockers': ['render']}, 'blocked'),
                          ({'queued': 1}, 'busy'), ({'slots_available': 0}, 'busy'), ({}, 'ready')]:
        capacity = dict(CAPACITY, gate=dict(CAPACITY['gate'], **change))
        assert choose(capacity, [MODEL], REGISTRY).state == state


def test_missing_admission_fails_closed(monkeypatch):
    def missing(*args, **kwargs):
        raise FileNotFoundError
    monkeypatch.setattr('opencode_voice_console.worker_slot.subprocess.check_output', missing)
    assert discover(None).state == 'unavailable'
