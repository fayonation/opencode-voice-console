"""Cheap, local diagnostics for the voice console's minute monitor.

Everything here reads local files the app already writes, so a monitor run
costs no model tokens. Only a real problem is worth reporting.
"""
from __future__ import annotations

import re
import time
from pathlib import Path

DAY_SECONDS = 86400
RECENT_SECONDS = 30 * 60
STUTTER_WINDOW = 10 * 60

_GAP = re.compile(r"playback gap ([0-9.]+)s")
_UNDERRUN = re.compile(r"playback device underruns: (\d+)")
_SUBMIT = re.compile(r"speech_end_to_submit=([0-9.]+)s")
_RELEASE_SUBMIT = re.compile(r"release_to_submit=([0-9.]+)s")


def _lines(path: Path, limit: int = 600) -> list[str]:
    try:
        with path.open(errors="replace") as handle:
            return handle.readlines()[-limit:]
    except OSError:
        return []


def _clock(line: str) -> float | None:
    """Wall-clock seconds-of-day from the 'HH:MM:SS ' prefix, else None."""
    try:
        hours, minutes, seconds = line[:8].split(":")
        return int(hours) * 3600 + int(minutes) * 60 + int(seconds)
    except (ValueError, IndexError):
        return None


def _recent(moment: float | None, now: float, window: int = RECENT_SECONDS) -> bool:
    if moment is None:
        return False
    age = (now - moment) % DAY_SECONDS  # logs cross midnight
    return age <= window


def transcripts(directory: Path, now: float) -> dict:
    """Count utterances, and name the newest one if it never got sent."""
    heard, sent = 0, 0
    last_event = ""
    last_clock: float | None = None
    last_text = ""
    for line in _lines(directory / "transcripts.log"):
        parts = line.rstrip("\n").split("\t")
        if len(parts) < 3:
            continue
        clock = _clock(line)
        if not _recent(clock, now, 15 * 60):
            continue
        decision = parts[1]
        if decision == "heard":
            heard += 1
        elif decision == "fragment":
            continue  # heard but deliberately held back as a fragment
        elif decision == "sent":
            sent += 1
        if decision in ("heard", "sent", "combined"):
            last_event, last_clock, last_text = decision, clock, parts[2][:60]
    unheard: list[str] = []
    # Only a *trailing* unheard line is a stuck turn. A fragment that was
    # followed by the repeated sentence was handled, not lost.
    if last_event == "heard" and last_clock is not None and (now - last_clock) % DAY_SECONDS > 30:
        unheard = [last_text]
    return {"heard": heard, "sent": sent, "unheard": unheard}


def playback(directory: Path, now: float) -> dict:
    gaps, underruns, submits = [], 0, []
    for line in _lines(directory / "voice-debug.log"):
        if not _recent(_clock(line), now):
            continue
        if match := _GAP.search(line):
            gaps.append(float(match.group(1)))
        if match := _UNDERRUN.search(line):
            underruns += int(match.group(1))
        if match := _RELEASE_SUBMIT.search(line) or _SUBMIT.search(line):
            submits.append(float(match.group(1)))
    return {
        "gaps": len([gap for gap in gaps if gap >= 0.35]),
        "worst_gap": round(max(gaps, default=0.0), 2),
        "underruns": underruns,
        "worst_submit": round(max(submits, default=0.0), 2),
    }


def audio(directory: Path) -> dict:
    folder = directory / "audio" / time.strftime("%Y%m%d")
    try:
        files = list(folder.glob("*.wav"))
        newest = max((item.stat().st_mtime for item in files), default=0.0)
    except OSError:
        files, newest = [], 0.0
    return {"today": len(files), "newest_age_min": round((time.time() - newest) / 60, 0)
            if newest else None}


def turn_problems(rows: list[dict], now: float) -> list[str]:
    problems = []
    for row in rows[-40:]:
        try:
            created = float(row.get("created_at") or 0)
        except (TypeError, ValueError):
            continue
        if not created or now - created > RECENT_SECONDS:
            continue
        if row["state"] in ("error", "uncertain"):
            problems.append(f'{row["state"]}: "{row["text"][:40]}" -> {str(row.get("result"))[:80]}')
        elif row["state"] == "ambiguous":
            problems.append(f'worker receipt unclear: "{row["text"][:40]}"')
        elif row["state"] == "cancelled":
            problems.append(f'cancelled: "{row["text"][:40]}"')
        else:
            try:
                took = float(row["updated_at"]) - created
            except (TypeError, ValueError):
                continue
            if took > 300 and row["route"] == "chat":
                problems.append(f'voice turn took {took / 60:.0f} min: "{row["text"][:40]}"')
    return problems[:4]


def snapshot(directory: Path, rows: list[dict], engines: dict) -> dict:
    now = time.time()
    heard = transcripts(directory, now)
    sound = playback(directory, now)
    alerts = list(turn_problems(rows, now))
    if heard["unheard"]:
        alerts.append(f'heard but not sent: "{heard["unheard"][-1]}"')
    if sound["underruns"]:
        alerts.append(f'{sound["underruns"]} audio device underruns')
    elif sound["gaps"] >= 2 and sound["worst_gap"] >= 0.5:
        alerts.append(f'reply audio stuttered {sound["gaps"]}x, worst {sound["worst_gap"]}s')
    if sound["worst_submit"] >= 6:
        alerts.append(f'turn end waited {sound["worst_submit"]}s before submitting')
    for name, ok in engines.items():
        if not ok:
            alerts.append(f"{name} is down")
    digest = {"heard": heard["heard"], "sent": heard["sent"],
              "audio": audio(directory), "playback": sound}
    return {"ok": not alerts, "alerts": alerts[:6], "digest": digest}
