"""Loopback-only web host. Starting it does not start audio or models."""
from __future__ import annotations

import argparse
import base64
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs

from .opencode import OpenCodeClient, load_password
from .voices import ACK_TEXT
from .web_backend import WebBackend

STATIC = Path(__file__).with_name('web_static')


_ACKS: dict = {}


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
    import queue
    from .hex_mic import HexMicWatcher
    probe = HexMicWatcher(queue.Queue(), threading.Event())
    hex_state = {'busy': True, 'epoch': 0}
    def watch_hex():
        while True:
            # Treat a failed status probe as unavailable, not permission to listen.
            import subprocess
            from .hex_mic import capture_is_active
            try:
                result = subprocess.run([probe.hex_path, 'status', '--json'], capture_output=True, text=True, timeout=1)
                if result.returncode:
                    raise RuntimeError('Hex status unavailable')
                busy = capture_is_active(json.loads(result.stdout))
            except Exception:
                busy = True
            if busy:
                hex_state['epoch'] += 1
            hex_state['busy'] = busy
            time.sleep(.15)
    threading.Thread(target=watch_hex, daemon=True).start()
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
                if url.path == '/api/voices':
                    return self.send({'voices': audio.voices() if audio else []})
                if url.path == '/api/hex':
                    return self.send(dict(hex_state))
                if url.path == '/api/thinker':
                    from .local_conversation import LocalConversation
                    try:
                        return self.send({'ok': True, 'model': LocalConversation.model_id(force=True)})
                    except Exception as exc:
                        return self.send({'ok': False, 'error': str(exc)[:300]}, 503)
                if url.path == '/api/health':
                    return self.send({'audio': audio is not None, 'microphone': 'browser opt-in only'})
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
                        'audio service': reachable('http://127.0.0.1:8791/api/health'),
                        'voice model': thinker,
                    }
                    return self.send(snapshot(STATE, rows[::-1], engines))
                if url.path == '/api/sessions':
                    return self.send([{'id': s.id, 'title': s.title, 'busy': s.busy, 'model': s.model_label} for s in backend.client.list_sessions()])
                if url.path == '/api/state':
                    session = parse_qs(url.query)['session'][0]
                    info = backend.client.get_session(session)
                    return self.send({'history': backend.history(session), 'pending': backend.pending(session), 'busy': info.busy, 'title': info.title, 'model': info.model_label, 'messages': [{'role': m.role, 'text': m.text} for m in backend.client.recent_text_messages(session, limit=8)]})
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
            try:
                size = int(self.headers.get('Content-Length', '0'))
                maximum = 6_000_000 if self.path == '/api/transcribe' else 65536
                if not 0 < size <= maximum:
                    raise ValueError('Invalid request size')
                data = json.loads(self.rfile.read(size))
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
                    from .local_conversation import LocalConversation
                    info = backend.client._json('POST', '/api/session', json={'title': 'Loki conversation', 'model': {'providerID': 'bifrost-local', 'id': LocalConversation.model_id().split('/', 1)[-1]}})['data']
                    return self.send({'id': info['id']})
                if self.path == '/api/vad':
                    if audio is None or hex_state['busy']:
                        return self.send({'speech': False})
                    return self.send({'speech': audio.has_speech(base64.b64decode(data['pcm'], validate=True))})
                if self.path == '/api/transcribe':
                    if hex_state['busy']:
                        raise ValueError('Hex has the microphone; utterance discarded.')
                    capture_epoch = hex_state['epoch']
                    if audio is None:
                        raise ValueError('CPU audio adapter is not loaded.')
                    result = audio.transcribe(base64.b64decode(data['pcm'], validate=True), bool(data.get('final')))
                    if hex_state['busy'] or hex_state['epoch'] != capture_epoch:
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
    def monitor():
        while True:
            backend.reconcile()
            time.sleep(1)
    threading.Thread(target=monitor, daemon=True).start()
    if audio is not None:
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
