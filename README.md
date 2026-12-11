# OpenCode Voice Console

A local, low-latency voice front end for [OpenCode](https://opencode.ai)
sessions. Speak an instruction, hear it accepted within a few hundred
milliseconds, and hear the result read back when the session finishes.

Everything on the voice path runs on this machine. OpenCode sessions keep
their own models, tools and permission model; the voice layer only binds an
utterance to one session, forwards it verbatim, and narrates what happened.

## Plan D — this branch (`feat/plan-d-shared-qwen`)

Loki speaks with Kokoro, hears with Parakeet, and uses the resident Qwen4
through local admission for short voice turns with thinking off. The intended
two-slot trial shares that same instance with the coding worker. The desktop
doesn't start or reconfigure Qwen4; see [BRANCH.md](BRANCH.md) for the slot
preflight and distinction between the running smoke test and the two-slot trial.

```bash
systemctl --user start loki-plan-d-desktop.service
bash scripts/loki-plan-d.sh desktop --show
```

Click **Start voice** to open the mic. Plan D has its own backend on `8794`.

Every plan also lists in the window's **Plan · X** button: switch the whole
stack to another plan in one go, load one plan's services without closing the
current one, or stop a plan. Each step's output is kept in a log with a
**Copy log** button for pasting errors back to an agent.

## Plan C — separate trial (`feat/plan-c-hybrid-voice`)

The desktop uses warm **Kokoro-82M** for continuous playback, **Parakeet TDT**
with Silero/Smart Turn for recognition, and Plan B's private **LFM3-1.7B** voice
brain. It has its own backend on port `8793`, turn history and desktop instance.
The existing audio service on `8791` and voice brain on `8084` are reused.

Start or raise the installed desktop with:

```bash
systemctl --user start loki-plan-c-desktop.service
bash scripts/loki-plan-c.sh desktop --show
```

Click **Start voice** to open the mic. See [BRANCH.md](BRANCH.md) for the service
layout and benchmark results.

## Plan B — separate trial (`feat/plan-b-duplex-voice`)

`main` remains **V1**: Kokoro speech, Parakeet recognition, gateway intent. This
branch keeps V1's session binding, routing, worker watch and UI, and replaces
the voice path with local engines that fit this machine:

| Role | Service | Port | Model |
|---|---|---|---|
| Speaks | `loki-plan-b-tts.service` | 8082 | LFM3-Audio-2B Q8 (llama.cpp, CPU), streaming PCM |
| Hears | `loki-plan-b-asr.service` | 8083 | Nemotron 3.5 streaming ASR + Silero VAD (speech.cpp) |
| Thinks | `loki-plan-b-chat.service` | 8084 | LFM3-1.7B-heretic Q4, JSON-schema output, one slot |
| Orchestrates | `loki-plan-b-web.service` | 8792 | this branch's backend, its own SQLite state |

The coding worker stays on the shared 35B model; the 1.7B exists so worker
generation cannot starve conversation.

```bash
export VOICE_TALKER=local LOKI_LFM3_TTS=1 LOKI_STREAMING_ASR=1 \
       LOKI_BACKEND_URL=http://127.0.0.1:8792 LOKI_CHAT_URL=http://127.0.0.1:8084 \
       VOICE_INSTANCE=opencode-voice-console-plan-b
.venv/bin/python -m opencode_voice_console --full
```

Key behaviours: turn-taking follows the recogniser (not a timer); a trailing-off
utterance is held, judged by the voice brain, and combined with what follows;
filler-only speech is never sent; one worker action at a time; late receipts
settle truthfully; status/repeat/identity never call a model; Hex keeps the mic
when it dictates.

The header exposes every engine with Reload/Stop (`All` opens the full panel
with Load/Reload/Stop, debug-data size and cleanup). A wave and an utterance
strip above the conversation show what was heard and what happened to it, and
the speed badge reports the thinking model's tokens/s.

Debug trail (local only, pruned automatically): utterance WAVs in
`~/.local/state/opencode-voice-console/audio/YYYYMMDD/` kept **2 days**,
`transcripts.log` and `voice-debug.log` trimmed to **2 MB**, turn records
**30 days**.

Full configuration, measurements and known limits: **`BRANCH.md`**.

> The sections below describe **V1 on `main`** (ConvFill/Kokoro, Haru
> experiments). They are kept for reference and are not the running setup on
> this branch.

## What it is

- **A concierge, not a coder.** The voice layer never edits files or runs
  commands. It lists, reads, sends to, waits on and interrupts OpenCode
  sessions. The OpenCode agent owns the actual work.
- **One utterance → one session.** At speech start a turn binds immutably to
  the selected session. Duplicate ASR finals are deduped, and a completion
  that lands after you switched away stays labelled with the session it
  belongs to.
- **Audible ack, then silence.** You get an acknowledgement within the
  deadline, then sparse fillers only every ≥20 s while the session works, then
  the final result once. Intermediate agent chatter is *shown* in the UI but
  not spoken (see `CONVFILL_PROGRESS_RELAY`).
- **Two talker backends.** `convfill` (default) is a warm Qwen-0.6B-ConvFill
  sidecar plus Kokoro. `legacy` is the old LFM3 responses-API concierge, kept
  byte-for-byte as the rollback path.

## What it is using

| Layer | Component | Where it runs |
| --- | --- | --- |
| GUI | PySide6 (compact Loki card + expanded window) | this project, `.venv` |
| Realtime audio | `speech-to-speech` OpenAI-Realtime-compatible WebSocket server | `s2s-agent.service`, `:8766` |
| STT | NVIDIA Parakeet TDT (`parakeet-tdt`, CPU) | inside s2s-agent |
| TTS | Kokoro-82M (`kokoro`, CPU, British/French voices) | inside s2s-agent **and** the talker sidecar |
| VAD / turn taking | s2s VAD + Smart Turn v3.2 | inside s2s-agent |
| Concierge talker | Qwen-0.6B-ConvFill (`vysri/Qwen-0.6B-ConvFill`, bf16) | `convfill-talker.service`, `:18090` |
| Legacy talker | LFM3-1.7B-heretic Q4_K_M via llama-server | `local-lfm3.service`, `:18088` |
| Session API | OpenCode HTTP API (Basic auth) | OpenCode server, `:49374` |
| WebSocket client | `websockets` (sync) | this project |
| Audio device | `sounddevice` (PortAudio) | this project |

Model weights are **not** bundled and nothing is fetched at runtime. They live
in the local Hugging Face cache / model store.

## Requirements

- Linux desktop, developed on KDE Wayland (X11 works with `QT_QPA_PLATFORM=xcb`)
- Python 3.12+
- A running OpenCode server (`opencode serve` or the desktop service)
- A running speech-to-speech server exposing the OpenAI Realtime API
- `systemctl --user` (for the sidecar and voice unit), and a Python with
  `torch` + `transformers` + `kokoro` for the sidecar (this machine:
  `/home/fay/.venvs/s2s/bin/python`)

Default endpoints:

```text
OpenCode        http://127.0.0.1:49374
Voice (s2s)     ws://127.0.0.1:8766/v1/realtime
Talker sidecar  http://127.0.0.1:18090
LFM3 (legacy)   http://127.0.0.1:18088
```

## Setup

### 1. Install the console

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

### 2. Install the talker sidecar unit

The sidecar must run under a Python that has `torch`, `transformers` and
`kokoro` (the s2s venv here). Point the unit at your ConvFill snapshot:

```bash
# scripts/convfill-sidecar.sh
export CONVFILL_MODEL_DIR=~/Models/store/huggingface/hub/models--vysri--Qwen-0.6B-ConvFill/snapshots/<rev>
export CONVFILL_PORT=18090
export CONVFILL_THREADS=6
```

```bash
systemctl --user link "$PWD/../../.config/systemd/user/convfill-talker.service"  # or copy it
systemctl --user enable --now convfill-talker.service
curl -s http://127.0.0.1:18090/health    # {"ready": true, ...}
```

The sidecar loads the model once (≈2–6 s), warms Kokoro for both voice
families, and then serves `/health`, `/session/reset`, `/turn/start`,
`/turn/thought` (NDJSON sentence stream with PCM) and `/turn/commit`,
`/turn/cancel`.

### 3. Install the console service and launcher

```bash
./scripts/install-service.sh
./scripts/install-desktop.sh
```

The unit starts compact with voice off; click the status pill or mic to wake
it. The desktop entry raises the existing window over a local single-instance
socket instead of starting a second voice client.

### 4. Run it directly (optional)

```bash
./scripts/run.sh            # compact card
./scripts/run.sh --full     # expanded
./scripts/run.sh --voice    # start listening immediately
```

### 5. Verify

```bash
curl -s http://127.0.0.1:18090/health            # sidecar ready
curl -s http://127.0.0.1:18088/health            # LFM3 (legacy only)
systemctl --user is-active s2s-agent.service opencode-voice-console.service
.venv/bin/python -m pytest tests/ -q             # 54 tests, offline
curl -s localhost:49374/api/session -u opencode:<password>   # OpenCode reachable
```

## Configuration

Everything is environment-driven (`Config` in `config.py`).

| Variable | Default | Meaning |
| --- | --- | --- |
| `OPENCODE_URL` | `http://127.0.0.1:49374` | OpenCode HTTP API |
| `OPENCODE_PASSWORD` | from `~/.config/opencode/service.json` | Basic auth password |
| `VOICE_URL` | `ws://127.0.0.1:8766/v1/realtime` | Realtime voice WebSocket |
| `VOICE_TALKER` | `convfill` | `convfill` \| `legacy` (rollback) |
| `CONVFILL_URL` | `http://127.0.0.1:18090` | Talker sidecar |
| `CONVFILL_ACK_DEADLINE_MS` | `250` | First-sentence budget before cached-Kokoro ack |
| `CONVFILL_FIRST_FILLER_MS` | `5000` | First filler after the ack |
| `CONVFILL_REPEAT_FILLER_MS` | `20000` | Minimum repeat filler interval |
| `CONVFILL_PROGRESS_RELAY` | off | Speak intermediate assistant messages mid-turn |
| `CONVFILL_TURN_TTL_S` | `1800` | Sidecar reaps turns with no activity |
| `VOICE_MAIN_SESSION` | empty | Session to forward to (id or title); empty = active |
| `VOICE_MODEL` / `VOICE_MODEL_UNIT` | `lfm3-1.7b-heretic` / `local-lfm3.service` | Legacy voice LLM |
| `VOICE_LLM_URL` | `http://127.0.0.1:18088` | Legacy LLM telemetry |

Voice profile (`S2S_KOKORO_VOICE` / `_LANG` / `_SPEED`) is written to
`~/.config/opencode-voice-console/voice.env` and read by `s2s-agent.service`;
the original unit is preserved as `s2s-agent.service.voice-backup`.

### Rollback

`VOICE_TALKER=legacy` restores the LFM3 concierge path unchanged. Wiring it
into the unit and restarting is enough — no code changes.

## Architecture

```text
┌───────────────────────────────────────────────┐
│  Voice Console (PySide6)                      │
│  sessions · captions · mic · tool executor    │
│  └── TurnCoordinator                          │
│        binding · dispatch · dedup · ack       │
│        fillers · progress · latency stats     │
└───────┬───────────────┬───────────────────────┘
        │ Realtime WS   │ HTTP
        ▼               ▼
  s2s-agent :8766    convfill-talker :18090
  Parakeet STT         Qwen-0.6B-ConvFill (bf16)
  Kokoro TTS           Kokoro (warm KPipeline)
  Smart Turn VAD       per-session dialogue state
        │
        │ responses API (legacy path only)
        ▼
  local-lfm3 :18088

        │ HTTP + Basic auth
        ▼
  OpenCode :49374 — sessions · prompts · messages
```

`TurnCoordinator` (`talker.py`) owns the lifecycle:

1. `speech_started` → `begin_utterance(session)` binds a `Turn` to the session.
2. ASR final → verbatim `client.prompt(session, text)`; duplicates inside 2 s
   are dropped.
3. Ack thread races the sidecar against `CONVFILL_ACK_DEADLINE_MS`; on timeout
   it plays the cached Kokoro ack instead (never both).
4. Watch thread polls the session once a second: committed assistant messages
   become `reasoner.progress` events; when the session goes idle the final
   text is spoken and the sidecar turn is committed.
5. Fillers (`<sil>` knowledge calls) fire only after `FIRST_FILLER_MS` and at
   most every `REPEAT_FILLER_MS`, and never while our own audio is playing.
6. Barge-in / session switch cancels the sidecar generation immediately.

## Voices

Kokoro voices are downloaded into the local Hugging Face cache at install time
(the repo bundles no weights):

| Voice | Language | Notes |
| --- | --- | --- |
| `bm_george` | British English | approved default |
| `bf_emma` | British English | strongest British grade |
| `bm_fable`, `bm_lewis`, `bm_daniel` | British English | |
| `bf_isabella`, `bf_alice`, `bf_lily` | British English | |
| `ff_siwis` | French | replies in French (needs multilingual ASR) |

Pick a voice or speed in the expanded window, or right-click the compact card.
While Loki is awake a change restarts `s2s-agent` and reconnects. **Preview**
generates a cached sample under
`~/.local/share/opencode-voice-console/voice-previews`; set `KOKORO_PYTHON` if
Kokoro is not in `~/.venvs/s2s`.

## Hex and the microphone

Hex owns push-to-talk. The console polls `hex status --json` and yields while
Hex records: the mic stream stops, queued speech is cancelled, the card shows
`○ Hex has mic`, and a manual mute is preserved across the handoff.

## Loki's personality

Loki is a playful trickster with a joker's timing, not a clown — dry wit, one
light touch per turn, card/heist imagery used sparingly. It never jokes about
failures, security, private data or lost work, and drops the act entirely when
something is serious. Session replies are summarized for the ear: no code, no
paths, no identifiers.

## Voice tools

`list_sessions`, `select_session`, `send_message`, `read_session`,
`session_status`, `wait_for_session`, `interrupt_session`, `set_microphone`.

Tool results omit session and message IDs on purpose, so the voice model has
nothing long to read aloud and addresses sessions by title.

Saying "mute", "be quiet", "hush" or "stop listening" mutes without a
confirmation round-trip; the intent is also intercepted from the transcript so
it works even if the model misses the tool call.

## Things that are deliberately not spoken

- Hidden reasoning / chain-of-thought.
- Intermediate agent status chatter (shown in the UI, `CONVFILL_PROGRESS_RELAY`
  re-enables speech).
- Raw tool logs, file paths, session/message IDs, URLs, code blocks.
- Fabricated percentages, ETAs or step counts (REQ-4.2).

## Measured behaviour (this machine)

| Metric | Gate | Measured |
| --- | --- | --- |
| Dispatch after ASR final | p95 ≤ 100 ms | 54 ms |
| Audible ack (warm / cached) | p95 ≤ 500 ms | 295 ms |
| Playback clear on barge-in | p95 ≤ 200 ms | <1 ms |
| Cancel round-trip on new turn | p95 ≤ 200 ms | 10 ms |
| Cross-session / duplicate delivery | 0 | 0 |
| Leaked boundary tokens spoken | 0 | 0 |
| Main-inference (LFM3) degradation | ≤ 5% | 4.7% |

Test suite: 54 offline tests (`tests/test_core.py`). A live harness,
`/tmp/opencode/real_session_regression.py`, drives real OpenCode + sidecar
through the failure matrix and prints the gate table.

## MVP scope

- [x] Session list with status, project, model, search
- [x] Live voice transcript and session transcript
- [x] Voice tool calls for session control
- [x] Send work to the selected session
- [x] Announce completed work
- [x] Mute button and voice-command mute
- [x] Compact Loki card (card-suit sphere, theme toggle, wake pill)
- [x] British and French Kokoro voices, adjustable speed, previews
- [x] Automatic Hex microphone handoff
- [x] Desktop launcher and systemd user service
- [x] ConvFill talker: verbatim dispatch, 250 ms ack, sparse fillers
- [x] Per-session dialogue state, replay dedup, labelled background results
- [x] Latency instrumentation (`[voice-stats]`, p50/p95, cache rate)
- [ ] Device pickers
- [ ] Session creation / model picker
- [ ] Packaging

## Known limitations

- The speech-to-speech server has one pipeline slot — run one voice client at
  a time.
- No echo cancellation: use headphones for reliable barge-in.
- The voice layer is a concierge; it does not edit files or run commands.
- `ff_siwis` is a French TTS voice; Parakeet STT here is English-only.
- The sidecar's knowledge feed is synchronous, so a long multi-sentence
  response delays the next filler tick (interval always stays ≥20 s).
- Two local patches to the `speech_to_speech` package must be re-applied after
  any upgrade: the `_input_terminal_disposition` ASR-final stall fix and
  `responses_api_request_timeout_s` 75 s.

## Security / privacy

- Audio is processed locally; the app talks only to loopback endpoints.
- OpenCode credentials come from the user's own service file, are never
  committed, and are never logged.
- The voice model can list/read/send/interrupt sessions; it cannot run shell
  commands. The OpenCode agent owns its own tools and permissions.

## License

MIT. See `LICENSE`.

The speech-style skill is adapted from the "soul" prompt in
[fluxions-ai/vui](https://github.com/fluxions-ai/vui), Apache-2.0. Bundled
fonts are under the SIL Open Font License; see the `OFL-*.txt` files beside
them.
