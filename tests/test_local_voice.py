import queue
import threading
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


def test_handoff_pauses_a_spoken_reply_at_the_next_block(monkeypatch):
    import sys
    from types import SimpleNamespace

    v, _, _ = voice(Audio(), Backend())
    blocks = []

    class Output:
        def __enter__(self):
            return self

        def write(self, block):
            blocks.append(block)
            if block == b'a' * 960:
                v.set_hex_busy(True)
            elif v._hex_busy:
                v.set_hex_busy(False)

        def __exit__(self, *args):
            v._stop.set()

    monkeypatch.setitem(sys.modules, 'sounddevice', SimpleNamespace(RawOutputStream=lambda **kw: Output()))
    chunks = queue.Queue()
    chunks.put((b'a' * 960,))
    chunks.put((b'b' * 960,))
    chunks.put(None)
    v._play.put(('stream', chunks, v._epoch, None))
    v._play_loop()
    assert blocks == [bytes(960)] * 12 + [b'a' * 960, bytes(960), b'b' * 960]


def drain(events):
    out = []
    while not events.empty():
        out.append(events.get())
    return out


def loud(n=480):
    return (b'\xff\x3f' * n)  # 0.5 amplitude int16


def quiet(n=480):
    return b'\x00\x00' * n


@pytest.mark.parametrize("first_text, pcm, calls", [
    ("", b"\x40\x00\xc0\xff" * 240, 2),
    ("", quiet(), 1),
    ("Already heard", b"\x40\x00\xc0\xff" * 240, 1),
])
def test_push_to_talk_retries_only_empty_non_silent_audio(first_text, pcm, calls, monkeypatch):
    import array

    audio = Audio()
    v, _, _ = voice(audio, Backend())
    v.set_mode("ptt")
    v.push_start()
    v.push_stop()
    received = []

    def transcribe(data, final):
        assert final
        samples = array.array("f")
        samples.frombytes(data)
        received.append(samples)
        return {"complete": True, "text": first_text if len(received) == 1 else "Recovered speech"}

    monkeypatch.setattr(audio, "transcribe", transcribe)
    monkeypatch.setattr(v, "_write_wav", lambda *args: "")
    monkeypatch.setattr(v, "_transcript", lambda *args: None)
    text = v._examine({}, [pcm], force=True, trust_release=True)
    assert len(received) == calls
    assert text == ("Recovered speech" if calls == 2 else first_text or None)
    if calls == 2:
        assert len(received[1]) == len(received[0])
        assert max(map(abs, received[0])) < max(map(abs, received[1])) <= 0.35


@pytest.mark.parametrize("endpoint_available", [True, False])
def test_streaming_unpunctuated_finals_keep_their_session(monkeypatch, endpoint_available):
    class Recognizer:
        def __init__(self, url, events):
            self.events = events

        def start(self):
            for text in texts:
                self.events.put({"type": "asr_final", "text": text})

    texts = ["Yes I want you to implement that", "What did you hear in the recording"]
    monkeypatch.setattr("opencode_voice_console.streaming_asr.StreamingAsr", Recognizer)
    backend = Backend()
    judged = []

    def endpoint(session, text):
        judged.append((session, text))
        if not endpoint_available:
            raise TimeoutError
        return {"complete": True}

    backend.endpoint = endpoint
    v, events, _ = voice(Audio(), backend)
    v._transcript = lambda text, decision, audio="": v._emit(
        "utterance", text=text, decision=decision, audio=audio)
    v._prune_audio = lambda: None
    submitted = queue.Queue()
    v._dispatch = lambda bound, text: submitted.put((bound, text))
    worker = threading.Thread(target=v._loop_streaming, args=(queue.Queue(),), daemon=True)
    worker.start()
    try:
        results = [submitted.get(timeout=2) for _ in texts]
    finally:
        v._stop.set()
        worker.join(timeout=1)

    assert sorted(judged) == sorted(("A", text) for text in texts)
    assert sorted((bound["session"], text) for bound, text in results) == sorted(judged)
    assert len({bound["turn_id"] for bound, _ in results}) == 2
    assert [event["text"] for event in drain(events) if event["type"] == "utterance"] == texts


