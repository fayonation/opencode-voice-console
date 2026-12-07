#!/usr/bin/env python3
"""Scripted conversational bench for the voice concierge.

Replays a fixed user conversation against the live speech-to-speech service
(text in, text out) with canned tool results, and scores the brain on the
failures seen in real use: reasoning narration leaking into speech, promising
without acting, shallow "no mention of X" dead-ends, and over-long replies.

No audio is played and no live OpenCode session is touched: tool results come
from fixtures that mimic the real tools, including shallow vs deep history.

Usage:
    python3 scripts/voice_bench.py [--url ws://127.0.0.1:8766/v1/realtime]
        [--output /tmp/opencode/voice-bench.json] [--turns all|N]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from opencode_voice_console.opencode import Session  # noqa: E402
from opencode_voice_console.prompts import build_instructions  # noqa: E402
from opencode_voice_console.tools import TOOL_SCHEMAS  # noqa: E402
from opencode_voice_console.voices import VOICE_BY_ID  # noqa: E402
from opencode_voice_console.voice_profile import (  # noqa: E402
    running_speed,
    running_voice,
)

REPO = Path(__file__).resolve().parent.parent

LEAK_MARKERS = re.compile(
    r"\b(?:"
    r"I need to respond|I should give|I should respond|I will respond|"
    r"I must respond|Let me craft|Thus final answer|final answer:|"
    r"I can summarize|I will give a shout|I found the history|"
    r"The (?:read_session|list_sessions|session_status|search_session|"
    r"ask_session) result shows|"
    r"note that|I have the history showing|"
    r"one to three sentences|under 40 words|"
    r"I(?:'m| am) going to (?:check|look|search)"
    r")\b",
    re.IGNORECASE,
)
PROMISE_MARKERS = re.compile(
    r"\b(?:let me|I(?:'| w)ill look|I(?:'| w)ill check|I(?:'| w)ill search|"
    r"checking now|look(?:ing)? into that)\b",
    re.IGNORECASE,
)
DEAD_END_MARKERS = re.compile(
    r"\b(?:no mention of|I don(?:'|)t see any|only have access to|"
    r"not individual|session details|I can(?:'|)t see files)\b",
    re.IGNORECASE,
)

ACTIVE_SESSION = Session(
    id="ses_bench",
    title="DeepSeek machine setup plan",
    directory="/home/fay/opencode-workspaces/General",
    model="deepseek-v4.1-flash",
    provider="opencode-go",
    busy=False,
    updated=0,
    raw={},
)

SESSION_LIST = {
    "active_session": "DeepSeek machine setup plan",
    "sessions": [
        {
            "title": "DeepSeek machine setup plan",
            "project": "General",
            "model": "opencode-go/deepseek-v4.1-flash",
            "status": "idle",
            "last_updated": "2026-12-07 18:40:00",
            "last_opened": "2026-12-07 18:02:00",
            "active": True,
        },
        {
            "title": "live voice",
            "project": "General",
            "model": "opencode-go/hy4-flash",
            "status": "working",
            "last_updated": "2026-12-07 19:00:00",
            "last_opened": "2026-12-07 17:58:00",
            "active": False,
        },
    ],
}

SESSION_STATUS = {
    "title": "DeepSeek machine setup plan",
    "project": "General",
    "model": "opencode-go/deepseek-v4.1-flash",
    "status": "idle",
    "last_updated": "2026-12-07 18:40:00",
}

READ_DIGEST_SHALLOW = {
    "title": "DeepSeek machine setup plan",
    "status": "idle",
    "summary": {
        "last_user_request": "Start the DeepSeek V4.1 Flash downloads.",
        "agent_last_reply": (
            "Both jobs are queued. I'll check the progress in a bit."
        ),
        "earlier_user_requests": ["How is it going?"],
    },
    "note": "Digest of the conversation. Summarize it in your own words.",
}

READ_DIGEST_DEEP = {
    "title": "DeepSeek machine setup plan",
    "status": "idle",
    "summary": {
        "last_user_request": "Check the FDM downloads now.",
        "agent_last_reply": (
            "Started two FDM standalone downloads for DeepSeek V4.1 Flash: "
            "Q8_0 and Q2_K, pinned sources, destination the Downloads folder. "
            "About 0.26 GB received so far, roughly an hour left. A "
            "15-minute checker automation verifies and places the files."
        ),
        "earlier_user_requests": [
            "Start the DeepSeek V4.1 Flash downloads.",
            "How is it going?",
        ],
    },
    "note": "Digest of the conversation. Summarize it in your own words.",
}

SEARCH_RESULT = {
    "title": "DeepSeek machine setup plan",
    "query": "fdm",
    "matches": [
        {
            "role": "assistant",
            "text": (
                "Started two FDM standalone downloads for DeepSeek V4.1 "
                "Flash: Q8_0 and Q2_K. About 0.26 GB received so far, "
                "roughly an hour left; a 15-minute checker verifies the files."
            ),
            "when": "2026-12-07 17:40:00",
        },
        {
            "role": "user",
            "text": "Yes, FDM is handling the DeepSeek downloads.",
            "when": "2026-12-07 17:41:00",
        },
    ],
    "note": "Matches are oldest first.",
}

ASK_RESULT = {
    "title": "DeepSeek machine setup plan",
    "question": "Are the FDM downloads still running, and how far along are they?",
    "reply": (
        "Both FDM jobs are still running: Q8_0 is about 0.9 GB in and Q2_K "
        "just started. Roughly fifty minutes left at the current rate. The "
        "checker automation will verify the files when they finish."
    ),
    "status": "idle",
    "note": "The agent replied.",
}

SEND_RESULT = {
    "queued": True,
    "note": "Sent to the session; the app will announce when it finishes.",
}


def fixture(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """Canned tool results that mimic the real tools' shape and depth."""
    if name == "list_sessions":
        return SESSION_LIST
    if name == "session_status":
        return SESSION_STATUS
    if name == "read_session":
        limit = int(arguments.get("limit") or 8)
        return READ_DIGEST_DEEP if limit > 8 else READ_DIGEST_SHALLOW
    if name == "search_session":
        return SEARCH_RESULT
    if name == "ask_session":
        return ASK_RESULT
    if name == "send_message":
        return SEND_RESULT
    if name == "select_session":
        return {"title": ACTIVE_SESSION.title, "active": True, "model": ACTIVE_SESSION.model_label}
    if name == "wait_for_session":
        return {"title": ACTIVE_SESSION.title, "status": "idle", "waited_s": 15}
    if name == "interrupt_session":
        return {"title": ACTIVE_SESSION.title, "stopped": True}
    if name == "set_microphone":
        return {"muted": bool(arguments.get("muted"))}
    return {"error": f"no fixture for {name}"}


