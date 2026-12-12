# Design: conversation first

Keep one implementation for B/C/D. Use the compact card's monochrome orb
and status pill for the current turn. Put details in the existing conversation
and plan views. [Requirements](requirements.md) · [Tasks](tasks.md)

| Priority | Approach |
|---|---|
| R1 · Trust | In `web_backend.py`, use the journal's session and request IDs for worker claims. If a chat reply promises an unrequested check, prefer a direct answer or clarification. Never turn that promise into permission to act. |
| R2 · Pace | In `local_voice.py`, check the turn again before playing delayed feedback. Prefer the answer as soon as it is ready. Use the same plain names for waiting, preparing audio, buffering and speaking across the two layouts and browser. |
| R3 · Background work | Keep worker status separate from the current voice turn. At playback, recheck session, mic ownership and speech activity. Queue the short result behind the current exchange; leave the full finding in history. |
| R4 · Controls | Relabel **Done / Hush / End** in the expanded view. Use the existing compact pill for the hold or interruption hint. Keep keyboard, button and accessible names consistent. Distinguish discarded input from a paused reply. |
| R5 · Readiness | `profiles.py` knows which services started. `engine_panel.py` should check the selected path asynchronously, including recognition and speech. The browser also needs the shared speech detector on B. Keep the window responsive during startup. |

## How to measure pace

Compare ten identical warm turns before and after on the same profile, voice
and hardware. Start the clock at PTT release or the last voiced Live frame;
stop at the first non-silent **answer** block. Report median and slowest time
separately for each mode. Use the existing submission, reply and playback
timestamps to find the largest delay first. Confirm the recording contains
the first word and final sentence. Device submission is not headphone latency.
