# Loki — history and measurements

The running contract lives in [README.md](README.md) and
[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md). This file records why the current
shape exists and what was measured. It is not an operating guide.

## Chronology

| Period | Work | Result |
|---|---|---|
| Initial MVP | Local PySide6 console for OpenCode sessions | Session binding, dispatch, readback |
| Dec 9–10 | Native compact/expanded UI, Hex mic handoff, Kokoro/Parakeet V1 | `4335381`; the owner-approved native pre-plan desktop |
| Dec 10 | Haru/speech.cpp duplex experiment | Merged as history (`468219b`); too slow for the live path, kept behind the `haru` mode |
| Dec 11 | Plan B: local engines that fit this machine | Nemotron/Silero `8083`, LFM3-Audio `8082`, private LFM3-1.7B `8084`, backend `8792` |
| Dec 11 | Plan C: hybrid voice | Warm Kokoro/Parakeet `8791`, same private brain, backend `8793` |
| Dec 12 | Plan D: one resident Qwen4 | Audio `8791`, shared Qwen4 through local-admit `18081`, backend `8794` |
| Dec 12 | Consolidation | One checkout and launcher for B/C/D; unified UI and turn journal |

All managed plans use `VOICE_TALKER=local` and `scripts/loki-plan.sh` on
`main`. The B/C/D worktrees and feature branches were retired. The local
comparison branch `save/pre-consolidation-20261212` and tag `save-20261212`
point to `8541609`. Use `git diff save-20261212 main` to compare committed
code. The tag does not contain uncommitted work or installed services;
those are in the private consolidation backup with `RESTORE.md`.

## Decisions that matter

- **One interface, three profiles.** Engine differences belong in the launcher
  and adapters, never in forks of the window or turn journal. Desktop
  preferences are shared; each plan keeps its own backend process and SQLite
  journal.
- **Voice conversation is separate from the worker.** The worker keeps its own
  model, tools and permission model. Plans B/C use a private 1.7B so worker
  generation cannot starve conversation. Plan D shares the resident Qwen4 with
  short, no-thinking, 160-token, lead-priority voice turns and a 12-second
  admission deadline.
- **Release-only PTT.** While Super+Space or the PTT button is held, Loki does
  not type, recognize, submit or speak. Cues mark hold and release; the whole
  utterance is submitted once on release. PTT stays selected until changed.
- **Microphone ownership epochs.** One watcher checks Hex status and PipeWire
  capture links. On handoff, capture closes, buffered audio and recognizer
  state are discarded, and a fresh stream opens when free. A finished reply is
  kept for playback rather than lost.
- **Exact receipts.** A worker request is journalled before it is sent and
  correlated by its own message ID. Launch acknowledgements are not results;
  a delegated child's findings must return to the parent before the turn is
  complete. Unresolved work is never replayed silently.
- **One action at a time.** OpenCode can merge queued prompts and copy one
  result onto both, so a second work request is refused while one is in
  flight or uncertain. Chat and status remain available.
- **No hidden prompts.** Selecting a session is a read and a binding. The
  first substantive response may title a new session; direct worker requests
  use a short request-derived title. User titles are preserved.
- **Deterministic answers first.** Status, repeat, identity, presence and
  busy/idle questions never call a model. Questions about the actual
  workstation, and explicit investigation requests, go to the selected worker
  with read-only intent instead of being answered from stale voice context.
- **Readback is fast and spoken-length.** Worker completions use a short
  complete-sentence summary without a second model call; the full result stays
  in the conversation. Complete opening sentences are preferred over a hard
  character cut.
- **Bounded self-repair.** A private-model reply truncated by its token budget
  is retried once with more room. Plan D keeps its fixed contract. A failed
  poll preserves state; a cancelled or interrupted turn is never overwritten
  by a late reply.
- **Idle unload is the model service's job.** Loading D can start the resident
  service. Switching away does not stop it. Strata unloads Qwen4 after the
  configured idle window (`idle_unload_s: 60`) and reloads it on demand.

## Measurements (this machine)

Plan B:

| Path | Result |
|---|---|
| LFM3-Audio Q8, CPU | RTF 0.74–0.95 idle-ish, 1.5–2.2 under load; first PCM ≈0.67 s at 1× |
| Private LFM3-1.7B Q4, CPU | 0.8–3.6 s per route decision; ≈27 tok/s |
| End-to-end voice reply | ≈5 s typical with the private brain; 20–100 s when it shared the 35B slot |
| Recognition | 5.46 s utterance in 0.42 s; submit ≈1 s after the last voiced frame |

Plan C, busy-worker synthesis of medium/long replies:

| Condition | Kokoro | LFM3-Audio |
|---|---|---|
| 1.15×, idle-ish | 3.8 s / 7.8 s | 10.1 s / 19.4 s |
| CPU and memory contention | 7.5 s / 14.7 s | 58.1 s / 100.5 s |

Times are complete synthesized audio, not end-to-end turns. Parakeet made two
word errors across 40 reference words in both conditions. Intel Nemotron
returned all four stress clips but made ten errors across the same 40 words.
Haru on Intel sustained 0.63× real time during ordinary worker activity and
0.37× under pressure.

Consolidation smoke checks: severe truncation of LFM3 JSON was reproduced at
160 tokens (`finish_reason: length`) and fixed by a single larger retry; the
same question then finished with `finish_reason: stop`. A full chat turn was
verified through the Plan C backend with 717,360 bytes of Kokoro playback
submitted after a simulated Hex handoff.

## Rejected or superseded

- **Haru Q8 on the iGPU** — 0.58–0.66× real time; kept only as a historical
  talker mode.
- **Qwen3-TTS 0.6B on CPU** — RTF ≈5.4.
- **Qwen CustomVoice** — no usable British timbre.
- **Whole-reply synthesis before playback** — later replaced by per-sentence
  Kokoro streaming so the first audio arrives sooner.
- **Hidden session-summary/facts prompts** — removed; they created stray worker
  turns and stale “already implemented” claims.
- **Shared 35B for B/C conversation** — worker generation starved replies;
  the private 1.7B is the current path.
- **Two-slot Qwen4 trial** — unverified: it needs an owner-approved Strata
  restart and a VRAM fit check. Idle-unloaded VRAM does not prove a two-slot
  fit; the effective admission limit is one slot.

## Legacy talker modes

`VOICE_TALKER` still accepts `legacy` (s2s OpenAI-Realtime server plus the LFM
concierge), `convfill` (sidecar turn coordinator) and `haru` (speech.cpp
dialogue/realtime). They are outside the managed B/C/D path and are not
started by Loki. Historical units such as `s2s-agent`, `convfill-talker`,
`voice-web` and `local-lfm3` must stay stopped.

The original ConvFill requirements (`specs/`) and the older Haru audit
(`docs/AUDIT.md`) were removed in the consolidation; Git history before the
release commit still contains them.
