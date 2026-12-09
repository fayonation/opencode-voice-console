# Loki Conversational Concierge v2 — Design

## 1. Process layout

```
opencode-voice-console (GUI, project .venv)
  ├── VoiceClient ──WS──▶ s2s-agent :8766
  │                        (Parakeet STT + Kokoro TTS + LFM3 responses API)
  │                        LFM3 llama-server :18088 (legacy Talker brain)
  ├── ToolExecutor ──HTTP──▶ OpenCode :49374 (sessions, prompt, events)
  └── TalkerClient ──HTTP──▶ convfill-talker :18090   [new sidecar]
                               ├── HF ConvFill 0.6B (CPU, transformers, warm)
                               ├── per-session DialogueStateManager state
                               └── Kokoro speaker (warm KPipeline, 24 kHz mono)
```

- **Sidecar** = `src/opencode_voice_console/talker_sidecar.py`, run by
  `scripts/convfill-sidecar.sh` under the s2s venv
  (`/home/fay/.venvs/s2s/bin/python`, torch 2.15.0+cu132, transformers
  5.24.1, kokoro). Managed by systemd user unit `convfill-talker.service`
  (`CPUAffinity=8-19`, `CUDA_VISIBLE_DEVICES=` empty — CPU by construction,
  mirroring `local-lfm3.service`).
- The sidecar owns the warm model + warm Kokoro pipeline; the GUI stays
  light and never loads torch.
- Model weights: snapshot dir
  `~/Models/store/huggingface/hub/models--vysri--Qwen-0.6B-ConvFill/snapshots/9195fc16…/`
  (config.json, tokenizer, chat_template.jinja, safetensors). Upstream code
  reference: `~/.agents/reference/conversational-infill` @ `64c20f8`.

## 2. Sidecar API (HTTP, JSON; stdlib `ThreadingHTTPServer`)

| Endpoint | Body | Returns |
|---|---|---|
| `GET /health` | — | `{ready, device, dtype, threads, warmup_ms, kokoro_ready, sessions}` |
| `POST /session/reset` | `{session_id}` | `{reset: true}` — drops that session's dialogue state |
| `POST /turn/start` | `{session_id, user_text}` | `{turn_id}` — records user turn, no generation |
| `POST /turn/thought` | `{turn_id, thought, voice, speed}` | chunked NDJSON: one `{"type":"fragment","text":…,"pcm_b64":…}` per sentence as it is generated+synthesized; ends with `{"type":"done", …stats}` |
| `POST /turn/commit` | `{turn_id}` | `{user_turn, response, thoughts}` — commits turn state (upstream `get_final_response_and_reset_turn_state`) |
| `POST /turn/cancel` | `{turn_id}` | `{cancelled: true}` — generation loop checks a cancel event between sentences |

Prompt format (upstream `TurnStateManager.build_prompt`, verbatim):

```
<|im_start|>user\n{user_turn}<|im_end|>\n
<|im_start|>assistant\n{response}<|im_end|>\n      (history pairs, oldest first)
<|im_start|>user\n{current_user_input}<|im_end|>\n
<|im_start|>assistant\n{response_1} {response_2} <|im_end|>\n   (if any)
<|im_start|>knowledge\n{thought}<|im_end|>\n
<|im_start|>assistant\n
```

- `thought` is a verified knowledge chunk or the literal `<sil>` (added
  special token; embeddings resized on load; upstream warmup = 8-token greedy
  generate).
- Generation: greedy, `max_new_tokens=256`, `top_p/top_k=None`,
  `pad_token_id` set; stop when `<|im_end|>` appears in the buffer;
  sentence-split on `(?:(?<=[.!?])|(?<=[.!?]["')\]]))\s+`.
- `inference_params.enable_thinking=false` is respected by construction (no
  thinking tokens are emitted by this base config).
- Kokoro synthesis per sentence: `KPipeline(lang_code=voice.lang,
  device="cpu")`, warm in-process; PCM = float32→int16 LE, 24 kHz mono,
  base64 in the NDJSON fragment.

## 3. Console-side modules

### 3.1 `talker.py` (new)

- `TalkerClient` — thin `requests` wrapper for the sidecar endpoints;
  `stream_thought(...)` yields `(text, pcm_bytes)` fragments with a socket
  deadline; every method degrades to `None` on connection error (REQ-1.4).
