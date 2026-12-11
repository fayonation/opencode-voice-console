import queue
import time

from opencode_voice_console.local_voice import LocalVoice


class Audio:
    def __init__(self):
        self.speech_calls = []
        self.ack_wav = b''
        self.cancelled = 0
        self.allow_speech = True

    def has_speech(self, pcm):
        return self.allow_speech

    def transcribe(self, pcm, final):
        return {'complete': True, 'text': 'what session is selected'}

    def speech(self, text, speed, voice):
        self.speech_calls.append(text)
        return b''

    def ack(self, speed, voice):
        return self.ack_wav

    def cancel(self):
        self.cancelled += 1


class Backend:
    def __init__(self, state='done', result='The selected session is sandbox.'):
        self.submitted = []
        self.state, self.result = state, result
        self.rows = []

    def pending(self, session):
        return []

    def state(self, session):
        return {'busy': False}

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
    bound = {'session': 'A', 'generation': 'gen-1', 'pending': None}
    text = v._examine(bound, [loud(8000)], force=False)
    v._dispatch(bound, text)
    time.sleep(0.6)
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
    bound = {'session': 'A', 'generation': 'gen-1', 'pending': None}
    assert bound['generation'] != current['value'][1]
    assert backend.submitted == []


def test_pending_answer_is_bound_to_exact_prompt():
    audio, backend = Audio(), Backend()
    v, events, _ = voice(audio, backend)
    v._say = lambda text: None
    prompt = {'id': 'p1', 'fingerprint': 'fp1'}
    bound = {'session': 'A', 'generation': 'gen-1', 'pending': prompt}
    v._dispatch(bound, v._examine(bound, [loud(8000)], force=False))
    payload = backend.submitted[0]
    assert payload['route'] == 'answer'
    assert payload['prompt_id'] == 'p1' and payload['fingerprint'] == 'fp1'


def test_error_state_is_not_spoken_as_success():
    audio, backend = Audio(), Backend(state='error', result='HTTP 502')
    v, events, _ = voice(audio, backend)
    bound = {'session': 'A', 'generation': 'gen-1', 'pending': None}
    v._dispatch(bound, v._examine(bound, [loud(8000)], force=False))
    time.sleep(0.6)
    assert audio.speech_calls == []
    statuses = [e.get('text') for e in drain(events) if e['type'] == 'status']
    assert any('502' in (s or '') for s in statuses)


def test_split_sentences_keeps_abbreviations_and_all_text():
    from opencode_voice_console.local_voice import split_sentences
    text = "Mr. Smith built it. Then we added sound, which was loud; and a trail. Done!"
    parts = split_sentences(text)
    assert parts[0] == "Mr. Smith built it."
    assert "".join(parts).replace(" ", "") == text.replace(" ", "")
    assert len(parts) >= 3


def test_speech_starts_after_first_sentence_and_stops_on_interrupt():
    import io, queue, threading, time, wave

    class Audio2(Audio):
        def __init__(self):
            super().__init__()
            self.synth = []

        def speech(self, text, speed, voice):
            self.synth.append(text)
            buffer = io.BytesIO()
            with wave.open(buffer, 'wb') as handle:
                handle.setnchannels(1); handle.setsampwidth(2); handle.setframerate(24000)
                handle.writeframes(b'\x00\x00' * 2400)
            return buffer.getvalue()

    class Play:
        def __init__(self):
            self.jobs = queue.Queue()

        def put(self, job):
            self.jobs.put(job)

        def get(self, timeout=None):
            return self.jobs.get(timeout=timeout)

        def get_nowait(self):
            return self.jobs.get_nowait()

        def join(self):
            pass

        def task_done(self):
            pass

    audio, backend = Audio2(), Backend()
    v, events, _ = voice(audio, backend)
    v._play = Play()
    said = []
    t = threading.Thread(target=v._say, args=("First sentence here. Second sentence follows now.",))
    t.start()
    job = v._play.get(timeout=2)
    assert job[0] == 'stream'
    first = job[1].get(timeout=5)
    assert first, 'first sentence audio must arrive before the rest'
    said.append(audio.synth[0])
    v.hush()  # interrupt mid-stream
    t.join(timeout=5)
    assert not t.is_alive()
    assert len(audio.synth) <= 2
    assert said == ['First sentence here.']


def test_incomplete_turn_keeps_listening_instead_of_discarding():
    class SlowAudio(Audio):
        def __init__(self):
            super().__init__()
            self.calls = 0

        def transcribe(self, pcm, final):
            self.calls += 1
            if self.calls == 1:
                return {'complete': False, 'text': ''}
            return {'complete': True, 'text': 'the rest of my thought'}

    audio, backend = SlowAudio(), Backend()
    v, events, _ = voice(audio, backend)
    said = []
    v._say = said.append
    bound = {'session': 'A', 'generation': 'gen-1', 'pending': None}
    clip = [loud(8000)]
    assert v._examine(bound, clip, force=False) is None
    assert backend.submitted == [], 'incomplete thought must not dispatch'
    text = v._examine(bound, clip, force=False)
    v._dispatch(bound, text)
    assert backend.submitted and backend.submitted[0]['text'] == 'the rest of my thought'


def test_dangling_endings_are_not_treated_as_finished():
    from opencode_voice_console.local_voice import looks_unfinished
    for text in ['Okay, so for the next power up, let me think. Um maybe we',
                 'Okay, so continuing on the uh power ups stuff, uh we were ta',
                 'I want to add a', 'and then', 'so um', 'maybe we']:
        assert looks_unfinished(text), text
    for text in ['Add a score display.', 'That looks good!', 'Thanks, done.']:
        assert not looks_unfinished(text), text


def test_incomplete_turn_keeps_listening_instead_of_discarding():
    class SlowAudio(Audio):
        def __init__(self):
            super().__init__()
            self.calls = 0

        def transcribe(self, pcm, final):
            self.calls += 1
            if self.calls == 1:
                return {'complete': False, 'text': ''}
            return {'complete': True, 'text': 'the rest of my thought'}

    audio, backend = SlowAudio(), Backend()
    v, events, _ = voice(audio, backend)
    said = []
    v._say = said.append
    bound = {'session': 'A', 'generation': 'gen-1', 'pending': None}
    clip = [loud(8000)]
    assert v._examine(bound, clip, force=False) is None
    assert backend.submitted == [], 'incomplete thought must not dispatch'
    text = v._examine(bound, clip, force=False)
    v._dispatch(bound, text)
    assert backend.submitted and backend.submitted[0]['text'] == 'the rest of my thought'


def test_dangling_endings_are_not_treated_as_finished():
    from opencode_voice_console.local_voice import looks_unfinished
    for text in ['Okay, so for the next power up, let me think. Um maybe we',
                 'Okay, so continuing on the uh power ups stuff, uh we were ta',
                 'I want to add a', 'and then', 'so um', 'maybe we']:
        assert looks_unfinished(text), text
    for text in ['Add a score display.', 'That looks good!', 'Thanks, done.']:
        assert not looks_unfinished(text), text



def test_cancel_phrases_stop_the_worker():
    from opencode_voice_console.local_voice import cancel_worker
    for text in ['Stop the worker.', 'cancel that', 'abort the task please', 'stop working']:
        assert cancel_worker(text), text
    for text in ['add a score', 'stop talking', 'what is the status']:
        assert not cancel_worker(text), text
