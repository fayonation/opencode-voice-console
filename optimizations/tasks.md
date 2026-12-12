# Loki UX worklist

Start at the top. Each item is independently deliverable. See
[acceptance criteria](requirements.md) and [design](design.md).

- [ ] **1. Eliminate false worker promises** (R1.1–R1.2). Replay the ghost
  orb question, a read-only hostname check and an uncertain submission.
  Compare spoken words with the exact worker request and result; expect
  zero actions for the creative question and no duplicate dispatches.
- [ ] **2. Make the first useful word arrive sooner.** Check the timing of
  the status pill (R2.1). Test an answer arriving during check-in synthesis
  (R2.2). Measure the largest delay and compare recordings before and after
  improving it (R2.3).
- [ ] **3. Deliver background results at a natural pause** (R3.1–R3.2).
  Start one bounded check, chat during it, then finish it mid-utterance.
  Repeat with a session switch. Record any Plan D queue delay separately.
- [ ] **4. Clarify voice controls** (R4.1–R4.2). Check both themes at
  1180×760 and on the 300×420 card. Exercise button and Super+Space holds,
  an empty release, mic takeover and Stop talking during a worker run.
- [ ] **5. Verify readiness after switching** (R5.1). Reproduce a slow Plan B
  audio startup, a missing dependency and recovery. Confirm the desktop and
  browser each explain what is unavailable and recover after a recheck.

**Done means:** run the relevant regression tests and exercise the changed
flow in the real UI with an isolated session. For speech changes, verify
captured output as well as text. Record the profile and any blocked checks;
keep physical-device and virtual-audio results distinct.
