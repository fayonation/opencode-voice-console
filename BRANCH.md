# Loki — voice experience recovery and experiment plan

## Plan D — one Qwen4 (`feat/plan-d-shared-qwen`)

Plan D keeps Plan C's Kokoro and Parakeet audio service on `8791`. The desktop
and its separate backend use `loki-plan-d-desktop.service` and
`loki-plan-d-web.service` (`8794`). Conversation and the OpenCode worker both
use the existing Qwen4 Heretic v2 through local-admit (`18081`). Only Loki's
requests use `reasoning_effort: none`, a 160-token output cap, a short prompt,
and a 12-second admission deadline. The worker's model and effort are its own.

The two-slot target is **two shared concurrent requests**, not reserved
engine slots. Loki asks for lead queue priority; it does not preempt a running
request. The saved Strata profile `loki-plan-d` points at the current model
configuration with `parallel=2`. `strata serve --profile loki-plan-d --plan`
maps it to engine `--batch 2` without loading anything. The existing
`local-model` Strata row passes `args` to the launch command; a two-slot launch
uses `["--parallel", "2"]` and should report `"slots": 2` to local-admit
after the engine confirms the capacity. The current running process and
admission gate still have one slot. A two-slot launch needs an owner-controlled
Strata restart and a fit check; the current model leaves about 1 GiB of VRAM
free, so the existing 262K context is not assumed to fit twice. Admission can
also reduce effective slots when throughput drops.

Acceptance: through `18081`, start a bounded coding-shaped request and send a
short Loki turn after it starts generating. Verify that both stream before the
first finishes and record voice time to first audio and worker tokens/second.
An idle voice reply or two accepted HTTP requests alone do not prove overlap.

**General Live Chat** is the separate, working two-model preset for Plans B/C.
It manages the existing Qwen4 and starts the fixed-port CPU LFM3 companion
(`loki-plan-b-chat.service`, `8084`) if needed. The companion stays outside the
coding gateway and stays available to B/C when the preset is unloaded.

### Monitoring (token-economical)

`GET /api/diagnostics` on the Plan D backend computes a small snapshot locally:
recent turn failures (error, uncertain, ambiguous, cancelled, a chat turn over
five minutes), a trailing utterance that was heard but never sent, reply
stutter (playback gaps ≥ 0.35 s), audio device underruns, a turn end that
waited six seconds or more, and whether the audio service or the voice model
is down. It parses the app's own logs, so a check costs no model tokens.

The automation **Loki Plan D monitor (alerts only)** runs that check once a
minute in Code Mode and sends nothing while the snapshot is healthy. It sends
one short line when a problem appears, and stays quiet about the same problem
for 30 minutes. The older turn-by-turn monitors are paused: they echoed every
finished turn and repeated the whole backlog.

### Plan switcher (in the window)

The header has a **Plan · X** button next to **All**. It opens a Plan profiles
window listing Plans B, C and D with their state, and three actions per plan:

- **Switch to this plan** — one go: stop the other plans' units (stops happen
  first so ports and the microphone are freed), load Qwen4 if the plan needs it,
  start this plan's units, then open its window.
- **Load** — start only this plan's services (no window) after stopping the
  others, so a forgotten previous plan cannot stay resident.
- **Stop plan** — stop this plan's services and its window.

The same rule is enforced by systemd itself: every unit of a plan carries
`Conflicts=` against the units of the other plans. Starting Plan B from the
tray, a shortcut or `systemctl --user start` therefore stops Plan D's window
and backend first, so two plans can never share the microphone or a port. Plan
B now has a persistent desktop unit (`loki-plan-b-desktop.service`) and its own
launcher (`scripts/loki-plan-b.sh` in that checkout) so it can be managed the
same way as C and D.

Every step is listed in a log with its exact command result, and **Copy log**
puts it on the clipboard for pasting into an agent. A failed unload stops the
switch instead of starting the new plan on top of a busy port. `LOKI_PROFILE`
tells the window which plan it is; the launchers set `c` or `d`.

### Push to talk

Hold **Super+Space** (either Meta key plus Space) and talk; release either key to
send. Super alone is ignored, so the desktop launcher shortcut still works, and
a bounced release cannot restart the same turn. The keys are read from the
kernel input devices (udev `uaccess` tag, added by
`/etc/udev/rules.d/70-loki-push-to-talk.rules`), so it works while the window is
in the background. A rising cue marks the open mic and a falling cue the end;
release finishes the turn immediately instead of waiting for silence.

While the mic is held open the app takes no typing: the focused field loses
focus, and key presses are swallowed application-wide, so the chord's space and
any words typed at the keyboard never reach the filter box or composer. Focus
returns on release. Escape still passes through.

Voice has three explicit modes in the transport row: **Off**, **Live** (continuous
listening, turns end on silence) and **Push to talk** (the microphone is closed
until Super+Space or the PTT button is held). The chosen mode is highlighted,
and the mode is applied to the voice client as it starts.

The **Push to talk · Super+Space** mode button is also the hold control, in both
views: click it to select that mode, hold it (or hold Super+Space) to talk. It is
green while selected and turns red for as long as the microphone is actually
held open. There is no separate hold button, so the transport row keeps three
voice buttons: **Off**, **Live**, **Push to talk**. A hold while voice is off
starts voice and then begins the turn, so the first press is not swallowed.

#### Push to talk must not lose the live experience

Push to talk changes only *when the microphone is open*; everything after a turn
must behave exactly as it does in Live.

- **Speaking is gated by mute, not by the microphone.** `_say`, `_ack` and the
  spoken receipts used to return when `_capturing()` was false. In Push to talk
  the mic shuts on release, so every answer was dropped silently: the worker
  result arrived (`speech_end_to_reply_observed`) and `speech()` was never
  called. They now check `_audible()` (not muted, Hex not holding the mic).
- **The held turn owns the speaker.** A reply paused by a hold is discarded when
  the held turn is dispatched, so it cannot resume over the new answer. Holding
  with nothing said resumes it.
- **The same live signals while held.** The held path emits `mic_level` (the
  level meter/wave react) and one `speech_started` per hold (the UI shows
  "Hearing you…" and a coordinator binds the session), and keeps the two-second
  rolling buffer.
- **Honest idle status in Push to talk:** the pill reads
  `Push to talk · hold Super+Space`, never `Listening`, and a long hold stays in
  "Hearing you…" instead of being reset after four seconds.
- **No false "No microphone signal":** the mic watchdog ignores the deliberately
  closed microphone between holds.
- **Playback gap tracing restored** (`playback gap N s`), which the diagnostics
  monitor needs to detect stuttered replies; the earlier buffering rewrite had
  removed it. Audio-device underruns are still counted.
- **A released turn is final.** The release path calls `_examine(...,
  trust_release=True)`: any non-empty transcription is sent, even if the engine
  or the tail heuristic calls it unfinished. Only silence gets "Didn't hear
  anything". A 15 s request ending "...the opponent is at the top." was
  transcribed perfectly and then refused as a `fragment` because `top` is three
  letters; verified fixed with that exact clip.
- **The clipped-tail heuristic respects punctuation.** A short final word is a
  clipped token only when the sentence is unpunctuated (or is a single bare
  word such as "St."); "...at the top." is a finished sentence.
