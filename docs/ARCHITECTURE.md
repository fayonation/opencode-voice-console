# Loki: shared architecture and audit

## What stays the same across plans

Plans B, C and D use the same Qt window, session picker, capture rules, worker
routing, permissions and turn status. The engine row describes what differs:
recognition, synthesis and voice conversation model. Each plan keeps its own
backend process and SQLite turn history. OpenCode owns the sessions and worker
execution; changing plans does not move or restart those sessions.

| Responsibility | Code owner |
|---|---|
| Plan environment, ports and database paths | `scripts/loki-plan.sh` |
| Engine display and switching | `profiles.py`, `engine_panel.py` |
| Shared window, preferences and session controls | `ui.py`; `compact.py` renders the compact card |
| Mic handoff and capture, release and playback | `mic_handoff.py`, `local_voice.py` |
| ASR, TTS and backend transport | `streaming_asr.py`, `backend_link.py` |
| Voice & accent preview lab (Plan B) | `voice_lab.py`, `voices.py` |
| Turn journal, dispatch, readback and session titles | `web_backend.py`, `local_conversation.py`, `opencode.py` |
| Worker eligibility and admission snapshot | `worker_slot.py` |
| HTTP transport and optional browser client | `web.py`, `web_static/` |

During Push to talk, the desktop keeps audio locally until release. Plan B
uses the batch endpoint of the same Nemotron engine it streams to in Live;
Plans C and D use Parakeet. Hex status and PipeWire capture links are watched
independently of Qt. On handoff the desktop closes its input stream, discards
buffered audio and recognizer state, and opens a fresh stream once idle. Other
PipeWire clients with active mic links also take precedence on the desktop.
The browser's server-side gate checks Hex specifically: the server cannot
identify which system stream belongs to a remote browser tab.

Opening a session is a read and a binding, not a worker prompt. The voice
model can title a fresh session in its first substantive response without a
separate inference call. Direct worker submissions use a short title from the
request. Titles chosen by the user or already set in OpenCode are preserved.

`worker_slot.py` matches the local admission snapshot to the model registry
and OpenCode's enabled chat catalog by served ID, not display name. Plan D
uses the admitted gateway ID; OpenCode actions use the picker ID. New sessions
use `bifrost-local/loki-unassigned` to avoid inheriting a remote default.
Only a new worker action may change an idle local session's model, after inbox
and pending-question checks. Loki reads the binding back and journals
`worker_model` before prompting. A session on any other provider keeps its own
model and is never rebound. Selection, poll recovery and permission answers do
not rebind. OpenCode's model change and prompt are separate calls:
an external switcher can still change a session, and a snapshot does not
reserve capacity. The gateway enforces admission at inference time.

Questions about what's installed or running on this workstation go directly
to the selected worker for a read-only check. If that worker starts background
work, the journal matches the returning child result to the original request
before marking it complete. The spoken reply waits if another app has the
microphone, and remains in its own session's history if the user switches away.
If the small voice model overruns its spoken budget and truncates its own
JSON, the turn is retried once with more room instead of being discarded.

## Installed launchers

Use the desktop shortcut, `scripts/show.sh`, or **Load plan** in either
layout. The installed `loki-plan-{b,c,d}-desktop.service` units use
`scripts/loki-desktop.sh <plan>`, a wrapper around `loki-plan.sh <plan> desktop`.
Their web units use `loki-plan.sh <plan> backend`. The shared audio unit uses
`scripts/loki-web.sh --audio`. All resolve to this checkout. The old B, C and D
checkout worktrees were reconciled and removed after the release backup; their
uncommitted work is preserved there, and the tracked history is in Git.

The browser connects to the selected plan's web unit. C/D forward audio
requests to `8791`. B uses `8791` for browser speech detection, Nemotron
for transcription and LFM3-Audio for speech. The B desktop uses Nemotron's
streaming detection in Live mode. During desktop microphone handoff, capture
is discarded but ongoing reply playback pauses and resumes at the same block.

The host's systemd drop-ins set `WorkingDirectory` to this checkout and replace
`ExecStart` with `/bin/bash` and the corresponding launcher. Unit dependencies
and engine services remain managed by systemd. To verify a deployment, read
back `systemctl --user cat` for all three pairs, switch plans, and verify that
the previous plan's exclusive units stop and the selected backend answers.

## Audit and next development boundaries

- **Fixed: runtime drift.** B and C previously launched older orchestration
  modules. The desktop and backend now use one checkout, `scripts/loki-plan.sh`
  defines every plan environment, and the installed units and shortcut point at
  the consolidated checkout. New engine differences belong in adapters or
  launch configuration, not in forks of the UI or turn journal.
- **Fixed: mic ownership and stale ASR.** One watcher drives capture, playback
  and status. On handoff the desktop closes capture, discards buffered audio
  and recognizer state, and reopens when the microphone is free. A finished
  reply waits instead of being lost.
- **Fixed: session opening side effects.** Selecting a session is a read and a
  binding. Context comes from recent session messages and real turn results;
  titles come from the user's topic.
- **Fixed: receipt and cleanup safety.** The action guard treats `uncertain` as
  in flight, late reconciliation cannot overwrite a cancelled turn, pruning
  keeps unresolved and unparseable-age rows, and tests no longer write to live
  state.
- **Next: UI extraction.** `ui.py` still owns widget construction and
  session/voice coordination. Split along those boundaries only when touching
  them; keep one selection and voice-mode implementation for both layouts.
- **Next: repeatable live replay.** Add an isolated mic/ASR replay across all
  three plans; the current checks are manual or shell-scripted.
- **Next: plan-aware monitoring.** The paused Plan D automation checks its port
  even when another plan is selected. Monitor the active plan and deduplicate
  alerts by problem, not by snapshot, if monitoring is resumed.
- **Keep legacy history labelled.** ConvFill, Haru and the original
  requirements are historical and outside the managed path. Before removing a
  legacy caller, verify which installations still run it.

## Graphify and verification

Start with `graphify def`, `graphify callers`, or `graphify query` with a
small budget. Open only the relevant source ranges and run `graphify update .`
after changes. The generated graph is ignored by Git; regenerate it in a fresh
checkout. Run focused tests plus a real UI or audio replay for the behavior
changed. There is no configured type checker.
