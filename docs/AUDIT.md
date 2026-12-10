# Audit — `feat/haru-speechcpp-voice` (2026-12-10)

Scope: the Haru branch (committed + working tree) against `BRANCH.md` and
`specs/requirements.md`. Unit tests pass (65 passed, 2 live tests skipped);
nothing below is caught by them. Ordered by impact.

## Goals check

| Goal | Source | State |
|---|---|---|
| Full-duplex local voice on Intel beside Qwen4 | BRANCH | Server side works (socket probe returned audio). Live window does not. |
| Spoken words become the OpenCode prompt | BRANCH, REQ-2.2 | Was missing (P0-1); fixed, unconfirmed live. |
| Barge-in / "stop talking" | REQ-3.7 | Was heuristic gates (P0-3, P0-5); now server VAD, unconfirmed live. |
| Unload frees RAM, never touches Qwen4 | BRANCH | Compact menu lacked it (P1-1); added. `stop_haru_server()` verified. |
| Results spoken back | Goal (ChatGPT-like) | Not built: Haru cannot take text mid-call. |
| Keeps up in real time | implicit | **No: 0.66× on Vulkan1, 0.90× on CPU.** |
| Truthful status (REQ-4.2) | specs | Haru has no session facts, so it invents (P1-3). |
| No transcripts in logs (REQ-6.3) | specs | `[voice-latency]` prints the first 40 chars of every utterance to the journal (P2-7). |
| `specs/` (ConvFill) | specs | Lists Haru as a non-goal experiment. The specs were never updated for this branch. |

## Fix status (2026-12-10, second pass)

Fixed in the working tree. Unit tests and the live socket tests pass (69).
**Not yet confirmed by the owner in the window.**

- P0-1: Haru mode builds a `TurnCoordinator` with `SilentTalker`, so every
  finished utterance (except hush and mute phrases) goes verbatim to the
  selected session with queue/steer, dedup and result watching.
- P0-2 / P0-3 / P0-5: the mic streams every frame to both sockets (silence
  when muted). The level gates, the duck and the wake hold are gone (the owner
  uses headphones). Server VAD `speech_started` opens Haru's audio, cuts
  playback (barge-in) and closes Haru's current line. Traced: Haru sends no
  per-reply `end`, so the old code could never close a reply.
- P0-4: `scripts/mic_check.py` records and asks the recognizer what it heard.
- P1-1: Reload and Unload are in the compact right-click menu.
- P1-2: the wake clip plays once per call, not on every dialogue restart.
- P1-4: "stop talking" is no longer a mute phrase; it hushes.

## Open blocker — Haru is slower than real time here

