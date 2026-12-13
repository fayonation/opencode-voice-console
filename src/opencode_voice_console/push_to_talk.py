"""Push to talk on Left Meta + Left Alt, even in the background.

Wayland does not let an unfocused window see key events, so the keys are read
from the kernel input devices. A udev rule tags them `uaccess`, which gives the
logged-in seat user read access without adding anyone to the `input` group.

The chord is two modifiers, so holding or releasing it never inserts a
character into the focused app. Meta+Space is available with
LOKI_PTT_KEY=super+space, but on KDE Wayland it types a space unless the
compositor consumes the chord.
"""
from __future__ import annotations

import errno
import glob
import os
import queue
import select
import struct
import threading
import time

EV_KEY = 1
KEY_LEFTMETA = 125
KEY_RIGHTMETA = 126
KEY_SPACE = 57
KEY_LEFTALT = 56
KEY_RIGHTCTRL = 97
PTT_LABEL = "Meta+Alt"
EVENT = struct.Struct("llHHi")  # struct input_event on 64-bit Linux
HOLD_SECONDS = 0.0


class SuperHold:
    """Super+Space held together, released on either key -> 'start' / 'stop'."""

    def __init__(self, hold_seconds: float = HOLD_SECONDS) -> None:
        self.hold_seconds = hold_seconds
        self.meta = False
        self.space = False
        self.active = False
        self.completed_at: float | None = None

    def feed(self, code: int, value: int, now: float) -> str | None:
        """value: 1 press, 0 release, 2 autorepeat (ignored)."""
        if value == 2:
            return None
        if code in (KEY_LEFTMETA, KEY_RIGHTMETA):
            self.meta = value == 1
        elif code == KEY_SPACE:
            self.space = value == 1
        else:
            return None
        if self.active and not (self.meta and self.space):
            self.active = False
            self.completed_at = now
            return "stop"
        if not self.active and self.meta and self.space:
            if self.completed_at is not None and now - self.completed_at < 0.25:
                # Bouncing keys during one release must not restart the turn.
                return None
            self.active = True
            return "start"
        return None

    def due(self, now: float) -> bool:
        """Kept for callers that poll; the chord starts on its own press."""
        return False


class MetaAltHold:
    """Left Meta + Left Alt held together; releasing either stops."""

    def __init__(self) -> None:
        self.meta = False
        self.alt = False
        self.active = False
        self.completed_at: float | None = None

    def feed(self, code: int, value: int, now: float) -> str | None:
        if value == 2:
            return None
        if code == KEY_LEFTMETA:
            self.meta = value == 1
        elif code == KEY_LEFTALT:
            self.alt = value == 1
        else:
            return None
        if self.active and not (self.meta and self.alt):
            self.active = False
            self.completed_at = now
            return "stop"
        if not self.active and self.meta and self.alt:
            if self.completed_at is not None and now - self.completed_at < 0.25:
                return None
            self.active = True
            return "start"
        return None

    def due(self, now: float) -> bool:
        return False


class RightCtrlHold:
    """Right Ctrl held alone -> start; released -> stop. No character is typed."""

    def __init__(self) -> None:
        self.active = False
        self.completed_at: float | None = None

    def feed(self, code: int, value: int, now: float) -> str | None:
        if value == 2 or code != KEY_RIGHTCTRL:
            return None
        if self.active and value == 0:
            self.active = False
            self.completed_at = now
            return "stop"
        if not self.active and value == 1:
            if self.completed_at is not None and now - self.completed_at < 0.25:
                return None
            self.active = True
            return "start"
        return None

    def due(self, now: float) -> bool:
        return False


class SuperWatcher(threading.Thread):
    """Read Super/Space transitions from every readable input device."""

    def __init__(self, events: "queue.Queue[dict]") -> None:
        super().__init__(name="loki-super-key", daemon=True)
        self.events = events
        mode = os.environ.get("LOKI_PTT_KEY", "meta+alt").strip().lower()
        if mode in {"super+space", "meta+space"}:
            self.hold = SuperHold()
        elif mode in {"rightctrl", "right+ctrl"}:
            self.hold = RightCtrlHold()
        else:
            self.hold = MetaAltHold()
        self._stop = threading.Event()
        self.error = ""

    def stop(self) -> None:
        self._stop.set()

    def _devices(self) -> list[str]:
        return sorted(glob.glob("/dev/input/event*"))

    def run(self) -> None:
        handles: dict[int, str] = {}
        while not self._stop.is_set():
            for path in self._devices():
                if not os.access(path, os.R_OK):
                    continue
                try:
                    descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
                except OSError as exc:
                    if exc.errno not in (errno.EACCES, errno.EPERM):
                        self.error = f"{type(exc).__name__}: {exc}"
                    continue
                handles[descriptor] = path
            if not handles:
                self.error = self.error or "no readable input device"
                self.events.put({"type": "ptt_unavailable", "text": self.error})
                return
            self.events.put({"type": "ptt_ready"})
            while not self._stop.is_set():
                try:
                    ready, _, _ = select.select(list(handles), [], [], 0.1)
                except (OSError, ValueError):
                    break
                for descriptor in ready:
                    try:
                        data = os.read(descriptor, EVENT.size * 64)
                    except OSError:
                        continue
                    for offset in range(0, len(data) - EVENT.size + 1, EVENT.size):
                        _, _, kind, code, value = EVENT.unpack_from(data, offset)
                        if kind != EV_KEY:
                            continue
                        decision = self.hold.feed(code, value, time.monotonic())
                        if decision == "stop":
                            self.events.put({"type": "ptt_stop"})
                        elif decision == "start":
                            self.events.put({"type": "ptt_start"})
            for descriptor in handles:
                try:
                    os.close(descriptor)
                except OSError:
                    pass
            handles.clear()