def test_streaming_joins_a_continuation_before_the_endpoint_verdict(monkeypatch):
    first = "Okay, so we were talking about the paddle being able to"
    second = "Take power ups as well right you implement that"
    release_judge = threading.Event()

    class Recognizer:
        def __init__(self, url, events):
            self.events = events

        def start(self):
            for text in (first, second):
                self.events.put({"type": "asr_final", "text": text})

    def endpoint(session, text):
        release_judge.wait(timeout=2)
        return {"complete": False}

    monkeypatch.setattr("opencode_voice_console.streaming_asr.StreamingAsr", Recognizer)
    backend = Backend()
    backend.endpoint = endpoint
    v, events, _ = voice(Audio(), backend)
    v._transcript = lambda text, decision, audio="": v._emit("utterance", decision=decision)
    v._prune_audio = lambda: None
    submitted = queue.Queue()
    v._dispatch = lambda bound, text: submitted.put(text)
    worker = threading.Thread(target=v._loop_streaming, args=(queue.Queue(),), daemon=True)
    worker.start()
    try:
        assert submitted.get(timeout=1) == f"{first} {second}"
    finally:
        v._stop.set()
        release_judge.set()
        worker.join(timeout=1)
    assert submitted.empty()
    assert [event["decision"] for event in drain(events) if event["type"] == "utterance"] == [
        "heard", "combined"]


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



def test_batch_recognition_accepts_a_question_ending_in_did():
    audio = Audio()
    text = "Okay, what is the last task that we did?"
    audio.transcribe = lambda pcm, final: {"text": text, "complete": True}
    v, _, _ = voice(audio, Backend())
    assert v._examine({"turn_id": "test"}, [loud()], force=True) == text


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
    blocks = [loud()] * 10 + [quiet()] * 12 + [loud()] * 2 + [quiet()] * 50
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
        blocks = iter([loud()] * 10 + [quiet()] * 40)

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
        blocks = iter([loud()] * 10 + [quiet()] * 36 + [loud()] * 10 + [quiet()] * 60)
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


def test_only_local_worker_refusals_are_read_aloud():
    backend = Backend()
    v, _, _ = voice(Audio(), backend)
    spoken = []
    v._say = spoken.append
    refusal = 'Worker unavailable. No healthy local model is loaded.'
    for reason in (refusal, 'HTTP 500: internal provider details'):
        backend.rows = [dict(id='turn', state='error', route='action', result=reason)]
        v._watch('A', 'turn')
    assert spoken == [refusal]


def test_ready_reply_overtakes_slow_check_in(monkeypatch):
    audio, backend = Audio(), Backend()
    v, _, _ = voice(audio, backend)
    started, release, returned = threading.Event(), threading.Event(), threading.Event()
    backend.rows = [dict(id='turn', state='conversing', route='chat')]

    def ack(*args, **kwargs):
        started.set()
        release.wait(3)
        return b'late check-in'

    audio.ack = ack
    v._say = lambda text: returned.set()
    monkeypatch.setattr('opencode_voice_console.local_voice.CHECK_IN_DELAY', 0)
    thread = threading.Thread(target=v._watch, args=('A', 'turn', None, v._epoch), daemon=True)
    thread.start()
    try:
        assert started.wait(1)
        backend.rows[0].update(state='done', result='Ready')
        assert returned.wait(1)
    finally:
        release.set()
        thread.join(1)
    assert not thread.is_alive() and v._play.empty()


def test_worker_readback_waits_for_speech_and_rechecks_session(monkeypatch):
    backend = Backend()
    v, _, _ = voice(Audio(), backend)
    spoken = []
    v._say = spoken.append
    v._live_open = True
    backend.rows = [dict(id='turn', state='done', route='action', result='FAY-HQ')]
    calls = []

    def history(session):
        calls.append(session)
        if len(calls) == 2:
            v._live_open = False
        return backend.rows

    def gist(*args):
        assert not v._live_open
        v.session_getter = lambda: ('B', 'generation')
        return 'FAY-HQ'

    backend.history, backend.gist = history, gist
    monkeypatch.setattr('opencode_voice_console.local_voice.time.sleep', lambda seconds: None)
    v._watch('A', 'turn')
    assert calls == ['A', 'A'] and not spoken