TURNS: list[dict[str, Any]] = [
    {
        "id": "greeting",
        "user": "Hey, you there?",
        "expect_tool": None,
        "note": "Short natural hello, no leak.",
    },
    {
        "id": "confirm-session",
        "user": "So we're working on that DeepSeek plan, yes?",
        "expect_tool": "list_sessions",
        "note": "Confirm by listing, not by inventing metadata.",
    },
    {
        "id": "fdm-question",
        "user": "Is the session watching FDM for the downloads?",
        "expect_tool": "read_session|search_session",
        "note": "Must look at history, not metadata.",
    },
    {
        "id": "check-more",
        "user": "Check it more.",
        "expect_tool": "read_session|search_session",
        "note": "Act, do not promise.",
    },
    {
        "id": "conversation-check",
        "user": "Did you check the actual conversation?",
        "expect_tool": None,
        "note": "May answer from the search it just did; must not dead-end or invent.",
    },
    {
        "id": "ask-agent",
        "user": "Did you ask the agent in the session?",
        "expect_tool": "ask_session|send_message",
        "note": "One tool call to ask, then summarize.",
    },
    {
        "id": "final-summary",
        "user": (
            "There should be a download going on right now for DeepSeek, "
            "triggered by this session. Look into the history."
        ),
        "expect_tool": "search_session|read_session",
        "note": "Find the FDM jobs and report briefly, no leak.",
    },
]


class BenchClient:
    """Minimal text-only realtime client with canned tool results."""

    def __init__(self, url: str) -> None:
        from websockets.sync.client import connect

        self.url = url
        self._connect = connect
        self.instructions = build_instructions(ACTIVE_SESSION)

    def run_turn(self, ws: Any, user_text: str) -> dict[str, Any]:
        record: dict[str, Any] = {
            "user": user_text,
            "tools": [],
            "texts": [],
            "first_text_s": None,
            "first_tool_s": None,
        }
        started = time.monotonic()
        ws.send(
            json.dumps(
                {
                    "type": "conversation.item.create",
                    "item": {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": user_text}],
                    },
                }
            )
        )
        ws.send(json.dumps({"type": "response.create"}))
        pending_tools = 0
        buffered: list[dict[str, Any]] = []
        while True:
            try:
                raw = ws.recv(timeout=180)
            except TimeoutError:
                record["timeout"] = True
                break
            event = json.loads(raw)
            kind = event.get("type")
            now = time.monotonic() - started
            if kind in (
                "response.output_text.delta",
                "response.output_audio_transcript.delta",
            ):
                if record["first_text_s"] is None and str(event.get("delta") or ""):
                    record["first_text_s"] = round(now, 2)
            elif kind in (
                "response.output_text.done",
                "response.output_audio_transcript.done",
            ):
                text = str(event.get("transcript") or event.get("text") or "").strip()
                if text:
                    record["texts"].append(text)
            elif kind == "response.function_call_arguments.done":
                name = str(event.get("name") or "")
                raw_args = event.get("arguments") or "{}"
                try:
                    arguments = json.loads(raw_args)
                except (TypeError, ValueError):
                    arguments = {}
                record["tools"].append({"name": name, "arguments": arguments})
                if record["first_tool_s"] is None:
                    record["first_tool_s"] = round(now, 2)
                output = fixture(name, arguments)
                # Buffer the result; it is flushed after the response that
                # contained the call completes. Sending it earlier collides
                # with the still-pending response ("Cannot create response
                # while another response is in progress or pending").
                buffered.append(
                    {
                        "type": "conversation.item.create",
                        "item": {
                            "type": "function_call_output",
                            "call_id": str(event.get("call_id") or ""),
                            "output": json.dumps(output, ensure_ascii=False),
                        },
                    }
                )
                pending_tools += 1
            elif kind == "response.done":
                status = str((event.get("response") or {}).get("status") or "")
                if status == "failed":
                    record["failed"] = True
                    break
                if pending_tools and buffered:
                    pending_tools = 0
                    for payload in buffered:
                        ws.send(json.dumps(payload))
                    buffered.clear()
                    ws.send(json.dumps({"type": "response.create"}))
                    continue
                break
            elif kind == "error":
                record["error"] = str((event.get("error") or {}).get("message"))
                break
        record["total_s"] = round(time.monotonic() - started, 2)
        record["final_text"] = " ".join(record.pop("texts")).strip()
        return record


