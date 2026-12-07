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
- a small desktop window with a session list (most recently opened first) and live captions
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

The app icon is a Joker playing card — a three-pointed jester cap with bells and
two diamond pips. `scripts/install-desktop.sh` installs it into the user's
`hicolor` icon theme (scalable SVG plus PNG sizes) and points the launcher at
`opencode-voice-console`.

The card-suit sphere is driven by the level of audio actually reaching the
speakers, not by websocket chunk arrivals. While Loki speaks, the hearts,
clubs, spades and diamonds deform, jitter and tumble with the whole sentence —
including a small floor between syllables so they never go slack.

## Voices

Kokoro is the TTS engine. These voices are downloaded into the local Hugging
Face cache; the repo does not bundle model weights and nothing is fetched at
runtime:

| Voice | Language | Notes |
| --- | --- | --- |
| `bm_george` | British English | approved default |
| `bf_emma` | British English | best British grade in the Kokoro table |
| `bm_fable` | British English | |
| `bf_isabella` | British English | |
| `bm_lewis` | British English | |
| `bf_alice` | British English | |
| `bf_lily` | British English | |
| `bm_daniel` | British English | |
| `ff_siwis` | French | replies in French |

Pick a voice from the **Voice** dropdown in the expanded window, or right-click
the compact card and use **Voice**. The choice is saved. When Loki is awake, a
change restarts the speech-to-speech service so the new Kokoro voice is loaded;
the app then reconnects by itself.

The **Speed** dropdown sets Kokoro's speaking rate. The default is **1.15×**,
a little quicker than the stock 1.0. Like a voice change, a speed change while
Loki is awake restarts the voice service and reconnects.

Press **Preview**, or use **right-click card → Preview voice**, to hear a cached
sample without changing the active voice. Samples are generated locally with
the same Kokoro setup and stored under
`~/.local/share/opencode-voice-console/voice-previews`. If Kokoro is not in
`~/.venvs/s2s`, set `KOKORO_PYTHON` to the Python that has `kokoro` installed.

The first voice or speed change updates the user's `s2s-agent.service` to read
`S2S_KOKORO_VOICE` / `S2S_KOKORO_LANG` / `S2S_KOKORO_SPEED` from
`~/.config/opencode-voice-console/voice.env`. The original unit is kept as
`s2s-agent.service.voice-backup`; the OpenCode/LLM key file is untouched.

## Hex and the microphone

Hex owns push-to-talk on this machine. The console polls `hex status --json` and
yields automatically while Hex is recording:

- Loki's microphone stream is stopped, not just ignored.
- Any reply already being spoken is cancelled and its audio buffer cleared.
- The card shows `○ Hex has mic`.
- When Hex stops recording, Loki's stream reopens and it listens again.
- A manual mute is preserved; if you muted Loki yourself, it stays muted after
  Hex finishes.

Clicking mute while Hex holds the microphone explains that Hex is using it
instead of fighting for the device.

## Loki's personality

The concierge is **Loki**, a playful trickster with a joker's timing — not a
clown. The prompt asks for dry wit, one light touch per turn, a little theatrical
relish, and card/heist imagery used sparingly. It never jokes about failures,
security, private data, lost work, or the user's frustration; when something is
serious, the act drops immediately and the answer is plain and useful. Session
replies are still summarized for the ear, never read as code or IDs.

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

Both the list in the full window and the compact card's session dropdown are
ordered by **most recently opened**, so you can pick up where you left off.
Sessions created by background agents are never opened in the UI; they fall
below the ones you have actually used, ordered by their last activity. Hover a
session to see when it was last opened, and the voice `list_sessions` tool
returns the same order with a `last_opened` field.

Saying "mute", "be quiet", "hush", or "stop listening" mutes the microphone
without a confirmation round-trip. The same intent is also intercepted from the
transcript, so the app mutes even if the small voice model misses the tool call.
Unmute by clicking the mic/status pill, since a muted microphone cannot hear you.

## Design assets

The compact card follows the supplied Loki handoff:

- 300×420 logical pixels, 20px rounded card, transparent exterior corners
- Pirata One (name), Inter (controls), Space Mono (status)
- card-suit sphere (hearts, clubs, spades, diamonds) that ripples and deforms
  with microphone and TTS levels; muted/error states freeze it
- filled mic, outlined session/expand/theme/power controls
- corner strokes stop short of the jester ornaments instead of running under them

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
- [x] Compact Loki card with card-suit sphere, theme toggle, wake pill, session selector, expand
- [x] British and French Kokoro voice picker
- [x] Adjustable Kokoro speed (default 1.15×) with local voice previews
- [x] Loki trickster/joker personality with a serious-mode escape hatch
- [x] Automatic Hex microphone handoff (pause, cancel speech, resume)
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
- `ff_siwis` is a French **TTS** voice. The current Parakeet STT profile is
  English; speaking French into it needs a multilingual ASR model.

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