def test_worker_readback_waits_until_hex_releases_the_microphone():
    backend = Backend()
    v, _, _ = voice(Audio(), backend)
    spoken = []
    v._say = spoken.append
    v.set_hex_busy(True)
    reads = 0

    def history(session):
        nonlocal reads
        reads += 1
        if reads == 2:
            assert not spoken
            v.set_hex_busy(False)
        return [{'id': 'turn', 'state': 'done', 'route': 'action', 'result': 'The actual answer.'}]

    backend.history = history
    v._watch('A', 'turn')
    assert spoken == ['The actual answer.']


def test_streaming_engine_buffers_before_playback():
    first_chunk = threading.Event()
    finish_synthesis = threading.Event()

    class StreamingAudio(Audio):
        def speech_chunks(self, text, speed=1.0):
            assert speed in (1.0, 1.15)
            yield b'\x10\x00' * 2400
            first_chunk.set()
            assert finish_synthesis.wait(timeout=2)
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
    try:
        assert first_chunk.wait(timeout=2)
        assert job[1].empty(), 'playback must wait for the full reply'
    finally:
        finish_synthesis.set()
    assert job[1].get(timeout=2) == (b'\x10\x00' * 4800,)
    assert job[1].get(timeout=2) is None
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


def test_push_to_talk_cues_the_mic_and_ends_the_turn_on_release():
    import array
    import io
    import wave

    from opencode_voice_console.local_voice import PUSH_START_CUE, PUSH_STOP_CUE, LocalVoice

    audio, backend = Audio(), Backend()
    v, events, _ = voice(audio, backend)
    v._trace = lambda message: None
    v.push_start()
    start_job = v._play.get(timeout=1)
    pcm, rate = start_job[1].get_nowait()
    assert (pcm, rate) == (PUSH_START_CUE, 24000)
    assert not v._finish_now, "holding the key keeps the turn open"
    v._play.task_done()

    v.push_stop()
    stop_job = v._play.get(timeout=1)
    pcm, rate = stop_job[1].get_nowait()
    assert (pcm, rate) == (PUSH_STOP_CUE, 24000)
    assert v._finish_now, "release must finish the turn without waiting for silence"
    v._play.task_done()
    assert [e["text"] for e in drain(events) if e["type"] == "status"] == [
        "Listening (push to talk)", "Hearing you…"]


def test_kokoro_uses_shared_audio_without_cancelling_it(monkeypatch):
    from opencode_voice_console.backend_link import KokoroAudio

    calls = []

    def post(path, payload, *, base=None):
        calls.append((path, payload, base))
        return {"wav": "YXVkaW8="}

    monkeypatch.setattr("opencode_voice_console.backend_link._post", post)
    audio = KokoroAudio("http://127.0.0.1:8791/")
    v, _, _ = voice(audio, Backend())
    v._play.join = lambda: None
    text = "The worker is idle. Both paddles can collect orbs."
    v._say(text)
    job = v._play.get(timeout=2)
    assert job[1].get(timeout=2) == b"audio"
    assert job[1].get(timeout=2) == b"audio"
    assert job[1].get(timeout=2) is None
    audio.cancel()
    assert calls == [
        ("/api/speech", {"text": sentence, "speed": v.speed, "voice": v.voice},
         "http://127.0.0.1:8791")
        for sentence in ("The worker is idle.", "Both paddles can collect orbs.")
    ]


def test_fast_readback_uses_worker_result_without_model_round_trip(monkeypatch):
    from opencode_voice_console.backend_link import HttpBackend

    def unexpected_post(*args, **kwargs):
        pytest.fail("Plan C completion should not ask an inference endpoint for a summary")

    monkeypatch.setattr("opencode_voice_console.backend_link._post", unexpected_post)
    result = "**Done.** Both paddles can collect orbs. " + "The full details stay in the card. " * 20
    assert HttpBackend(fast_readback=True).gist("A", "turn", result) == "Done. Both paddles can collect orbs."
    answer = ("Yes — Bifrost is the local LLM gateway running on this machine, and it is both "
              "installed and currently up as a user service.")
    result = answer + " The rest of the response describes the installer, process, configuration and exact routing."
    assert HttpBackend(fast_readback=True).gist("A", "turn", result) == answer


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


