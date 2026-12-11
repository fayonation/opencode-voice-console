# OpenCode Voice Console — agent guide

A PySide6 desktop window ("Loki") that lets the owner talk to an OpenCode
session. Read this first, then `BRANCH.md` for the state of the current
branch and `docs/AUDIT.md` for known defects. `README.md` covers setup for
the ConvFill/Kokoro path on `main`.

## Navigate with graphify first

`graphify-out/graph.json` is the code graph (git hooks rebuild it on commit
and checkout). Before reading source:

- `graphify def NAME`, `graphify callers NAME`, `graphify outline FILE`
- `graphify query "how does the mic reach the recognizer"`
- `graphify explain HaruVoiceClient`

Read only the lines those point to. After editing code run `graphify update .`.
`ui.py` is ~2900 lines; never read it whole.

## Talker modes (`VOICE_TALKER`, `config.py`)

| Mode | Voice path | Who sends words to OpenCode |
|---|---|---|
| `legacy` | `VoiceClient` → s2s-agent `:8766` (Parakeet + Kokoro + LFM3 `:18088`) | LFM tool calls via `ToolExecutor` |
| `convfill` (main default) | same socket, plus `TalkerClient` → sidecar `:18090` | `TurnCoordinator` |
| `haru` (this branch) | `HaruVoiceClient` → speech.cpp `:8080` `/v1/dialogue` + `/v1/realtime` | `TurnCoordinator` with `SilentTalker` |

The target shape is talker + thinker (as in ChatGPT voice): Haru only talks
and acknowledges; the OpenCode main session interprets and does the work.
See "Direction" in `docs/AUDIT.md`.

## Files that matter

- `ui.py` — `MainWindow`: layout, compact card, the voice event pump
  (`_drain_voice`), status/pill text, model load/unload. Branches on
  `config.voice_talker` in many places.
- `haru_voice.py` — Haru client: mic capture, gates, two websockets,
  playback, server start/stop helpers.
- `voice.py` — legacy `VoiceClient`, shared `PlaybackBuffer`, `_pcm_level`.
- `talker.py` / `talker_sidecar.py` — ConvFill turn coordinator and sidecar.
- `prompts.py` — LFM instructions, `haru_card`, `spoken_gist` (readback text).
- `pending_prompts.py` — OpenCode questions (forms) and permission requests
 by voice: `spoken_prompt` reads one aloud, `answer_for` maps the next
 utterance to the reply. `TurnCoordinator` arms and answers them.
- `opencode.py` — OpenCode HTTP client (`:49374`). `tools.py` — LFM tools.
- `app.py` — single-instance entry (`VOICE_INSTANCE`).
- `scripts/haru-serve.sh` — starts speech.cpp on `Vulkan1`.
- `scripts/mic_check.py` — records the default input and prints what the
  recognizer on `:8080` heard.
- `specs/` — the original ConvFill requirements (REQ-1..7).

## Commands

```sh
.venv/bin/python -m pytest -q                      # ~75 s, 2 tests need :8080
.venv/bin/python -m pytest -q tests/test_haru_wake.py   # fast Haru unit tests
.venv/bin/python scripts/mic_check.py 5            # talk for 5 s (server up)
.venv/bin/python scripts/haru_speed.py 25          # real-time factor (server up)
tail -f ~/.local/state/opencode-voice-console/haru-serve.log
journalctl --user -u opencode-voice-console-haru.service -f
```

There is no type checker configured. Say so when reporting "done".

## Machine facts

- Haru must run on `Vulkan1` (Intel). `gpu`/`Vulkan0` is the NVIDIA card
  holding the coding model (Qwen4 via strata). Never stop strata.
- Default input is a Burr-Brown USB audio codec; output is Bluetooth
  headphones. The Haru client has no echo gate because of that. On open
  speakers, use PipeWire's `libpipewire-module-echo-cancel` source.
- Haru Q8 runs below real time here (0.66× on Vulkan1, 0.90× on CPU).
  Measure with `scripts/haru_speed.py` before blaming the client.
- Haru emits one 3200-sample frame per frame it hears, silence included,
  sends no per-reply `end`, and accepts no JSON after `start`.

## Do not

- Do not edit `~/.config/systemd/user/opencode-voice-console.service`
  (main's unit) or point it at Haru. This branch uses
  `opencode-voice-console-haru.service`.
- Do not re-enable `s2s-agent`, `convfill-talker`, `voice-web`, `local-lfm3`.
- After making changes to the app, restart `loki-web.service` if the backend
  changed, then restart the native desktop service
  `opencode-voice-console-haru.service` and bring the window forward with
  `scripts/show.sh`. The owner has authorized these restarts without a
  separate confirmation. Keep mic autostart off and leave the resident model
  and OpenCode sessions alone.
- Do not commit unless asked. `*.wav` is gitignored, including the wake clip.
- A passing pytest run is not proof the live window hears the mic. Use the
  `voice-console-debug` skill to verify the real loop.
