from __future__ import annotations

import json
import shutil
import subprocess
import threading
from queue import Queue
from typing import Any


def capture_is_active(payload: dict[str, Any]) -> bool:
    """Interpret `hex status --json` without assuming one exact version."""
    capture = payload.get("capture") or {}
    meeting = payload.get("meeting") or {}
    if capture.get("pending_jobs"):
        return True
    if capture.get("recording"):
        return True
    if str(capture.get("state") or "").lower() in (
        "recording",
        "starting",
        "capturing",
    ):
        return True
    if str(meeting.get("state") or "").lower() in ("recording", "starting"):
        return True
    return False


class HexMicWatcher(threading.Thread):
    """Watch Hex's owner-only CLI so Loki can yield the microphone."""

    def __init__(
        self,
        events: "Queue[dict[str, Any]]",
        stop_event: threading.Event,
        *,
        interval: float = 0.8,
        hex_path: str | None = None,
    ) -> None:
        super().__init__(name="hex-mic-watcher", daemon=True)
        self.events = events
        self.stop_event = stop_event
        self.interval = interval
        self.hex_path = hex_path or shutil.which("hex") or "/home/fay/.local/bin/hex"

    @staticmethod
    def streaming(pid: int | None) -> bool:
        """True while any PipeWire client of Hex's holds a capture stream.

        Hex's JSON only reports meetings while a *dictation* is in progress, so
        the stream itself is the reliable signal that the mic is taken.
        """
        if not pid:
            return False
        try:
            result = subprocess.run(["pactl", "--format=json", "list", "source-outputs"],
                                    capture_output=True, text=True, timeout=2)
            if result.returncode != 0:
                return False
            for stream in json.loads(result.stdout or "[]"):
                props = stream.get("properties") or {}
                if str(props.get("application.process.id")) == str(pid):
                    return True
        except Exception:
            return False
        return False

    def probe(self) -> bool:
        try:
            result = subprocess.run(
                [self.hex_path, "status", "--json"],
                capture_output=True,
                text=True,
                timeout=2.5,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        if result.returncode != 0:
            return False
        try:
            payload = json.loads(result.stdout)
            if self.streaming(payload.get("pid")):
                return True
        except (TypeError, ValueError):
            return False
        return capture_is_active(payload)

    def run(self) -> None:
        last: bool | None = None
        candidate: bool | None = None
        streak = 0
        while not self.stop_event.is_set():
            busy = self.probe()
            if busy == candidate:
                streak += 1
            else:
                candidate = busy
                streak = 1
            # Require two consecutive matching probes so a single flapping
            # status read cannot spam the conversation with handoff notices.
            if streak >= 2 and busy != last:
                self.events.put({"type": "hex_mic", "busy": busy})
                last = busy
            self.stop_event.wait(self.interval)
