"""Native Loki voice loop on the proven CPU pipeline.

Same behavioural contract as the browser client: one utterance in, one
durable turn out, one audible authority. Microphone capture and playback live
in this process; recognition and synthesis run in the CPU engine child.
"""
from __future__ import annotations

import array
import io
import queue
import threading
import time
import uuid
import wave

SAMPLE_RATE = 16000
FRAME = 480  # 30 ms


def _to_float32(pcm16: bytes) -> bytes:
    samples = array.array("h")
    samples.frombytes(pcm16)
    floats = array.array("f", (value / 32768.0 for value in samples))
    return floats.tobytes()


def _rms(pcm16: bytes) -> float:
    samples = array.array("h")
    samples.frombytes(pcm16)
    if not samples:
        return 0.0
    total = sum(value * value for value in samples)
    return (total / len(samples)) ** 0.5 / 32768.0


class LocalVoice:
    def __init__(self, audio, backend, browser: str, events, session_getter,
                 voice: str = "bm_fable", speed: float = 1.0):
        self.audio = audio
        self.backend = backend
        self.browser = browser
        self.events = events
        self.session_getter = session_getter  # () -> (session_id, generation) | None
        self.voice = voice
        self.speed = speed
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._play: queue.Queue = queue.Queue()
        self._out_rate = 24000
        self._epoch = 0
        self._muted = False
        self._hex_busy = False
        self._stream = None
        self._inflight = 0.0

    # -- lifecycle -------------------------------------------------
    @property
    def running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="loki-local-voice", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self.hush()
        thread = self._thread
        if thread and thread.is_alive():
            thread.join(timeout=3)
        self._thread = None

    def set_muted(self, muted: bool) -> None:
        self._muted = bool(muted)

    def set_hex_busy(self, busy: bool) -> None:
        # Hex owns the microphone; stop speaking and stop capturing.
        self._hex_busy = bool(busy)
        if busy:
            self.hush()

    def hush(self) -> None:
        self._epoch += 1
        while True:
            try:
                self._play.get_nowait()
            except queue.Empty:
                break
        self.audio.cancel()

    cancel_response = hush

    def send_text(self, text: str) -> None:  # parity with socket talkers
        self.hush()

    # Session switches update the socket talkers' prompt; the local loop reads
    # the selected session live, so these are accepted and ignored.
    def set_instructions(self, text: str) -> None:
        self._instructions = text

    def set_card(self, card: str) -> None:
        self._card = card

    def log(self, message: str) -> None:
        pass

    # -- helpers ---------------------------------------------------
    def _emit(self, kind: str, **fields) -> None:
        self.events.put({"type": kind, **fields})

    def _capturing(self) -> bool:
        return not self._muted and not self._hex_busy

    def _say(self, text: str) -> None:
        text = " ".join(str(text or "").split())
        if not text or not self._capturing():
            return
        epoch = self._epoch
        try:
            wav = self.audio.speech(text[:900], self.speed, self.voice)
        except Exception as exc:
            self._emit("status", text=f"Speech unavailable: {exc}")
            return
        if epoch != self._epoch or not wav:
            return
        with wave.open(io.BytesIO(wav), "rb") as handle:
            self._out_rate = handle.getframerate()
            raw = handle.readframes(handle.getnframes())
        self._emit("assistant_start")
        self._emit("assistant", text=text)
        self._emit("status", text="Speaking…")
        if epoch != self._epoch:
            return
        self._play.put(raw)
        self._play.join()
        self._emit("done")
        if self.running:
            self._emit("status", text="Listening")

    def _play_loop(self) -> None:
        import sounddevice as sd
        while not self._stop.is_set():
            try:
                raw = self._play.get(timeout=.1)
            except queue.Empty:
                continue
            try:
                with sd.RawOutputStream(samplerate=self._out_rate, channels=1,
                                        dtype="int16") as out:
                    step = 960
                    for offset in range(0, len(raw), step):
                        if self._stop.is_set():
                            break
                        out.write(raw[offset:offset + step])
            except Exception as exc:
                self._emit("status", text=f"Playback failed: {exc}")
            finally:
                self._play.task_done()

    # -- main loop -------------------------------------------------
    def _run(self) -> None:
        import sounddevice as sd
        threading.Thread(target=self._play_loop, daemon=True).start()
        frames: queue.Queue = queue.Queue()
        try:
            def callback(indata, count, time_info, status):
                frames.put(bytes(indata))
            self._stream = sd.RawInputStream(samplerate=SAMPLE_RATE, channels=1,
                                             dtype="int16", blocksize=FRAME,
                                             callback=callback)
            with self._stream:
                if self._stop.is_set():
                    return
                self._emit("status", text="Listening")
                self._loop(frames)
        except Exception as exc:
            self._emit("status", text=f"Microphone unavailable: {exc}", error=True)
        finally:
            self._stream = None

    def _loop(self, frames: queue.Queue) -> None:
        preroll: list[bytes] = []
        preroll_bytes = 0
        clip: list[bytes] = []
        clip_bytes = 0
        silence = 0
        bound = None
        while not self._stop.is_set():
            try:
                block = frames.get(timeout=.2)
            except queue.Empty:
                continue
            if not self._capturing():
                preroll.clear(); preroll_bytes = 0
                clip.clear(); clip_bytes = 0
                bound = None
                continue
            voiced = _rms(block) > .012
            if bound is None:
                preroll.append(block)
                preroll_bytes += len(block)
                while preroll_bytes > 8000 and len(preroll) > 1:
                    preroll_bytes -= len(preroll.pop(0))
                if not voiced or preroll_bytes < 4096:
                    continue
                try:
                    speech = self.audio.has_speech(_to_float32(b"".join(preroll)))
                except Exception as exc:
                    self._emit("status", text=f"Speech check failed: {exc}")
                    preroll.clear(); preroll_bytes = 0
                    continue
                if not speech:
                    continue
                self.hush()  # barge-in: Loki stops when the person starts
                current = self.session_getter()
                if current is None:
                    continue
                bound = {"session": current[0], "generation": current[1],
                         "pending": self._one_pending(current[0])}
                clip = list(preroll)
                clip_bytes = preroll_bytes
                preroll = []
                preroll_bytes = 0
                silence = 0
                self._emit("speech_started")
                self._emit("status", text="Hearing you…")
                continue
            current = self.session_getter()
            if current is None or current[1] != bound["generation"]:
                clip.clear(); clip_bytes = 0; bound = None
                continue
            clip.append(block)
            clip_bytes += len(block)
            silence = 0 if voiced else silence + len(block)
            if silence >= SAMPLE_RATE * .7 and clip_bytes >= 8000:
                self._finish(bound, clip, force=False)
                clip.clear(); clip_bytes = 0; bound = None
            elif clip_bytes >= SAMPLE_RATE * 2 * 55:
                self._finish(bound, clip, force=True)
                clip.clear(); clip_bytes = 0; bound = None

    def _one_pending(self, session_id: str):
        try:
            pending = self.backend.pending(session_id)
        except Exception:
            return None
        return pending[0] if len(pending) == 1 else None

    def _finish(self, bound, clip, force=False) -> None:
        self._emit("status", text="Thinking…")
        try:
            result = self.audio.transcribe(_to_float32(b"".join(clip)), final=force)
        except Exception as exc:
            self._emit("status", text=f"Recognition failed: {exc}")
            self._emit("done")
            return
        text = str(result.get("text") or "").strip()
        if not result.get("complete") or not text or not self._capturing():
            self._emit("done")
            if self.running:
                self._emit("status", text="Listening")
            return
        if self._inflight and time.monotonic() < self._inflight:
            # Do not let a second action merge into the first execution.
            self._emit("status", text="Still working on the last request.")
            self._emit("done")
            return
        prompt = bound.get("pending")
        route = "answer" if prompt else "chat"
        payload = {"browser": self.browser, "session": bound["session"],
                   "generation": bound["generation"],
                   "turn_id": "dsk-" + uuid.uuid4().hex, "text": text, "route": route}
        if prompt:
            payload["prompt_id"] = prompt["id"]
            payload["fingerprint"] = prompt["fingerprint"]
        if route == "action":
            # A busy session merges queued inputs into one execution; wait for
            # the current run to finish so this request keeps its own result.
            deadline = time.monotonic() + 180
            while not self._stop.is_set() and time.monotonic() < deadline:
                try:
                    if not self.backend.state(bound["session"]).get("busy"):
                        break
                except Exception:
                    break
                self._emit("status", text="Waiting for the worker to finish…")
                time.sleep(2)
        self._emit("user", text=text)
        try:
            turn = self.backend.submit(**payload)
        except Exception as exc:
            # A changed question must never become a new worker instruction.
            self._emit("system", text=str(exc))
            self._emit("status", text=str(exc))
            self._emit("done")
            return
        self._watch(bound["session"], turn["id"])

    def _watch(self, session: str, turn_id: str) -> None:
        spoken = False
        deadline = time.monotonic() + 900
        self._inflight = deadline
        try:
            while not self._stop.is_set() and time.monotonic() < deadline:
                time.sleep(.8)
                try:
                    row = next((r for r in self.backend.history(session) if r["id"] == turn_id), None)
                except Exception:
                    continue
                if row is None:
                    continue
                state = row["state"]
                if state in ("error", "uncertain") and not spoken:
                    spoken = True
                    self._emit("status", text=row.get("result") or state)
                    return
                if state in ("done", "answered", "ambiguous") and row.get("result") and not spoken:
                    text = row["result"]
                    if row.get("route") == "action" and state in ("done", "ambiguous"):
                        gist = getattr(self.backend, "gist", None)
                        if gist is not None:
                            text = gist(session, turn_id, text)
                    spoken = True
                    self._say(text)
                    return
        finally:
            self._inflight = 0.0
