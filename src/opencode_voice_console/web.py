"""Loopback-only web host. Starting it does not start audio or models."""
from __future__ import annotations

import argparse
import base64
import json
import os
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs

from .mic_handoff import MicrophoneWatcher
from .opencode import OpenCodeClient, load_password
from .voices import ACK_TEXT
from .web_backend import WebBackend

STATIC = Path(__file__).with_name('web_static')

# Idle proof for controlled memory relief (engine-switcher loki_relief.py).
# Browser capture is client-side, so presence and capture state arrive as
# same-origin heartbeats; audio work is counted while it runs. `/api/idle/claim`
# takes the same lock as job entry, so a relief stop cannot race new work.
IDLE_API_VERSION = 1
IDLE_SETTLE_S = 60.0
CLIENT_TTL_S = 12.0
CLAIM_TTL_S = 120.0
PENDING_STATES = ('submitting', 'accepted', 'queued', 'running', 'awaiting_user',
                  'uncertain', 'generating', 'conversing', 'answered')


class VoiceActivity:
    def __init__(self, backend, audio, mic, clock=time.monotonic):
        self.backend = backend
        self.audio = audio
        self.mic = mic
        self.clock = clock
        self.lock = threading.Lock()
        self.clients = {}
        self.in_flight = 0
        self.rendering = 0
        self.last_activity = clock()
        self.claim = None

    def touch(self):
        with self.lock:
            self.last_activity = self.clock()

    def heartbeat(self, client_id, capturing):
        with self.lock:
            # Presence is itself a reason to refuse relief; it is not work.
            self.clients[client_id] = {'seen': self.clock(),
                                       'capturing': bool(capturing)}

    def leave(self, client_id):
        with self.lock:
            self.clients.pop(client_id, None)

    def enter(self, rendering=False):
        with self.lock:
            if self.claim is not None:
                return False
            self.in_flight += 1
            if rendering:
                self.rendering += 1
            self.last_activity = self.clock()
            return True

    def exit(self, rendering=False):
        with self.lock:
            self.in_flight = max(0, self.in_flight - 1)
            if rendering:
                self.rendering = max(0, self.rendering - 1)
            self.last_activity = self.clock()

    def _expire(self, now):
        for client_id, row in list(self.clients.items()):
            if now - row['seen'] > CLIENT_TTL_S:
                del self.clients[client_id]
        if self.claim is not None and now - self.claim['since'] > CLAIM_TTL_S:
            self.claim = None

    def _pending(self):
        try:
            with self.backend.lock:
                placeholders = ','.join('?' * len(PENDING_STATES))
                row = self.backend.db.execute(
                    f'SELECT COUNT(*) FROM turns WHERE state IN ({placeholders})',
                    PENDING_STATES).fetchone()
            return int(row[0]) if row is not None else None
        except Exception:
            return None

    def _mic_busy(self):
        try:
            return bool(self.mic.state[0])
        except Exception:
            return True  # unreadable microphone state must refuse relief

    def snapshot(self):
        now = self.clock()
        with self.lock:
            self._expire(now)
            clients = len(self.clients)
            capturing = any(row['capturing'] for row in self.clients.values())
            in_flight = self.in_flight
            rendering = self.rendering > 0
            frozen = self.claim is not None
            frozen_s = round(now - self.claim['since'], 1) if frozen else None
            idle_s = max(0.0, now - self.last_activity)
        payload = {'version': IDLE_API_VERSION,
                   'audio': self.audio is not None,
                   'clients': clients, 'capturing': capturing,
                   'in_flight': in_flight, 'pending_turns': self._pending(),
                   'rendering': rendering, 'mic_held': self._mic_busy(),
                   'frozen': frozen, 'idle_seconds': round(idle_s, 1)}
        if frozen_s is not None:
            payload['frozen_s'] = frozen_s
        return payload

    def claim_now(self):
        """Atomically prove idle and freeze audio work; (claim, reason)."""
        now = self.clock()
        with self.lock:
            self._expire(now)
            if self.claim is not None:
                return None, 'voice backend is already held for a pause'
            if self.audio is None:
                return None, 'CPU audio backend is not loaded'
            if self.in_flight or self.rendering:
                return None, 'audio work is in flight'
            active = [row for row in self.clients.values()
                      if now - row['seen'] <= CLIENT_TTL_S]
            if active:
                return None, 'a browser client is open'
            if any(row['capturing'] for row in active):
                return None, 'voice capture is active'
            if now - self.last_activity < IDLE_SETTLE_S:
                return None, 'voice backend activity is too recent'
            pending = self._pending()
            if pending is None:
                return None, 'pending turn state is unreadable'
            if pending:
                return None, f'{pending} pending turn(s)'
            if self._mic_busy():
                return None, 'the microphone is held by another voice client'
            self.claim = {'id': secrets.token_hex(8), 'since': now}
            self.last_activity = now
            return dict(self.claim), ''

    def release(self, claim_id):
        with self.lock:
            if self.claim is None or self.claim['id'] != claim_id:
                return False
            self.claim = None
            self.last_activity = self.clock()
            return True


