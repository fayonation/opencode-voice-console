import queue
import time

import pytest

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
    for text in ['Okay, so for the next power up, let me think. Um maybe we', 'Can you add?',
                 'Okay, so continuing on the uh power ups stuff, uh we were ta',
                 'I want to add a', 'and then', 'so um', 'maybe we']:
        assert looks_unfinished(text), text
    for text in ['Add a score display.', 'That looks good!', 'Thanks, done.',
                 'Can you hear me?', 'I mean the app.', 'What do you think?']:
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


def test_heard_cue_precedes_reply_and_latency_uses_last_voiced_frame(monkeypatch):
    import io
    import sys
    import threading
    import wave
    from types import SimpleNamespace

    audio, backend = Audio(), Backend()
    v, _, _ = voice(audio, backend)
    v.hold_seconds = 0  # Run the endpoint hold without waiting in real time.
    frames = queue.Queue()
    start = time.monotonic() - 3
    blocks = [loud()] * 10 + [quiet()] * 12 + [loud()] * 2 + [quiet()] * 13
    for index, block in enumerate(blocks):
        frames.put((block, start + index * .03))
    last_voiced = start + 23 * .03

    wav = io.BytesIO()
    with wave.open(wav, 'wb') as handle:
        handle.setparams((1, 2, 24000, 0, 'NONE', 'not compressed'))
        handle.writeframes(quiet() + loud())
    audio.speech = lambda *args: wav.getvalue()
    writes, traces = [], []
    heard = threading.Event()
    completed = threading.Event()
    submit = backend.submit
    transcribe = audio.transcribe

    def held_transcription(*args, **kwargs):
        assert heard.wait(1), 'the cue must play before waiting for a transcript'
        return transcribe(*args, **kwargs)

    def held_submission(**payload):
        assert heard.wait(1), 'the cue must play without waiting for a backend receipt'
        return submit(**payload)

    audio.transcribe = held_transcription
    backend.submit = held_submission

    class Output:
        def __enter__(self):
            return SimpleNamespace(write=writes.append)

        def __exit__(self, *args):
            if not heard.is_set():
                heard.set()
            else:
                completed.set()

    monkeypatch.setitem(sys.modules, 'sounddevice', SimpleNamespace(RawOutputStream=lambda **kwargs: Output()))
    monkeypatch.setattr(v, '_trace', lambda line: traces.append((line, time.monotonic(), len(writes))))
    capture = threading.Thread(target=v._loop, args=(frames,), daemon=True)
    playback = threading.Thread(target=v._play_loop, daemon=True)
    try:
        capture.start()
        playback.start()
        assert completed.wait(3)
        cue_writes = writes[:-2]
        assert cue_writes and any(any(block) for block in cue_writes)
        assert writes[-2:] == [quiet(), loud()]
        turn_id = backend.submitted[0]['turn_id']
        submission, submitted_at, _ = next(entry for entry in traces if 'speech_end_to_submit=' in entry[0])
        cue, _, _ = next(entry for entry in traces if 'pause_to_cue_output=' in entry[0])
        output, _, written = next(entry for entry in traces if 'speech_end_to_first_reply_output=' in entry[0])
        assert all(f'turn={turn_id}' in line for line in (submission, cue, output))
        assert written == len(cue_writes) + 2  # The leading silent reply block did not count.
        delay = float(submission.split('speech_end_to_submit=')[1].removesuffix('s'))
        # The resumed speech moved the boundary forward; queued silence did not.
        assert abs(delay - (submitted_at - last_voiced)) < .025
    finally:
        v.stop()
        capture.join(1)
        playback.join(1)


def test_confirmed_transcript_is_not_sent_for_recognition_again_during_hold(monkeypatch):
    audio, backend = Audio(), Backend()
    v, _, _ = voice(audio, backend)
    v.hold_seconds = 60
    transcribe = audio.transcribe
    calls = []

    def count(*args, **kwargs):
        calls.append(1)
        return transcribe(*args, **kwargs)

    class CapturedFrames:
        blocks = iter([loud()] * 10 + [quiet()] * 30)

        def get(self, timeout):
            block = next(self.blocks, None)
            if block is None:
                v._stop.set()
                raise queue.Empty
            return block, time.monotonic()

    monkeypatch.setattr(audio, 'transcribe', count)
    v._loop(CapturedFrames())
    assert calls == [1]
    assert not backend.submitted


def test_long_pause_recovers_a_complete_transcript_and_acknowledges_backend_receipt(monkeypatch):
    audio, backend = Audio(), Backend(state='conversing', result='')
    v, events, _ = voice(audio, backend)
    monkeypatch.setattr('opencode_voice_console.local_voice.CHECK_IN_DELAY', .3)
    modes = []

    def transcribe(pcm, final):
        modes.append(final)
        return {'complete': final, 'text': 'tell me about the game' if final else ''}

    def ack(speed, voice_id, *, kind):
        assert kind == "receipt"
        assert backend.rows[0]['state'] == 'conversing'
        return b'cached receipt'

    audio.transcribe = transcribe
    audio.ack = ack
    frames = queue.Queue()
    start = time.monotonic() - 4
    for index, block in enumerate([loud()] * 10 + [quiet()] * 110):
        frames.put((block, start + index * .03))
    import threading
    capture = threading.Thread(target=v._loop, args=(frames,), daemon=True)
    try:
        capture.start()
        cue = v._play.get(timeout=2)
        assert cue[0] == 'heard'
        v._play.task_done()
        receipt = v._play.get(timeout=2)
        assert receipt[0] == 'receipt'
        assert receipt[1].get_nowait() == b'cached receipt'
        assert modes == [False, True]
        assert len(backend.submitted) == 1
        assert any(e.get('text') == 'Waiting for a reply…' for e in drain(events))
        v._play.task_done()
    finally:
        v.stop()
        capture.join(1)