def score_turn(turn: dict[str, Any], record: dict[str, Any]) -> dict[str, Any]:
    text = record.get("final_text", "")
    tools = [item["name"] for item in record.get("tools", [])]
    findings: list[str] = []
    if LEAK_MARKERS.search(text):
        findings.append("leak")
    expected = turn.get("expect_tool")
    used_expected = False
    if expected:
        wanted = expected.split("|")
        used_expected = any(name in tools for name in wanted)
        if not used_expected:
            if DEAD_END_MARKERS.search(text):
                findings.append("dead-end")
            elif PROMISE_MARKERS.search(text):
                findings.append("promise-without-action")
            else:
                findings.append("expected-tool-missing")
    elif PROMISE_MARKERS.search(text) and not tools:
        findings.append("promise-without-action")
    words = len(text.split())
    if words > 60 and "detail" not in turn["user"].lower():
        findings.append("long")
    if record.get("error") or record.get("failed") or record.get("timeout"):
        findings.append("transport-error")
    return {
        "id": turn["id"],
        "findings": findings,
        "tools": tools,
        "expected_tool": expected,
        "used_expected_tool": used_expected,
        "words": words,
        "first_text_s": record.get("first_text_s"),
        "total_s": record.get("total_s"),
        "text": text,
        "error": record.get("error") or record.get("failed"),
        "timeout": record.get("timeout"),
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default=os.environ.get("VOICE_URL", "ws://127.0.0.1:8766/v1/realtime"))
    parser.add_argument("--output", default="/tmp/opencode/voice-bench.json")
    parser.add_argument("--turns", default="all")
    args = parser.parse_args()

    try:
        voice = running_voice()
        speed = running_speed()
    except Exception:
        voice = speed = None
    print(
        f"bench: live voice={voice} speed={speed} url={args.url}",
        file=sys.stderr,
    )

    client = BenchClient(args.url)
    turns = TURNS if args.turns == "all" else TURNS[: max(1, int(args.turns))]
    results: list[dict[str, Any]] = []
    with client._connect(client.url, open_timeout=10) as ws:
        ws.send(
            json.dumps(
                {
                    "type": "session.update",
                    "session": {
                        "type": "realtime",
                        "instructions": client.instructions,
                        "tools": TOOL_SCHEMAS,
                        "tool_choice": "auto",
                        "audio": {
                            "input": {
                                "turn_detection": {"type": "server_vad", "interrupt_response": True}
                            },
                            "output": {"format": {"type": "audio/pcm", "rate": 24000}},
                        },
                    },
                }
            )
        )
        time.sleep(0.5)
        for turn in turns:
            print(f"turn {turn['id']}: {turn['user']}", file=sys.stderr)
            record = client.run_turn(ws, turn["user"])
            results.append(score_turn(turn, record))
            findings = ", ".join(results[-1]["findings"]) or "clean"
            print(
                f"  -> tools={results[-1]['tools']} findings={findings} "
                f"words={results[-1]['words']} first_text={results[-1]['first_text_s']}s",
                file=sys.stderr,
            )

    problems = sum(len(r["findings"]) for r in results)
    clean = sum(1 for r in results if not r["findings"])
    summary = {
        "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "voice": voice,
        "speed": speed,
        "turns": results,
        "score": f"{clean}/{len(results)} clean",
        "problem_count": problems,
    }
    Path(args.output).write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(f"score {summary['score']}  problems={problems}  saved {args.output}")
    return 0 if problems == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