_ACKS: dict = {}


def voice_readiness(audio) -> dict:
    """Check dependencies of browser capture without opening a stream."""
    import urllib.request
    from .local_conversation import LocalConversation

    profile = os.environ.get('LOKI_PROFILE', '')
    missing = []
    targets = {}
    if audio is None:
        missing.append('audio adapter')
    elif profile == 'b':
        targets = {'recognition': 'http://127.0.0.1:8083/health',
                   'speech': 'http://127.0.0.1:8082/health',
                   'speech detector': 'http://127.0.0.1:8791/api/health'}
    elif profile in ('c', 'd'):
        targets['recognition and speech'] = os.environ['LOKI_KOKORO_URL'].rstrip('/') + '/api/health'
    for name, url in targets.items():
        try:
            with urllib.request.urlopen(url, timeout=1) as response:
                if url.endswith('/api/health') and not json.load(response).get('audio'):
                    missing.append(name)
        except (OSError, ValueError):
            missing.append(name)
    if profile:
        try:
            LocalConversation.model_id(force=True)
        except Exception:
            missing.append('conversation model')
    return {'ready': not missing, 'missing': missing, 'shared': profile == 'd'}


def ack_wav(audio, voice: str, speed: float, kind: str = 'action') -> bytes:
    """Pre-synthesized acknowledgement so dispatch is audible immediately."""
    text = ACK_TEXT[kind]
    key = (voice, round(speed, 2), kind)
    cached = _ACKS.get(key)
    if cached is None:
        try:
            cached = audio.speech(text, speed, voice)
        except Exception:
            cached = b""
        if cached:
            _ACKS[key] = cached
    return cached


