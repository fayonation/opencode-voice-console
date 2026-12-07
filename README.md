# OpenCode Voice Console

A small, local, fast voice console for [OpenCode](https://opencode.ai) sessions.

It gives a fast local voice model ears and a mouth, and lets it work through your
existing OpenCode sessions. You can switch between sessions live, ask for status,
send work, and hear a short announcement when a background task finishes.

The voice loop is local. The voice model is local. OpenCode sessions keep their
own models and tools.

## Why

OpenCode's web UI is excellent for text. Its built-in voice call is a separate
cloud realtime experience. This project is the local alternative:

- Kokoro / Parakeet / Qwen4 voice stack already running on this machine
- OpenCode's HTTP API on `127.0.0.1:49374`
- a small desktop window with a session list and live captions
- no account login for the voice console
- no secrets in this repository

## Requirements

- Linux desktop (developed on KDE Wayland)
- Python 3.12+
- OpenCode server running locally (`opencode serve` / the OpenCode desktop service)
- A local speech-to-speech server exposing the OpenAI Realtime WebSocket API

The default endpoints are:

```text
OpenCode   http://127.0.0.1:49374
Voice      ws://127.0.0.1:8766/v1/realtime
```

## Install

```bash
cd /path/to/opencode-voice-console
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -e .
```

Or with plain pip:

```bash
python3.12 -m venv .venv
.venv/bin/pip install -e .
```

## Run

```bash
./scripts/run.sh
```

The app starts as the compact Loki card. Click the status pill (or the mic) to
wake voice. Expand with the arrow button.

Start expanded:

```bash
./scripts/run.sh --full
```

Start listening immediately:

```bash
./scripts/run.sh --voice
```

or set `OPENCODE_VOICE_AUTOSTART=1`.

Compact mode is the default; `--compact` is still accepted:

```bash
./scripts/run.sh --compact
```

The card follows the desktop theme (KDE `kdeglobals` first, then the platform
palette). The sun/moon button flips light and dark and remembers the choice.

Install a user service and desktop launcher:

```bash
./scripts/install-service.sh
./scripts/install-desktop.sh
```

The service starts compact with voice off. Click the status pill or mic to wake
it. The desktop entry raises the existing window through a local single-instance
socket, so clicking it does not start a second voice client. Stop the service
with `systemctl --user stop opencode-voice-console.service`.

The app reads the OpenCode service password from
`~/.config/opencode/service.json` at runtime. It is never written to this repo
and never logged.

Environment overrides:

```bash
OPENCODE_URL=http://127.0.0.1:49374
VOICE_URL=ws://127.0.0.1:8766/v1/realtime
VOICE_MODEL=liquid-fusion-2b-pool3
OPENCODE_PASSWORD=...          # optional; otherwise service.json
QT_QPA_PLATFORM=wayland        # or xcb
```

The compact card is a monochrome black/white design that follows the desktop
theme. Toggle light/dark from the card or the full window. When no local model
is resident, the console starts `liquid-fusion-2b-pool3` as the voice model
before connecting; if another local model is resident, it adds Fusion alongside.

## How it works

```text
┌──────────────────────────────┐
│  Voice Console (PySide6)     │
│  sessions · captions · mic   │
│  tool executor               │
└────────────┬─────────────────┘
             │  Realtime WebSocket        HTTP + Basic auth
             ▼                            ▼
   speech-to-speech server         OpenCode server (:49374)
   Kokoro · Parakeet · local model sessions · prompts · messages
```

The fast voice model is a **concierge**, not the coder. It has tools:

- `list_sessions`
- `select_session`
- `send_message`
- `read_session`
- `session_status`
- `wait_for_session`
- `interrupt_session`
- `set_microphone` (mute/unmute the app immediately)

For a long task it sends the work, says a short filler, and returns control.
The app watches the selected session and announces the result when it becomes
idle. For a quick status question it reads the session and summarizes.

Tool results deliberately omit session/message IDs: the voice model addresses
sessions by title, so it has nothing long to read aloud.

Saying "mute", "be quiet", "hush", or "stop listening" mutes the microphone
without a confirmation round-trip. The same intent is also intercepted from the
transcript, so the app mutes even if the small voice model misses the tool call.
Unmute by clicking the mic/status pill, since a muted microphone cannot hear you.

## Design assets

The compact card follows the supplied Loki handoff:

- 300×420 logical pixels, 20px rounded card, transparent exterior corners
- Pirata One (name), Inter (controls), Space Mono (status)
- particle-sphere widget with mic/TTS activity, muted and error states
- filled mic, outlined session/expand/theme/power controls

The fonts are bundled under `src/opencode_voice_console/assets/fonts` with their
OFL licenses. Icons are bundled under `assets/icons`; the simple shell follows
the handoff/Lucide style. Nothing is downloaded at runtime.

## MVP scope

- [x] Session list with status, project, model, search
- [x] Live voice transcript and session transcript
- [x] Voice model tool calls for session control
- [x] Send work to the selected session
- [x] Announce completed work
- [x] Voice-only controls (no extra text inputs)
- [x] Mute button and voice-command mute
- [x] Compact Loki card with particle sphere, theme toggle, wake pill, session selector, expand
- [x] Frameless rounded card with transparent corners and compositor drag
- [x] Starts compact by default; desktop launcher raises the live instance
- [x] Desktop launcher and systemd user service
- [x] Conversational speech style (no code/paths/IDs read aloud)
- [x] Liquid Fusion voice-model preflight (start or add alongside)
- [ ] Device pickers
- [ ] Session creation / model picker
- [ ] Deeper progress narration
- [ ] Packaging

## Known limitations

- The speech-to-speech server has one pipeline slot. Run one voice client at a time
  (this app, the terminal client, or the test browser page).
- The app does not echo-cancel. Use headphones for reliable barge-in; otherwise
  speakers can be picked up as speech.
- The fast voice model is a concierge. It can read, send, switch, wait, and
  interrupt sessions; it does not edit files or run commands itself.
- Session creation and model switching are not in this MVP yet.

## Security / privacy

- Audio is processed locally by the speech-to-speech server.
- The app talks only to loopback endpoints.
- OpenCode credentials are read from the user's own service file.
- No credentials, tokens, logs, or user sessions are committed here.
- The voice model can only list/read/send/interrupt OpenCode sessions. It cannot
  run shell commands itself; the OpenCode agent owns its own tools and permission
  model.

## License

MIT. See `LICENSE`.

The speech-style skill is adapted from the "soul" prompt in
[fluxions-ai/vui](https://github.com/fluxions-ai/vui), Apache-2.0. Bundled fonts
are under the SIL Open Font License; see the `OFL-*.txt` files next to them.
