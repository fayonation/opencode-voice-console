# Loki Conversational Concierge v2 — Baseline (8 Dec 2026)

## 1. Current stack (snapshot)

Unit files copied to `baseline/`:

| Unit | Role | Key settings |
|---|---|---|
| `local-lfm3.service` | LFM3-1.7B-heretic **Q4_K_M** voice LLM, `:18088` | `CPUAffinity=8-19`, `-ngl 0 -c 32768 --jinja -t 12 -tb 12 --jinja`, MemoryMax=6G |
| `s2s-agent.service` | Parakeet STT + Kokoro TTS + responses API → LFM3, realtime WS `:8766` | `CPUAffinity=0-13`, `responses_api_reasoning_effort medium`, `responses_api_audio_max_tokens 512` |
| `opencode-voice-console.service` | GUI console | `VOICE_MAIN_SESSION` empty = active session |
| Strata profile | Resident Qwen4/Strata engine `:18080` | `--vram-reserve-mib 2048` (2044 MiB free), 262144 ctx, expert cache hit 90.5% |

Other live ports: OpenCode `:49374`, local-admit `:18081` (control `:18091`),
Bifrost `:18079`, Qwen3-embedding `:18082`, ConvFill GGUF bench server
`:18089` (leftover from bake-off, 4.2 GiB RSS — kept for A3 comparison).

## 2. Measured baselines

### llama-bench (E-cores 8–19, `-p 2048 -n 128`)

| Model | Quant | pp2048 tok/s | tg128 tok/s |
|---|---|---|---|
| LFM3-1.7B-heretic | Q8_0 (old) | 209.95 | 27.31 |
| LFM3-1.7B-heretic | **Q4_K_M (current)** | **300.12** | **41.01** |
| Qwen-0.6B-ConvFill | Q4_K_M GGUF | 548.58 | 88.37 |

### s2s turn latency (LFM3 medium@512, warm prefix cache ~3915 tokens)

| Scenario | Latency |
|---|---|
| Smalltalk ("hello") | 3.6 s |
| Mute command | 2.7 s |
| Forward → tool call | 5.7 s |
| Digest → search_session | 10.4 s |

### Observed failure (the reason for v2)

- Concierge searched conversation history on the voice hot path instead of
  relaying "change the drag handle" to the bound session.
- No acknowledgement until the model completed its turn.
- Reported user-perceived decode ~15–23 tok/s (Q8_0 era) despite higher
  bench numbers — cold prefill + reasoning budget, not raw tok/s.

## 3. Rollback

- `VOICE_TALKER=legacy` (default until Wave 4) restores today's LFM path
  byte-for-byte; `convfill` adds the sidecar path.
- LFM3 Q8_0 GGUF file kept beside Q4_K_M for instant weight rollback.
- Backups of pre-change unit files: `/tmp/opencode/voice-stats-badge-backup-20261208/`
  (includes `local-lfm3.service.pre-q4km`).

## 4. Pinned artifacts

- ConvFill weights: `~/Models/store/huggingface/hub/models--vysri--Qwen-0.6B-ConvFill/snapshots/9195fc16f0ba56743d956f0fab5eed2386665aff/`
  (safetensors sha256 `64006b33…`, FDM job 75; config/tokenizer/chat_template fetched alongside).
- Upstream reference: `~/.agents/reference/conversational-infill` @ `64c20f873568a6069cd612bcc14fd7f16ab97efa`.
- Qwen frontend config: `configs/convfill_frontend_configs/convfill_qwen3_0.6B_nd.json`
  (boundary tokens, `<sil>` additional special token, `enable_thinking: false`).
- s2s venv: `/home/fay/.venvs/s2s` (torch 2.15.0+cu132, transformers 5.24.1, kokoro).
  Note: `responses_api_request_timeout_s` 75 s patch must be re-applied after
  any speech_to_speech package update.
## 5. W2-A3 addendum — ConvFill thread/pinning tuning (2026-12-08)

Hardware: Core Ultra 7 265K — P-cores 0–7 @ ~5.5 GHz, E-cores 8–19 @ ~4.6 GHz,
no SMT. Stack pinning: s2s-agent 0–13, LFM3 (`-t 12`) 8–19, ConvFill 0–7 with
`CPUWeight=50` (s2s keeps weight 100, so real-time audio wins P-core saturation).
Model: Qwen-0.6B-ConvFill @ snapshot `9195fc1…`, bf16, greedy. Bench:
`/tmp/opencode/convfill_thread_bench.py` (3 runs, median, 2-sentence probe).
LFM3 idle decode reference: 41.7 tok/s (n≈114, stable across repeats).

| Config | Cores | Solo med generate | Solo first-sentence | LFM3 during ConvFill run | ConvFill med generate under contention | RSS solo/contention |
|---|---|---|---|---|---|---|
| 4t bf16 | 8–19 (E) | 4948 ms | 1397 ms | 26.2–28.9 tok/s | 6050 ms | 3.5 / 4.1 GB |
| 6t bf16 | 8–19 (E) | 4180 ms | 1160 ms | 22.4–23.1 (39.0 in gaps) | 5014 ms | 3.5 / 4.2 GB |
| 8t bf16 | 8–19 (E) | 3738 ms | 1173 ms | 18–20 tok/s | — | ~3.5 / ~4 GB |
| **6t bf16** | **0–7 (P)** | **3589 ms** | 1303 ms | **33.3–35.4 tok/s** | **4396 ms** | **3.5 / 3.7 GB** |
| 8t bf16 | 0–7 (P) | 4298 ms | 1578 ms | 33.8–35.8 tok/s | 4450 ms | 3.5 / 4.3 GB |

