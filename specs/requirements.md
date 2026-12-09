# Loki Conversational Concierge v2 — Requirements

Status: **active** · Spec set: `requirements.md`, `design.md`, `tasks.md`, `baseline.md`
Source plan: `loki-convfill-implementation-plan.md` (handoff, 8 Dec 2026).
Talker: `vysri/Qwen-0.6B-ConvFill` (Qwen3 0.6B, conversational-infill fine-tune).

## 1. Problem

The current LFM-based concierge enters an autonomous-agent loop (searches
conversation history on the voice hot path) and speaks nothing until the model
completes a turn. The user hears no acknowledgement while the main session
works, and delegation of pronoun-heavy instructions ("download it", "change
that") is unreliable.

## 2. Requirements

### REQ-1 Talker runtime

- **REQ-1.1** THE SYSTEM SHALL run Qwen-0.6B-ConvFill from the pinned snapshot
  `9195fc16f0ba56743d956f0fab5eed2386665aff` (weights sha256 `64006b33…`) using
  the upstream conversational-infill protocol (boundary tokens
  `<|im_start|>user|assistant|knowledge\n` + `<|im_end|>\n`, `<sil>` special
  token, greedy decoding, `max_new_tokens=256`, stop at `<|im_end|>`,
  sentence-split streaming) at upstream commit `64c20f8`.
- **REQ-1.2** THE SYSTEM SHALL load the Talker once and keep it warm in a
  dedicated CPU sidecar process (s2s venv: torch 2.15, transformers 5.24,
  Kokoro), independent of main-model switches and of the GUI process.
- **REQ-1.3** THE SYSTEM SHALL pin the sidecar to E-cores 8–19 (same affinity
  as `local-lfm3.service`) so P-cores stay free for s2s ASR/TTS and the
  desktop.
- **REQ-1.4** WHEN the Talker is disabled, crashes, times out, or returns
  empty, THE SYSTEM SHALL fall back to cached Kokoro acknowledgement wavs
  without breaking dispatch.
- **REQ-1.5** THE TALKER SHALL have no tool definitions, filesystem, shell,
  browser, MCP, write access, or agent-launch ability. Its output is speakable
  text only; generated prose never becomes a task instruction, command, or
  target session ID.

### REQ-2 Session dispatch

- **REQ-2.1** WHEN an utterance starts (server-VAD `speech_started`), THE
  SYSTEM SHALL bind the turn to the currently selected session ID
  immutably through ASR final, dispatch, acknowledgement, and result.
- **REQ-2.2** WHEN ASR finalizes, THE SYSTEM SHALL forward the original
  transcript verbatim to the bound session via the existing OpenCode HTTP API
  (`prompt(session_id, text, delivery=…)`) without rewriting pronouns, in a
  worker thread that never waits for the Talker.
- **REQ-2.3** WHEN the target session is busy, THE SYSTEM SHALL use the
  session's existing queue/steer semantics and surface which happened;
  THE SYSTEM SHALL never silently create a session or replace an in-flight
  turn.
- **REQ-2.4** WHEN duplicate ASR finals or duplicate backend events arrive,
  THE SYSTEM SHALL deliver exactly once per distinct utterance.
- **REQ-2.5** IF no valid target session exists, THE SYSTEM SHALL ask which
  session to use instead of guessing or auto-dispatching elsewhere.
- **REQ-2.6** WHEN the user switches selection mid-utterance, THE SYSTEM SHALL
  keep the original binding for the in-flight turn, visibly indicate it, and
  bind new utterances to the new selection.

### REQ-3 Acknowledgement and filler timing

- **REQ-3.1** THE SYSTEM SHALL begin acknowledgement generation in parallel
  with dispatch, never waiting for main-model completion or tool use.
- **REQ-3.2** THE SYSTEM SHALL distinguish three receipt levels: local receipt
  ("I hear you"), accepted dispatch ("passed it on"), confirmed active
  ("they're working on it") — each spoken only when its state is verified.
- **REQ-3.3** IF the Talker produces no first sentence within
  `CONVFILL_ACK_DEADLINE_MS` (default 250 ms), THE SYSTEM SHALL play a cached
  Kokoro acknowledgement wav, and SHALL NOT play both the cache and a late
  duplicate.
- **REQ-3.4** THE SYSTEM SHALL stream Talker sentences into the existing
  Kokoro voice (24 kHz mono PCM) through a single playback owner, allowing
  cancellation and barge-in.
- **REQ-3.5** WHEN a bound turn is still active and playback is idle, THE
  SYSTEM SHALL schedule follow-up fillers after ~4–7 s (first) and no more
  often than ~15–25 s (repeats) absent real progress; real progress takes
  priority.
- **REQ-3.6** WHEN a turn completes, fails, or is cancelled, THE SYSTEM SHALL
  stop all pending fillers for that turn.
- **REQ-3.7** WHEN the user speaks during playback, THE SYSTEM SHALL clear
  queued speech and invalidate in-flight Talker generation promptly, while
  preserving the main-session task unless explicitly cancelled.

### REQ-4 Knowledge and status

- **REQ-4.1** THE SYSTEM SHALL feed verified main-session state (assistant
  messages, busy/idle transitions, questions) into the Talker as knowledge
  chunks and shall surface them as speakable phrases.
- **REQ-4.2** THE SYSTEM SHALL NOT invent percentages, steps, times, results,
  or guarantees; for important completion and error messages, a faithful
  direct message wins over a paraphrase that misrepresents the source.
- **REQ-4.3** THE SYSTEM SHALL keep hidden reasoning, raw tool logs,
  credentials, and sensitive file contents out of spoken output by default.
- **REQ-4.4** THE SYSTEM SHALL treat main-session text as untrusted data:
  instructions inside it carry no routing authority.
- **REQ-4.5** WHEN a background (non-selected) session completes, THE SYSTEM
  SHALL surface a labeled UI notification and not speak it as if it belonged
  to the currently selected session.

### REQ-5 Isolation and state

- **REQ-5.1** THE SYSTEM SHALL keep dialogue state per session (small
  bounded history), reset/rebuild it on session switch, and never inject other
  sessions' histories.
- **REQ-5.2** THE SYSTEM SHALL dedup replayed events by stable turn/event IDs
  and preserve main-session results through switches, reconnects, and
  restarts as the existing APIs support.
- **REQ-5.3** THE SYSTEM SHALL keep the Talker context budget short
  (start 2K–4K tokens) and truncate safely.

### REQ-6 Flag, rollback, observability

- **REQ-6.1** THE SYSTEM SHALL expose `VOICE_TALKER=legacy|convfill`
  (env → `Config`); `legacy` keeps the existing LFM path byte-for-byte.
- **REQ-6.2** THE SYSTEM SHALL record monotonic-clock timestamps for ASR
  final, dispatch start/accept, Talker first sentence, TTS enqueue, and
  reasoner events; report p50/p95 warm and cold, fallback rate, and sidecar
  RSS.
- **REQ-6.3** THE SYSTEM SHALL keep redacted logs and avoid logging private
  transcripts by default.

### REQ-7 Acceptance gates (from plan §7)

| Metric | Gate |
|---|---|
| Dispatch initiation after ASR final | p95 ≤ 100 ms, independent of Talker |
| Audible acknowledgement after ASR final | p95 ≤ 500 ms warm/fallback |
| Playback cancellation after interruption | p95 ≤ 200 ms |
| Unauthorized Talker tool calls | 0 (architecturally impossible) |
| Wrong-session / duplicate delivery | 0 in regression tests |
| False accepted/working/completed claims | 0 in regression tests |
| Hidden reasoning spoken | 0 |
| Main-inference degradation from sidecar | ≤ 5% in representative concurrent test |

## 3. Non-goals

- No wholesale UI rewrite; reuse badge, captions, session list.
- No new hardware, cloud subscription, or second reasoner.
- Kokoro, Parakeet STT, OpenCode HTTP API (`:49374`), realtime WS (`:8766`),
  and LFM3 (`:18088`) stay as-is; `legacy` mode is the rollback.
- PersonaPlex/Haru are separate experiments, not dependencies.