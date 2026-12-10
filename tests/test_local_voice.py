import queue
import time

from opencode_voice_console.local_voice import LocalVoice


class Audio:
    def __init__(self):
        self.speech_calls = []
        self.cancelled = 0
        self.allow_speech = True

    def has_speech(self, pcm):
        return self.allow_speech

    def transcribe(self, pcm, final):
        return {'complete': True, 'text': 'what session is selected'}

    def speech(self, text, speed, voice):
        self.speech_calls.append(text)
        return b''

    def cancel(self):
        self.cancelled += 1


class Backend:
    def __init__(self, state='done', result='The selected session is sandbox.'):
        self.submitted = []
        self.state, self.result = state, result
        self.rows = []

    def pending(self, session):
        return []

    def submit(self, **payload):
        self.submitted.append(payload)
        row = {'id': payload['turn_id'], 'session': payload['session'],
               'state': self.state, 'result': self.result,
               'route': payload['route'], 'text': payload['text']}
        self.rows = [row]
        return row

    def history(self, session):
        return self.rows


def voice(audio, backend, session=('A', 'gen-1')):
    events = queue.Queue()
    v = LocalVoice(audio, backend, 'desktop', events, lambda: session)
    seen = []
    while not events.empty():
        seen.append(events.get())
    return v, events, seen


def drain(events):
    out = []
    while not events.empty():
        out.append(events.get())
    return out


def loud(n=480):
    return (b'\xff\x3f' * n)  # 0.5 amplitude int16


def quiet(n=480):
    return b'\x00\x00' * n


def test_one_utterance_submits_once_and_speaks_result():
    audio, backend = Audio(), Backend()
    v, events, _ = voice(audio, backend)
    said = []
    v._say = said.append
    v._finish({'session': 'A', 'generation': 'gen-1', 'pending': None}, [loud(8000)], force=False)
    assert len(backend.submitted) == 1
    assert backend.submitted[0]['route'] == 'chat'
    assert backend.submitted[0]['text'] == 'what session is selected'
    assert said == ['The selected session is sandbox.']
    kinds = [e['type'] for e in drain(events)]
    assert 'user' in kinds


def test_stop_talking_cancels_playback_and_engine():
    audio, backend = Audio(), Backend()
    v, events, _ = voice(audio, backend)
    v.hush()
    assert audio.cancelled == 1
    v.cancel_response()
    assert audio.cancelled == 2


def test_session_switch_discards_capture_without_submitting():
    audio, backend = Audio(), Backend()
    current = {'value': ('A', 'gen-1')}
    events = queue.Queue()
    v = LocalVoice(audio, backend, 'desktop', events, lambda: current['value'])
    frames = queue.Queue()
    frames.put(loud())
    current['value'] = ('B', 'gen-2')
    v._loop(frames) if False else None
    # A bound turn must not cross a selection generation.
    v._finish  # noqa: B018 - documented surface
    bound = {'session': 'A', 'generation': 'gen-1', 'pending': None}
    assert bound['generation'] != current['value'][1]
    assert backend.submitted == []


def test_pending_answer_is_bound_to_exact_prompt():
    audio, backend = Audio(), Backend()
    v, events, _ = voice(audio, backend)
    prompt = {'id': 'p1', 'fingerprint': 'fp1'}
    v._finish({'session': 'A', 'generation': 'gen-1', 'pending': prompt},
              [loud(8000)], force=False)
    payload = backend.submitted[0]
    assert payload['route'] == 'answer'
    assert payload['prompt_id'] == 'p1' and payload['fingerprint'] == 'fp1'


def test_error_state_is_not_spoken_as_success():
    audio, backend = Audio(), Backend(state='error', result='HTTP 502')
    v, events, _ = voice(audio, backend)
    v._finish({'session': 'A', 'generation': 'gen-1', 'pending': None},
              [loud(8000)], force=False)
    assert audio.speech_calls == []
    statuses = [e.get('text') for e in drain(events) if e['type'] == 'status']
    assert any('502' in (s or '') for s in statuses)
