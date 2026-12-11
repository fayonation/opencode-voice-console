"""Push to talk on Super+Space, even while Loki is in the background.

Wayland does not let an unfocused window see key events, so the keys are read
from the kernel input devices. A udev rule tags them `uaccess`, which gives the
logged-in seat user read access without adding anyone to the `input` group.

The chord is deliberate: Super alone is the desktop launcher, Super+Space is not
used by this desktop's defaults, and either key ending the turn makes it feel
like a walkie-talkie. A lone Super tap is ignored.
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


class SuperWatcher(threading.Thread):
    """Read Super/Space transitions from every readable input device."""

    def __init__(self, events: "queue.Queue[dict]") -> None:
        super().__init__(name="loki-super-key", daemon=True)
        self.events = events
        self.hold = SuperHold()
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
