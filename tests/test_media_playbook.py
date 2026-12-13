"""Media playbook intake: explicit requests, journaled generation, no retries."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from opencode_voice_console import media_playbook
from opencode_voice_console.web_backend import WebBackend


class Client:
    def __init__(self):
        self.calls = []

    def get_session(self, sid):
        return SimpleNamespace(id=sid, provider='bifrost-local')

    def pending_prompts(self, sid):
        return []

    def prompt(self, sid, text, **kw):
        self.calls.append((sid, text))
        return {'id': kw['message_id']}

    def interrupt(self, sid):
        pass


@pytest.mark.parametrize('text,kind,prompt', [
    ('Create an image of a bunny in a garden', 'image', 'a bunny in a garden'),
    ('make a video of waves at sunset', 'video', 'waves at sunset'),
    ('Please draw a picture of a red apple', 'image', 'a red apple'),
    ('What is an image?', '', ''),
    ('generate an image', '', ''),
    ('explain diffusion models', '', ''),
])
def test_detect(text, kind, prompt):
    assert media_playbook.detect(text) == (kind, prompt)


def test_generate_reads_last_json_line(monkeypatch):
    class Done:
        stdout = 'progress\n{"ok": true, "output": "/tmp/x.png"}\n'
        stderr = ''
    monkeypatch.setattr(media_playbook.subprocess, 'run', lambda *a, **k: Done())
    assert media_playbook.generate('image', 'x')['output'] == '/tmp/x.png'


def test_generate_reports_failure(monkeypatch):
    def boom(*_a, **_k):
        raise OSError('no tool')
    monkeypatch.setattr(media_playbook.subprocess, 'run', boom)
    assert media_playbook.generate('image', 'x')['ok'] is False


def test_action_media_routes_to_playbook(tmp_path, monkeypatch):
    written = {}

    def fake_generate(kind, prompt, timeout=None):
        written.update(kind=kind, prompt=prompt)
        return {'ok': True, 'kind': kind, 'output': '/tmp/bunny.png', 'seconds': 8.1}

    monkeypatch.setattr(media_playbook, 'generate', fake_generate)
    backend = WebBackend(Client(), tmp_path / 'state.sqlite')
    generation = backend.select('browser', 'A')
    backend.submit('browser', 'A', generation, 'media-1',
                   'Create an image of a bunny in a garden')
    for _ in range(50):
        row = backend.db.execute(
            "SELECT state,result FROM turns WHERE id='media-1'").fetchone()
        if row['state'] in {'done', 'error'}:
            break
        import time
        time.sleep(0.02)
    assert row['state'] == 'done' and '/tmp/bunny.png' in row['result']
    assert written == {'kind': 'image', 'prompt': 'a bunny in a garden'}
    assert backend.client.calls == []  # the LLM worker was never asked


def test_media_busy_blocks_second_action(tmp_path, monkeypatch):
    import threading
    started = threading.Event()
    release = threading.Event()

    def slow_generate(kind, prompt, timeout=None):
        started.set()
        release.wait(5)
        return {'ok': True, 'kind': kind, 'output': '/tmp/p.png', 'seconds': 1}

    monkeypatch.setattr(media_playbook, 'generate', slow_generate)
    backend = WebBackend(Client(), tmp_path / 'state.sqlite')
    generation = backend.select('browser', 'A')
    backend.submit('browser', 'A', generation, 'media-2', 'make a video of rain')
    assert started.wait(3)
    with pytest.raises(ValueError):
        backend.submit('browser', 'A', generation, 'media-3', 'make a video of snow')
    release.set()
