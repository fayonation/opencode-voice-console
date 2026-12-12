"""Switch Loki between experiment plans from inside the app.

Each plan is a set of systemd user units plus, for the shared-model plans, the
resident Qwen4. Switching stops the other plans first so two engines never
fight over the microphone or the GPU. Every step returns its own result, so the
window can run the whole switch or one step at a time and show copyable errors.
"""
from __future__ import annotations

import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable

MODEL_UNIT = "local-model@qwen4-35b-a3b-heretic-v2-ud-q4-k-xl.service"
SWITCH_UNIT = "loki-plan-switch.service"
PRIVATE_CHAT_UNIT = "loki-plan-b-chat.service"


@dataclass(frozen=True)
class Profile:
    id: str
    label: str
    units: tuple[str, ...]
    desktop: str
    needs_model: bool = False
    needs_audio: bool = False
    note: str = ""


PROFILES: tuple[Profile, ...] = (
    Profile("b", "Plan B — LFM3 speech + private 1.7B",
            ("loki-plan-b-tts.service", "loki-plan-b-asr.service",
              PRIVATE_CHAT_UNIT, "loki-plan-b-web.service"),
            "loki-plan-b-desktop.service",
            note="Streams LFM3-Audio on CPU; its own 1.7B voice brain."),
    Profile("c", "Plan C — Kokoro speech + private 1.7B",
             (PRIVATE_CHAT_UNIT, "loki-plan-c-web.service"), "loki-plan-c-desktop.service",
            needs_audio=True,
            note="Reuses the warm Kokoro/Parakeet audio service on 8791."),
    Profile("d", "Plan D — Kokoro speech + shared Qwen4",
            ("loki-plan-d-web.service",), "loki-plan-d-desktop.service",
            needs_model=True, needs_audio=True,
            note="Voice turns go to the resident Qwen4 through local admission."),
)

BY_ID = {profile.id: profile for profile in PROFILES}
AUDIO_UNIT = "loki-web.service"


def current_profile() -> str:
    override = os.environ.get("LOKI_PROFILE", "").strip().lower()
    if override in BY_ID:
        return override
    if os.environ.get("LOKI_SHARED_QWEN") == "1":
        return "d"
    if os.environ.get("LOKI_KOKORO_URL"):
        return "c"
    if os.environ.get("LOKI_LFM3_TTS") == "1":
        return "b"
    return ""


@dataclass
class Step:
    label: str
    unit: str
    action: str          # start | stop | check
    optional: bool = False


@dataclass
class Result:
    step: Step
    ok: bool
    detail: str = ""


def run_systemctl(action: str, unit: str) -> str:
    """Empty string on success, otherwise the full command output to copy."""
    try:
        finished = subprocess.run(["systemctl", "--user", action, unit],
                                  capture_output=True, text=True, timeout=180)
    except Exception as exc:
        return f"{type(exc).__name__}: {exc}"
    if finished.returncode != 0:
        message = (finished.stderr or finished.stdout or "").strip()
        return message or f"systemctl --user {action} {unit} exited {finished.returncode}"
    return ""


def unit_active(unit: str) -> bool:
    try:
        finished = subprocess.run(["systemctl", "--user", "is-active", unit],
                                  capture_output=True, text=True, timeout=5)
    except Exception:
        return False
    return finished.stdout.strip() == "active"


def plan_steps(target: Profile, *, active=unit_active,
               others: Iterable[Profile] = ()) -> list[Step]:
    """The ordered steps a switch needs. Stops first, so ports are freed."""
    steps: list[Step] = []
    handled = set(target.units)
    for other in others or PROFILES:
        if other.id == target.id:
            continue
        for unit in other.units:
            if unit not in handled and active(unit):
                steps.append(Step(f"Stop {other.label.split(' —')[0]}: {unit}", unit, "stop"))
                handled.add(unit)
        if active(other.desktop):
            steps.append(Step(f"Close {other.label.split(' —')[0]} window", other.desktop, "stop"))
    if target.needs_model and not active(MODEL_UNIT):
        steps.append(Step("Load Qwen4 (resident model)", MODEL_UNIT, "start"))
    for unit in target.units:
        if not active(unit):
            steps.append(Step(f"Start {unit}", unit, "start"))
    if not active(AUDIO_UNIT) and target.needs_audio:
        steps.append(Step("Start shared audio service", AUDIO_UNIT, "start"))
    if not active(target.desktop):
        steps.append(Step(f"Open {target.label.split(' —')[0]} window", target.desktop, "start"))
    return steps


def profile_active(profile: Profile, *, excluding: tuple[str, ...] = (), active=unit_active) -> bool:
    return active(profile.desktop) or any(active(unit) for unit in profile.units if unit not in excluding)


def switch(target: Profile, *, active=unit_active, act=run_systemctl,
           others: Iterable[Profile] = (),
           on_step: Callable[[Step], None] | None = None
           ) -> list[Result]:
    results: list[Result] = []
    for step in plan_steps(target, active=active, others=others):
        if on_step is not None:
            on_step(step)
        detail = act(step.action, step.unit)
        results.append(Result(step, not detail, detail))
        if detail and not step.optional:
            # A failed stop would leave two plans sharing ports; stop here.
            break
    return results


def summary(results: list[Result]) -> str:
    if not results:
        return "That plan is already running."
    failed = [r for r in results if not r.ok]
    if not failed:
        return f"Done — {len(results)} step(s) completed."
    lines = [f"{r.step.label}: {r.detail}" for r in failed]
    return "\n\n".join(lines)


def launch_job(action: str, target: Profile) -> str:
    """Run outside the desktop's service so stopping it cannot kill the switch."""
    try:
        finished = subprocess.run(
            ["systemd-run", "--user", f"--unit={SWITCH_UNIT}", "--collect",
             "--service-type=exec", "--", sys.executable, str(Path(__file__).resolve()),
             action, target.id],
            capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return str(exc)
    if finished.returncode:
        return (finished.stderr or finished.stdout).strip() or "Could not start the plan job."
    return ""


def job_log() -> str:
    try:
        finished = subprocess.run(
            ["journalctl", "--user", f"--unit={SWITCH_UNIT}", "--lines=60",
             "--output=cat", "--no-pager"],
            capture_output=True, text=True, timeout=3,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    output = finished.stdout.strip()
    start = output.rfind("Plan action:")
    return output[start:] if start >= 0 else ""


def _main() -> int:
    if len(sys.argv) != 3 or sys.argv[1] not in ("load", "stop") or sys.argv[2] not in BY_ID:
        print("Usage: profiles.py {load|stop} {b|c|d}", file=sys.stderr)
        return 2
    _, action, profile_id = sys.argv
    target = BY_ID[profile_id]
    print(f"Plan action: {action} {target.label}", flush=True)
    if action == "load":
        results = switch(target, on_step=lambda step: print(step.label, flush=True))
    else:
        results = []
        in_use = {
            unit for other in PROFILES
            if other.id != target.id and profile_active(other, excluding=target.units)
            for unit in other.units
        }
        for unit in (*target.units, target.desktop):
            if unit not in in_use and unit_active(unit):
                step = Step(f"Stop {unit}", unit, "stop")
                print(step.label, flush=True)
                detail = run_systemctl(step.action, unit)
                results.append(Result(step, not detail, detail))
        if not results:
            print("That plan is already stopped.", flush=True)
            return 0
    print(summary(results), flush=True)
    return int(any(not item.ok and not item.step.optional for item in results))


if __name__ == "__main__":
    raise SystemExit(_main())