Measured with a silent 25 s call: Q8 on `Vulkan1` produces **0.66×** real
time and Q8 on CPU **0.90×**. A full-duplex model that falls behind
underruns playback, which sounds clipped and slow (the owner's complaint)
and delays every reply further. Options, cheapest first: `haru-4b:q4_k`
(4.5 GB vs 6.6 GB; generation is bandwidth-bound, so roughly 1.4× faster,
not fetched yet) on CPU or Vulkan1; then a chained pipeline (recognizer →
small LLM → TTS) instead of full duplex.

## Direction — talker and thinker

ChatGPT voice (GPT-Live), LiveKit ("subagent delegation") and OpenAI's
realtime agents ("chat-supervisor") all split the job: a fast voice model
handles turn-taking and acknowledgements and delegates real work to a slower,
smarter backend, then speaks the verified result. Here the talker is Haru and
the thinker is the OpenCode main session (Qwen4). No engine pivot is needed
for the shape. Two gaps remain:

1. **Readback.** Haru takes one `start` card per call and no text after it,
   so it cannot be told the result. Read results with the same server's
   `POST /v1/audio/speech` (load a synthesis model next to Haru, one per
   task), through the same `PlaybackBuffer`.
2. **Routing.** Every utterance goes to OpenCode today. The coding model is
   the one smart enough to interpret "rename that file to X", which is the
   owner's requirement. Chit-chat filtering can come later if it proves noisy.

## P0 — breaks the branch's purpose (as found)

**P0-1. Transcripts never reach OpenCode in Haru mode.** `TurnCoordinator`
is only built when `voice_talker == "convfill"` (`MainWindow.__init__`). The
`user` event handler in `_drain_voice` dispatches only through the
coordinator, so in Haru mode the words are shown and dropped. The Haru branch
inside `_coordinator_user_final` is dead code. The system line "What you say
is sent to OpenCode session: …" is false.

**P0-2. Reply text accumulates forever.** `HaruVoiceClient._handle` sets
`_started_reply = True` on the first `text` piece and never resets it on
`end`. Every later reply is appended to the whole previous transcript and
re-emitted as one `assistant` message. This is the "same blob after each user
line" symptom. Fix: reset `_started_reply` and `_assistant_text` on `end`
(and on restart/hush).

**P0-3. The mic is replaced with zeros whenever playback has bytes.**
`_take_mic` ducks every frame below `BARGE_IN_LEVEL` (0.12) while
`_model_speaking and playback.is_active()`. `is_active()` is true for any
queued byte. A full-duplex model normally streams audio frames continuously,
silence included. If Haru does, `_model_speaking` never clears, and the
dialogue socket and the recognizer both get zeros. The person is then
"not heard" unless they are louder than the speaker. The ASR feed is ducked
too, so barge-in transcripts are lost even when the gate opens.
Unverified: whether Haru streams silence frames (needs a live trace).
Root fix: echo cancellation at the source (PipeWire
`libpipewire-module-echo-cancel` is installed). Then send the raw mic
continuously to both sockets and delete the duck/gate heuristics.

**P0-4. The speech gate may never open on this input.** The default source
is a Burr-Brown USB audio codec (usually a line-level interface). Measured
room level: median 0.0007–0.002, max 0.006. The gate needs 0.02 for five
consecutive 20 ms frames, and nothing is sent to either socket until it opens.
Run `scripts/mic_check.py` while talking to settle it.

**P0-5. The recognizer turn is left open, so the pill sticks on "Hearing
you".** `server_vad` closes a turn only when it receives trailing silence.
Two paths stop the frames: `hush()` resets `_user_gate`, so frames stop until
loud speech again, and `_send_asr` skips frames while muted. Both should
keep streaming (zeros when muted). The 4 s `_arm_hearing_timeout` only
repaints the pill.

## P1 — wrong behaviour

1. **Unload is not reachable in compact mode**, which is what the launcher
   opens (`--compact`). `_show_compact_menu` (Haru branch) has no
   Unload/Reload.
2. **The wake clip replays on every dialogue restart.** `_one_dialogue`
   calls `_play_ready_line` each time, and session switches and voice changes
   restart the dialogue. On a fresh clone the clip is absent (`*.wav` ignored).
3. **Haru has nothing true to say.** The card holds only the session title
   ("answer about that session"), so it improvises ("the pong game…").
   This needs a design decision: either Haru only acknowledges and OpenCode
   answers, or verified session state is fed in.
4. **The mute list and the stop-talking list overlap** ("shut up",
   "stop talking"). Mute is checked first, so the same words mute or hush
   depending on punctuation.
5. **`_mic_held()` mutates state** from the PortAudio callback, the sender
   thread and the receiver thread without a lock.
6. **`scripts/show.sh` swallows `systemctl` errors**, so a click can do
   nothing and show nothing.

## P2 — structure, duplication, hygiene

1. **Config has several sources of truth.** Seed 11 is in
   `prompts.HARU_SEED`, the `HaruVoiceClient` start body and `haru-serve.sh`.
   Sampling values are in both `Config` and the script. `haru_language` is
   `"auto"` in the dataclass, `"en"` in the loader, and ignored by `ui.py`,
   which hardcodes `"en"`. `haru_model` and `haru_port` are not passed to the
   script.
2. **`haru_card(digest=…)` discards `digest`**, yet both callers compute
   `session_digest(...)`.
3. **`_hearing_token` is read through `getattr(self, …, 0)`** in four places
   and should be initialised in `__init__`.
4. **Errors are classified by substring** (`wake_failure_label`,
   `_compact_status_text`, `_sphere_state`), all parsing display strings.
   Events should carry a `code`.
5. **`ui.py` (2900 lines) branches on `voice_talker`** 13 times. A
   per-talker strategy object (start/stop/on_user_final/build_bar) would
   remove most of them.
6. **`config.py` changes the default talker to `haru`.** That is harmless on
   this branch, but it would flip `main` if merged.
7. **REQ-6.3:** the transcript prefix is printed to stderr (the journal).
8. **No type checker or linter.** Suggest adding `ruff` and `pyright` to the
   `dev` extras.

## Suggested order (remaining)

Owner check in the window → speed blocker (q4_k) → readback via
`/v1/audio/speech` → P1-3, P1-5, P1-6 → P2.
