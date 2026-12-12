from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
from queue import Queue
from typing import Any


def capture_is_active(payload: dict[str, Any]) -> bool:
    """Interpret `hex status --json` without assuming one exact version."""
    capture = payload.get("capture") or {}
    meeting = payload.get("meeting") or {}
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


def microphone_clients(graph: list[dict]) -> set[int]:
    """Processes with an active PipeWire link from an audio input source."""
    nodes = {item["id"]: item["info"]["props"] for item in graph
             if item["type"].endswith(":Node") and item.get("info", {}).get("props")}
    clients = {item["id"]: item["info"]["props"] for item in graph
               if item["type"].endswith(":Client") and item.get("info", {}).get("props")}
    capture = set()
    for item in graph:
        info = item.get("info") or {}
        if not item["type"].endswith(":Link") or info.get("state") != "active":
            continue
        source = nodes.get(info.get("output-node-id"), {})
        target = nodes.get(info.get("input-node-id"), {})
        if source.get("media.class") != "Audio/Source" or target.get("media.class") != "Stream/Input/Audio":
            continue
        client = clients.get(target.get("client.id"), {})
        # For Pulse streams the native peer is pipewire-pulse, shared by
        # every application. Use the originating process for those links.
        pid = client.get("pipewire.sec.pid")
        if client.get("pulse.server.type") or not pid:
            pid = client.get("application.process.id") or target.get("application.process.id") or pid
        if pid:
            capture.add(int(pid))
    return capture


class MicrophoneWatcher(threading.Thread):
    """One microphone handoff probe for desktop and web capture."""

    def __init__(
        self,
        events: "Queue[dict[str, Any]] | None",
        stop_event: threading.Event,
        *,
        interval: float = 0.12,
        hex_path: str | None = None,
        other_apps: bool = False,
    ) -> None:
        super().__init__(name="microphone-watcher", daemon=True)
        self.events = events
        self.stop_event = stop_event
        self.interval = interval
        self.other_apps = other_apps
        # A listener waits for a successful idle decision before opening its mic.
        self.state = (True, 0)
        self.hex_path = hex_path or shutil.which("hex") or "/home/fay/.local/bin/hex"

    def probe(self) -> bool:
        hex_pid = None
        try:
            result = subprocess.run([self.hex_path, "status", "--json"],
                                    capture_output=True, text=True, timeout=.2)
            if result.returncode == 0:
                status = json.loads(result.stdout)
                if capture_is_active(status):
                    return True
                hex_pid = status.get("pid")
            elif result.returncode != 3:  # Hex is not running
                return True
        except FileNotFoundError:
            pass
        except (OSError, subprocess.SubprocessError, AttributeError, TypeError, ValueError):
            return True

        if not hex_pid and not self.other_apps:
            return False
        try:
            result = subprocess.run(["pw-dump"], capture_output=True, text=True,
                                    timeout=.2, check=True)
            capture = microphone_clients(json.loads(result.stdout))
        except FileNotFoundError:
            # PipeWire is optional; the explicit Hex status still works.
            return False
        except (OSError, subprocess.SubprocessError, KeyError, TypeError, ValueError):
            return True
        return hex_pid in capture or (self.other_apps and bool(capture - {os.getpid()}))

    def run(self) -> None:
        last: bool | None = None
        idle_probes = 0
        while not self.stop_event.is_set():
            busy = self.probe()
            idle_probes = 0 if busy else idle_probes + 1
            if (busy or idle_probes >= 2) and busy != last:
                self.state = (busy, self.state[1] + 1)
                if self.events is not None:
                    self.events.put({"type": "mic_handoff", "busy": busy})
                last = busy
            self.stop_event.wait(self.interval)
