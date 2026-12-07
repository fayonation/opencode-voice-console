#!/usr/bin/env python3
"""Read-only selftest for the OpenCode client and the local voice loop.

Examples:
  .venv/bin/python scripts/selftest.py --list
  .venv/bin/python scripts/selftest.py --voice
"""
from __future__ import annotations

import argparse
import json
import queue
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from opencode_voice_console.config import load_config  # noqa: E402
from opencode_voice_console.opencode import OpenCodeClient  # noqa: E402
from opencode_voice_console.prompts import build_instructions  # noqa: E402
from opencode_voice_console.state import SessionState  # noqa: E402
from opencode_voice_console.tools import ToolExecutor  # noqa: E402
from opencode_voice_console.voice import VoiceClient  # noqa: E402


def list_sessions(client: OpenCodeClient) -> None:
    sessions = client.list_sessions(limit=100)
    print(f"{len(sessions)} sessions")
    for session in sessions[:25]:
        status = "working" if session.busy else "idle"
        print(f"{session.id}  {status:7}  {session.model_label:55}  {session.title}")


def voice_test(client: OpenCodeClient, state: SessionState) -> None:
    cfg = load_config()
    events: "queue.Queue[dict]" = queue.Queue()
    sessions = client.list_sessions(limit=1)
    active = sessions[0] if sessions else None
    if active:
        state.set(active)

    executor = ToolExecutor(
        client,
        state,
        on_select=lambda s: print("SELECT", s.title, flush=True),
        on_sent=lambda s, ms, pid: print("SENT", s.title, ms, pid, flush=True),
        on_answered=lambda sid: print("ANSWERED", sid, flush=True),
    )
    voice = VoiceClient(
        cfg.voice_url,
        build_instructions(active),
        executor.execute,
        events,
        send_rate=cfg.send_rate,
        recv_rate=cfg.recv_rate,
        playback_buffer_ms=cfg.playback_buffer_ms,
        mic_enabled=False,
    )
    voice.start()
    try:
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            try:
                event = events.get(timeout=0.2)
            except queue.Empty:
                continue
            print("EVENT", json.dumps(event, ensure_ascii=False)[:500], flush=True)
            if event.get("type") == "status" and "Listening" in str(event.get("text")):
                break
        voice.send_text("What OpenCode sessions do I have? Answer in one short sentence.")
        deadline = time.monotonic() + 30
        saw_assistant = False
        while time.monotonic() < deadline:
            try:
                event = events.get(timeout=0.2)
            except queue.Empty:
                continue
            print("EVENT", json.dumps(event, ensure_ascii=False)[:500], flush=True)
            if event.get("type") == "assistant":
                saw_assistant = True
            if event.get("type") == "done" and saw_assistant:
                break
    finally:
        voice.stop()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--list", action="store_true", help="list sessions")
    parser.add_argument("--voice", action="store_true", help="connect the voice client and ask one question")
    args = parser.parse_args()
    cfg = load_config()
    if not cfg.opencode_password:
        print("No OpenCode password found in service.json or OPENCODE_PASSWORD", file=sys.stderr)
        raise SystemExit(1)
    client = OpenCodeClient(cfg.opencode_url, cfg.opencode_password)
    state = SessionState()
    try:
        if args.list or not args.voice:
            list_sessions(client)
        if args.voice:
            voice_test(client, state)
    finally:
        client.close()


if __name__ == "__main__":
    main()
