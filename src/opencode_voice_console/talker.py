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
from typing import Any, Callable

import requests

from .prompts import sanitize_for_speech


@dataclass
class Turn:
    """One voice utterance, bound immutably to one session."""

    turn_id: str
    session_id: str
    title: str
    started: float = field(default_factory=time.monotonic)
    sent_ms: int = 0
    prompt_id: str = ""
    dead: bool = False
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

    def iter_thought(self, turn_id: str, thought: str, voice: str, lang: str, speed: float):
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

    def thought(self, turn_id: str, thought: str, voice: str, lang: str, speed: float):
        """Collect all fragments of one knowledge call (list or None)."""
        items = list(self.iter_thought(turn_id, thought, voice, lang, speed))
        return items or None

    def commit(self, turn_id: str) -> dict | None:
        return self._post("/turn/commit", {"turn_id": turn_id})

    def cancel(self, turn_id: str) -> bool:
        data = self._post("/turn/cancel", {"turn_id": turn_id})
        return bool(data and data.get("cancelled"))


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

    def _record_turn(self, turn: Turn) -> None:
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
                self.talker.cancel(previous.turn_id)
            turn = Turn(
                turn_id=uuid.uuid4().hex,
                session_id=str(session.id),
                title=str(session.title),
            )
            self.current = turn
            return turn

    def on_session_change(self) -> None:
        """Selection switched: invalidate in-flight Talker generation."""
        with self._lock:
            turn = self.current
        if turn is not None:
            turn.dead = True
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
        key = " ".join(text.lower().split())
        now = time.monotonic()
        if key == self._last_final_key and now - self._last_final_ts < self.dedup_window_s:
            return  # duplicate ASR final (REQ-2.4)
        self._last_final_key = key
        self._last_final_ts = now
        turn.t_asr_final = now
        self._emit(turn, "user.final", text)

        # Register the turn with the sidecar so /turn/thought can resolve it.
        # The sidecar hands out its own turn ids; adopt the one it returns.
        started = self.talker.turn_start(turn.session_id, text)
        if started:
            turn.turn_id = started

        ctx = _Ctx(
            voice=voice,
            lang=lang,
            speed=speed,
            playback_active=playback_active,
            play_pcm=play_pcm,
            play_cache=play_cache,
        )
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
        delivery = "steer" if session.busy else "queue"
        try:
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

    # -- acknowledgement (250 ms deadline, cached fallback) --------------

    def _run_ack(self, turn: Turn, ctx: _Ctx) -> None:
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
        if item.get("type") == "done":
            turn.stats = dict(item)
            return
        pcm_b64 = item.get("pcm_b64")
        if not pcm_b64:
            return
        try:
            ctx.play_pcm(base64.b64decode(pcm_b64))
        except Exception:  # noqa: BLE001 - a broken fragment must not kill the turn
            pass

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
        while turn.sent_ms == 0 and not turn.dead and time.monotonic() < deadline:
            time.sleep(0.1)
        if turn.dispatch_failed:
            return
        while not turn.dead:
            time.sleep(1.0)
            if turn.dead:
                break
            try:
                session = self.client.get_session(turn.session_id)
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
                    self._emit(turn, "reasoner.completed", response)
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
        thought = sanitize_for_speech(str(thought_text or ""), limit=600)
        if not thought:
            return
        # sanitize_for_speech strips ">" as markdown punctuation, which would
        # break the <sil> sentinel; restore it so the sidecar sees the one
        # special token the model was warmed up with.
        if thought.strip() in ("<sil", "<sil>"):
            thought = "<sil>"
        items = self.talker.thought(
            turn.turn_id, thought, ctx.voice, ctx.lang, ctx.speed
        )
        for item in items or []:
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