- `TurnCoordinator` — owns the turn lifecycle for `convfill` mode:
  - `begin_utterance(selected_session)` → `Turn(turn_id, session_id, title,
    sent_at)`; immutable binding snapshot (REQ-2.1).
  - `on_user_final(turn, text)` → dedup (same text within 2 s for the same
    binding → drop, REQ-2.4) → worker thread dispatches
    `client.prompt(session_id, text, delivery="steer" if busy else "queue")`
    → emits `dispatch.pending` → `dispatch.accepted|queued|failed` with
    `prompt_id`/`sourceMessageId`.
  - `watch(turn)` → progress loop (1 s tick): polls
    `latest_assistant_reply(session_id, after_ms=sent_ms)` and session
    busy state; new assistant text → knowledge chunk →
    `/turn/thought` → fragments played through `VoiceClient.play_pcm`;
    idle+reply → `/turn/commit`; busy & playback idle & no progress for
    `first_filler_ms` → `<sil>` filler, repeats ≥ `repeat_filler_ms`.
  - `cancel(turn)` → `/turn/cancel` + mark turn dead (REQ-3.6/3.7).
- Event contract (emitted into the existing `ui_events` queue, rendered in
  captions/status):

```json
{"type": "voice_event",
 "event": {"eventId": "…", "sessionId": "…", "turnId": "…", "sequence": 3,
           "timestampMs": 1733700000000,
           "type": "user.final|dispatch.pending|dispatch.accepted|dispatch.queued|dispatch.failed|reasoner.progress|reasoner.question|reasoner.completed|reasoner.failed|reasoner.cancelled",
           "text": "…", "sourceMessageId": "…"}}
```

### 3.2 `voice.py` (small change)

- `VoiceClient.play_pcm(pcm: bytes)` — appends Talker audio to the existing
  playback buffer (same 24 kHz mono format), so acks/fillers share the one
  playback owner and `speech_started` barge-in already clears them.

### 3.3 `ui.py` (wiring)

`convfill` branch in the voice-event handler:

| Event | Action |
|---|---|
| `speech_started` | `coordinator.begin_utterance(_main_session())`; if a turn is in flight, keep its binding (REQ-2.6) |
| `user` (ASR final) | `coordinator.on_user_final(turn, text)`; ack stream with 250 ms deadline → first fragment played, else cached `ensure_ack_phrases` wav via `play_preview` (only if no fragment arrived) |
| `select_session` / list change | `POST /session/reset` for the old session; new utterances bind to new selection |
| `done` / `response.done` | leave main-path status logic untouched |

`legacy` mode keeps today's code path unchanged (LFM3 tool-calling concierge).

## 4. Configuration

| Env | Default | Meaning |
|---|---|---|
| `VOICE_TALKER` | `legacy` | `legacy` \| `convfill` feature flag (REQ-6.1) |
| `CONVFILL_URL` | `http://127.0.0.1:18090` | sidecar base URL |
| `CONVFILL_ACK_DEADLINE_MS` | `250` | first-sentence budget before cached fallback |
| `CONVFILL_FIRST_FILLER_MS` | `5000` | first follow-up filler after ack |
| `CONVFILL_REPEAT_FILLER_MS` | `20000` | minimum repeat interval |
| `CONVFILL_THREADS` | `6` | torch intra-op threads in the sidecar |

## 5. Failure matrix (REQ-1.4 / plan §7)

| Failure | Behavior |
|---|---|
| Sidecar down at turn start | cached Kokoro ack; dispatch unaffected; status shows "Talker offline" |
| `/turn/thought` timeout/empty | cached ack (if not yet played); watcher retries knowledge on next tick |
| Talker emits garbage/leaked tokens | sentence splitter drops empties; `<|im_…|>` fragments stripped before TTS |
| Target session vanished | `dispatch.failed` event; honest failure, no redirect |
| Selection changed mid-turn | result stays tagged with original `sessionId`; UI labels it |
| Duplicate ASR final | 2 s dedup window per binding |

## 6. Latency instrumentation (REQ-6.2)

`voice_stats.py`-style monotonic timestamps recorded per turn:
`asr_final → dispatch_start → dispatch_accept → talker_first_sentence →
pcm_enqueued → cache_fallback(used?)`. Aggregated p50/p95 exposed via a
`GET`-able in-process summary and printed in the expanded window's status
line. Sidecar RSS via `/health`.