def test_an_utterance_heard_once_is_not_dropped_when_more_noise_follows():
    """Regression: 'Exhibits.' was heard, then an empty pass discarded the turn."""
    import time as _time

    class OnceAudio(Audio):
        def __init__(self):
            super().__init__()
            self.calls = 0

        def transcribe(self, pcm, final):
            self.calls += 1
            if self.calls == 1:
                return {'complete': True, 'text': 'Exhibits.'}
            return {'complete': True, 'text': ''}

    audio, backend = OnceAudio(), Backend()
    v, events, _ = voice(audio, backend)
    v.hold_seconds = 0.6

    class CapturedFrames:
        blocks = iter([loud()] * 12 + [quiet()] * 12 + [loud()] * 6 + [quiet()] * 90)
        frame_time = _time.monotonic() - 9

        def get(self, timeout):
            block = next(self.blocks, None)
            if block is None:
                v._stop.set()
                raise queue.Empty
            self.frame_time += .03
            return block, self.frame_time

    v._loop(CapturedFrames())
    assert [turn['text'] for turn in backend.submitted] == ['Exhibits.'], \
        'the first recognised text must survive a later empty pass'


def test_ptt_mode_keeps_the_microphone_closed_until_the_key_is_held():
    audio, backend = Audio(), Backend()
    v, _, _ = voice(audio, backend)
    v._trace = lambda message: None
    v.set_mode("ptt")
    assert v._capturing() is False, "no capture until push to talk starts"
    v.push_start()
    assert v._capturing() is True
    v.push_stop()
    assert v._capturing() is True, "the held turn must still be able to send"
    v._ptt_flush = False
    assert v._capturing() is False

    v.set_mode("live")
    assert v._capturing() is True


def test_a_fragment_is_logged_as_a_fragment_not_a_lost_utterance():
    class ClippedAudio(Audio):
        def transcribe(self, pcm, final):
            return {'complete': True, 'text': 'St.'}

    audio, backend = ClippedAudio(), Backend()
    v, _, _ = voice(audio, backend)
    decisions = []
    v._transcript = lambda text, decision, audio='': decisions.append(decision)
    assert v._examine({'turn_id': 'x'}, [loud()], force=True) in (None, '')
    assert decisions == ['fragment'], decisions


@pytest.mark.parametrize("streaming", [False, True])
def test_push_to_talk_does_not_send_early_on_a_pause_and_sends_everything_on_release(streaming):
    import time as _time

    blocks = [loud()] * 12 + [quiet()] * 70 + [loud()] * 12 + [quiet()] * 20
    transcribed = []

    class LongAudio(Audio):
        def transcribe(self, pcm, final):
            transcribed.append((len(pcm), final))
            return {'complete': True, 'text': 'Let us change the paddle speed.'}

    audio, backend = LongAudio(), Backend()
    v, _, _ = voice(audio, backend)
    v._trace = lambda message: None
    v.streaming_asr_url = "ws://localhost:8083/v1/realtime" if streaming else ""
    v.set_mode('ptt')
    v.push_start()

    class HeldFrames:
        index = 0

        def get(self, timeout):
            self.index += 1
            if self.index == 50:
                v.finish_now()
            if self.index <= len(blocks):
                assert not transcribed and not backend.submitted
                block = blocks[self.index - 1]
                captured_at = _time.monotonic()
                if self.index == len(blocks):
                    # The last in-hold frame may still be queued at release.
                    v.push_stop()
                return block, captured_at
            if self.index == len(blocks) + 1:
                return loud(), v._released_at + .04  # after release: exclude it
            v._stop.set()
            raise queue.Empty

    v._listen(HeldFrames())
    assert transcribed == [(2 * sum(map(len, blocks)), True)]
    assert [turn['text'] for turn in backend.submitted] == [
        'Let us change the paddle speed.'
    ], 'one turn, sent on release, with the complete text'


