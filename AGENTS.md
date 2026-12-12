# OpenCode Voice Console — agent guide

Loki is a PySide6 desktop window that talks to one OpenCode session through a
local voice backend. Read `README.md` for use and installation and
`docs/ARCHITECTURE.md` for the runtime and file ownership. `BRANCH.md` is
history and measurements only; do not treat it as a runbook.

## Navigate with graphify first

`graphify-out/graph.json` is the code graph (rebuild with `graphify update .`).
Before reading source:

```sh
graphify def NAME
graphify callers NAME
graphify outline FILE
graphify query "how does the mic reach the recognizer"
```

Read only the lines those point to. `ui.py` is about 4,300 lines; never read it
whole. There is no configured type checker; do not claim a type check passed.

## Layout

| Responsibility | Code |
|---|---|
| Plan ports, state paths, engine env | `scripts/loki-plan.sh` (single source) |
| Plan lifecycle and switching | `profiles.py`; dialog in `engine_panel.py` |
| Window, compact card, preferences | `ui.py`, `compact.py`, `ui_events.py` |
| Capture, PTT, playback, mic epochs | `local_voice.py`, `mic_handoff.py`, `streaming_asr.py` |
| Backend client and TTS/ASR transport | `backend_link.py` |
| Turn journal, routing, readback, titles | `web_backend.py`, `local_conversation.py`, `opencode.py` |
| HTTP API and browser client | `web.py`, `web_static/` |
| Permissions and forms by voice | `pending_prompts.py` |
| Entry point / single instance | `app.py` |

Plans B/C/D share all code. Engine differences belong in `loki-plan.sh` and
adapters; never fork the UI or journal. Legacy `legacy`, `convfill` and `haru`
modes remain for history; the managed path is `VOICE_TALKER=local`.

## Invariants

- One utterance binds to one session. Selecting a session is not a worker
  prompt.
- PTT holds everything until release: no typing, recognition, submission or
  speech while held. Release submits the whole turn once.
- While Hex or another PipeWire client owns the mic, discard capture and stale
  recognition; never send interrupted audio. Keep finished replies for later.
- Journal an action before sending it. Correlate the exact request ID; a
  launch acknowledgement is not a result. Never silently retry a side effect.
- Only one action at a time per session; `uncertain` counts as in flight.
- A late poll must not overwrite a cancelled or interrupted turn.
- Keep the worker's permission model. Never infer consent from ambiguous
  speech.
- Do not load, unload or restart the resident model. Leave Strata and
  `opencode-voice-console.service` alone. Keep mic autostart off.
- Retire old checkouts only after launch paths and state are migrated and
  verified. The installed units and shortcut must point at this checkout.

## Commands

Run tests with isolated state; the default path contains live history.

```sh
T=$(mktemp -d /tmp/opencode/loki-check.XXXXXX)
LOKI_STATE_DIR="$T/state" XDG_STATE_HOME="$T/xdg" QT_QPA_PLATFORM=offscreen \
  PYTHONPATH="$PWD/src" .venv/bin/python -m pytest -q        # ~90 s
.venv/bin/python -m pytest -q tests/test_local_voice.py      # focused voice
.venv/bin/python -m pytest -q tests/test_web_backend.py      # focused journal
node --test tests/test_web_audio_queue.cjs tests/test_web_error_recovery.cjs
```

Live checks for the active plan: `curl -fsS
http://127.0.0.1:<port>/api/diagnostics`, then exercise the real window. A
passing pytest run does not prove the microphone loop works.

Restart rules for Plans B/C/D: web unit if orchestration changed, shared
`loki-web.service` if audio/HTTP code changed, then the active desktop unit,
then `scripts/show.sh`. These restarts are pre-approved; model services and
OpenCode sessions are not.

## Do not

- Edit or repoint `~/.config/systemd/user/opencode-voice-console.service`.
- Re-enable `s2s-agent`, `convfill-talker`, `voice-web` or `local-lfm3`.
- Commit generated graphs, WAVs, credentials, transcripts or temporary plans.
- Add a model, dependency or abstraction without a measured reason.
- Commit, push or delete branches unless the owner asked for this release task.
