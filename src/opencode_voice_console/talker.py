"""ConvFill turn coordination on the console side.

Two pieces:

- ``TalkerClient`` — thin HTTP client for the ``convfill-talker`` sidecar
  (warm HF ConvFill + Kokoro). Degrades to ``None`` when the sidecar is down;
  forwarding never depends on it (REQ-1.4).
- ``TurnCoordinator`` — owns the voice-turn lifecycle for ``convfill`` mode:
  immutable session binding at speech start, verbatim dispatch to the bound
  session, duplicate-final dedup, the 250 ms acknowledgement deadline with
  cached-Kokoro fallback, filler scheduling while the session works, and
  verified progress/completion events (REQ-2.x / 3.x).
"""

from __future__ import annotations

import base64
import json
import math
import queue
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Iterator

import requests

from .pending_prompts import answer_for, is_voice_answerable, spoken_prompt
from .prompts import sanitize_for_speech, spoken_gist


@dataclass
class Turn:
    """One voice utterance, bound immutably to one session."""

    turn_id: str
    session_id: str
    title: str
    started: float = field(default_factory=time.monotonic)
    sent_ms: int = 0
    prompt_id: str = ""
    dead: bool = False  # invalid input binding, not worker cancellation
    audio_cancelled: bool = False
    submitted: bool = False
    dispatch_failed: bool = False
    ack_source: str = ""  # "talker" | "cache"
    filler_count: int = 0
    # Monotonic latency marks (REQ-6.2).
    t_asr_final: float = 0.0
    t_dispatch_start: float = 0.0
    t_dispatch_accept: float = 0.0
    t_first_fragment: float = 0.0
    stats: dict[str, Any] = field(default_factory=dict)


@dataclass
class _Ctx:
    voice: str
    lang: str
    speed: float
    playback_active: Callable[[], bool]
    play_pcm: Callable[[bytes], None]
    play_cache: Callable[[], None]


class TalkerClient:
    """HTTP client for the convfill-talker sidecar."""

    def __init__(self, base_url: str, *, timeout: float = 30.0) -> None:
        self.base_url = base_url.rstrip("/")
        self._timeout = timeout
        self._http = requests.Session()

    def health(self) -> dict | None:
        try:
            response = self._http.get(f"{self.base_url}/health", timeout=3)
            return response.json() if response.ok else None
        except requests.RequestException:
            return None

    def _post(self, path: str, payload: dict) -> dict | None:
        try:
            response = self._http.post(
                f"{self.base_url}{path}", json=payload, timeout=self._timeout
            )
            return response.json() if response.ok else None
        except requests.RequestException:
            return None

    def session_reset(self, session_id: str) -> bool:
        data = self._post("/session/reset", {"session_id": session_id})
        return bool(data and data.get("reset"))

    def turn_start(self, session_id: str, user_text: str) -> str | None:
        data = self._post(
            "/turn/start", {"session_id": session_id, "user_text": user_text}
        )
        return str(data["turn_id"]) if data and data.get("turn_id") else None

    def iter_thought(
        self, turn_id: str, thought: str, voice: str, lang: str, speed: float
    ) -> Iterator[dict[str, Any]]:
        """Stream sidecar fragments as NDJSON lines arrive.

        Yields dicts: ``{"type": "fragment", "text": ..., "pcm_b64": ...}``
        per sentence, then ``{"type": "done", ...}``. Returns nothing when
        the sidecar is unreachable (caller falls back to the cache).
        """
        try:
            with self._http.post(
                f"{self.base_url}/turn/thought",
                json={
                    "turn_id": turn_id,
                    "thought": thought,
                    "voice": voice,
                    "lang": lang,
                    "speed": speed,
                },
                stream=True,
                timeout=self._timeout,
            ) as response:
                if not response.ok:
                    return
                for line in response.iter_lines():
                    if not line:
                        continue
                    try:
                        yield json.loads(line)
                    except ValueError:
                        continue
        except requests.RequestException:
            return

    def commit(self, turn_id: str) -> dict | None:
        return self._post("/turn/commit", {"turn_id": turn_id})

    def cancel(self, turn_id: str) -> bool:
        data = self._post("/turn/cancel", {"turn_id": turn_id})
        return bool(data and data.get("cancelled"))