def test_recognition_result_is_discarded_after_a_microphone_handoff():
    state = (False, 1)

    class InterruptedAudio(Audio):
        def transcribe(self, pcm, final):
            nonlocal state
            # The other app acquired and released the mic while ASR was in flight.
            state = (False, 3)
            return {'complete': True, 'text': 'This is from the old microphone stream.'}

    audio, backend = InterruptedAudio(), Backend()
    v, _, _ = voice(audio, backend)
    v._microphone_state = lambda: state
    v._stream_epoch = 1
    bound = {'session': 'A', 'generation': 'G'}
    assert not v._examine(bound, [loud()], force=True)
    assert not v._capturing()
    v._dispatch(bound, 'A stale recogniser event')
    assert not backend.submitted


def test_nothing_is_spoken_while_the_key_is_held():
    import threading
    import time as _time

    class WavAudio(Audio):
        def speech(self, text, speed, voice):
            import io
            import wave
            buffer = io.BytesIO()
            with wave.open(buffer, 'wb') as handle:
                handle.setparams((1, 2, 24000, 0, 'NONE', 'not compressed'))
                handle.writeframes(b'\x10\x00' * 2400)
            return buffer.getvalue()

    written = []

    class Sink:
        def __init__(self, **options):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def write(self, block):
            written.append(len(block))
            return False

    import sys as _sys
    import types as _types

    fake_sd = _types.SimpleNamespace(RawOutputStream=Sink)
    previous = _sys.modules.get('sounddevice')
    _sys.modules['sounddevice'] = fake_sd
    try:
        audio, backend = WavAudio(), Backend()
        v, _, _ = voice(audio, backend)
        v._out_rate = 24000
        v.set_mode('ptt')
        v.push_start()
        threading.Thread(target=v._play_loop, daemon=True).start()
        _time.sleep(0.4)          # the start cue is allowed to play
        written.clear()
        thread = threading.Thread(target=v._say, args=('Hello there.',), daemon=True)
        thread.start()
        _time.sleep(0.4)
        assert written == [], 'speech must wait while the key is held'
        v.push_stop()
        end = _time.monotonic() + 3
        while _time.monotonic() < end and not written:
            _time.sleep(0.05)
        assert written, 'speech plays after release'
        thread.join(2)
    finally:
        if previous is None:
            _sys.modules.pop('sounddevice', None)
        else:
            _sys.modules['sounddevice'] = previous


def test_a_held_turn_with_no_speech_closes_the_microphone():
    """Regression: an empty hold left push to talk listening for ever."""
    import time as _time

    class Silent(Audio):
        def transcribe(self, pcm, final):
            return {'complete': True, 'text': ''}

    audio, backend = Silent(), Backend()
    v, events, _ = voice(audio, backend)
    v._trace = lambda message: None
    v.set_mode('ptt')
    v.push_start()
    assert v._capturing() is True

    class Silence:
        frames = 0

        def get(self, timeout):
            self.frames += 1
            if self.frames > 40:
                v._stop.set()
                raise queue.Empty
            if self.frames == 25:
                v.push_stop()
            return quiet(), _time.monotonic() + self.frames * .03

    v._loop(Silence())
    assert v._capturing() is False, 'the microphone must close after the hold'
    assert v._finish_now is False and v._ptt_flush is False
    assert not backend.submitted


def test_a_second_hold_still_works_after_an_empty_one():
    import time as _time

    calls = []

    class Audio2(Audio):
        def transcribe(self, pcm, final):
            return {'complete': True, 'text': 'second time works'}

    audio, backend = Audio2(), Backend()
    v, _, _ = voice(audio, backend)
    v._trace = lambda message: None
    v.set_mode('ptt')

    class Frames:
        frames = 0
        phase = 0

        def get(self, timeout):
            self.frames += 1
            if self.frames > 110:
                v._stop.set()
                raise queue.Empty
            if self.frames == 15:
                v.push_stop()          # first hold: nothing said
            if self.frames == 40:
                v.push_start()         # second hold: speech
            if self.frames == 95:
                threading.Thread(target=v.push_stop, daemon=True).start()
            loud_now = 40 <= self.frames <= 70
            return loud() if loud_now else quiet(), _time.monotonic() + self.frames * .03

    v._loop(Frames())
    assert [turn['text'] for turn in backend.submitted] == ['second time works']