- **A breath no longer starts recognition.** The first endpoint check ran after
  0.35 s of silence, which is inside a sentence ("I asked to *please* keep me
  updated"), and every check blocks the capture loop for the whole
  transcription. A turn that paused mid-thought therefore paid 2.5 s for a
  check it did not need, was 2.5 s behind afterwards, and checked the real end
  late: 6.9 s from last voice to submit. It now waits 1.0 s (`FIRST_CHECK_PAUSE`)
  for the first check; 0.35 s still triggers the "heard" tone.
- **Long think-pauses are shortened before recognition.** Recognition cost grows
  with clip length and the whole turn was re-sent on every check: 12.8 s of
  audio (5 s of speech, an 8 s think-pause) cost 3 s. `condense_gaps` keeps the
  first 0.6 s of any silence longer than 2 s; shorter breaths are untouched
  because cutting those changed the transcription. The stored clip and logged
  transcript stay complete. Measured on the same failed turn: submit 6.9 s →
  2.2 s after the last voiced frame.
- **"Going on?" is a finished question.** `on` joined the words that a full stop
  settles, so "What is going on?" no longer prompts "Only caught part of that".

### Conversation quality fixes after the first live Plan D session
The first live session showed answers that sounded evasive: “I can’t confirm
the details”, “I’m not able to send messages”, and a status report that only
said “Fixed and verified”. The cause was context and routing, not the model:

- **Last completed work is now in the prompt.** The most recent finished
  worker result is passed as data, so “what did we finish?” is answered from
  the record instead of from the one-line summary.
- **“What did we do last?” is deterministic.** It never calls the model: the
  answer is the last finished result, two sentences, with how long ago it
  finished. Same for status reports, whose excerpt grew from 110 to 220 words.
- **“Ask the worker” is a consultation, not a task.** The request is routed as
  action and the worker is told to answer the referenced question and not to
  change files.
- **Short utterances are accepted.** “What is the last task that we did?” was
  rejected as a fragment because `did` was treated as a clipped word.
- **Nothing heard is silently dropped.** If a word was recognised and a later
  recognition pass over more noise returns nothing, the recognised text is sent
  instead of the turn ending in “didn’t catch that”.
- **Faster turns.** A question or finished sentence now waits 1.2 s for a
  continuation instead of 3.0 s. A replayed status clip dispatched 0.81 s after
  the last voiced frame (0.95 s for the last-task question), against 3.0 s
  before.


## Plan C — hybrid voice (`feat/plan-c-hybrid-voice`)

Plan C uses Kokoro-82M for buffered spoken replies, Parakeet TDT with
Silero/Smart Turn for capture, and Plan B's private LFM3-1.7B text model for
voice routing. The three roles stay local. The OpenCode worker keeps its own
model and runs independently of the voice turn.

| Role | Address | Service |
|---|---|---|
| Speech and default recognition | `127.0.0.1:8791` | Existing warm `loki-web.service` CPU audio endpoints |
| Voice conversation | `127.0.0.1:8084` | Existing `loki-plan-b-chat.service` |
| Plan C turns and routing | `127.0.0.1:8793` | `loki-plan-c-web.service`, with an independent SQLite database |
| Desktop | `opencode-voice-console-plan-c` | `loki-plan-c-desktop.service`, mic opt-in |

`scripts/loki-plan-c.sh backend` and `scripts/loki-plan-c.sh desktop --full`
are the entry points for those units. To raise the running window, use
`bash scripts/loki-plan-c.sh desktop --show`. The audio service and voice
brain are shared, so the window only controls the Plan C backend. Barge-in
cancels local playback rather than cancelling speech on the shared server.
Worker completions speak a short excerpt of the result without a second
model call; the full result stays in the conversation.
Set `LOKI_STREAMING_ASR=1` on the desktop to opt in to the existing CPU
Nemotron service, or use `LOKI_STREAMING_ASR_URL` for an alternate instance.

During the busy-worker benchmark at 1.15×, Kokoro produced the medium and long
test replies in **3.8 s / 7.8 s**, against **10.1 s / 19.4 s** for LFM3-Audio.
With additional CPU and memory contention that became **7.5 s / 14.7 s**
against **58.1 s / 100.5 s**. These are times to complete synthesized audio,
not end-to-end voice-turn times. The desktop waits for complete audio before
playback. Parakeet made two word errors across 40 reference words in both
conditions; CPU Nemotron was faster on several clips but missed the final on
one stress clip within the test window. These are small replay samples.
Intel Nemotron returned all four stress clips but made 10 word errors across
the same 40 words. Haru on Intel sustained 0.63× real time during ordinary
worker activity and 0.37× under added pressure. No sustained idle window was
available without interrupting the worker.

The local state, WAVs and timing traces live in
`~/.local/state/opencode-voice-console-plan-c/`. This workstation's Plan C
database was seeded from a read-only snapshot of Plan B. Benchmark traces and
generated WAVs are under `/tmp/opencode/loki-audio-bench.KfcVA2/`.

## Plan B — configuration of the previous trial (Dec 11)

Branch `feat/plan-b-duplex-voice`. **V1 on `main` is untouched and stays the
production app.** This branch reruns Loki's voice path on engines that fit this
machine: V1's session binding, routing, worker watch and UI are kept; spoken
output, recognition and the conversational model are replaced.

### Services

| Role | Unit | Port | Model / engine |
|---|---|---|---|
| Speaks | `loki-plan-b-tts.service` | `:8082` | LFM3-Audio-2B Q8 on llama.cpp, CPU, 10 threads, `--metrics`. Streams PCM (`speech_chunks`, 0.5 s blocks). Voices are one female + one male per language; pinned to `da:male` (Loki) and `fr:female` (Luna). |
| Hears | `loki-plan-b-asr.service` | `:8083` | speech.cpp with `nemotron-3.5-asr-streaming-0.6b` + `silero-vad`. `/v1/realtime`: speech_started, partial `…transcription.delta`, speech_stopped, `…completed`. Server VAD silence 1000 ms. |
| Thinks | `loki-plan-b-chat.service` | `:8084` | **LFM3-1.7B-heretic Q4_K_M** on llama.cpp, CPU, 6 threads, `-c 8192 -np 1` (one slot: `-np 4` silently divides context to 2048 and caused HTTP 500s), `--metrics`, JSON-schema output. |
| Orchestrates | `loki-plan-b-web.service` | `:8792` | This branch's `opencode_voice_console.web`, **no `--audio`** (Kokoro is not in this path). State file `web-plan-b.sqlite3`, seeded from V1 so history carried over. |

The **coding worker stays on the shared 35B (Qwen4) through strata**; the 1.7B is
only the voice brain, so worker generation cannot starve conversation (before
this split, replies waited 20–100 s behind the worker).

### Window environment (desktop trial window)

```
VOICE_TALKER=local
LOKI_LFM3_TTS=1                 # speak through :8082
LOKI_STREAMING_ASR=1            # recognise through :8083
LOKI_BACKEND_URL=http://127.0.0.1:8792
LOKI_CHAT_URL=http://127.0.0.1:8084   # voice brain; backend uses the same
VOICE_INSTANCE=opencode-voice-console-plan-b
OPENCODE_VOICE_AUTOSTART=0
```

`LOKI_CHAT_URL` absent ⇒ the shared gateway (`:18081`) is used instead.

Start scripts: `scripts/lfm3-serve.sh`, `scripts/nemotron-serve.sh`,
`scripts/loki-web-plan-b.sh`. Units live in `~/.config/systemd/user/`
(`loki-plan-b-{tts,asr,chat,web}.service`; the window is a transient unit).

### Behaviour that differs from V1

- **Turn-taking**: the recogniser decides when you stopped, not a timer. A final
  transcript is either sent immediately (clear ending, >3 words), held for the
  model's opinion when it trails off, or combined with what follows within the
  hold window. Filler-only utterances ("um", "uh") are held and discarded —
  never sent to the model.
- **The model judges the pause**: `POST /api/endpoint` asks the voice brain
  `{complete, prompt}`; if it says incomplete, Loki waits 4 s then says the
  model's own short line ("Go on…"). If the brain cannot answer within 1.5 s the
  text shape decides, so a busy model never blocks a turn.
- **One action at a time**: a second work request while another is in flight is
  refused with *“The worker is already on … so I did not start a second task.”*
  (OpenCode would otherwise merge two instructions and copy one result onto both).
- **Late receipts**: a turn whose session is no longer selected is cancelled
  quietly; a queued action the worker no longer holds settles to `ambiguous`
  after 10 min with a truthful line instead of looking pending forever.
- **Facts**: once per session the worker is asked what is implemented; the list
  is cached 30 min and injected as "already implemented, do not propose these".
- **Deterministic answers**: status, repeat ("didn't catch that" included),
  busy/done, identity and presence never call a model.
- **Mic ownership**: Hex's JSON misses dictation, so busy detection also checks
  Hex's PipeWire capture stream; while Hex holds the mic the capture loop stops
  and the status says so.

### UI

- Header: engine cluster (`Voice · LFM3-Audio`, `Hearing · Nemotron`,
  `Backend · port 8792`, `Thinking · <model>`) with Reload/Stop per unit and
  **All** for the full Engines window (Load/Reload/Stop/Reload all, plus
  *Debug data* size and **Clean now**).
- Start voice becomes a green **Live** button while running.
- Wave row above the conversation: 170 px mic/out meter plus a strip of the last
  six utterances with what happened to each — `heard` (amber), `combined`
  (blue), `sent` (green) — so "what I said" can be compared with "what was sent".
  The meter keeps moving with your voice while the status says *Thinking*.
- Conversation: chat cards with timestamps and state chips (done/working/failed),
  replies attributed to Worker or Luna/Loki, bottom-anchored, themed scrollbars.
- Speed badge shows the **thinking** model's tokens/s (`:8084`), `–` when idle.

### Debug trail and retention

| What | Where | Kept |
|---|---|---|
| Utterance audio (16 kHz mono, 1.5 s preroll) | `~/.local/state/opencode-voice-console/audio/YYYYMMDD/*.wav` | 2 days |
| Transcripts + decision + audio path | `…/transcripts.log` | trimmed to 2 MB |
| Timing trace (onset, submit, playback gaps) | `…/voice-debug.log` | trimmed to 2 MB |
| Conversation turns | `…/web-plan-b.sqlite3` | 30 days |

Cleanup runs at launch and daily (`housekeeping.py`), and from the Engines
window. Nothing is uploaded. `-unbound.wav` files are audio for finals that
arrived without an onset — evidence, not a normal case.

### Measurements (this machine)

| Path | Result |
|---|---|
| Speech engine (LFM3-Audio Q8, CPU) | RTF 0.74–0.95 idle-ish, 1.5–2.2 under load; first streamed PCM 0.67 s at 1× |
| Voice brain (LFM3-1.7B Q4, CPU) | 0.8–3.6 s per route decision; 27 tok/s while generating |
| End-to-end voice reply | ~5 s typical with the private brain; 20–100 s when it shared the 35B slot |
| Recognition | 5.46 s utterance transcribed in 0.42 s; submit ~1 s after last voiced frame |
| Rejected alternatives | Qwen3-TTS 0.6B CPU RTF 5.4; Haru Q8 on iGPU 0.58× real time; Qwen CustomVoice has no British timbre |

### Commands

```bash
# branch tests (PYTHONPATH is required: otherwise the installed V1 package runs)
PYTHONPATH=$PWD/src .venv/bin/python -m pytest -q \
  tests/test_local_voice.py tests/test_web_backend.py tests/test_local_conversation.py

systemctl --user status loki-plan-b-{tts,asr,chat,web}.service
curl -fsS 127.0.0.1:8082/health 127.0.0.1:8083/health 127.0.0.1:8084/health
curl -fsS 127.0.0.1:8792/api/thinker
tail -f ~/.local/state/opencode-voice-console/{transcripts.log,voice-debug.log}
```

### Known limits

- `da:male` / `fr:female` read English with Danish and French accents by design;
  more English timbres need another engine (Pocket TTS / Piper).
- Voice replies, speech synthesis and the worker share the CPU. Under heavy
  worker load playback can gap (logged as `playback gap`); the audio itself is
  complete.
- The voice brain's context is 8192 tokens; very long sessions plus worker
  context will need trimming or a larger context.
- Worker "facts" prompting is visible as a turn inside the OpenCode session.
- Plan C (Qwen voices) parked; Haru (true duplex) parked behind its real-time gap.

### History

The sections below are the earlier recovery work (Dec 9–10) and remain as
reference. They no longer describe the running configuration.

### Historical plan (pre-Plan B)

**Branch:** `feat/haru-speechcpp-voice` · **Handoff:** 2026-12-10  
**Status:** OPEN — real owner experience is not satisfactory; no production winner yet.  
**Scope:** This replaces BRANCH.md and consolidates the older voice plans, Dec 9 report, Haru working config and latest Dec 10 branch report. Follow the checklist below, update this same file as work progresses, and stop once the experience works. Do not start another open-ended optimization project.

## Expanded native view redesign (Dec 10)

Matches the web client's controls, native PySide6 only:

- Session column: filter, New session, list, Refresh.
- Voice row: Start voice, Mute, Stop talking, End voice, voice selector, speed, Preview, Session activity toggle, Compact, theme.
- Conversation pane first, with a typed composer (Enter or Send) going through the same durable backend.
- Pending question/answer panel with exact request binding; shown only when one request is waiting.
- Session activity collapsed by default in its own pane.

Verified in the actual Qt window on Wayland: all expected controls present, typed composer turn produced the grounded reply in the pane, Start voice reached `Listening` with `LocalVoice` running and backend healthy, then stopped. Screenshots `/tmp/opencode/expanded-final.png` and `expanded-listening.png` inspected. `tests/test_local_voice.py` + `test_web_backend.py`: 12 passed.

The running Desktop-shortcut app (PID from service) now uses `VOICE_TALKER=local`, autostart off, backend up on :8791.

## Latest correction — native PySide6 only (Dec 10)

Owner asked for the simplest working link: keep the proven backend unchanged and connect the native UI to it. Implemented exactly that.

- `backend_link.py`: thin stdlib HTTP client for `http://localhost:8791` (same requests the browser makes). No browser, no model loading in the Qt venv, no Haru.
- `local_voice.py`: native mic capture (sounddevice) → backend `/api/vad` + `/api/transcribe` → durable `/api/turn` → result speech via `/api/speech` played natively. Barge-in/hush cancels audio; session switches invalidate capture; pending questions bind exact ID+fingerprint; errors are spoken as status, never as success.
- `ui.py`: `VOICE_TALKER=local` mode; starts the backend host automatically if down; Start/Stop/Mute/Hush and session switching wired; expanded view prioritises Conversation.
- `scripts/haru-voice.env`: `VOICE_TALKER=local`, `OPENCODE_VOICE_AUTOSTART=0`.

Verified with the real backend (models loaded in the host): health audio=true, session binding, exact turn submitted, grounded reply "The selected session is Loki web acceptance sandbox.", speech WAV 202,844 bytes. Qt runtime probe: Start voice → status `Listening`, `LocalVoice` running, then clean stop. `tests/test_local_voice.py` 5 passed. Running desktop service now uses VOICE_TALKER=local with autostart off (mic opens only on Start voice).

Not verified: an actual spoken sentence from the owner through the mic into a worker turn, and the owner's listening verdict. Backend must stay running (Start voice auto-starts it).



Owner explicitly rejected embedding the web client. Keep the original Python/PySide6 widgets and native audio architecture; redesign the native expanded view. Web remains a separate browser-testing surface, not a desktop dependency. This overrides the WebEngine proposal below. Removed this continuation's `desktop_web.py` and its test; restored app.py's original native entry path and removed WebEngine/software-render flags. No existing dirty work reverted. Initial native expanded-view edits prioritize Conversation over Session activity, narrow session sidebar, and expose existing Start/Stop/Mute/Compact/Theme controls in Haru expanded mode without changing their handlers.

Verified after the owner demanded completion checks: native flow probe with the real client/100 sessions passed expanded ordering (Conversation above Session activity), Start/Stop/Mute visible, switch A→B→A restored the correct title/active ID, compact/expand round-trip, and voice client stayed absent (mic off). Screenshot read again. This corrected my earlier overclaim: the desktop had NOT been verified. The branch service was then restarted through the Desktop launcher path (`show.sh`), process 1212468 is the native window with no QtWebEngineProcess, and no voice autostart/mic ran (autostart now 0 in branch env). Focused native tests: 65 passed in test_core/test_turn_lifetimes/test_pending_prompts. Not verified: real microphone/Haru speech, a live worker task from voice, and final owner listening verdict — all still require owner participation.

Actual Wayland native window exercised via bounded Python probe, microphone disabled/no voice client created. Probe caught Start hidden by old Haru bar; fixed explicitly. Second probe assertion incorrectly assumed voice client existed; corrected to assert voice is None. Final runtime probe PASS: expanded native widget visible, controls visible, no voice capture. Screenshot `/tmp/opencode/loki-native-expanded.png` read visually. Real 100-session list/status loaded. This is native UI verification only, not working voice parity or desktop-launch acceptance. Existing shortcut service environment still has historical OPENCODE_VOICE_AUTOSTART=1: do not restart it blindly, as that can start Haru/mic. Previously running embedded process must be closed/replaced safely with autostart disabled before desktop shortcut readback. Main unit/installed launcher unchanged. Native voice behavior still historical Haru, not yet equivalent to web; do not claim otherwise.

## Superseded proposal — Plan A desktop delivery (Dec 10)

Owner is satisfied with the tested web experience. Web was the rapid development/test surface; **Plan A now delivers that same experience in the Wayland desktop app opened from Desktop**, starting with the expanded view. Preserve conversation, routing, voices, history and controls; do not reintroduce the old Haru conversational path or change behavior for cosmetic reasons. Anticipatory safety fixes are allowed when they preserve intended behavior. Previous desktop-no-polish/web-only instructions below are historical where they conflict with this decision. Main service stays untouched; existing shortcut should reach the updated branch window. Owner approved isolated web-host restart, not automatic microphone capture.

Implementation started: `desktop_web.py` embeds the identical localhost web client through installed Qt WebEngine, with origin-restricted navigation, no popups, a separate local profile, explicit audio-only microphone permission confirmation, reconnect action and no capture/model autostart. Branch instance in `app.py` selects this expanded window by default, ignoring historical --compact/voice autostart. `--legacy-desktop` keeps the old Qt/Haru window available. Default/main instance unchanged; no installed unit/shortcut edits. This is a desktop shell using the existing pipeline, not a second implementation of voice logic. Focused exact-origin test passes, compile/diff/graph checks pass. **Not GUI-verified yet**: desktop launch, Wayland WebEngine capture/playback, close behavior and exact desktop shortcut activation require runtime checks. Backend startup/reconnect ownership and safe model controls still need completion; currently needs existing localhost:8791 host. Do not claim desktop ready from import/unit checks.

Next: verify no in-flight backend receipts, apply approved isolated host restart, then launch desktop window with owner's permission (mic off), exercise selected-session/history/composer flow, verify WebEngine actual audio/device support with owner. No web conversation redesign. Preserve SQLite and existing dirty files. New desktop shell/tests are outside original save point; rollback branch app.py hunks and review new files individually.

## Owner decision — Paradev development and web client (Dec 10, historical delivery target)

Continue this project in **Paradev on this same workstation**, using `/home/fay/Projects/opencode-voice-console` and its current branch/dirty worktree. Paradev is the development environment; its browser pane is the intended place to open and test Loki's new **web UI**. Do not move audio/model execution to a cloud workspace or transmit conversation off-machine without explicit approval.

The delivery target is now a **browser-based Loki with the same useful capabilities as the existing desktop app launched from the Desktop**, not another round of Qt-only fixes. Preserve session selection, per-session conversation/results, natural mic conversation, interrupt/stop, mute, real worker status, pending questions/permissions, and essential voice-owned load/unload/error controls where applicable. Inspect the current desktop behavior before implementing parity; reuse the working backend mechanisms, not its known defects. Keep the web interface focused; no unrelated redesign, settings platform or model manager. Existing desktop app/shortcut and main service remain untouched as a reversible fallback; no requirement to maintain two feature-complete clients or validate Qt audio as the final gate.

Separate browser capture/playback and presentation from backend orchestration. Keep worker execution, exact session/request binding, result persistence, prompt/permission handling and cancellation in reusable backend code. Browser disconnect, tab reload, mute or barge-in must not cancel accepted worker work or replay mutations. Use one audible response authority. Do not expose OpenCode/model credentials to frontend code. Default to loopback; browser microphone access requires a secure context (localhost or an explicitly approved HTTPS route). If Paradev's embedded browser cannot grant mic access, verify that limitation and use a supported local browser for the listening gate rather than claiming browser automation proves audio works. Ask before opening the microphone or starting voice/model services.

**Execution order:** revalidate T0 against the recorded checkpoint (preserve newer work, do not redo completed checks blindly), then finish T1 shared backend correctness and implement the minimal web client alongside T2's isolated grounded pipeline. The frontend is an explicit deliverable, not an optional experiment or a new candidate model. Run deterministic backend tests and browser interaction checks during development; the final A–J acceptance scenarios below now target the web UI, with real owner speech/audio and the active local worker. Record browser/origin, mic permissions, actual device path and reload/reconnect behavior. Historical references to desktop/Qt/window tests describe prior evidence; they do not override this new delivery target. T3–T6 remain conditional: stop experimenting when a viable pipeline and web experience pass.

## 0. Read this first — the actual product

Fay wants the experience of ChatGPT Live / Grok Voice, locally: talk naturally to Loki, interrupt it at any moment, have it understand the conversation, send work to the selected OpenCode session in the background, and hear short, truthful, useful updates/results. Work and conversation should continue independently. The conversation is the record of what was requested, done, failed or remains pending.

**The implementation is not the product.** Full duplex, Haru, shared Qwen4, separate voice models, native audio versus ASR/LLM/TTS, and particular voices are all replaceable means. Do not preserve an architecture simply because we spent time building it. Do not add more model teams, settings pages, launchers, filler systems, agents, dashboards or model-management features unless essential to making the experience work. Reuse the current UI and model switcher where useful. Prefer a simple working pipeline or an existing upstream harness over custom machinery.

Loki is the point of contact, not a second coding agent. It may converse, clarify, interpret and summarize; the worker does the real work. A natural discussion is not automatically a coding instruction. For clear requests to act, delegate without needless questions. For a question about the current session, use its actual context/status (including the dropdown title) rather than inventing information. No code, UUIDs, long paths, raw logs or internal reasoning aloud; put details on screen/in the conversation. Usually speak 1–2 sentences, longer only when useful or requested. Do not claim completion until the worker has reported it. Acknowledge actual waiting or failure truthfully, not with perpetual filler.

Local-first, no new hardware; favor low memory use and no artificial nerfing of the main model. Prefer uncensored/abliterated conversational models when available and competent, but do not assume any new speech checkpoint has that property. Keep personality/voice coherent, not elaborate role prompts. Do not require one particular model or literal full duplex if the perceived experience passes. Cloud worker mode may be a useful control/optional configuration when explicitly selected; do not silently send audio or conversation off-machine.

## 1. Requirements (Kiro-style)

| ID | Requirement / acceptance criterion |
|---|---|
| R1 | When the user speaks or pauses mid-thought, Loki hears the real microphone, does not cut them off, understands the full utterance, and does not send duplicates or fragments. |
| R2 | When the user interrupts Loki or says stop talking, current audio stops promptly, new speech is accepted, and background worker execution/results survive unless the user explicitly cancels work. |
| R3 | When the user gives an actionable request, Loki routes it to the selected session once, acknowledges receipt truthfully, and remains available while it executes. A casual exchange does not start unwanted work. |
| R4 | When a worker starts, finishes, fails, asks a question or needs permission, Loki can report the relevant facts, ask the actual question and route the user's answer to that exact pending request. Never silently stall or grant permissions implicitly. |
| R5 | When switching the session dropdown, Loki restores that session's task conversation. No cross-session references, calls, audio or confirmations; previously accepted work continues in its original session. |
| R6 | When results arrive, speak a short grounded gist, not a fabricated answer, raw code or merely the first two sentences. Keep the actual result and conversation in the correct thread even if audio is interrupted. |
| R7 | When the main model is actively generating, voice remains responsive without destabilizing it, OOM, clipping, underruns or material unapproved context/throughput loss. |
| R8 | When a component fails/reconnects, surface a useful status/error; do not freeze the UI, lose accepted work or replay mutations. Load/unload only voice-owned resources. |
| R9 | Maintain a usable conversation record and this living handoff, with actual evidence, known failures, candidate status, changed configuration and rollback. |

### Performance gates (targets, not claims)

Measure in the actual web UI (Paradev browser pane when microphone support permits), with the owner speaking, headphones as the initial control, both idle and actively generating worker. Measure from **end of actual user speech**, not just ASR final. Log endpoint delay, routing, execution receipt, first audible ack, first meaningful audio, TTS cancellation, worker throughput and context, peak CPU/RAM/VRAM, audio underruns and any OOM. Report p50/p95 when sample size permits and count sample size; distinguish cached clips from genuine speech. Do not hide a 1.5–2 s endpointing delay by reporting only TTS latency.

| Metric | Initial target |
|---|---|
| End of speech → meaningful first audio for a simple conversational/status turn | <800 ms preferred; report actual, aim for a responsive ~1 s experience |
| Stable ASR → dispatch for explicit delegation | <100 ms, excluding intentional clarification/inference |
| End of speech → truthful delegation ack | <500 ms preferred; measure separately from meaningful response |
| Barge-in → silence of old audio | <200 ms; no late PCM resumes |
| Native duplex | Sustain ≥1× real time throughout, with useful headroom; zero audible underruns in a live call |
| Main model | Prefer <5% throughput loss, keep desired context (Qwen4 solo target 262144 if supported), no worker eviction or swap thrash |
| Additional voice resources | Prefer 0–2 GB dedicated VRAM, <5 GB RAM; measure total process/runtime usage, not model file size |
| Correctness | Zero wrong-session or duplicate dispatches, no fabricated status, no unauthorized destructive action; no lost results on interruption |

A long-running coding task cannot produce an immediate final answer; immediate *truthful* response and ongoing interaction matter, not fabricated instantaneous completion. If the ideal latency or resource target cannot be reached, record the actual trade-off and let the owner decide. Correctness gates are not optional. Cached “On it” by itself is not a pass. A green pytest suite is not a pass. The owner's listening experience is the final gate.

## Current recovery checkpoint — Dec 10, 15:06 UTC

T0 inventory and first T1 edits performed; no live voice/product pass. All five voice units remain inactive; no microphone, UI, service restart, model switch or download was initiated. Resident worker is now Qwen4 35B A3B UD-Q4_K_XL under Strata (PID 364257 at inventory), gateway :18081 / admission :18091 / Bifrost :18079. Current lead session uses `litellm/leader`, not the local worker. GPU snapshot: RTX 5080, 16303 MiB total, 15541 MiB used; CPU Ultra 7 265K. Audio defaults are Burr-Brown USB input and HDMI output, **not headphones**; confirm headphones/echo control before live tests. Vulkan index mapping remains unverified. Historical Pong session returns 404; no old form answered.

Preservation: save point `20261210T145235Z-loki-t0-before-recovery` captures pre-edit src/scripts/tests/BRANCH/docs, including existing uncommitted changes, with manifest SHA256s. Rollback: first `save-point restore 20261210T145235Z-loki-t0-before-recovery --dry-run`; then, only on owner instruction, restore individual touched files using `--only /home/fay/Projects/opencode-voice-console/src/opencode_voice_console/talker.py` (similarly ui.py, tests/test_core.py, BRANCH.md). New `tests/test_turn_lifetimes.py` was not in the snapshot; review/remove separately on rollback. Do not restore whole directories over later owner work. Services/config outside repo were observed only, not modified.

T1 edited: independent worker/audio lifetimes; stale input final rejection; per-session dedup and one submission per turn; readback response close plus late-fragment suppression; ack waits for actual acceptance; original worker result retained in completion event and inactive session history. Offline checks: initial targeted run 24 passed / 1 failed (old generic-sidecar-result expectation); updated assertion and failing scenario rerun passed. Two additional targeted checks passed (inactive-history persistence and watcher survival after final wait-loop change). Compile checks and git diff whitespace check passed. Ruff/Pyright executables unavailable in this shell/venv; no project-wide type-checker config. Graph updated. No full-suite or live Qt/audio verification claimed.

Unresolved: Haru autonomous speech still competes with readback; intent/chat routing and grounded gist remain unfixed. Worker result correlation still uses timestamps/session idle, not exact parent request; concurrent same-session turns can duplicate/misattribute results. Pending prompt watchers/replies need exact-ID stale-request and duplicate-watcher handling before live safety sign-off. Audio cancellation still needs real device race/latency measurement. Do not call T1 complete.

Local read-only subagent confirmed existing `/home/fay/.venvs/s2s` Parakeet/Smart Turn/Kokoro and cached weights; STT-final endpointing patch exists in installed speech_to_speech 1.1.0. Old s2s unit points at disabled :18088. Its recommendation to start that existing unit is NOT adopted: main's service must stay untouched and a URL swap alone does not establish one audible/intent authority. Admission lease released (expired during task; no runtime changes).

**Current execution checkpoint (Dec 10, ~15:25 UTC):** T0 revalidated, original snapshot exists and dirty work preserved. All five voice units inactive; admitted resident Qwen4 unchanged; 70 MiB free GPU reported (do not co-load GPU voice). Read-only audio inspection used a bounded local Qwen4 subagent; lease released. Default actual output remains HDMI; browser audio devices/headphones not yet validated. Paradev workspace `23ca0e8e-b010-40a2-bdcd-424d8fb51a52`, new pane `pane-263b7084-8f5b-48c0-aa56-e504d3a34ae7`, `http://localhost:8791`: secure context, getUserMedia API present, 100 sessions listed, selection changes and actual idle status rendered, no console errors. No mic permission requested/capture started. A foreground Python web host was started for browser checks **without audio/models**, not a systemd unit; latest on-disk changes require restarting that process. Main service/launcher and Qt UI untouched during this continuation.

New files: `web.py`, `web_backend.py`, `local_conversation.py`, `web_audio.py`, `web_static/{index.html,style.css,app.js}`, `tests/test_web_backend.py`. Durable SQLite per-session transcript/receipt journal, same-origin/Host validation, server-only credentials, local-worker provider guard, stale selection rejection, once-only submission IDs, exact pending ID+fingerprint and fail-closed permission speech implemented. OpenCode installed OpenAPI confirms idempotent prompt IDs but **no assistant parent request ID**: exact delivered message interval now used, no timestamp attribution; intervening user/synthetic input is explicitly ambiguous rather than assigned. No live execution proof yet. Desktop coordinator uses this resolver on real client; removed duplicate watcher after prompt answer. Pending lookup failure no longer falls through to dispatch; durable permission grants cannot be inferred by speech.

Checks read: first focused run 13 pass/2 fail (old unsafe permission/unpresented-form expectations); corrected expectations and two failed cases pass. Backend/coordinator subset 21 pass/37 deselected (~76s); latest web/pending subset 9 pass. Compile, JS syntax, diff whitespace and graph update passed at those checkpoints. No full-suite or type-checker claim. Final audio/gist edits still need focused checks and live validation. CPU audio adapter and resident conversation/gist path are **implemented but UNVERIFIED**, not a selected production winner. Current browser capture uses energy onset + Smart Turn at silence with 55s cap, 16kHz requested AudioContext; native sample-rate/device and resume races need real probes. PCM synthesis cancellation is cooperative between Kokoro chunks, browser epoch rejects late responses; no <200ms claim. Explicit intent selector is diagnostic; automatic structured local routing is implemented but not model-tested. No disposable live mutation test executed yet. `End voice` releases browser capture only; process-owned CPU models currently release by stopping the isolated web host, not a UI model unload endpoint.

Rollback remains the recorded pre-recovery save point; restore only individual touched preexisting files on owner instruction. New web files/test are outside that snapshot and must be reviewed separately. SQLite lives at `~/.local/state/opencode-voice-console/web.sqlite3` (not desktop settings); preserve accepted receipts/history, do not delete as rollback. No automatic mutation replay after restart/timeout.

**Dec 10 ~15:38 UTC continuation:** Owner explicitly approved local load/unload and microphone testing. Qwen4 kept unchanged. Isolated CPU audio host running (PID 446639 at checkpoint, no systemd/desktop launcher edits); restart after latest code changes with `bash scripts/loki-web.sh --audio`. Initial launch failed because inherited HF_HOME/HF_HUB_CACHE pointed at `/mnt/bigdata`; actual cached artifacts are under `/home/fay/Models/store/huggingface`. Adapter now resolves that canonical cache and enforces offline loading. Gateway first probe timed out while an explicit admission lease occupied the single slot, then unleased probe correctly returned 401; fixed server-side existing Bifrost key lookup (key never sent to browser), authenticated chat probe returned valid chat JSON in 0.88s. TTS synthetic 3.55s WAV generated in 0.63s; resampled synthesized speech + silence transcribed in 0.28s ('Hello Faye, this is a local voice test.'). CPU models actually loaded successfully; no GPU voice loaded.

Disposable root local-worker session `ses_d9f6b60bbffexgttpoQw38kj6W`, title 'Loki web acceptance sandbox', location `/tmp/opencode`: exact prompt `msg_53abca65271b46f6bd81ae80bba709c0` accepted, actual assistant result 'Loki correlation check passed.' with durable idle observed. No tools requested. Disposable form `frm_26096e111001KMYq0Y5m6kAilU` created and answered via actual Paradev web controls; API readback confirms `answered`, choice `square`. Typed session-title query answered correctly. Reload restored both history records with audio off and no repeated mutations. Additional 4 backend tests pass, JS syntax/diff check and graph updated. Correlation further tightened: wait for durable idle; multiple inputs in one execution are ambiguous for *both* requests. Browser-reloaded code contains newest audio baseline fix; host needs restart for latest Python.

Paradev getUserMedia successfully opened then **explicitly ended**: AudioContext running 16000Hz, browser track actual 48000Hz mono, echoCancellation/noiseSuppression/autoGain true, default input via PipeWire USB Audio CODEC. No real owner utterance or audible listening verdict obtained yet. Default sink still HDMI. No mic currently open at checkpoint. Historical console error was automation reading DOM before load, not app path; ScriptProcessor deprecation warning remains (AudioWorklet migration is appropriate before final gate). Current cancellation is between Kokoro chunks, not measured <200ms. Pending prompt speech/routing added but not live owner verified. Runtime bounded chat/summary probes and CPU synthetic performance are not A–J pass.

**Exact next task:** restart only isolated web host to pick up latest auth/correlation changes, add focused runtime regressions for audio cancellation/late results and improve browser audio transport as needed; then guide owner through A–J. Authorization already granted; do not ask again for ordinary isolated CPU/model/mic work. Latest isolated host PID 453006 (replaces earlier PIDs); launched with `bash scripts/loki-web.sh --audio`. Browser capture migrated to AudioWorklet (`web_static/capture.js`); JS syntax + Python compile + graph update passed, new capture path needs browser readback. Microphone is still off until Start listening. Initial A–B owner probe is the next interaction, not completion. Owner then requested active monitoring; one-minute transcript/UI monitor `aut_2609c5806001DPSpLGyl4YxqbW` enabled (stop when test ends). Actual live utterance 'Also ... you should be watching the conversation' transcribed, but local conversational model returned prose rather than required JSON. Reproduced directly; added strict JSON-schema response_format, same utterance now returns valid chat object. Isolated host restarted PID 459693 to apply fix; no worker/model switch. Browser mic was enabled on owner request and remains browser-owned across backend restart. Headphones confirmed on by owner. This is a demonstrated live failure and focused fix, not an A–J pass. Preserve desktop/main and worker context. Live owner speech, busy-worker latency/co-residency, multi-input ambiguity UX, late-result audio queueing and true voice-resource UI unload remain open. Run disposable local-session correctness/API tests, verify actual cached library APIs and grounded intent/gist under idle/busy worker, fix blockers, then A–J owner web listening gate. Do not mark T1/T2/WEB complete from these browser/unit checks. Implement the minimal browser client and isolated T2 profile using existing CPU ASR/TTS components through the admitted shared-model route. Follow the owner decision at the top: web UI is now the delivery target; desktop stays unchanged as fallback. Keep Haru/ConvFill autonomous generation off in that profile. Ask owner before any live mic/service launch. T7 owner listening gate remains pending.

### Current continuation — correctness recovery (Dec 10)

T0 revalidated against actual state rather than replayed: branch `feat/haru-speechcpp-voice`, current HEAD `57cfbf9` already contains web/T2 implementation. Existing dirty desktop/Haru edits preserved. Resident Strata Qwen4 PID 364257 still serves 262144 context; no worker/model changes. Isolated CPU audio host PID 1073749 already running; `/api/health` audio=true. All five historical voice systemd units inactive (user bus explicitly resolved). Recorded pre-recovery save point/individual-file rollback above remains the fallback; no restore attempted.

New focused fixes (not yet loaded in existing Python host): auto-routed mutation receipt failure remains **uncertain**, not error, so reconciliation can recover its exact message ID; conversational history is bounded before its own turn, never subsequent turns; host restart resolves orphaned conversational inference as interrupted without replay; pending answer dedup includes exact question ID/fingerprint and rejects a second answer ID for the same possibly-delivered reply; boolean question answers require explicit exact assent/rejection rather than matching words inside a sentence. Browser speech now serializes playback and epoch-cancels obsolete queued speech; results arriving during speech capture remain eligible for later playback instead of being marked spoken and silently dropped.

Checks actually read: focused Python web/conversation group initially 13 pass/2 fail (new fixture shape and test setup defects); corrected two cases pass. New duplicate-answer test and boolean safety test pass. Node speech queue/cancel test passes; existing polling recovery test passes; JS syntax and diff whitespace pass. Graph updated after edits. No full-suite or configured type checker claim. Browser check in actual Paradev new pane `pane-652a1958-99d3-425b-8562-4b32c5108d77`: localhost secure origin, local connection, mic off, new speech queue present; selected existing acceptance sandbox and typed harmless session-title question, exact correct response displayed with error empty. This exercised the existing running backend, NOT the new Python changes or real audio. No worker task replayed, no inference/model calls needed for deterministic title response. Main/desktop launcher unchanged.

Next: owner approval needed before restarting isolated audio/model host or opening microphone under the current instruction. Apply Python changes only at an idle receipt boundary; preserve SQLite. Then verify fresh browser runtime and pending-answer/reconnect safety in disposable session, implement real voice-resource load/unload, complete busy-worker probes and A-J owner listening acceptance. Speech queue is synthetic-tested only; latency, real endpointing, audible interruption and owner verdict remain OPEN. Do not mark T1/T2/WEB complete. New regression `tests/test_web_audio_queue.cjs` is outside original save point; rollback review separately. Do not restore SQLite or replay uncertain mutations.

### Web checkpoint before return to desktop

Owner requested final labels Loki and Lora, without language/voice suffixes, and a commit checkpoint before returning to the desktop UI. Updated selector and preview introduction; browser confirms exactly Loki/Lora, updated preview handler and no error. Focused 11 Python web/conversation tests and JS error recovery test passed; JS syntax checked. Prior browser playback checks covered both underlying voices. Web change-only automation removed at owner's transition away from web development; web host left intact, desktop not launched. Known gaps remain: native French pronunciation, acknowledgement latency, startup SIGSEGV root cause, and overlapping short confirmation routing/ambiguous receipts. No full suite/type checker claim.

### Two-character voice selector

Web picker now exposes only Loki (bm_fable) and Selene (ff_siwis); legacy selections migrate to Fable, valid character choices persist. Preview wording uses the selected name. Existing mic/speed controls preserved; Siwis still uses experimental English synthesis, not native French. This changes voice choices, not the conversation model's personality. JS syntax, error recovery test, graph update and diff checks passed; browser playback verification recorded separately.

### Availability restored (19:30)

PID 1070105 exited SIGSEGV during startup before listening; cause not established, do not claim fixed permanently. Owner requested restore. New isolated PID 1073749 starts and health confirms CPU audio loaded on 8791. Direct admitted conversation probe returned chat; /api/speech with proper Origin generated valid 2.98s WAV. First speech probe without Origin correctly rejected 403 (not audio failure). Pane was on non-app page; navigated to localhost:8791, verified Local connection, Mic off, Worker idle, 54 voices, new error recovery JS loaded. Historical failed Hello K receipt remains visibly preserved, not evidence of another fresh 502. No mic opened, utterance replayed, or work dispatched. No full end-to-end live-owner acceptance claimed. Old minute prompt automation removed after 173 invocations; replacement aut_2616d4f61001dGGFQY9n5wGka1 uses code-only API change detection with no idle model invocation, pinned known conversation, does not inspect UI/mic state.

### Conversation 502 follow-up (19:26)

Actual failed 'Hello K' turn reproduced HTTP 502 with real same-session history and worker context; gateway returned upstream_unavailable. Same context without response_format succeeded. Removed upstream prompt/post-validation schema option, retaining JSON instructions and strict local validation (exact keys, string values, route enum); invalid intent fails closed, original action text preserved. Three focused conversation tests passed including malformed intent cases. Live-context diagnostic returned valid chat without submitting/replaying any turn (one earlier assertion expected chat but got another valid route; subsequent probe chat, routing remains nondeterministic). No provider/model changes or retries added. No unresolved turns before isolated restart PID 1070105, 24-hour timeout; readiness pending. Current historical error receipt preserved. Polling frontend fix still awaits next page load; do not reload/capture on owner's behalf. Graph/diff checks passed; no type checker configured.

### Polling error recovery fix (19:22)

Owner requested fixing visible app error. Root cause: successful state polling restored connection text but never cleared a prior polling failure. Frontend now keeps errors by source; successful state polling clears only poll errors, never submission/audio errors or unresolved turn receipts. Added deterministic Node regression tests in tests/test_web_error_recovery.cjs: recovery, preservation of operation errors, uncertain-turn visibility and turn resolution. Tests pass; JS syntax and diff check passed. Changes served on next page load; current pane still runs old JS (clearError absent), so NOT live. Do not reload while owner is listening: latest pane has Listening locally, worker idle, error empty after new conversational turns 'I see.' and 'Yeah.'; no inferred work dispatched. No backend restart required. Earlier isolated host timeout recovered with PID 870956 and 24-hour shell timeout, health checked; no in-flight receipts before restart. No promise of zero future outages.

### All official voice files / pane previews delivered

All 54 official Kokoro voice artifacts at pinned HF f3ff3571791e39611d31c381e3a41a3af07b4987 verified SHA256, 28,264,709 bytes total. Nine cached, 45 downloaded via FDM standalone jobs 85-129 (all finished); manifest /tmp/opencode/kokoro-voices-download.json, central canonical snapshot voices folder. No further downloads pending. All 54 generated nonempty local test speech. American pipeline shares existing model, British pipeline retained; non-English embeddings explicitly labelled experimental English previews, NOT native-language support. /api/voices enumerates local files; frontend picker has 54 options, saves selection, preview works with mic off. Isolated host PID 717703 healthy; pane reloaded after no in-flight turns. Actual preview playing readback duration 6.55s, time 4.45s, error empty, mic off. JS/Python syntax, graph/diff checks passed. Owner requested closing FDM notifications: KDE DBus CloseNotification requires known IDs; no enumeration exposed, no safe FDM-only close completed yet. Do not claim dismissed. No unrelated notifications closed or download jobs cancelled. Acknowledgements still pending.

### Personality / voice browsing

Owner clarified laughing, not Latin; asks original mischievous/funny Loki personality while browsing compatible voices. Updated LocalConversation system style: warm clever trickster, occasional dry wit, natural contractions, no forced laughter/stage directions/actor imitation, jokes off for failures/frustration, usefulness first. Live local model probe returned playful chat; two focused conversation tests passed, graph/diff checks passed. Current voice/timbre unchanged (no arbitrary speed/pitch manipulation or unsupported laughter tags). Official voice catalogue verified https://huggingface.co/hexgrad/Kokoro-82M/blob/main/VOICES.md ; voice artifacts under repository voices/. Mic muted, worker idle, SQLite no in-flight turns before isolated restart PID 700449; readiness pending. Acknowledgement behavior still pending implementation, not included in this personality edit.

### Incremental worker context / token overhead

Owner observed every worker message reattaches all prior voice conversation. _worker_instruction now clears context at each prior confirmed action handoff (accepted/queued/running/done/awaiting_user/ambiguous); only newer local discussion attaches, and no new discussion means original latest utterance alone. Persistent existing receipts are the boundary, including across reload; uncertain submissions are not treated as delivered. Eight focused handoff/delta/backend tests passed, including reload, first contextual approval, no duplicate prior requirements, uncertain boundary and session isolation. No original tasks replayed. Browser mic muted/worker idle, SQLite no in-flight/unresolved turns before isolated restart PID 679173; readiness pending. This restart also applies previously tested inspection-question routing. Graph/diff checks passed. Delayed acknowledgements remain NOT implemented; do not claim otherwise.

### Live grounding failure: inspection questions

Monitor observed successful contextual game creation and half-speed change reported by worker. Loki guessed speed and then guessed current colors instead of inspecting implementation. Added routing instruction in local_conversation.py: actual file/code/settings/colors/numeric questions go to worker unless exact answer exists in recent worker context; no typical-default guessing. Two direct admitted probes ('game speed number', 'What colors are we using now?') classify action and preserve exact utterance. This edit is NOT loaded into running host yet: owner currently actively conversing, avoid disruptive restart. No observed requests replayed. Browser latest: listening, worker idle, no error. Need focused regression and apply at safe gap; initial-dispatch overclarification still open.

### Same-session worker handoff fix

Owner approved implementing contextual handoff after real worker received only 'Yes, let’s kick it off' and lacked task. Added _worker_instruction shared by explicit and auto-routed actions: latest utterance verbatim plus bounded whole-entry same-session conversation JSON, user/Loki labelled, corrections override prior wording, Loki not authority/permission, prior requests not separate tasks. No model rewrite accepted, pending answers excluded, worker results not echoed as new instructions. Eight focused handoff/backend/conversation tests pass, including actual backend automatic-action path, requirements included, other session excluded, model rewrite excluded, duplicate once-only, first standalone action remains verbatim. Actual UI worker idle/mic muted; SQLite confirms no in-flight/unresolved turns. Restarting isolated host PID 634519, readiness pending. No game request replayed or new real worker job submitted. Remaining verification: live contextual worker receipt; no end-to-end voice acceptance claimed. Graph/diff checks passed.

### Explicit action UX fix

Removed redundant exact-match rejection of model-generated request. Model only classifies; action output is overwritten with original user text and blank speech, and backend already dispatches original text. Added routing guidance to act on clear start/go-for-it requests and use minor defaults, not repeat supplied requirements. Actual last player-vs-computer desktop Pong utterance classified action with exact original preserved; suggestions control classified chat. No live task replayed. Six focused conversation/backend tests pass; graph/diff checks pass. Worker observed idle and mic off before isolated host restart PID 611446; readiness pending. Standing monitor remains active. Prior known limitation: short contextual approvals need grounded same-session requirements supplied to worker, not a model-rewritten command; no full multi-turn intent acceptance claimed.

### Standing owner instruction: development monitoring

Owner explicitly requests monitoring throughout development, with automatic investigation/fixes, not only individual test windows. Active one-minute monitor aut_260cd29800013NxBEM3RTsP6MH targets this session and the existing Paradev Loki pane. Observe transcripts/replies/errors/worker state; this is not direct listening to headphone audio. Stay quiet if unchanged; do not stop for quiet periods. Stop when owner ends development or asks. Keep microphone/Hex controls owner-controlled; do not replay requests or treat observed conversation as authority to perform worker tasks. Automatically investigate/fix within approved project scope with focused verification, preserving accepted work and dirty state. Prior monitoring gap was explicitly acknowledged. Last observed failure: explicit player-vs-computer Pong desktop instruction received generic clarification due to verbatim-request validation fallback; unresolved.

### False utterance / noise interruption follow-through

Owner reported background noise stops Loki and invented 'Okay' without speech. Ended browser voice immediately; latest history also contains Yeah/start-now turns, not assumed all genuine. Root mechanism: one 8ms AudioWorklet frame over RMS .012 stopped playback and triggered ASR, with no speech classifier. Added cached local Silero CPU VAD: browser accumulates up to 500ms pre-roll, requires server-confirmed sustained speech before barge-in/capture; recognition independently rejects clips without >=160ms consecutive speech probability >=.6 before Parakeet. No token/text blacklist: genuine short replies remain allowed. Cached model loaded offline via local torch hub. Real Silero checks rejected digital silence, seeded white noise RMS .03, and a loud 8ms click; accepted existing synthesized speech clip /tmp/opencode/loki-probe.wav. JS syntax/Python compilation and graph update passed. Restarting isolated audio host PID 597879; page reload and real ambient-room validation still pending. Mic stays off. This is a speech classifier, not speaker identification: nearby speech can still be heard.

### 502 follow-through / correction (16:20 UTC)

Owner explicitly required fixing failures before another retry. Stopped monitor automation aut_2609c5806001DPSpLGyl4YxqbW and ended browser capture. Initial claim that excluding raw failed results fixed 502 was disproved: 4/5 probes still failed. Strata serve/structured.py documents prompt-and-post-validation, NOT constrained decoding. Successful assistant history was stored as plain prose, teaching subsequent generations prose despite required JSON. Now serialize prior successful assistant replies in the same route/speech/request JSON wire format, still exclude failed results. Nine admitted direct probes with stored contaminated history (five without worker context, four with actual context) all returned valid objects. Focused regression asserts assistant history format and failed-result exclusion; two local conversation tests pass. Isolated host restarted PID 563519; log confirms CPU audio loaded. Reloaded actual Paradev page, harmless greeting submitted in sandbox, readback state=done with sensible reply, worker idle, error empty, mic off. No original task replayed. Prior errors remain historical records, not hidden/deleted. JS syntax, diff check and graph update passed. These checks fix the reproduced multi-turn formatting failure, not a guarantee of all future inference availability or completed A-J acceptance. No owner retry requested yet; microphone remains off.

### Spoken error fix (~16:21 UTC)

Owner reported Loki still speaking errors. Confirmed web observeSpeech treated error results as audible and conversation history fed raw HTTP/JSON failures back as assistant replies. Removed error turns from speech candidates, surface latest failure on screen, exclude failed results from conversational assistant history. Live page patched to suppress raw technical error speech immediately without reopening mic. Strict schema still enabled. Model action rewriting now clarifies safely rather than throwing or dispatching rewritten work. Two focused new tests in tests/test_local_conversation.py passed; JS syntax/diff check and graph updated. Restarted isolated host PID 550386; no worker switch. Actual prior 502 upstream cause remains unproven: direct probes now return 200, sometimes rewritten action (correctly refused). Do not claim gateway failure resolved. Recent live greeting/status replies succeeded but intermittent 502 persisted. No mutations replayed.

### Compact web UI / Hex interlock continuation

Owner requested mic exclusion while using Hex and a minimal functional UI matching useful expanded desktop controls. Loki capture explicitly ended before changes. Replaced oversized hero/sidebar with compact single-column session/filter/new/refresh bar, voice start/mute/stop/end, voice/speed/preview, theme, conversation, collapsible actual session activity/model and composer. History follows the bottom on changes, preserves scrolling up, Latest button returns to bottom. Manual mute and Hex pause are independent. Same-origin `/api/hex` uses existing `capture_is_active` interpretation, ~150ms backend polling / 250ms browser polling; disables browser track, clears captured utterance and cancels speech while Hex busy; status failures fail closed. Recognition spanning a Hex capture epoch is discarded server-side; stale in-flight browser recognition is also discarded. This is polling, **not an instantaneous OS-level exclusive mic claim**; real Hex-start/end timing remains to verify with owner. Mic deliberately remains OFF after reload.

Checks: 9 web/pending tests passed; JS syntax/Python compile/diff check and graph update passed. Actual Paradev 721x950 viewport has no page overflow; conversation 644px tall, scrollTop 334 + clientHeight 644 = scrollHeight 978 (bottom). Browser synthetic Hex busy transition shows 'Mic paused · Hex', clears samples, idle transition restores 'Mic off'; no capture opened in that probe. Actual Hex status idle verified. One isolated audio-host launch exited SIGILL before output; replacement PID 469757 loaded successfully, health audio=true, RSS ~5.8GB (above preferred <5GB target). No GPU/worker/main changes. Existing 502 conversation failures remain unresolved and retained in history; not a successful voice experience. Current UI does not yet expose true CPU model unload/reload, and voice options are a minimal English subset. Do not claim full desktop parity yet. Latest owner request is compact/minimal functional UX, not more decorative layout.

## 2. Historical supplied state — Dec 10, 14:20 UTC (superseded by checkpoint)

Source: incoming BRANCH.md third pass supersedes its earlier first-pass state. Repository `~/Projects/opencode-voice-console`; branch above, one earlier branch commit `f852d03` over `main` merge-base `ce79c1e`; latest edits uncommitted. Main is deliberately untouched. Historical Dec 9 report was at `42b2d81` and is not the current runtime.

- Qwen4 was **unloaded** for the GPU experiment. The selected worker was **Nemotron 3.5 Bolt E4B**, llama-server ~6 GB NVIDIA, `bifrost-local/nemotron-bolt-e4b` in `~/.config/opencode/opencode.json`. Do not assume still running. This was a temporary fit compromise, not a desired replacement for Qwen4/DeepSeek. Nemotron claimed it could not access the desktop/browser despite build-agent tools, so check worker behavior too.
- RTX 5080 16 GB class; report gives 16.3 GB budget. 64 GB DDR5. CPU inventory previously described Core Ultra 7 265K/265KF, P 0–7 / E 8–19. The latest report names Vulkan1 as Intel; verify actual CPU, devices and mapping rather than assuming an iGPU exists or a stable Vulkan index. `Vulkan0` was NVIDIA. Never hard-code guessed hardware facts.
- `opencode-voice-console-haru.service` inactive after owner closed the window; both voice speech servers stopped with its cgroup. Owner launches from desktop. Do not unexpectedly open the microphone/UI, interrupt a call or reload the worker used by the agent executing this file.
- Latest Haru environment in `scripts/haru-voice.env`: `HARU_DEVICE=Vulkan0`, `HARU_ALLOW_NVIDIA=1`. `speech.cpp` 0.15.0 (Vulkan, `~/.local/bin/speech`). Haru Q8 dialogue + Nemotron streaming ASR + Silero VAD on `:8080`; separate CPU Qwen3-TTS 0.6B (`ryan`) on `:8081`. The console routes through OpenCode HTTP `:49374`. Bifrost/local-admit routes reported variously as `:18079` / `:18081`; discover actual endpoints. Prior Strata Qwen4 `:18080`. All local/loopback. No secret logging.
- Current Haru logic: mic frames go to `/v1/dialogue` and `/v1/realtime`; ASR merge → `TurnCoordinator` → pending question/permission reply or verbatim worker dispatch → watcher → `HaruReadbackTalker` CPU TTS. **Haru cannot receive worker results during this installed dialogue call, yet speaks independently about them.** This makes two competing sources of speech. That is a structural blocker, not solved by personality tuning.
- Test session `ses_da48c194dffeDrI4Mc0cSjARox`, title “Pong game HTML file on desktop”; previous form `frm_2602d84630018txZnxgPRRdfRb` waiting on File Content Type, options Another Game / Static Page / Config/Script / Other. Verify it still exists; do not replay pending mutations or answer it without the owner. Use a disposable session for automated tests. History was stored in `~/.config/opencode-voice-console/voice-console.conf`, keyed by session ID.
- Latest checks: 77 passed, 2 skipped (`test_haru_hear` needs :8080); Ruff F clean; Pyright clean on touched files except `ui.py` (20 pre-existing type errors). No project-wide type checker config. The owner still reported poor experience. Synthetic server tests bypassed actual Qt/audio device path.

### Critical runtime failures to fix regardless of model

1. Haru free speech overlaps user and invents outcomes. Descriptive character card, guidance/temperature and backchannel tuning did not resolve it. A second TTS voice was bolted on for actual worker results.
2. ASR split instructions into several prompts; duplicates followed. Latest 1.5 s merge with 6 s resumed-speech wait yielded one successful merged utterance just before close, not a validated general fix. Nemotron ASR garbled English (“Iż originaw”, “punk game”, “Pon game”).
3. Barge-in clears the PCM buffer but streaming readback appends new chunks. `speech_started` → `begin_utterance` also kills the prior worker watcher: ordinary speech/noise loses results. Separate playback, input and worker lifetimes.
4. OpenCode question/permission bridge is implemented (`pending_prompts.py`, `opencode.pending_prompts/reply_prompt`, `TurnCoordinator._check_prompts/_prompt_awaiting/_answer_prompt`) but not tested with the live owner. A worker waiting on a question looked frozen at GPU 1%. Queued prompts waited behind it.
5. Readback is a 200-character/2-sentence extraction, not intelligent summarization. Sometimes it repeats irrelevant text. Status questions should use real session metadata, not ask the worker to guess its own identity.
6. Older microphone/wake/unload failures: gates stopped frames incl. trailing silence; recognizer stuck in Hearing you. Wake card rambled, audio repeated, wrong device sample rate caused apparent clipping, unload button could restart voice. Later mic gates removed, NVIDIA playback became real-time; verify real mic, wake and unload in window, not just socket tests.

## 3. Evidence register — do not repeat proven dead ends

Legend: **PASS (limited)** = measured component/scenario only; **FAIL** = recorded adverse outcome; **PARTIAL** = useful but not product-ready; **OPEN** = not established by these reports. Preserve results even if a candidate is abandoned.

| Experiment | Result | Decision |
|---|---|---|
| Liquid Fusion 2B GPU (`liquid-fusion-2b-pool3`) | Fast (owner previously reported ~300 tok/s), weak role/tool discipline, narrated actions | FAIL as autonomous concierge; do not retry unchanged |
| LFM3-1.7B Heretic Q8 → Q4_K_M, E-cores | 27.3→41 tok/s decode, 210→300 tok/s prefill; loaded Qwen4 contention reduced live rate to ~19 tok/s | PARTIAL optimization; not solution to role failures |
| LFM3 original audio/tool route | Narrated “continue” without valid calls (`Tools: chars=2`), ~3.8K instructions, audio max 120, temp 0.4; local agent reported tool path worked; 15-rule contract already present | FAIL in that configuration; exact root cause not independently proven; don't keep adding rules. Only reuse as bounded chat/summarizer if clearly necessary |
| Qwen ConvFill 0.6B GGUF Q4_K_M | 88.4 tok/s, 548.6 pp2048; `<sil>` special token and streaming fragile | FAIL for production unchanged |
| ConvFill HF BF16 + Kokoro | 3.6 s for two sentences; 3.5–4.3 GB RSS; 1–1.3 s first sentence lost 250 ms ack race, cache won 100% in reported run; cannot reliably own tools | PARTIAL, cosmetic only. Bypass by default, do not make a required service |
| ConvFill CPU tuning | 4/6/8 E-thread gen 4948/4180/3738 ms; LFM3 ~26–29/22–23/18–20 tok/s. 6 P threads 3589 ms, LFM3 33–35; 8 P 4298 ms, 34–36. Winner P0–7, 6 threads, CPUWeight=50, MemoryMax=6G | Historical results; bandwidth contention real; do not rerun sweep |
| ConvFill duty cycle | LFM3 19.4→18.5 tok/s, −4.7%, 4 bursts/~111s while Qwen4 background; synchronous feed could delay next filler ~40s | Limited pass vs LFM3, **not** proof of worker throughput or low-latency interaction |
| Direct HTTP + cached Kokoro acknowledgment | Dec 9 dispatch p95 54 ms, audible ack p95 295 ms, cancellation p95 10 ms, no duplicate/cross-session deliveries in measured set. Live switch-mid-turn/sidecar-down tests timed out | Reuse concepts; revalidate actual desktop. Not evidence of real conversation |
| Parakeet TDT CPU + Kokoro-82M | Previously preferred fast English STT, warm small TTS, 8 British voices + French TTS only; Whisper CPU too slow/awkward for partials | Strong baseline to reuse; verify current environment. No need to install espeak just because absent |
| Smart Turn v3.2 + s2s endpoint patch | Synth probes at 700/1200/2000 ms pauses produced one coherent response; ASR-final stall fixed in library | PASS on probes only; see reproduction below, verify actual mic and patch persistence |
| Haru Q8 in speech.cpp browser Talk, NVIDIA | Dec 9 ~12.8 min; 5753 frames, 767.1 s audio / 767.7 s wall, real-time. Standalone conversational audio only | PASS (standalone transport), NOT integration/grounding proof |
| Haru Q8 CPU / Intel Vulkan1 / NVIDIA Vulkan0 | Latest measured 0.90× / 0.66× / 1.00× respectively; slower paths clipped; NVIDIA fixed underruns but required worker compromise | FAIL CPU/Intel Q8 unchanged; NVIDIA only partial fit; lower quantization still open but quality risk |
| Haru + Nemotron Bolt + ASR | ~6 GB worker + ~8.3 GB speech, ~14.6 GB live call; adding GPU TTS ~15.8 GB caused Vulkan OOM after ~5 min | FAIL as large-worker co-residency strategy; do not repeat GPU TTS combination |
| Qwen3-TTS 0.6B separate | CPU ~1.4× realtime; Intel ~0.78×; streamed chunks 0.5 s; server first audio 0.168 s once, roughly 0.1 s reported after worker finishes | PARTIAL; short grounded text needed, cancel producer not just buffer |
| Haru card/sampling A/B on actual recording | Old, imperative, descriptive, calm, short cards all poor; some recited persona or answered 1.5 s early. 0.5 temp/2.0 guidance least bad | FAIL as truthful integrated talker. No further card tuning loop |
| Haru ASR merge/VAD | 2 s VAD silence insufficient by itself; latest client merge passed one live turn only | PARTIAL, not proof; do not endlessly increase timeout |
| PersonaPlex | Removed previously, no reliable local performance result in supplied files | Previously tried/removed, no reason recorded here; no priority retry |
| Shared loaded Qwen4 as independent voice + worker requests | Earlier endpoint-swap plan and reported isolated exact tool-call validation (~212.4 tok/s, 262144 context; conditions unspecified). No controlled concurrent live result in supplied reports | OPEN; distinct from failed single voice-agent-owns-everything design |
| Qwen4 + Qwen4 separate team | Existing solo 262144 and co-resident ~100K profiles mentioned previously; no validated 2-instance voice team result | OPEN, low priority because duplicates may evict worker or reduce context |
| Qwen3 4B 2507 / Qwen3.5 4B or 2B / MiniCPM5 2B / Gemma 3 4B / Phi-4 Mini / SmolLM3 / Granite and smaller dispatch models | Earlier shortlist, no local voice evidence in these reports; Gemma/Bolt etc. can be too large | Park; at most one small proven-compatible model if all higher-ranked paths fail for a specific reason. No model zoo |

### Reproducible historical settings (reference, not mandatory new defaults)

Dec 9 main path: `s2s-agent.service` WS :8766, `convfill-talker.service` :18090, `local-lfm3.service` :18088, `opencode-voice-console.service`. ASR/timing knobs: `--min_silence_ms 200 --min_speech_ms 200 --min_speech_continuation_ms 100 --speculative_reopen_ms 800 --smart_turn_threshold 0.5 --smart_turn_max_wait_ms 1500 --smart_turn_incomplete_delay_ms 1000`; `unanswered_reopen_ms=7000` default. Patched `speech_to_speech/.../handlers/audio.py` `_input_terminal_disposition` to commit held input terminal as soon as STT final (`turns.gate(..., commit=True)`), plus `responses_api_request_timeout_s 75`; inspect actual installed fork/patch after upgrades. Fixes: JSON create_session, preserve `<sil>`, `CONVFILL_PROGRESS_RELAY` off, record cache ack timestamp, reconnect on Voice stopped. Old filler cadence 5 s then ≥20 s, no overtalk; not a new product requirement. Keep sidecar optional/off for baseline.

Haru standalone reproduction (only if safe and owner permits call): `speech serve haru-4b:q8_0 --device gpu --host 127.0.0.1 --port 8080`, browser Talk tab. Use headphones; do not co-load TTS on same GPU. Q8 ~6.62 GB file in `~/.cache/speech.cpp/models/sakasegawa--Haru-4B-GGUF/` (also central `~/Models/store/speechcpp/models/`). Original revision `8d6e83bcd3701a76fc27a764965665da1df7da78`. 24 kHz mono s16 LE, 3200 samples/frame / 133.3 ms model steps; client 20 ms frames, output resample to real device (44100 Hz observed), `PlaybackBuffer` startup 300 ms (measure before changing). Dialogue accepts one start card, then audio, no second start; reconnect on switch/end; `ping_interval=None` because pings dropped call. Omit empty gender, male/female valid; seed 11 isn't a speaker. No built-in named voices; use legitimate `--add-voice` only if needed. Original defaults temp .7/guidance 1.5/top_k 25/top_p 1/speak_first false/max_seconds 3600/eop_bias 0. Latest temp .5/guidance 2, max_seconds 1200/reconnect, `HARU_TURN_SILENCE_MS=2000`, `USER_PAUSE_S=1.5`, `USER_RESUMED_S=6`; CPU readback `HARU_READBACK_VOICE=ryan`, :8081. Q8 + long 3600 s KV + TTS did not fit. `haru_voice.set_card`, `haru-serve.sh`, `prompts.spoken_gist`, `sanitize_for_speech` are useful inspection points. No need to recreate the unverified wake WAV (gitignored) or old UI experiments.

## 4. Minimal design — invariants, not a new framework

```
mic / turn detection → one stable utterance + immutable session binding
                    → one conversational/intent path
                         ├─ chat / clarification / actual status → speech
                         └─ action or reply to pending form → OpenCode async
                                      └─ events / actual worker results → grounded speech
                                      └─ persistent transcript/status in origin session
user speech / stop / switch → cancel obsolete audio or unsubmitted request only
```

A native duplex harness may implement this differently. Do not force a cascade on a working duplex solution. Only one authority for audible responses and one coordinator for side effects. Keep listening, event ingestion, worker lifetime, inference and playback independent. No blocking network/TTS call on audio or UI loop. If the talker fails, work/results remain available and an error is surfaced. If the same Qwen4 serves voice and worker, share one weight allocation with independent request history, not one mixed conversation.

Session contract: bind server/workspace identity, session ID, utterance/turn ID and selection generation when speech starts. Cancel unsubmitted stale turns on switch; never redirect accepted work. Use per-session bounded conversation history and recent typed/voice worker context, global personality/preferences only. Persist inactive histories on disk, not a permanent KV slot per session. Correlate results to request/message IDs, not just session idle. Late results stored in originating thread, optionally labeled quiet notification; default no interruption of other session. Dedup by ID; never retry uncertain mutations blindly after timeout. Exact target and session-specific confirmation for ambiguous or destructive actions; switch/target change invalidates pending confirmation. Preserve OpenCode permission rules. Pending forms/permissions require exact request identity and valid answer; no guessing a choice. On interrupt, stop producer and queued PCM via cancellation/generation token; late audio is dropped, worker watcher remains. Spoken errors or useful UI status instead of silence.

## 5. Execution checklist — shortest route to a working product

Use this file as the living spec. The existing repo has `specs/{requirements,design,tasks,baseline}.md` and `docs/AUDIT.md`; these are historical/supporting details, not competing plans. Do not spend a session rewriting specs. Update this checklist and the experiment ledger below directly; if repo conventions require syncing tasks, do so minimally. Subagents may inspect independent code paths/docs in parallel; only one owner edits shared runtime/services and executes resource-intensive tests. Never run two GPU experiments at once.

- [ ] **T0 — Inventory and preserve (R7–R9; no dependencies).** Inspect live processes, service definitions, git status/diff, config, model routes, devices, actual pending worker/form state and model serving this agent. Record a reversible snapshot of uncommitted changes and exact rollback commands; protect secrets, don't discard or commit owner changes, don't switch worker behind owner's back. Keep main's desktop/service untouched. Start with current repo and inspect `docs/AUDIT.md`, relevant AGENTS.md, logs and previous tests. Record which experiment is actually active. Check whether older voice services or duplicate generation paths are alive; do not start all of them. Preserve branch isolation and a functioning worker. If a necessary backend restart would kill this agent, checkpoint and arrange an independent supervisor/owner-approved maintenance step. Do not invoke broad kill-by-name.
- [ ] **T1 — Fix the common live blockers (R1–R6, R8; T0).** Minimal edits only: one committed utterance, one dispatch; eliminate duplicate audible responders; cancel TTS generator and PCM with a generation token; separate worker watchers from mic turns; retain results and handle session switches. Verify pending question/permission bridge in a sandbox session; report true queued/running/awaiting-user/done/error states. Ensure actual audio frames incl. silence reach endpointing and echo doesn't dispatch Loki's own words. Use the actual microphone/window with owner when available; log timestamps/IDs. Use headphones as control, then actual setup. Existing good paths can be retained; do not retune VAD blindly. If needed, a push-to-talk/explicit route is a *diagnostic control*, not the final experience. Keep reliable conversation record. No extra UI beyond essential listening/working/error indicators.
- [ ] **T2 — Fastest candidate: simple grounded local pipeline using existing components (R1–R9; T0/T1).** On isolated branch profile, bypass Haru's autonomous voice and ConvFill. Use Parakeet CPU + Smart Turn + warm Kokoro CPU, or equivalent existing proven ASR/TTS; compare CPU Qwen3-TTS only if necessary. Keep only the services required. Route clear actions through direct OpenCode API, with immediate truthful cached ack *only after acceptance*, actual status/forms directly, and grounded short summaries from already available text (ask worker to produce concise spoken gist with its full result when suitable). Use a short conversational request to an already-resident capable model for chat/ambiguity/summary, not a second coding agent. Try existing Qwen4 shared endpoint with independent context (~4–8K voice including prompt/history; main desired 262144 solo), non-thinking if supported, short output, model-compatible sampling and sufficient tool budget. Prefer structured bounded intent output or deterministic clear paths over full tool schemas. Test idle and busy; no duplicate weights, no blanket context reduction. Verify slots, dynamic KV pool, queue priority, MTP and prefill contention; do not assume two slots retain 262K, or that shorter context means smaller weights. Existing prior service-swap proposal referenced `s2s-agent.service` and `VOICE_MODEL` but current branch is different: inspect actual routes rather than applying stale edits. If worker busy blocks chat, measure whether native scheduling can solve it without destabilizing work; otherwise record failure and move on. **If live gate passes, stop experimenting and ship this.**
- [ ] **T3 — Native small audio candidate: LFM2.5-Audio-1.5B (R1–R9; T0/T1, if T2 misses latency/naturalness).** Different from failed text-only Liquid Fusion/LFM3. Inspect upstream supported runtime and local artifacts before downloading. Try official GGUF CPU path with audio encoder/projector, vocoder and tokenizer, not just LLM weights. First test real mic speech, latency, interruption and natural responses beside active large worker. Verify ability to condition on real worker outputs dynamically and route intent reliably; a CLI WAV→WAV demo or interleaved audio/text does not establish duplex/live API. A simple cancellable turn-based integration is acceptable if it feels live. If no usable incremental audio/control, unacceptable latency or grounding failure, stop rather than invent a huge new server. Record artifact/version, resource and quality measurements. Reference links below.
- [ ] **T4 — Haru reduced-footprint feasibility (R1,R2,R6,R7; parallel research with T3, runtime only sequential).** We already know Q8 works alone on NVIDIA, fails real-time CPU/Intel in existing config and cannot ground worker replies via installed dialogue protocol. Check upstream version/capabilities before trying any quant. If no legitimate live mechanism for worker result conditioning/controlled speech, Haru is not a candidate as sole conversational authority; don't spend days on tuning. If a route exists, test existing `speech.cpp` compatible Q6_K on CPU/Intel first (one brief A/B, Q8 reference), lower Q5/Q4 only if there is evidence quality remains acceptable. Upstream explicitly warns Q4 text degenerates; do not assume Q4 preserves dialogue. Consider alternate GGUF/audio-module implementation only if verified end-to-end duplex compatibility on Linux, not a text-only llama.cpp load. Verify real-time headroom and correctness while Qwen4/DeepSeek actively generates, not idle. If no fit or grounding, keep standalone Talk as optional experiment, disable autonomous Haru from Loki; no need to uninstall. No worker downgrade just to keep Haru alive. If no architecture path to R6, mark skipped with reason, not failed benchmark.
- [ ] **T5 — Existing purpose-built duplex harness: AmphionLive (R1–R9; research may run alongside T2/T3).** Strong architectural match: native interaction frontend with async coding backend. First inspect upstream code/demo, agent adapter hooks, model/talker dependencies, cancellation/result injection and session routing. Prefer reusing an existing adapter or small OpenCode bridge, rather than porting entire frontend. OpenCode support not established by upstream README; check actual interface. 0.6B is an unverified GPU-only research candidate; shared audio components can dominate memory. Run a small resource feasibility check only if full runtime fits without touching active worker, otherwise skip local weights and reuse relevant harness ideas if useful. 1.7B reported 13.3 GiB even NF4 talker; 4B 18 GiB, 9B 26.5 GiB, not realistic alongside heavy worker here. No large downloads on faith. If using a cloud worker is explicitly chosen, standalone GPU demo can separate voice quality from co-residency issues but is not a pass for local-worker use.
- [ ] **T6 — Conditional fallbacks, only after evidence (R7; T2–T5 considered).** Moshi / PersonaPlex are low-latency native duplex candidates but high continuous GPU load. Official Moshi PyTorch path needs ~24GB class GPU; MLX Q4 is Apple-specific; verify actual Linux quantized runtime and conditioning/tool bridge before retry. Test primarily with worker on cloud/voice-only GPU if owner selects it, not by evicting local model. If T2 only fails due to inference scheduling, try one proven compatible lightweight uncensored chat model or one reduced-context Qwen4 team profile only if estimated and measured headroom justifies it. Earlier Qwen4+Qwen4 idea is lower priority: separate processes often duplicate weights; shared model is preferred, no blind dual load. Do not re-benchmark old 3–4B shortlist wholesale. No hardware purchases. If no candidate satisfies both experience and co-residency, document the smallest necessary trade-off and viable modes rather than cycling indefinitely.
- [ ] **T7 — Live acceptance and cleanup (R1–R9; first viable candidate).** Run the scenarios in §6, including meaningful conversation under real load, switching, barge-in, pending questions and late results. Fix only failures that block the gate. Keep one selected default path and a reversible known-good fallback; unused experiments stay off, not running in background. Restore normal worker through existing switcher only when safe/approved; preserve main/context and session data. Verify stop/unload frees just voice resources, actual route and status after reconnect. Record exact chosen components, config, commands, limitations and owner verdict. No commit/merge or launcher changes unless requested. **STOP once the owner says it feels right and safety/correctness checks pass.**

### Candidate decision order

T2 is the quickest path because the fast parts already existed. T3 is the smallest new audio architecture worth a serious test. T4 is a conditional, bounded Haru check, not another week of persona tweaking. T5 is the strongest purpose-built harness candidate; inspect its adapter and memory feasibility early, promote ahead of T3/T4 if it can be used without resource sacrifice. T6 is deliberately last. A candidate gets one minimal reproduction, one focused fix for a demonstrated blocker, then a decision. Skip tests with a known hard incompatibility, mark the reason. Do not force every checkbox to be executed after a winner passes.

## 6. Live acceptance script (owner's experience is the goal)

Use a disposable session and safe fixture targets for action tests. Keep real conversation and worker progress visible. Avoid launching a live mic call without owner participation. If owner is unavailable, run deterministic tests now and mark owner sign-off pending; do not declare product done.

| Test | Scenario | Expected |
|---|---|---|
| A | Say hello; discuss an idea; ask Loki what session is selected | Natural short answers; correct actual title; no unwanted worker run |
| B | Say a long instruction with 0.7/1.2/2 s pauses, include a correction | One coherent committed request; no fragment or duplicate; record latency |
| C | Ask worker to create a harmless test file or continue known work; talk again while worker is busy | One accepted dispatch, prompt truthful ack, continued conversation, real result later |
| D | Interrupt Loki during readback; say “stop talking” mid-sentence; immediately ask another question | Old audio stops, no late chunks, worker keeps going and result stays available |
| E | Worker asks a multiple-choice question / permission; answer exact question by voice | Correct pending request resolved; no accidental approvals or new prompt; useful progress follows |
| F | Session A YouTube; B game; switch dropdown; “download it”; switch back | Only B target resolved, A history restored; simulate actions, no actual unwanted downloads |
| G | Ambiguous “delete it”, confirm in A then switch B, switch mid-ASR/tool/audio | Clarify exact target, invalid stale confirmation, zero cross-session mutation; already accepted work stays A |
| H | Worker completes while another session is active, or while user is speaking | Store completion in origin, do not interrupt/misattribute; can retrieve later; no lost/duplicated result |
| I | Simulate timeout/disconnect, talker down, busy worker, pending form and reconnect | UI remains responsive, honest error/status; no silent dead-end or duplicate mutation |
| J | 10–15 minute real call beside actively generating Qwen4 (and DeepSeek if available/safe); repeat load/unload | No OOM, clipping or sustained slowdown; measure R7 and latency, no stale mic processes. Compare worker baseline same workload/context. |

Minimum useful trace: `session_id`, selection generation, `turn_id`, transcript revision/final, route, request/message ID, `accepted/queued/running/awaiting_user/done/error`, time to meaningful audio, audio cancel epoch, worker throughput, memory, result persisted, owner feedback. Log only needed content locally and redact credentials. Separate synthetic/offline tests from real mic/window tests. A small trace and honest listening verdict beat large synthetic benchmark suites.

## 7. Living task / experiment ledger — maintain here, not in new reports

Use statuses `OPEN`, `RUNNING`, `PASS-LIMITED`, `PASS-LIVE`, `FAIL`, `SKIPPED(reason)`, `BLOCKED(reason)`; do not delete failed rows. Mark task checkbox only when disposition documented. Each trial append one compact row or replace its OPEN row with actual evidence. Never claim a fix from a unit test alone. If handing off, update latest runtime, unresolved blocker and exact next task at top of this file; don't make another BRANCH v2.

| ID | Status at handoff | Evidence / next decision |
|---|---|---|
| T0 | PASS-LIMITED | Snapshot and read-only inventory recorded above; Vulkan mapping and live audio remain unverified |
| T1 | RUNNING | First lifetime/cancellation/history edits and focused offline checks pass; exact request correlation, prompt races and live mic pending |
| T2 | OPEN | Existing CPU components/patch/caches verified by local subagent; isolated profile not implemented; no busy-worker live test |
| T3 | OPEN | Native LFM2.5-Audio not established as tried locally |
| T4 | OPEN (Q8 already failed CPU/Intel) | Hard grounding gate first; Q6/alternate implementation only if justified |
| T5 | OPEN | AmphionLive adapter/resource preflight, 0.6B unmeasured |
| T6 | OPEN / conditional | Moshi, PersonaPlex, tiny chat fallback or dual team only with reason |
| WEB | OPEN / required | Owner-selected web replacement for desktop capabilities; develop/test in Paradev on this workstation; shared backend first, minimal browser client alongside T2 |
| T7 | OPEN | Web UI browser checks plus real owner mic/listening acceptance pending; Qt audio is no longer the final gate |

Append trial entries in this format:

```text
Date/time | task/candidate | git/version/model/quant/device/context | worker active? baseline→test tok/s | peak RAM/VRAM | endpoint/ack/meaningful audio/barge-in | actual mic or synthetic? n= | success/failure + log path | decision/next task | rollback
```

If winner found, write here: **Default mode:** TBD · **Fallback:** TBD · **Known limitations:** TBD · **Owner verdict:** pending · **Next step:** T0 then T1/T2 (parallel research T5).

## 8. Local operational references and upstream leads

Local repo pointers: `src/opencode_voice_console/{ui,haru_voice,talker,prompts,config,pending_prompts,opencode}.py`; `TurnCoordinator`, `PlaybackBuffer`, `HaruVoiceClient`; `scripts/{haru-serve.sh,haru-voice.env,show.sh,install-service.sh,mic_check.py,haru_speed.py,haru_tune.py}`; `tests/test_core.py`, `tests/test_haru_wake.py`, `tests/test_haru_hear.py`; earlier `scripts/voice_bench.py`, `convfill_thread_bench.py`, `vad_pause_probe.py`, `/tmp/opencode/real_session_regression.py` may exist. Check before use. `scripts/show.sh` previously swallowed errors; don't confuse inactive service with a working launcher. Legacy main's `scripts/console-voice.env` absent on branch, its user unit left disabled; preserve main. Branch `VOICE_INSTANCE=opencode-voice-console-haru`, own socket/service. Don't re-enable all older units or point main service at Haru.

Observe without restarting:

```sh
cd ~/.local/state/opencode-voice-console
tail -F haru-client.log | grep -v 'speed '
# separate terminal
tail -F haru-serve.log | grep -v '/api/ps\|/v1/models'
journalctl --user -u opencode-voice-console-haru.service -f
```

Voice-only restart if needed **when owner call is stopped/approved**: `systemctl --user restart opencode-voice-console-haru.service`. Check cgroup ownership, health/model identity and actual resource release. Historical revert to Qwen4 `local-model switch qwen4-35b-a3b-heretic-v2-ud-q4-k-xl --yes` is a reference, NOT an instruction to run blindly. Prior revert `HARU_DEVICE=Vulkan1` / remove `HARU_ALLOW_NVIDIA` caused clipping; prefer the chosen working configuration rather than restoring a known broken voice setting.

Upstream references checked 2026-12-10 (external claims, not local measurements; verify installed-version capabilities):

- speech.cpp [Haru docs](https://github.com/nyosegawa/speech.cpp/blob/main/docs/models/haru.md), [server protocol](https://github.com/nyosegawa/speech.cpp/blob/main/docs/server.md), [known compatible Haru GGUF pack](https://huggingface.co/sakasegawa/Haru-4B-GGUF). Pack lists Q6_K 5.61 GB, Q5_K 5.05 GB, Q4_K 4.52 GB; audio components stay higher precision. Authors warn lower quants diverge from reference and Q4 text becomes corrupted. Lower file size is not guaranteed higher CPU speed or good turn-taking. Alternate [Haru GGUF/audio modules](https://huggingface.co/Jayanth-MKV/Haru-4B-GGUF) is a separate implementation candidate, not confirmed drop-in speech.cpp compatible.
- Liquid AI [LFM2.5-Audio-1.5B](https://huggingface.co/LiquidAI/LFM2.5-Audio-1.5B), [official GGUF](https://huggingface.co/LiquidAI/LFM2.5-Audio-1.5B-GGUF). Official CPU-capable audio path exists; check installed tooling, full audio components, streaming and interrupt support. Not equivalent to confirmed continuous full duplex.
- [AmphionLive repo](https://github.com/AmphionTeam/AmphionLive), [models](https://huggingface.co/AmphionLive), [technical report](https://arxiv.org/abs/2612.13684), [demo](https://amphionlive.github.io/). Upstream describes native conversation/async delegation, 0.6B–9B checkpoints, Codex/Claude/Pi/DeepSeek Harness integrations. 0.6B runtime VRAM unverified; 1.7B/4B/9B NF4 talker figures above measured on A100 with BF16 thinker, not this PC. Check license and exact model version.
- [Moshi](https://github.com/kyutai-labs/moshi), [PersonaPlex](https://github.com/NVIDIA/personaplex). True duplex and persona control are relevant; no confirmed coexistence with our big local models. Do not equate reported algorithmic latency with end-to-end response latency under load.
- [OpenCode API](https://opencode.ai/docs/build/api), [llama.cpp server](https://github.com/ggml-org/llama.cpp/tree/master/tools/server), [Strata Qwen4 notes](https://github.com/Niko1221/Strata/blob/main/docs/QWEN4_35B.md), [HF speech-to-speech realtime docs](https://github.com/huggingface/speech-to-speech/blob/main/src/speech_to_speech/api/openai_realtime/README.md). Historical [OpenCode async busy-session issue #46842](https://github.com/anomalyco/opencode/issues/46842) is a lead only: verify installed version and actual execution events; don't diagnose by issue number alone.

Local source provenance (consolidated, retain originals in existing history if available): incoming `BRANCH.md` third/first pass Dec 10; `Loki Voice Concierge — Everything We Tried(1).md` Dec 9 (same report as earlier copy); `haru-4b-q8-gpu-talk-config.md` Dec 9; previous `qwen4-shared-voice-concierge.md`, `loki-session-isolation.md`, `loki-conversation-recovery.md`. These describe past attempts and proposed designs, not new verified outcomes. This plan has not executed any local changes; the local agent must inspect and decide using the actual machine.
