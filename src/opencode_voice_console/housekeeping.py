"""Keep the debugging trail useful without letting it grow forever.

What this branch writes to disk:

  audio/YYYYMMDD/*.wav       microphone audio behind each utterance (debug)
  transcripts.log            one line per utterance, with its audio path
  voice-debug.log            timing trace (onset, submit, playback gaps)
  web-plan-{b,c,d}.sqlite3   per-plan turn journals (web.sqlite3 for V1)

Policy: audio 2 days, logs trimmed to ~2 MB, settled turns 30 days. Unresolved
work and rows with no usable timestamp are never pruned. Nothing is uploaded.
"""
from __future__ import annotations

import os
import sqlite3
import time
from pathlib import Path

STATE = Path(os.environ.get('LOKI_STATE_DIR') or Path.home() / '.local/state/opencode-voice-console')
AUDIO_DAYS = 2
LOG_BYTES = 2 * 1024 * 1024
TURN_DAYS = 30


def sizes() -> dict[str, int]:
    out = {'audio': 0, 'logs': 0, 'turns': 0}
    for folder in (STATE / 'audio').glob('*'):
        for item in folder.glob('*.wav'):
            out['audio'] += item.stat().st_size
    for path in STATE.glob('*.log'):
        out['logs'] += path.stat().st_size
    for path in STATE.glob('*.sqlite3'):
        out['turns'] += path.stat().st_size
    return out


def human(num: int) -> str:
    value = float(num)
    for unit in ('B', 'KB', 'MB', 'GB'):
        if value < 1024 or unit == 'GB':
            return f'{value:.0f} {unit}' if unit == 'B' else f'{value:.1f} {unit}'
        value /= 1024
    return f'{value:.1f} GB'


def _trim_log(path: Path, keep: int = LOG_BYTES) -> None:
    try:
        if path.exists() and path.stat().st_size > keep:
            lines = path.read_text(errors='replace').splitlines()
            kept = lines[-3000:]
            path.write_text('\n'.join(kept) + '\n')
    except OSError:
        pass


def _prune_audio(days: int = AUDIO_DAYS) -> None:
    cutoff = time.time() - days * 86400
    root = STATE / 'audio'
    for folder in root.glob('*'):
        try:
            if folder.is_dir() and folder.stat().st_mtime < cutoff:
                for item in folder.glob('*.wav'):
                    item.unlink(missing_ok=True)
                folder.rmdir()
        except OSError:
            pass


def _prune_turns(days: int = TURN_DAYS) -> None:
    cutoff = time.time() - days * 86400
    for path in list(STATE.glob('web.sqlite3')) + list(STATE.glob('web-plan-*.sqlite3')):
        try:
            with sqlite3.connect(path) as db:
                # Only settled history may age out. Unresolved work, unknown
                # timestamps and permission receipts must survive cleanup.
                db.execute(
                    "DELETE FROM turns WHERE CAST(created_at AS REAL) > 0 "
                    "AND CAST(created_at AS REAL) < ? "
                    "AND state IN ('done','answered','error','cancelled','ambiguous')",
                    (cutoff,),
                )
                db.commit()
        except sqlite3.Error:
            pass


def clean() -> dict[str, int]:
    _prune_audio()
    for path in STATE.glob('*.log'):
        _trim_log(path)
    _prune_turns()
    return sizes()