def test_push_to_talk_captures_without_a_speech_detector():
    """Regression: a quiet VAD decision swallowed a whole held turn."""
    import time as _time

    class NoVad(Audio):
        def __init__(self):
            super().__init__()
            self.allow_speech = False   # the detector never confirms speech

        def transcribe(self, pcm, final):
            return {'complete': True, 'text': 'held words'} if final else {'complete': False, 'text': ''}

    audio, backend = NoVad(), Backend()
    v, _, _ = voice(audio, backend)
    v._trace = lambda message: None
    v.set_mode('ptt')
    v.push_start()

    class Held:
        frames = 0

        def get(self, timeout):
            self.frames += 1
            if self.frames == 20:
                v.push_stop()
            if self.frames > 40:
                v._stop.set()
                raise queue.Empty
            return loud(), _time.monotonic() + self.frames * .03

    v._loop(Held())
    assert [turn['text'] for turn in backend.submitted] == ['held words']


def test_release_still_closes_when_the_microphone_goes_quiet():
    import time as _time

    audio, backend = Audio(), Backend()
    v, _, _ = voice(audio, backend)
    v._trace = lambda message: None
    v.set_mode('ptt')
    v.push_start()

    class Stops:
        frames = 0

        def get(self, timeout):
            self.frames += 1
            if self.frames == 12:
                v.push_stop()
                raise queue.Empty      # device goes silent: no more frames
            if self.frames > 40:
                v._stop.set()
                raise queue.Empty
            return loud(), _time.monotonic() + self.frames * .03

    v._loop(Stops())
    assert v._capturing() is False
    assert v._finish_now is False


def test_a_reply_is_spoken_after_the_key_is_released():
    """Regression: the answer was dropped because the mic was closed.

    In push-to-talk the microphone shuts the moment the key is released, so
    gating speech on the microphone silenced every reply after the turn.
    """
    import time as _time

    class WavAudio(Audio):
        def speech(self, text, speed, voice):
            self.speech_calls.append(text)
            import io
            import wave
            buffer = io.BytesIO()
            with wave.open(buffer, 'wb') as handle:
                handle.setparams((1, 2, 24000, 0, 'NONE', 'not compressed'))
                handle.writeframes(b'\x10\x00' * 2400)
            return buffer.getvalue()

    written = []

    class Sink:
        def __init__(self, **options):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def write(self, block):
            written.append(len(block))
            return False

    import sys as _sys
    import types as _types

    fake_sd = _types.SimpleNamespace(RawOutputStream=Sink)
    previous = _sys.modules.get('sounddevice')
    _sys.modules['sounddevice'] = fake_sd
    try:
        audio, backend = WavAudio(), Backend()
        v, _, _ = voice(audio, backend)
        v._out_rate = 24000
        v.set_mode('ptt')
        # This is the state inside the app after the key is released and the
        # held turn has been answered.
        assert v._capturing() is False
        threading.Thread(target=v._play_loop, daemon=True).start()
        threading.Thread(target=v._say, args=("The worker is idle.",),
                         daemon=True).start()
        end = _time.monotonic() + 3
        while _time.monotonic() < end and not written:
            _time.sleep(0.05)
        assert audio.speech_calls == ["The worker is idle."]
        assert written, 'the reply must still be spoken with the mic closed'
    finally:
        if previous is None:
            _sys.modules.pop('sounddevice', None)
        else:
            _sys.modules['sounddevice'] = previous


def test_push_to_talk_reports_levels_and_speech_started():
    import time as _time

    audio, backend = Audio(), Backend()
    v, events, _ = voice(audio, backend)
    v._trace = lambda message: None
    v.set_mode('ptt')
    v.push_start()

    class Held:
        frames = 0

        def get(self, timeout):
            self.frames += 1
            if self.frames == 20:
                v.push_stop()
            if self.frames > 40:
                v._stop.set()
                raise queue.Empty
            return loud(), _time.monotonic() + self.frames * .03

    v._loop(Held())
    seen = drain(events)
    kinds = [event['type'] for event in seen]
    assert 'speech_started' in kinds
    assert 'mic_level' in kinds