class SilentTalker(TalkerClient):
    """No sidecar: the voice model speaks for itself (Haru).

    The coordinator still dispatches, dedups and watches the session; every
    talker call is a no-op, so acks and fillers stay silent.
    """

    def __init__(self) -> None:
        super().__init__("")

    def health(self) -> dict | None:
        return None

    def _post(self, path: str, payload: dict) -> dict | None:
        del path, payload
        return None

    def iter_thought(
        self, turn_id: str, thought: str, voice: str, lang: str, speed: float
    ) -> Iterator[dict[str, Any]]:
        del turn_id, thought, voice, lang, speed
        yield from ()


class HaruReadbackTalker(SilentTalker):
    """Reads the gist of each finished OpenCode reply aloud.

    Haru cannot be told anything mid-call, so the session's answer is
    spoken by a synthesis server instead, played as it streams in.
    """

    CHUNK_BYTES = 24000  # 0.5 s of 24 kHz int16

    def __init__(self, speech_url: str, voice: str, *, timeout: float = 60.0) -> None:
        super().__init__()
        self._speech_url = speech_url.rstrip("/") + "/v1/audio/speech"
        self._voice = voice
        self._timeout = timeout
        self._stream_lock = threading.Lock()
        self._cancelled: set[str] = set()
        self._responses: dict[str, requests.Response] = {}

    def cancel(self, turn_id: str) -> bool:
        with self._stream_lock:
            self._cancelled.add(turn_id)
            response = self._responses.get(turn_id)
        if response is not None:
            # Closing a socket may block; never do it on the Qt event thread.
            threading.Thread(target=response.close, daemon=True, name="tts-cancel").start()
        return True

    def iter_thought(
        self, turn_id: str, thought: str, voice: str, lang: str, speed: float
    ) -> Iterator[dict[str, Any]]:
        del voice, lang, speed
        with self._stream_lock:
            if turn_id in self._cancelled:
                return
        if thought == "<sil>":
            return
        text = spoken_gist(thought)
        if not text:
            return
        try:
            response = self._http.post(
                self._speech_url,
                json={
                    "input": text,
                    "voice": self._voice,
                    "language": "en",
                    "response_format": "pcm",
                },
                stream=True,
                timeout=self._timeout,
            )
        except requests.RequestException as exc:
            print(f"[readback] speech failed: {exc}", file=sys.stderr, flush=True)
            return
        with self._stream_lock:
            self._responses[turn_id] = response
            cancelled = turn_id in self._cancelled
        if cancelled:
            response.close()
            with self._stream_lock:
                self._responses.pop(turn_id, None)
            return
        yield from self._read_response(turn_id, response, text)

    def _read_response(
        self, turn_id: str, response: requests.Response, text: str
    ) -> Iterator[dict[str, Any]]:
        try:
            with response:
                yield from self._read_chunks(turn_id, response, text)
        finally:
            with self._stream_lock:
                self._responses.pop(turn_id, None)
                self._cancelled.discard(turn_id)

    def _read_chunks(
        self, turn_id: str, response: requests.Response, text: str
    ) -> Iterator[dict[str, Any]]:
        if not response.ok:
            print(
                f"[readback] speech {response.status_code}: {response.text[:200]}",
                file=sys.stderr,
                flush=True,
            )
            return
        label = text
        pending = b""
        try:
            for chunk in response.iter_content(self.CHUNK_BYTES):
                with self._stream_lock:
                    if turn_id in self._cancelled:
                        return
                pending += chunk
                whole = len(pending) - len(pending) % 2
                if not whole:
                    continue
                pcm, pending = pending[:whole], pending[whole:]
                yield {
                    "type": "fragment",
                    "text": label,
                    "pcm_b64": base64.b64encode(pcm).decode("ascii"),
                }
                label = ""
        except requests.RequestException as exc:
            print(f"[readback] speech stream broke: {exc}", file=sys.stderr, flush=True)