def make_handler(backend, audio=None):
    # Browser capture lives outside this process; only the explicit Hex signal
    # applies here. Otherwise the browser's own stream would count as a conflict.
    mic = MicrophoneWatcher(None, threading.Event())
    if audio is not None:
        mic.start()
    activity = VoiceActivity(backend, audio, mic)
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass  # No utterances, session IDs or credentials in access logs.

        def send(self, value, status=200):
            data = json.dumps(value).encode()
            self.send_response(status)
            self.headers_out('application/json', len(data))
            self.wfile.write(data)

        def headers_out(self, kind, size):
            self.send_header('Content-Type', kind)
            self.send_header('Content-Length', str(size))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Content-Security-Policy', "default-src 'self'; connect-src 'self'; media-src 'self' blob: data:; style-src 'self'; script-src 'self'; frame-ancestors 'none'")
            self.end_headers()

        def safe_host(self):
            return self.headers.get('Host') in {f'127.0.0.1:{self.server.server_port}', f'localhost:{self.server.server_port}'}

        def do_GET(self):
            if not self.safe_host():
                return self.send({'error': 'Invalid host'}, 403)
            url = urlparse(self.path)
            try:
                if url.path == '/api/idle':
                    return self.send(activity.snapshot())
                if url.path != '/api/health':
                    activity.touch()
                if url.path == '/api/voices':
                    return self.send({'voices': audio.voices() if audio else []})
                if url.path == '/api/hex':
                    busy, epoch = mic.state
                    return self.send({'busy': busy, 'epoch': epoch})
                if url.path == '/api/thinker':
                    from .local_conversation import LocalConversation
                    try:
                        return self.send({'ok': True, 'model': LocalConversation.model_id(force=True)})
                    except Exception as exc:
                        return self.send({'ok': False, 'error': str(exc)[:300]}, 503)
                if url.path == '/api/health':
                    return self.send({'audio': audio is not None, 'microphone': 'browser opt-in only'})
                if url.path == '/api/readiness':
                    return self.send(voice_readiness(audio))
                if url.path == '/api/diagnostics':
                    from .diagnostics import snapshot
                    from .housekeeping import STATE
                    from .local_conversation import LocalConversation
                    import urllib.request

                    def reachable(target: str) -> bool:
                        try:
                            with urllib.request.urlopen(target, timeout=1.5) as probe:
                                return probe.status == 200
                        except Exception:
                            return False

                    rows = []
                    for session_row in backend.db.execute(
                            'SELECT * FROM turns ORDER BY rowid DESC LIMIT 60'):
                        rows.append(dict(session_row))
                    try:
                        thinker = bool(LocalConversation.model_id())
                    except Exception:
                        thinker = False
                    engines = {
                        'audio service': reachable(
                            (os.environ.get('LOKI_KOKORO_URL')
                             or 'http://127.0.0.1:8791').rstrip('/') + '/api/health'
                            if os.environ.get('LOKI_LFM3_TTS') != '1'
                            else 'http://127.0.0.1:8082/health'),
                        'voice model': thinker,
                    }
                    return self.send(snapshot(STATE, rows[::-1], engines))
                if url.path == '/api/sessions':
                    return self.send([{'id': s.id, 'title': s.title, 'busy': s.busy, 'model': s.model_label} for s in backend.client.list_sessions()])
                if url.path == '/api/state':
                    query = parse_qs(url.query)
                    session = query['session'][0]
                    info = backend.client.get_session(session)
                    # Capture and playback poll history rapidly. Only the UI
                    # needs discovery; dispatch always performs its own check.
                    worker = {} if query.get('worker') == ['0'] else backend.client.worker_slot(info).public()
                    return self.send({'history': backend.history(session), 'pending': backend.pending(session),
                                      'worker': worker,
                                      'busy': info.busy, 'title': info.title, 'model': info.model_label,
                                      'messages': [{'role': m.role, 'text': m.text}
                                                   for m in backend.client.recent_text_messages(session, limit=8)]})
                names = {'/': ('index.html', 'text/html'), '/app.js': ('app.js', 'text/javascript'), '/capture.js': ('capture.js', 'text/javascript'), '/style.css': ('style.css', 'text/css')}
                name, kind = names[url.path]
                data = (STATIC / name).read_bytes()
                self.send_response(200)
                self.headers_out(kind, len(data))
                self.wfile.write(data)
            except Exception as exc:
                self.send({'error': str(exc)}, 400)

        def do_POST(self):
            origin = self.headers.get('Origin')
            expected = f'http://{self.headers.get("Host")}'
            if not self.safe_host() or origin != expected or self.headers.get('Content-Type') != 'application/json':
                return self.send({'error': 'Same-origin JSON required'}, 403)
            lease = None
            try:
                size = int(self.headers.get('Content-Length', '0'))
                maximum = 6_000_000 if self.path == '/api/transcribe' else 65536
                if not 0 < size <= maximum:
                    raise ValueError('Invalid request size')
                data = json.loads(self.rfile.read(size))
                if self.path == '/api/client/heartbeat':
                    client_id = data.get('id')
                    if not isinstance(client_id, str) or not 0 < len(client_id) <= 80:
                        raise ValueError('Invalid client id')
                    activity.heartbeat(client_id, data.get('capturing') is True)
                    return self.send({'ok': True})
                if self.path == '/api/client/leave':
                    client_id = data.get('id')
                    if not isinstance(client_id, str) or not 0 < len(client_id) <= 80:
                        raise ValueError('Invalid client id')
                    activity.leave(client_id)
                    return self.send({'ok': True})
                if self.path == '/api/idle/claim':
                    claim, reason = activity.claim_now()
                    if claim is None:
                        return self.send({'ok': False, 'reason': reason}, 409)
                    return self.send({'ok': True, 'claim': claim['id'],
                                      'since': claim['since'],
                                      'expires_s': CLAIM_TTL_S})
                if self.path == '/api/idle/release':
                    claim_id = data.get('claim')
                    if not isinstance(claim_id, str) or not claim_id:
                        raise ValueError('Invalid claim id')
                    if not activity.release(claim_id):
                        return self.send({'ok': False,
                                          'reason': 'claim is not held'}, 409)
                    return self.send({'ok': True})
                lease = self.path in {'/api/speech', '/api/ack'}
                if not activity.enter(lease):
                    lease = None
                    return self.send({'error': 'Voice backend is pausing.'}, 409)
                if self.path == '/api/audio/cancel':
                    if audio is not None:
                        audio.cancel()
                    return self.send({'cancelled': True})
                if self.path == '/api/gist':
                    row = next((r for r in backend.history(data['session']) if r['id'] == data['turn_id']), None)
                    if row is None or row['state'] != 'done':
                        raise ValueError('No completed result for that exact turn.')
                    if backend.conversation is None:
                        raise ValueError('Conversation adapter disabled.')
                    return self.send({'text': backend.conversation.gist(row['result'], backend.client.get_session(data['session']).title)})
                if self.path == '/api/new-session':
                    session = backend.client.create_local_session()
                    return self.send({'id': session.id})
                if self.path == '/api/vad':
                    if audio is None or mic.state[0]:
                        return self.send({'speech': False})
                    return self.send({'speech': audio.has_speech(base64.b64decode(data['pcm'], validate=True))})
                if self.path == '/api/transcribe':
                    busy, capture_epoch = mic.state
                    if busy:
                        raise ValueError('Hex has the microphone; utterance discarded.')
                    if audio is None:
                        raise ValueError('CPU audio adapter is not loaded.')
                    result = audio.transcribe(base64.b64decode(data['pcm'], validate=True), bool(data.get('final')))
                    if mic.state != (False, capture_epoch):
                        raise ValueError('Hex used the microphone during recognition; utterance discarded.')
                    return self.send(result)
                if self.path == '/api/ack':
                    if audio is None:
                        raise ValueError('CPU audio adapter is not loaded.')
                    return self.send({'wav': base64.b64encode(
                        ack_wav(audio, str(data.get('voice', 'bm_fable')),
                                float(data.get('speed', 1)), str(data.get('kind', 'action')))).decode()})
                if self.path == '/api/speech':
                    if audio is None:
                        raise ValueError('CPU audio adapter is not loaded.')
                    text = str(data['text'])[:1200]
                    return self.send({'wav': base64.b64encode(audio.speech(text, float(data.get('speed', 1)), str(data.get('voice', 'bm_george')))).decode()})
                if self.path == '/api/interrupt':
                    backend.interrupt(str(data['session']))
                    return self.send({'interrupted': True})
                if self.path == '/api/select':
                    return self.send({'generation': backend.select(data['browser'], data['session'])})
                if self.path == '/api/endpoint':
                    text = str(data['text'])[:1200]
                    session = str(data['session'])
                    info = backend.client.get_session(session)
                    history = [{'text': r['text']} for r in backend.history(session)[-4:]]
                    return self.send(backend.conversation.endpoint(text, info.title, history))
                if self.path == '/api/turn':
                    return self.send(backend.submit(**data))
                self.send({'error': 'Unknown endpoint'}, 404)
            except Exception as exc:
                self.send({'error': str(exc)}, 409)
            finally:
                if lease is not None:
                    activity.exit(lease)
    return Handler


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=8791)
    parser.add_argument('--state', type=Path, default=Path.home() / '.local/state/opencode-voice-console/web.sqlite3')
    parser.add_argument('--audio', action='store_true', help='Explicitly load cached CPU ASR, Smart Turn and Kokoro; never opens a microphone')
    args = parser.parse_args()
    client = OpenCodeClient(os.environ.get('OPENCODE_URL', 'http://127.0.0.1:49374'), load_password())
    from .local_conversation import LocalConversation
    backend = WebBackend(client, args.state, conversation=LocalConversation())
    audio = None
    if args.audio:
        from .web_audio import LocalAudio
        audio = LocalAudio()
    elif os.environ.get('LOKI_PROFILE') in ('c', 'd'):
        from .backend_link import KokoroAudio
        audio = KokoroAudio(os.environ['LOKI_KOKORO_URL'])
    elif os.environ.get('LOKI_PROFILE') == 'b':
        from .backend_link import BrowserLfm3Audio
        audio = BrowserLfm3Audio()
    def monitor():
        while True:
            backend.reconcile()
            time.sleep(1)
    threading.Thread(target=monitor, daemon=True).start()
    if args.audio:
        def warm() -> None:
            for voice in ('bm_fable', 'ff_siwis'):
                for speed in (1.0, 0.9, 1.15):
                    ack_wav(audio, voice, speed, 'receipt')
                    ack_wav(audio, voice, speed)
        threading.Thread(target=warm, daemon=True).start()
    server = ThreadingHTTPServer(('127.0.0.1', args.port), make_handler(backend, audio))
    print(f'Loki web: http://localhost:{args.port} (CPU audio {"loaded" if audio else "off"}; microphone opt-in)', flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        client.close()


if __name__ == '__main__':
    main()