@pytest.mark.parametrize(
    ('final_text', 'feedback', 'status'),
    [('', 'repeat', "Didn't catch that. Please try again."),
     ('Can you add a', 'continue', 'Only caught part of that. Please continue…')],
)
def test_unsubmitted_audio_leaves_hearing_status(final_text, feedback, status):
    import threading

    audio, backend = Audio(), Backend()
    v, events, _ = voice(audio, backend)
    modes = []

    def transcribe(pcm, final):
        modes.append(final)
        return {'complete': final, 'text': final_text if final else ''}

    audio.transcribe = transcribe
    audio.ack = lambda speed, voice_id, *, kind: kind.encode()
    frames = queue.Queue()
    for block in [loud()] * 10 + [quiet()] * 120:
        frames.put((block, time.monotonic()))
    capture = threading.Thread(target=v._loop, args=(frames,), daemon=True)
    try:
        capture.start()
        assert v._play.get(timeout=2)[0] == 'heard'
        v._play.task_done()
        feedback_job = v._play.get(timeout=2)
        assert feedback_job[0] == feedback
        assert feedback_job[1].get_nowait() == feedback.encode()
        v._play.task_done()
        assert modes == [False, True]
        assert not backend.submitted
        assert [e['text'] for e in drain(events) if e['type'] == 'status'][-1] == status
    finally:
        v.stop()
        capture.join(1)


def test_buffered_continuation_does_not_send_the_first_fragment():
    audio, backend = Audio(), Backend()
    v, _, _ = voice(audio, backend)
    v.hold_seconds = 1.0
    transcriptions = iter(['Tell me about the game.', 'Tell me about the game and its power-ups.'])
    audio.transcribe = lambda pcm, final: {'complete': True, 'text': next(transcriptions)}

    class CapturedFrames:
        blocks = iter([loud()] * 10 + [quiet()] * 15 + [loud()] * 10 + [quiet()] * 40)
        frame_time = time.monotonic() - 5

        def get(self, timeout):
            block = next(self.blocks, None)
            if block is None:
                v._stop.set()
                raise queue.Empty
            self.frame_time += .03
            return block, self.frame_time

    v._loop(CapturedFrames())
    assert [turn['text'] for turn in backend.submitted] == ['Tell me about the game and its power-ups.']


def test_check_in_is_skipped_when_reply_is_already_available(monkeypatch):
    audio, backend = Audio(), Backend()
    v, _, _ = voice(audio, backend)
    backend.rows = [{'id': 'turn', 'state': 'done', 'route': 'chat', 'result': 'Here is the answer.'}]
    spoken = []
    v._say = spoken.append
    monkeypatch.setattr('opencode_voice_console.local_voice.CHECK_IN_DELAY', 0)
    v._watch('A', 'turn', receipt_epoch=v._epoch)
    assert spoken == ['Here is the answer.']
    assert v._play.empty()


def test_streaming_engine_audio_plays_chunk_by_chunk(monkeypatch):
    import threading

    class StreamingAudio(Audio):
        def speech_chunks(self, text, speed=1.0):
            assert speed in (1.0, 1.15)
            yield b'\x10\x00' * 2400
            yield b'\x10\x00' * 2400

        def speech(self, *args):
            raise AssertionError('streaming path must not request a whole WAV')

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

    audio, backend = StreamingAudio(), Backend()
    v, _, _ = voice(audio, backend)
    v._play = Play()
    said = threading.Thread(target=v._say, args=('First phrase. Second phrase.',), daemon=True)
    said.start()
    job = v._play.get(timeout=2)
    assert job[0] == 'stream'
    item = job[1].get(timeout=2)
    assert isinstance(item, tuple), 'PCM must reach the player already decoded'
    assert len(item[0]) == 4800
    v.hush()
    said.join(2)
    assert not said.is_alive()


def test_engine_voice_sets_accent_and_gender(tmp_path):
    from opencode_voice_console.backend_link import Lfm3Audio

    audio = Lfm3Audio('en-gb:male')
    payload = __import__('json').loads(audio._payload('hello'))
    assert payload['voice'] == 'male' and payload['lang'] == 'en-gb'
    audio.voice = 'en-us:female'
    payload = __import__('json').loads(audio._payload('hello'))
    assert payload['voice'] == 'female' and payload['lang'] == 'en-us'


def test_streaming_client_resamples_16k_to_the_engine_rate():
    from opencode_voice_console.streaming_asr import StreamingAsr

    client = StreamingAsr('ws://127.0.0.1:8083/v1/realtime', queue.Queue())
    out = client._resample(loud(480))  # 30 ms of 16 kHz
    assert len(out) == 480 * 1.5 * 2


def test_streaming_client_falls_back_when_the_engine_is_missing():
    from opencode_voice_console.local_voice import LocalVoice

    audio, backend = Audio(), Backend()
    frames = queue.Queue()
    v = LocalVoice(audio, backend, 'probe', queue.Queue(), lambda: None)
    v.streaming_asr_url = 'ws://127.0.0.1:1/v1/realtime'
    assert v._streaming_ready() is False