class TurnCoordinator:
    """Binds utterances to sessions and coordinates dispatch + speech."""

    def __init__(
        self,
        client: Any,  # OpenCodeClient (kept loose for tests)
        talker: TalkerClient,
        *,
        first_filler_ms: int = 5000,
        repeat_filler_ms: int = 20000,
        ack_deadline_ms: int = 250,
        dedup_window_s: float = 2.0,
        progress_relay: bool = False,
        ui_events: "queue.Queue[dict[str, Any]] | None" = None,
    ) -> None:
        self.client = client
        self.talker = talker
        self.first_filler_s = max(1.0, first_filler_ms / 1000)
        self.repeat_filler_s = max(1.0, repeat_filler_ms / 1000)
        self.ack_deadline_s = max(0.0, ack_deadline_ms / 1000)
        self.dedup_window_s = dedup_window_s
        # When False (default) intermediate assistant messages are shown as
        # events but NOT spoken; only the final result is read aloud.
        self.progress_relay = progress_relay
        self.ui_events = ui_events
        self.current: Turn | None = None
        self._last_final_key = ""
        self._last_final_ts = 0.0
        self._lock = threading.Lock()
        self._sequence = 0
        self._latencies: list[dict[str, Any]] = []
        # The OpenCode question/permission the next utterance answers, and
        # every prompt already read aloud (each is announced once).
        self._pending: dict[str, Any] | None = None
        self._announced: set[str] = set()

    # -- lifecycle -----------------------------------------------------

    def reset_session(self, session_id: str) -> bool:
        """Reset the sidecar dialogue state for one session (W2-B2)."""
        try:
            return bool(self.talker.session_reset(session_id))
        except Exception:  # noqa: BLE001 - a failed reset must not block a switch
            return False

    # -- latency instrumentation (W2-D2) --------------------------------

    def latency_report(self) -> dict[str, Any]:
        """p50/p95 of the recorded turn latencies, plus fallback rate."""
        with self._lock:
            samples = list(self._latencies)
        if not samples:
            return {"turns": 0}

        def pct(values: list[float], q: float) -> float:
            if not values:
                return 0.0
            ordered = sorted(values)
            idx = max(0, min(len(ordered) - 1, math.ceil(q * len(ordered)) - 1))
            return round(ordered[idx], 1)

        dispatch = [s["dispatch_ms"] for s in samples if s.get("dispatch_ms") is not None]
        # Audible-ack latency covers both sources: talker first fragment and
        # cached-Kokoro fallback (both set t_first_fragment).
        acks = [s["ack_ms"] for s in samples if s.get("ack_ms") is not None]
        cache_acks = sum(1 for s in samples if s.get("ack_source") == "cache")
        totals = [s["total_ms"] for s in samples if s.get("total_ms") is not None]
        fillers = [s.get("fillers", 0) for s in samples]
        return {
            "turns": len(samples),
            "dispatch_ms_p50": pct(dispatch, 0.50),
            "dispatch_ms_p95": pct(dispatch, 0.95),
            "ack_ms_p50": pct(acks, 0.50),
            "ack_ms_p95": pct(acks, 0.95),
            "ack_cache_count": cache_acks,
            "ack_cache_rate": round(cache_acks / len(samples), 3),
            "total_ms_p50": pct(totals, 0.50),
            "total_ms_p95": pct(totals, 0.95),
            "fillers_avg": round(sum(fillers) / len(fillers), 2) if fillers else 0.0,
        }

    def _record_turn(self, turn: Turn) -> dict[str, Any]:
        now = time.monotonic()
        sample: dict[str, Any] = {
            "turn_id": turn.turn_id,
            "session_id": turn.session_id,
            "ack_source": turn.ack_source,
            "fillers": turn.filler_count,
            "dispatch_failed": turn.dispatch_failed,
        }
        if turn.t_asr_final:
            if turn.t_dispatch_accept:
                sample["dispatch_ms"] = round(
                    (turn.t_dispatch_accept - turn.t_asr_final) * 1000, 1
                )
            if turn.t_first_fragment:
                sample["ack_ms"] = round(
                    (turn.t_first_fragment - turn.t_asr_final) * 1000, 1
                )
            sample["total_ms"] = round((now - turn.t_asr_final) * 1000, 1)
        with self._lock:
            self._latencies.append(sample)
            # Bound memory: keep the most recent 500 turns.
            if len(self._latencies) > 500:
                del self._latencies[: len(self._latencies) - 500]
        return sample

    def begin_utterance(self, session: Any) -> Turn | None:
        """Bind a new turn to the currently selected session (REQ-2.1)."""
        if session is None:
            return None
        with self._lock:
            previous = self.current
            if previous is not None:
                previous.dead = True
                previous.audio_cancelled = True
            turn = Turn(
                turn_id=uuid.uuid4().hex,
                session_id=str(session.id),
                title=str(session.title),
            )
            self.current = turn
        if previous is not None:
            self.talker.cancel(previous.turn_id)
        return turn

    def on_session_change(self) -> None:
        """Invalidate input/audio, but keep submitted worker watchers alive."""
        with self._lock:
            turn = self.current
            self._pending = None
            if turn is not None:
                turn.dead = True
                turn.audio_cancelled = True
        if turn is not None:
            self.talker.cancel(turn.turn_id)

    def on_user_final(
        self,
        turn: Turn,
        text: str,
        *,
        voice: str = "bm_george",
        lang: str = "b",
        speed: float = 1.0,
        playback_active: Callable[[], bool] = lambda: False,
        play_pcm: Callable[[bytes], None] = lambda pcm: None,
        play_cache: Callable[[], None] = lambda: None,
    ) -> None:
        text = (text or "").strip()
        if not text:
            return
        key = f"{turn.session_id}:" + " ".join(text.lower().split())
        now = time.monotonic()
        with self._lock:
            if turn.dead or turn.submitted:
                return
            if key == self._last_final_key and now - self._last_final_ts < self.dedup_window_s:
                return
            self._last_final_key = key
            self._last_final_ts = now
            turn.submitted = True
            turn.t_asr_final = now
        self._emit(turn, "user.final", text)
        ctx = _Ctx(
            voice=voice,
            lang=lang,
            speed=speed,
            playback_active=playback_active,
            play_pcm=play_pcm,
            play_cache=play_cache,
        )
        try:
            prompt = self._prompt_awaiting(turn.session_id)
        except RuntimeError as exc:
            turn.dispatch_failed = True
            self._emit(turn, "dispatch.failed", str(exc))
            return
        if prompt is not None:
            threading.Thread(
                target=self._answer_prompt,
                args=(turn, prompt, text, ctx),
                daemon=True,
                name="answer",
            ).start()
            return

        # Register the turn with the sidecar so /turn/thought can resolve it.
        # The sidecar hands out its own turn ids; adopt the one it returns.
        started = self.talker.turn_start(turn.session_id, text)
        if started:
            turn.turn_id = started

        threading.Thread(
            target=self._dispatch, args=(turn, text), daemon=True, name="dispatch"
        ).start()
        threading.Thread(
            target=self._run_ack, args=(turn, ctx), daemon=True, name="ack"
        ).start()
        threading.Thread(
            target=self._run_watch, args=(turn, ctx), daemon=True, name="watch"
        ).start()

    # -- dispatch ------------------------------------------------------

    def _dispatch(self, turn: Turn, text: str) -> None:
        turn.t_dispatch_start = time.monotonic()
        self._emit(turn, "dispatch.pending", text)
        try:
            session = self.client.get_session(turn.session_id)
        except Exception as exc:  # noqa: BLE001 - honest failure (REQ-2.3)
            self._emit(turn, "dispatch.failed", f"{type(exc).__name__}: {exc}")
            turn.dispatch_failed = True
            return
        if turn.dead:
            turn.dispatch_failed = True
            return
        delivery = "steer" if session.busy else "queue"
        try:
            if hasattr(self.client, "request_result"):
                sent = self.client.prompt(session.id, text, delivery="queue",
                                          message_id="msg_" + turn.turn_id)
            else:
                sent = self.client.prompt(session.id, text, delivery=delivery)
        except Exception as exc:  # noqa: BLE001
            self._emit(turn, "dispatch.failed", f"{type(exc).__name__}: {exc}")
            turn.dispatch_failed = True
            return
        prompt_id = str(sent.get("id") or "")
        created = int((sent.get("time") or {}).get("created") or time.time() * 1000)
        turn.sent_ms = created
        turn.prompt_id = prompt_id
        turn.t_dispatch_accept = time.monotonic()
        queued = bool(session.busy) and delivery == "queue"
        self._emit(
            turn,
            "dispatch.queued" if queued else "dispatch.accepted",
            "Queued behind the session's current work."
            if queued
            else "Sent to the session.",
        )
        if self.ui_events is not None:
            self.ui_events.put(
                {
                    "type": "sent",
                    "session_id": session.id,
                    "title": session.title,
                    "sent_ms": created,
                    "prompt_id": prompt_id,
                }
            )

    # -- OpenCode questions and permission requests ----------------------

    def _check_prompts(self, turn: Turn, ctx: _Ctx) -> None:
        """Read a newly pending question aloud and arm it for the next reply."""
        lister = getattr(self.client, "pending_prompts", None)
        if lister is None:
            return
        try:
            prompts = lister(turn.session_id)
        except Exception:  # noqa: BLE001 - transient API errors are retried
            return
        with self._lock:
            ids = {p["id"] for p in prompts}
            if (
                self._pending is not None
                and self._pending.get("sessionID") == turn.session_id
                and self._pending["id"] not in ids
            ):
                self._pending = None  # answered on screen
            fresh = [p for p in prompts if p["id"] not in self._announced]
            if not fresh:
                return
            prompt = fresh[0]
            self._announced.add(prompt["id"])
            if is_voice_answerable(prompt):
                self._pending = prompt
        self._say_prompt(turn, prompt, ctx)

    def _prompt_awaiting(self, session_id: str) -> dict[str, Any] | None:
        """The prompt this utterance answers.

        A session waiting on a question can do nothing else, so a question
        that was pending before any watcher saw it is answered too.
        """
        lister = getattr(self.client, "pending_prompts", None)
        if lister is None:
            return None
        try:
            prompts = lister(session_id)
        except Exception as exc:
            raise RuntimeError("Cannot verify pending questions; nothing was sent.") from exc
        if not prompts:
            return None
        with self._lock:
            armed = self._pending
        if armed is None or armed.get("sessionID") != session_id:
            raise RuntimeError("Review the pending question before answering; nothing was sent.")
        matching = [p for p in prompts if p["id"] == armed["id"] and p == armed]
        if len(matching) != 1:
            raise RuntimeError("The pending question changed; review it again.")
        return matching[0]

    def _say_prompt(self, turn: Turn, prompt: dict[str, Any], ctx: _Ctx) -> None:
        text = spoken_prompt(prompt)
        self._emit(turn, "reasoner.question", text)
        self._feed_knowledge(turn, text, ctx)

    def _answer_prompt(
        self, turn: Turn, prompt: dict[str, Any], text: str, ctx: _Ctx
    ) -> None:
        if turn.dead or prompt.get("sessionID") != turn.session_id:
            return
        body = answer_for(prompt, text)
        if body is None:
            with self._lock:
                self._pending = prompt
            self._say_prompt(turn, prompt, ctx)
            return
        try:
            with self._lock:
                fresh = self.client.pending_prompts(turn.session_id)
                if turn.dead or prompt not in fresh or self._pending != prompt:
                    raise RuntimeError("Question is stale or no longer armed; nothing was answered.")
                self._pending = None
                self.client.reply_prompt(prompt, body)
        except Exception as exc:  # noqa: BLE001 - honest failure, prompt stays armed
            self._emit(turn, "dispatch.failed", f"{type(exc).__name__}: {exc}")
            turn.dispatch_failed = True
            return
        with self._lock:
            if self._pending is prompt:
                self._pending = None
        turn.sent_ms = int(time.time() * 1000)
        turn.t_dispatch_accept = time.monotonic()
        self._emit(turn, "prompt.answered", json.dumps(body))
        # Accepted task watchers survive the answer utterance. Do not start a
        # second uncorrelated watcher for a permission/form reply.

    # -- acknowledgement (250 ms deadline, cached fallback) --------------

    def _run_ack(self, turn: Turn, ctx: _Ctx) -> None:
        while not turn.t_dispatch_accept:
            if turn.dead or turn.dispatch_failed:
                return
            time.sleep(0.01)
        if turn.audio_cancelled:
            return
        collected: "queue.Queue[Any]" = queue.Queue()

        def pump() -> None:
            for item in self.talker.iter_thought(
                turn.turn_id, "<sil>", ctx.voice, ctx.lang, ctx.speed
            ):
                collected.put(item)
            collected.put(None)

        threading.Thread(target=pump, daemon=True, name="ack-pump").start()
        try:
            first = collected.get(timeout=self.ack_deadline_s)
        except queue.Empty:
            first = None
        if turn.audio_cancelled:
            return
        if first is None:
            turn.ack_source = "cache"
            # The cache wav starts playing synchronously here, so this is the
            # audible-ack moment for the fallback path too (REQ-6.2).
            turn.t_first_fragment = time.monotonic()
            ctx.play_cache()
            # Drain whatever is already queued without playing duplicates;
            # get_nowait so a finished pump cannot hang this thread.
            while True:
                try:
                    item = collected.get_nowait()
                except queue.Empty:
                    break
                if item is not None and item.get("type") == "done":
                    turn.stats = dict(item)
            return
        turn.ack_source = "talker"
        turn.t_first_fragment = time.monotonic()
        self._play_item(first, turn, ctx)
        while True:
            item = collected.get()
            if item is None:
                break
            self._play_item(item, turn, ctx)

    def _play_item(self, item: dict, turn: Turn, ctx: _Ctx) -> None:
        if turn.audio_cancelled:
            return
        if item.get("type") == "done":
            turn.stats = dict(item)
            return
        pcm_b64 = item.get("pcm_b64")
        if not pcm_b64:
            return
        try:
            ctx.play_pcm(base64.b64decode(pcm_b64))
        except Exception:  # noqa: BLE001 - a broken fragment must not kill the turn
            return
        if item.get("text"):
            self._emit(turn, "talker.spoken", str(item["text"]))

    # -- progress watching and fillers -----------------------------------

    def _run_watch(self, turn: Turn, ctx: _Ctx) -> None:
        seen: set[str] = set()
        seen_texts: set[str] = set()
        last_progress = time.monotonic()
        last_filler = 0.0
        idle_strikes = 0
        last_text = ""
        # Wait for the dispatch to land so sent_ms is meaningful.
        deadline = time.monotonic() + 15.0
        while not turn.sent_ms and not turn.dispatch_failed and time.monotonic() < deadline:
            time.sleep(0.1)
        if turn.dispatch_failed or not turn.sent_ms:
            return
        # Accepted work outlives mic turns and selection changes.
        while True:
            time.sleep(1.0)
            try:
                session = self.client.get_session(turn.session_id)
                if hasattr(self.client, "request_result"):
                    outcome = self.client.request_result(turn.session_id, turn.prompt_id)
                    self._check_prompts(turn, ctx)
                    if outcome["state"] in {"done", "error", "ambiguous", "unresolved"}:
                        text = outcome.get("text", "")
                        self._emit(turn, "reasoner.completed" if outcome["state"] == "done" else "dispatch.failed", text)
                        if outcome["state"] == "done" and text:
                            self._feed_knowledge(turn, text, ctx)
                        return
                    continue
                messages = self.client.messages(
                    turn.session_id, limit=60, message_type="assistant"
                )
            except Exception:  # noqa: BLE001 - transient API errors are retried
                continue
            fresh = [
                m
                for m in messages
                if m.completed
                and m.text
                and m.created >= turn.sent_ms - 1000
                and m.id not in seen
            ]
            # Replay dedup: the same text under a fresh id (re-polled or
            # re-sent message) must not be announced twice.
            deduped = []
            for message in sorted(fresh, key=lambda m: m.created):
                key = " ".join(message.text.split()).lower()
                if key in seen_texts:
                    continue
                seen_texts.add(key)
                deduped.append(message)
            for message in deduped:
                seen.add(message.id)
                last_progress = time.monotonic()
                idle_strikes = 0
                last_text = message.text
                self._emit(turn, "reasoner.progress", message.text)
                if self.progress_relay:
                    self._feed_knowledge(turn, message.text, ctx)
            if session.busy:
                self._check_prompts(turn, ctx)
                now = time.monotonic()
                if (
                    now - last_progress >= self.first_filler_s
                    and now - last_filler >= self.repeat_filler_s
                    and not ctx.playback_active()
                ):
                    last_filler = now
                    turn.filler_count += 1
                    self._feed_knowledge(turn, "<sil>", ctx)
            else:
                idle_strikes += 1
                if fresh or idle_strikes >= 3:
                    # With the progress relay off, speak the final result
                    # here — the only mid-turn speech is the ack and
                    # scheduled fillers (must run BEFORE the commit, which
                    # retires the sidecar turn).
                    if not self.progress_relay and last_text:
                        self._feed_knowledge(turn, last_text, ctx)
                    committed = self.talker.commit(turn.turn_id)
                    response = str((committed or {}).get("response") or "")
                    self._emit(turn, "reasoner.completed", last_text or response)
                    sample = self._record_turn(turn)
                    report = self.latency_report()
                    print(
                        f"[voice-stats] turn dispatch={sample.get('dispatch_ms')}ms "
                        f"ack={sample.get('ack_ms')}ms({turn.ack_source}) "
                        f"fillers={turn.filler_count} | "
                        f"p50/p95 dispatch={report['dispatch_ms_p50']}/"
                        f"{report['dispatch_ms_p95']}ms "
                        f"ack={report['ack_ms_p50']}/"
                        f"{report['ack_ms_p95']}ms "
                        f"cache_rate={report['ack_cache_rate']}",
                        file=sys.stderr,
                        flush=True,
                    )
                    break

    def _feed_knowledge(self, turn: Turn, thought_text: str, ctx: _Ctx) -> None:
        if turn.audio_cancelled:
            return
        thought = sanitize_for_speech(str(thought_text or ""), limit=600)
        if not thought:
            return
        # sanitize_for_speech strips ">" as markdown punctuation, which would
        # break the <sil> sentinel; restore it so the sidecar sees the one
        # special token the model was warmed up with.
        if thought.strip() in ("<sil", "<sil>"):
            thought = "<sil>"
        for item in self.talker.iter_thought(
            turn.turn_id, thought, ctx.voice, ctx.lang, ctx.speed
        ):
            self._play_item(item, turn, ctx)

    # -- events -----------------------------------------------------------

    def _emit(self, turn: Turn, event_type: str, text: str = "") -> None:
        with self._lock:
            self._sequence += 1
            sequence = self._sequence
        event = {
            "eventId": uuid.uuid4().hex,
            "sessionId": turn.session_id,
            "sessionTitle": turn.title,
            "turnId": turn.turn_id,
            "sequence": sequence,
            "timestampMs": int(time.time() * 1000),
            "type": event_type,
            "text": text,
        }
        if self.ui_events is not None:
            self.ui_events.put({"type": "voice_event", "event": event})