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
| Turn journal, dispatch, readback and session titles | `web_backend.py`, `local_conversation.py`, `opencode.py` |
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
`scripts/loki-web.sh --audio`. All resolve to this checkout. The old B and C
checkouts are experiment history and may contain local work; managed services
do not import them.

The host's systemd drop-ins set `WorkingDirectory` to this checkout and replace
`ExecStart` with `/bin/bash` and the corresponding launcher. Unit dependencies
and engine services remain managed by systemd. To verify a deployment, read
back `systemctl --user cat` for all three pairs, switch plans, and verify that
the previous plan's exclusive units stop and the selected backend answers.

## Audit and next development boundaries

- **Fixed: runtime drift.** B and C previously launched older orchestration
  modules. The desktop and backend now both use the same source, and plan
  launch variables have one definition. New engine differences belong in
  adapters or launch configuration, not in forks of the UI or turn journal.
- **Fixed: mic ownership and stale ASR.** The desktop used debounced status
  notices as its capture gate, and Plan B could keep queued streaming results
  after a handoff. Use the shared watcher for both notification and capture
  invalidation. Verify Live and PTT across pause, handoff and resume.
- **Fixed: session opening side effects.** Selection used to send a hidden
  project-summary request. Current context comes from recent session messages
  and real turn results. Session titles come from the user's topic.
- **Next: UI extraction.** `ui.py` still owns both widget construction and
  session/voice coordination. Split along those boundaries when touching them;
  keep one selection and voice-mode implementation for both layouts. Move
  display-only choices out of the capture and dispatch path.
- **Next: configuration and checks.** `profiles.py` owns systemd dependencies
  while the launcher owns process environment. Keep these responsibilities
  distinct and add parity checks when changing ports, model labels or units.
  Add a repeatable, isolated mic/ASR replay across all three installed plans.
- **Next: plan-aware monitoring.** The current Plan D automation checks its
  port even when the owner has switched to Plan B or C. Monitor the selected
  plan and deduplicate alerts by problem rather than by the whole snapshot.
- **Keep legacy history labelled.** ConvFill and Haru have separate clients and
  old audit material. They are outside the managed B/C/D path. Before removing
  a legacy caller, verify which installations still run it.

## Graphify and verification

Start with `graphify def`, `graphify callers`, or `graphify query` with a
small budget. Open only the relevant source ranges and run `graphify update .`
after changes. The generated graph is ignored by Git; regenerate it in a fresh
checkout. Run focused tests plus a real UI or audio replay for the behavior
changed. There is no configured type checker.