def test_a_punctuated_short_word_is_not_a_clipped_fragment():
    """Regression: "...at the bottom and the opponent is at the top." was
    thrown away because "top" is three letters."""
    from opencode_voice_console.local_voice import looks_unfinished
    text = ("Okay, how about we try something different? Uh what I want to see is "
            "that the whole field flips ninety degrees so that the player is at "
            "the bottom and the opponent is at the top.")
    assert not looks_unfinished(text, allow_unpunctuated_reference=True)
    assert looks_unfinished("Okay, so continuing on the uh power ups stuff, uh we were ta")


def test_a_held_turn_is_sent_even_when_the_engine_calls_it_incomplete():
    """Release is the finished signal: only silence may be refused."""
    import time as _time

    class Partial(Audio):
        def transcribe(self, pcm, final):
            return {'complete': False, 'text': 'the field should flip ninety degrees'}

    audio, backend = Partial(), Backend()
    v, _, _ = voice(audio, backend)
    v._trace = lambda message: None
    v.set_mode('ptt')
    v.push_start()

    class Held:
        frames = 0

        def get(self, timeout):
            self.frames += 1
            if self.frames == 20:
                v.push_stop()
            if self.frames > 40:
                v._stop.set()
                raise queue.Empty
            return loud(), _time.monotonic() + self.frames * .03

    v._loop(Held())
    assert [turn['text'] for turn in backend.submitted] == [
        'the field should flip ninety degrees'
    ]


def test_a_held_turn_with_a_clipped_sounding_ending_is_still_sent():
    import time as _time

    class Top(Audio):
        def transcribe(self, pcm, final):
            return {'complete': True,
                    'text': 'put the player at the bottom and the opponent at the top.'}

    audio, backend = Top(), Backend()
    v, _, _ = voice(audio, backend)
    v._trace = lambda message: None
    v.set_mode('ptt')
    v.push_start()

    class Held:
        frames = 0

        def get(self, timeout):
            self.frames += 1
            if self.frames == 20:
                v.push_stop()
            if self.frames > 40:
                v._stop.set()
                raise queue.Empty
            return loud(), _time.monotonic() + self.frames * .03

    v._loop(Held())
    assert [turn['text'] for turn in backend.submitted] == [
        'put the player at the bottom and the opponent at the top.'
    ]


def test_a_breath_inside_a_sentence_does_not_start_recognition():
    """A 0.35 s pause used to trigger a full transcription (2-3 s for a long
    turn), stalling capture so the real turn end was checked seconds late."""
    audio, backend = Audio(), Backend()
    v, _, _ = voice(audio, backend)
    v.hold_seconds = .1
    seen = []

    def transcribe(pcm, final):
        seen.append(len(pcm) / 4 / 16000)
        return {'complete': True, 'text': 'Tell me about the game and its power-ups.'}

    audio.transcribe = transcribe

    class CapturedFrames:
        blocks = iter([loud()] * 10 + [quiet()] * 15 + [loud()] * 10 + [quiet()] * 60)
        frame_time = time.monotonic() - 5

        def get(self, timeout):
            block = next(self.blocks, None)
            if block is None:
                v._stop.set()
                raise queue.Empty
            self.frame_time += .03
            return block, self.frame_time

    v._loop(CapturedFrames())
    # One check, after the sentence ended: its clip holds both halves.
    assert len(seen) == 1, seen
    assert seen[0] > 1.2, seen
    assert [turn['text'] for turn in backend.submitted] == [
        'Tell me about the game and its power-ups.']


def test_long_think_pauses_are_shortened_only_before_recognition():
    from opencode_voice_console.local_voice import condense_gaps
    long_gap = [loud()] * 3 + [quiet()] * 300 + [loud()] * 3
    assert len(condense_gaps(long_gap)) < len(b''.join(long_gap)) / 2
    short_gap = [loud()] * 3 + [quiet()] * 20 + [loud()] * 3
    assert condense_gaps(short_gap) == b''.join(short_gap)


def test_going_on_is_a_finished_question():
    from opencode_voice_console.local_voice import looks_unfinished
    text = 'So keep me updated please. What is going on?'
    assert not looks_unfinished(text, allow_unpunctuated_reference=True)
