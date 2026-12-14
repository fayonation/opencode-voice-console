# OpenCode Voice Console

Loki is a local, low-latency voice front end for [OpenCode](https://opencode.ai)
sessions. Speak a request, see it heard, and hear the result read back when the
selected worker finishes. The voice layer binds one utterance to one session,
forwards the instruction verbatim, and narrates what happened. OpenCode owns the
work, tools and permissions.

Loki processes audio locally. OpenCode handles text requests through the
selected worker's provider.

## Plans

Plans B, C and D are runtime options in one checkout of `main`. No Git branch
switch is needed. They share the window, preferences and OpenCode sessions.
Each plan has its own backend and SQLite journal, so switching plans does not
move earlier voice turns into the new plan.

| Plan | Recognition | Speech | Voice conversation | Backend |
|---|---|---|---|---|
| B | Nemotron + Silero | LFM3-Audio on CPU | Private CPU LFM3-1.7B (`8084`) | `8792` |
| C | Parakeet | Kokoro on CPU | Private CPU LFM3-1.7B (`8084`) | `8793` |
| D | Parakeet | Kokoro on CPU | Shared local model through admission (`18081`) | `8794` |

The desktop shortcut opens the active plan, defaulting to **D**. Use **Plan · X**
in either layout and choose **Load plan** to switch, or **Stop plan** to stop
it. The switch stops the previous plan before starting the next, and keeps a
copyable log.

B and C share the private CPU voice brain, so switching between them keeps it
warm. D requires an already loaded compatible local model and stops the private
brain. Use B or C to keep chatting while rendering with no worker loaded.

### Local worker slot

The worker indicator shows the current model and availability. Ask **“Is the
worker available?”** to check without sending a task. A session bound to any
provider uses its own model; a cloud session is never blocked by local model
discovery. For local sessions, Loki checks the admission gate, healthy
residents, registry validation and OpenCode's local text/tool routes, and keeps
a compatible session model when possible. A new local session starts unassigned
and binds on its first worker request.

If the worker is unavailable or busy, Loki declines new work. It refreshes
availability automatically; ask again to submit a declined request. Loki never
loads a worker, switches to a cloud provider, or retries a failed dispatch.

For the browser, open `http://127.0.0.1:<port>/` using the active plan's
backend port above. **Preview** plays the selected voice without opening the
microphone. **Start voice** requests browser microphone access. Desktop PTT
and global shortcuts are not browser controls.

On Plan B (LFM3-Audio), **Voices & accents** in the expanded window opens the
voice lab: pick an engine voice (male/female), an accent (19 languages), and a
phrase (casual reply, short notice excerpt or the full session notice). **Hear**
plays it through the same streaming generator the app uses; **Use this voice**
makes it live and saves it. The engine has two voices and no cloning.

## Using Loki

- **Off / Live / Push to talk.** Choose one. Live captures continuously and
  submits after a detected pause. Select **Push to talk**, then hold
  **Meta+Alt** or the on-screen PTT button to keep one turn open.
  Release submits everything spoken, including
  speech across pauses. Releasing an empty turn sends nothing.
- **Microphone ownership.** Loki yields while Hex or another PipeWire client
  holds the microphone. Interrupted audio and recognizer state are discarded;
  capture reopens when the microphone is free. A finished reply is kept and
  spoken when playback is allowed again.
- **Sessions.** Both pickers put **New session** first and sort by recent
  activity. New sessions use the local coding worker. Selecting a session is a
  read and a binding; it does not send a prompt. A new session is titled from
  the first substantive topic.
- **Stop talking** silences playback; it does not cancel OpenCode work.
  **Stop the worker** (voice command) interrupts the current run. **Mute** and
  **End voice** control capture.
- **Questions and permissions.** When the worker asks a form or permission
  question, Loki reads it aloud and accepts an unambiguous spoken answer. A
  request that is not clearly yes/no is asked again, never guessed.
- **Readback.** Worker results are read as a short complete-sentence summary;
  the full result stays in the conversation card. Chat replies are spoken in
  the selected character's voice. If the small model's reply is cut off by its
  token budget, it is retried once with more room (private plans only).

Status cues: a short chime means a pause was detected and Loki is still
listening; **Waiting for a reply** means the turn is pending. A check-in is
spoken only if a reply is still pending after the delay. Output timing in the
log stops when audio is submitted to the device, not when it reaches the
headphones.

## Install and run

Requirements: Linux desktop (KDE Wayland; X11 with `QT_QPA_PLATFORM=xcb`),
Python 3.12+, `systemctl --user`, a running OpenCode server, and the local
model/audio services for the chosen plan. Model weights are not bundled.
These steps assume the Loki systemd user units are already provisioned.
`install-desktop.sh` installs shortcuts and the icon, not the services.

```bash
cd /path/to/opencode-voice-console
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -e .
./scripts/install-desktop.sh
./scripts/show.sh                 # open the active plan
```

Launch a specific plan from a terminal:

```bash
./scripts/loki-plan.sh d backend   # Plan D backend on 8794
./scripts/loki-plan.sh d desktop   # start in another terminal; --show only raises a running window
```

`scripts/loki-plan.sh` is the single source of plan environment: ports, state
paths, engine URLs, shared-model flags and engine services. The installed
`loki-plan-{b,c,d}-{web,desktop}.service` units and the desktop shortcut call
it. `scripts/loki-plan-{b,c,d}.sh` are compatibility shims.

The shared `loki-web.service` serves the cached CPU audio stack on `8791`
(Parakeet, Silero/Smart Turn, Kokoro). The browser uses its Silero speech
detector on every plan, including B. Plan B additionally needs
`loki-plan-b-asr.service` (`8083`), `loki-plan-b-tts.service` (`8082`) and
`loki-plan-b-chat.service` (`8084`). Plans C/D need the audio service and the
private brain (C) or a compatible resident model (D).

The microphone is off at launch. Select **Live** or **Push to talk** on
desktop, or **Start voice** in the browser.

## Verify

```bash
# Backend health and diagnostics for the active plan (C example):
curl -fsS http://127.0.0.1:8793/api/health
curl -fsS http://127.0.0.1:8793/api/diagnostics

# Python suite, isolated from live state:
T=$(mktemp -d /tmp/opencode/loki-check.XXXXXX)
LOKI_STATE_DIR="$T/state" XDG_STATE_HOME="$T/xdg" \
  QT_QPA_PLATFORM=offscreen PYTHONPATH="$PWD/src" \
  .venv/bin/python -m pytest -q

node --test tests/test_web_audio_queue.cjs tests/test_web_error_recovery.cjs
```

Turns and timings under `$XDG_STATE_HOME` (default `~/.local/state`):

- B: `opencode-voice-console/`; C/D: `opencode-voice-console-plan-{c,d}/`.
- Each directory contains `web-plan-<letter>.sqlite3` and `turns.log`.
- `…/voice-debug.log` — speech end, submission and first playback marks; the
  last value is device submission, not headphone arrival
- `…/transcripts.log` — utterance text and debug WAV path

The app has no configured type checker. A passing unit suite is not proof that
the live microphone path works; exercise the real window when changing capture,
recognition or playback.

## Configuration

Managed launches set these; do not duplicate them in unit files.

| Variable | Meaning |
|---|---|
| `OPENCODE_URL` / `OPENCODE_PASSWORD` | OpenCode API (default `127.0.0.1:49374`; password from the user's service file) |
| `LOKI_PROFILE` | `b`, `c` or `d` |
| `LOKI_BACKEND_URL` | This plan's backend (`8792`/`8793`/`8794`) |
| `LOKI_CHAT_URL` | `8084` for B/C, `18081` for D |
| `LOKI_SHARED_QWEN` | Legacy flag for D's shared local route; model ID discovered at runtime |
| `LOKI_CHAT_TIMEOUT` | D's admission deadline (12 s) |
| `LOKI_KOKORO_URL` | Shared CPU audio service (C/D) |
| `LOKI_LFM3_TTS`, `LOKI_STREAMING_ASR` | Plan B speech and recognition |
| `LOKI_STATE_DIR` | Per-plan state directory (set by the launcher) |
| `VOICE_TALKER=local` | Managed voice path |
| `VOICE_INSTANCE` | Single-instance identity per plan |
| `OPENCODE_VOICE_AUTOSTART=0` | Never open the microphone at launch |

Direct `python -m opencode_voice_console` runs use the code defaults; the
launcher is the supported entry point.

## Retention and privacy

- Utterance WAVs (debug): 2 days.
- Logs: trimmed to about 2 MB.
- Settled turn records: 30 days per plan database. Unresolved work and rows
  without a usable timestamp are never pruned.
- Audio stays local. Text sent to OpenCode follows the selected worker's
  provider settings. OpenCode credentials are read from the user's own
  service file and are not logged.
- Audio is debug material on disk, not a permanent recording library.

## Known limits

- Local admission currently runs one shared slot; a coding request can make a
  D voice turn wait. Normal voice turns use lead priority, not preemption.
- Speech synthesis, recognition and the local worker share the CPU; heavy
  worker load can cause playback buffering.
- No echo cancellation. Use headphones for reliable barge-in; on open speakers
  use a PipeWire echo-cancel source.
- Parakeet is English-only. `ff_siwis` is a French voice.
- A long pause can still split a thought after a turn was submitted. Reply
  latency varies with recognition, the model queue and synthesis.
- The private 1.7B voice model occasionally needs more than its spoken token
  budget; the retry keeps the turn but does not make the model larger.
  It can also say it will check with a worker without starting work. Look
  for a worker turn and its result before relying on such a statement.
- Legacy `convfill`, `legacy` and `haru` talker modes remain in the code for
  history and are outside the managed B/C/D path.

## Planned UX improvements

The [optimization worklist](optimizations/tasks.md) links to the proposed
requirements and design for voice timing, worker feedback and controls.

## History

See [BRANCH.md](BRANCH.md) for experiment history, decisions and measurements,
and [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for the shared runtime and
ownership boundaries.

## License

MIT. See `LICENSE`. Bundled fonts are under the SIL Open Font License; see the
`OFL-*.txt` files beside them. The speech-style guidance is adapted from
[fluxions-ai/vui](https://github.com/fluxions-ai/vui), Apache-2.0.
