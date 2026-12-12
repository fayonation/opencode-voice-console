# Loki voice UX optimizations

**Goal:** I can keep my eyes on my work, talk naturally, and trust what Loki
says about the selected OpenCode session. These are proposed improvements.
See [design](design.md) and [tasks in priority order](tasks.md).

## R1 · Trust what Loki says

As a speaker, I want to know whether Loki is offering an idea or doing work.

- **R1.1** When I ask for creative advice, Loki shall answer or ask a relevant
  question without promising or starting a worker check. Example: “What color
  should the ghost orb be in our game?”
- **R1.2** When I ask for a workstation check, Loki shall report progress only
  from the matching request and read the finding once. If the outcome is
  unknown, it shall say so without retrying the action.

## R2 · Shorten the wait for the first useful word

As a speaker, I want to know Loki heard me without filling each pause with chatter.

- **R2.1** When I release PTT or finish a Live turn, the current stage shall
  appear within 250 ms of the corresponding event. “Speaking” starts with
  reply audio, not a cue or the start of synthesis.
- **R2.2** If the answer becomes ready before a queued “One moment” starts,
  Loki shall skip the check-in. A delayed turn gets at most one check-in.
- **R2.3** A latency change shall reduce median time to actual reply audio
  on the targeted path without introducing clipped answers or playback gaps.

## R3 · Keep a conversation going during work

As a speaker, I want to continue chatting while a worker investigates something.

- **R3.1** While a worker runs, ordinary chat shall stay conversational. If the
  shared model is occupied, Loki shall show the wait without silently switching models.
- **R3.2** When a result arrives while I am talking, Loki shall wait for a
  conversational pause and read it once. If I switch sessions, the result
  shall stay in its original session without interrupting the new one.

## R4 · Make the controls predictable

As a desktop user, I want to stop speech without wondering whether I stopped my task.

- **R4.1** The window shall distinguish **Send now**, **Stop talking** and
  **End voice**. Send now shall only be available for an open Live utterance.
  None of these controls shall cancel worker execution.
- **R4.2** While I hold PTT, both layouts shall indicate “Release to send”.
  If another app takes the mic mid-hold, Loki shall tell me to repeat the
  discarded turn when the mic is free. An empty release shall submit nothing
  and trigger no spoken reply.

## R5 · Know when a plan is ready

As a user switching plans, I want to know when I can actually speak.

- **R5.1** After **Load plan**, Loki shall show **Starting** until the selected
  voice path answers. A timeout shall name the unavailable component and offer
  a recheck that neither opens the mic nor resubmits work.