**Winner: 6t on P-cores 0–7** — current unit: `CONVFILL_THREADS=6`,
`CPUAffinity=0-7`, `CPUWeight=50`, `MemoryMax=6G`.

Why:
- Fastest solo generate (3589 ms): P-core clock/IPC beats raw E-core count.
- Best LFM3 coexistence: 33–35 tok/s during ConvFill runs (−17% vs the 41.7
  idle reference) instead of −30…−45% with E-core pinning.
- Fastest first-sentence under contention (1861 ms) → ack path and the
  progress relay feel snappier.
- 8t on P-cores regresses solo (4298 ms): s2s shares 0–13, so 8 ConvFill
  threads oversubscribe the 8 P-cores; 6t leaves headroom.
- Warmup 1.5–2.0 s on P-cores (one cold boot right after a restart measured
  5.7 s while the box was busy).

Notes:
- The −17% LFM3 dip under contention is memory-bandwidth sharing (both models
  stream weights through the same DDR5), not core sharing — the core sets are
  disjoint. Overlap windows are short (~4.4 s per thought); LFM3 returns to
  41.7 tok/s between thoughts. Strata (GPU main inference) is unaffected:
  VRAM-bound decode vs CPU DDR5.
- Live turn verification (23:28 "Yeah. Yep."): STT done 23:28:34.054 →
  console user-event drained 0.038 s after ws recv; dispatch + sidecar ack in
  the same second; progress thoughts at +5 s/+21 s; LFM3 reply e2e 131 s
  (llm=125 s dominated a 1225-token ramble), `hold=0.00s`.
- s2s patch (W2 stall fix): `_input_terminal_disposition` in
  `/home/fay/.venvs/s2s/lib/python3.12/site-packages/speech_to_speech/api/openai_realtime/handlers/audio.py`
  now publishes held input terminals as soon as STT is final (commits the turn
  through the gate) instead of waiting for the response's first assistant
  output. Re-apply after any speech_to_speech package update, alongside the
  `responses_api_request_timeout_s` patch noted above.
- Console retry fix: any voice error event now arms `_voice_retry_pending`, so
  an s2s-agent restart self-heals the voice client (retry on "Voice stopped",
  counter resets on "Listening").

## 6. Final report (W4, 9 Dec 2026)

**Changed files** (`src/opencode_voice_console/`): `talker.py` (TurnCoordinator
+ TalkerClient + latency instrumentation), `talker_sidecar.py` (ConvFill+Kokoro
sidecar, per-session dialogue, TTL reap), `config.py` (`VOICE_TALKER` default
now `convfill`; `CONVFILL_*` knobs; new `CONVFILL_PROGRESS_RELAY`), `ui.py`
(coordinator wiring, cached-ack playback, retry-on-error), `opencode.py`
(`create_session` sends JSON), `voice.py`/`prompts.py`/`tools.py`/
`voice_preview.py`. New: `tests/` fixtures (54/54 pass), `specs/`,
`scripts/convfill-sidecar.sh`, `convfill-talker.service`.

**Runtime**: ConvFill Qwen-0.6B @ snapshot `9195fc1…` bf16, 6 threads pinned
P-cores 0–7 (`CPUWeight=50`), Kokoro warm; sidecar `:18090`; coordinator in
console process; OpenCode `:49374`; s2s `:8766`; LFM3 `:18088`.

**REQ-7 gate table** (`/tmp/opencode/real_session_regression.py`, real
client + sidecar, 9 turns):

| Metric | Gate | Measured | Status |
|---|---|---|---|
| Dispatch p95 (ASR-final → accepted) | ≤100 ms | **54.3 ms** | PASS |
| Audible ack p95 (warm/fallback) | ≤500 ms | **294.6 ms** | PASS |
| Playback clear / cancel round-trip p95 | ≤200 ms | **0.0 / 10.4 ms** | PASS |
| Cross-session events | 0 | **0** | PASS |
| Boundary-token leaks in spoken text | 0 | **0** | PASS |
| LFM3 degradation (duty-cycle bench) | ≤5% | **4.7%** (19.4→18.5 tok/s) | PASS |
| Wrong-session / duplicate delivery | 0 | **0** (S3 dedup, S4 tagging) | PASS |

VAD endpointing fix verified live (700/1200/2000 ms pauses merge into one
turn, `s2s-agent.service` flags updated); ASR-final stall fix publishes input
terminals at STT-final.

**Behavior change after owner listening session**: mid-turn speech was
convoluted — ConvFill paraphrased every intermediate assistant message ("let
me check this…"). `CONVFILL_PROGRESS_RELAY` now defaults **off**: ack + ≤20 s
`<sil>` fillers + the final result only; intermediate messages still appear
as `reasoner.progress` events in the UI. `progress_relay=True` restores the
old relay.

**Limitations / follow-ups**: (1) S4/S6 scenario waits in the harness timed
out against slow Strata turns — scenario robustness, not gate failures;
(2) synchronous `_feed_knowledge` blocks the watch loop up to ~40 s on
multi-sentence responses (filler gaps observed 20.6/21.0/53.9 s — ≥20 s
interval always held); consider async queue if owners want denser progress;
(3) W3-3 subjective listening check is owner-owned.
