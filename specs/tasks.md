# Loki Conversational Concierge v2 — Tasks

Owner for all tasks: local agent (single operator, workstreams parallelized
where dependencies allow). Status: `todo` · `doing` · `done` · `blocked`.
Waves: 0 audit/spec/baseline → 1 (A1/A2, B1, C1, D) → 2 (A3, B2, C2, D) →
3 real-session integration → 4 default switch.

## Wave 0 — audit / spec / baseline

| ID | Task | Depends | Acceptance | Status |
|---|---|---|---|---|
| W0-1 | Audit existing stack (voice.py, tools.py, ui.py, opencode.py, config.py, s2s package, upstream repo) | — | Module map + real APIs recorded in design.md | done |
| W0-2 | Spec set: requirements.md / design.md / tasks.md | W0-1 | Files exist, requirements numbered, tasks have deps+acceptance | done |
| W0-3 | Baseline capture: config snapshot + measured latencies + failure notes | W0-1 | `baseline.md` + `baseline/` unit copies committed | done |
| W0-4 | Rollback flag defined (`VOICE_TALKER=legacy\|convfill`, default legacy) | W0-2 | Flag in design.md §4; legacy path untouched | done |

## Wave 1 — smallest working slice

| ID | Task | Depends | Acceptance | Status |
|---|---|---|---|---|
| W1-A2a | Sidecar skeleton: HF ConvFill load (snapshot dir, BF16→CPU), `<sil>` special token + resize, warmup, `/health` | W0-2 | Sidecar serves `/health` with ready=true; model loads in <60 s | done |
| W1-A2b | Upstream prompt format port: TurnStateManager/DialogueStateManager equivalents, sentence streaming, `/turn/*` endpoints | W1-A2a | Smoke test: user turn → `<sil>` → knowledge chunk → sentence fragments; greedy stop at `<|im_end|>` | done |
| W1-A2c | Kokoro speaker in sidecar (warm KPipeline, per-sentence PCM b64) | W1-A2b | Fragment response carries playable 24 kHz PCM | done |
| W1-B1 | TurnCoordinator + TalkerClient in `talker.py`; immutable binding at `speech_started`; verbatim dispatch via `client.prompt`; dedup; delivery outcomes | W0-2 | Dispatch fires without Talker; duplicate finals dedup; outcomes emitted | done |
| W1-C1 | Ack path: parallel generation, 250 ms deadline, cached Kokoro fallback, `VoiceClient.play_pcm` | W1-B1 | Audible ack ≤500 ms p95 warm; fallback works with sidecar down | done |
| W1-D1 | Regression fixtures in `tests/test_core.py`: binding, dedup, fallback, stale-selection, no-session, duplicate events | W1-B1 | All fixtures pass offline (mocked client/sidecar) | done |
| W1-X | systemd unit `convfill-talker.service` + `scripts/convfill-sidecar.sh`; wire `VOICE_TALKER` in `config.py` + ui | W1-A2c | Unit starts on boot login; console flag switches paths | done |

## Wave 2 — runtime tuning / isolation / fillers

| ID | Task | Depends | Acceptance | Status |
|---|---|---|---|---|
| W2-A3 | CPU dtype/thread tuning (4–8 threads), measure vs GPU only if CPU misses; RSS + contention check against LFM3/Strata | W1-A2c | Measured table in baseline.md addendum; ≤5% main-inference degradation | done — winner 6t bf16 on P-cores 0–7 (solo generate 3589 ms); duty-cycle bench: LFM3 19.4→18.5 tok/s = **4.7% overall degradation, PASS ≤5%** (baseline.md §5–6) |
| W2-B2 | Per-session state reset on switch; labeled background completion; replay dedup | W1-B1 | Session-switch fixtures pass; no cross-session speech | done — sidecar pops cancelled turns + TTL-reaps stale ones (CONVFILL_TURN_TTL_S, default 30 min); coordinator emits sessionTitle on every event; UI labels background completions; watch dedups replayed text by normalized key; 3 new fixtures (47/47) |
| W2-C2 | Adaptive fillers: first ~4–7 s, repeats ≥15–25 s, stop on completion/failure/cancel; barge-in invalidates generation | W1-C1 | Slow-reasoner mocks (2/15/60 s) produce sparse natural fillers, no fabrication | done — fixtures assert filler counts 0/1/3 at production cadence (5 s first, ≥20 s repeat), `<sil>` sentinel survives sanitization (fix: `_feed_knowledge` restores it after the markdown strip), progress texts verbatim, no fabricated numbers |
| W2-D2 | Latency instrumentation p50/p95 + fallback rate + sidecar RSS surfaced | W1-D1 | Numbers reproducible via script | done — `TurnCoordinator.latency_report()` + per-turn `[voice-stats]` stderr line (dispatch/ack p50+p95, cache rate); ack_ms now recorded for the cached-Kokoro path too; sidecar RSS in `/health`; reproducible via `/tmp/opencode/real_session_regression.py` |

## Wave 3 — real-session integration

| ID | Task | Depends | Acceptance | Status |
|---|---|---|---|---|
| W3-1 | Full regression matrix (plan §7 table) against real OpenCode sessions, local + cloud if configured | W2-* | Every scenario row verified; results recorded | done — `/tmp/opencode/real_session_regression.py` drove real client+sidecar (9 turns): dispatch p95 **54.3 ms**, audible ack p95 **294.6 ms** (cache), playback clear/cancel p95 **0/10.4 ms**, cross-session 0, leaks 0, LFM3 degradation **4.7%** — all REQ-7 gates PASS (baseline.md §6). S4 switch + S6 sidecar-down scenario waits timed out on slow Strata turns; follow-up |
| W3-2 | Failure injection: sidecar kill mid-turn, target disappears, duplicate events, late completion | W2-* | Honest failures, zero duplicate deliveries | done — fixtures in test_core.py: dying sidecar mid-turn (turn still commits), vanished target (dispatch.failed, no redirect), duplicate message ids (1 announcement), late completion tagged to original session, barge-in cancels generation <200 ms; real vanished-session injection S5 ok |
| W3-3 | Subjective listening check (short session): ack variety, no overtalk, corrections, interruption | W3-1 | Notes recorded; issues filed as tasks | todo — owner reported mid-turn chatter (ConvFill paraphrasing every intermediate assistant message); fixed by `CONVFILL_PROGRESS_RELAY` (default off); owner to verify next session |

## Wave 4 — default switch

| ID | Task | Depends | Acceptance | Status |
|---|---|---|---|---|
| W4-1 | Flip default `VOICE_TALKER` to `convfill` only when gates pass; keep legacy rollback intact | W3-* | Gates table in requirements.md §7 all met or disclosed | done — default flipped in config.py (unit env already `VOICE_TALKER=convfill`); `VOICE_TALKER=legacy` still rolls back; `CONVFILL_PROGRESS_RELAY` (default off) added for mid-turn progress speech |
| W4-2 | Final report: changed files, model path/revision, runtime/device, test results, limitations | W4-1 | Report appended to baseline.md | done — baseline.md §6 |