"""What the app needs to run, with load / reload / stop controls.

Plan B spreads across three local services. When one is down the window can
look broken with no way back. This panel shows each one's real health and can
start, restart or stop it, so a failure is visible and recoverable in the app.
"""
from __future__ import annotations

import subprocess
import threading
import urllib.request
from dataclasses import dataclass

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
)


@dataclass(frozen=True)
class Engine:
    key: str
    label: str
    unit: str
    health: str
    detail: str


ENGINES: tuple[Engine, ...] = (
    Engine("voice", "Voice engine", "loki-plan-b-tts.service",
           "http://127.0.0.1:8082/health", "LFM3-Audio speech, British/Danish voices"),
    Engine("recognition", "Recognition", "loki-plan-b-asr.service",
           "http://127.0.0.1:8083/health", "Nemotron streaming ASR + Silero VAD"),
    Engine("backend", "Backend", "loki-plan-b-web.service",
           "http://127.0.0.1:8792/api/health", "Turns, routing, session binding"),
)


def probe(url: str, timeout: float = 1.5) -> tuple[bool, str]:
    """Return "is it answering" plus a short reason when it is not."""
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            return response.status == 200, f"HTTP {response.status}"
    except Exception as exc:  # connection refused, timeout, 5xx
        return False, f"{type(exc).__name__}: {exc}"[:120]


def unit_active(unit: str) -> bool:
    try:
        result = subprocess.run(["systemctl", "--user", "is-active", unit],
                                capture_output=True, text=True, timeout=3)
        return result.stdout.strip() == "active"
    except Exception:
        return False


def control(unit: str, action: str) -> str:
    """Run a systemd action; return an empty string when it worked."""
    try:
        result = subprocess.run(["systemctl", "--user", action, unit],
                                capture_output=True, text=True, timeout=120)
    except Exception as exc:
        return f"{type(exc).__name__}: {exc}"
    if result.returncode != 0:
        return (result.stderr or result.stdout or f"exit {result.returncode}").strip()[:200]
    return ""


class EnginePanel(QDialog):
    """A row per engine: state, error text, and load / reload / stop."""

    def __init__(self, parent=None, *, dark: bool = True) -> None:
        super().__init__(parent)
        self.setWindowTitle("Engines")
        self.setModal(False)
        self.resize(560, 260)
        self._rows: dict[str, tuple[QLabel, QLabel, QPushButton, QPushButton, QPushButton]] = {}
        layout = QVBoxLayout(self)
        intro = QLabel("What this app needs to work. Start, reload or stop each one.")
        intro.setWordWrap(True)
        layout.addWidget(intro)
        for engine in ENGINES:
            layout.addLayout(self._build_row(engine))
        footer = QHBoxLayout()
        reload_all = QPushButton("Reload all")
        reload_all.clicked.connect(lambda: self._act_all("restart"))
        footer.addWidget(reload_all)
        footer.addStretch(1)
        close = QPushButton("Close")
        close.clicked.connect(self.close)
        footer.addWidget(close)
        layout.addLayout(footer)
        self._timer = QTimer(self)
        self._timer.timeout.connect(self.refresh)
        self._timer.start(2000)
        self.refresh()

    def _build_row(self, engine: Engine):
        row = QHBoxLayout()
        name = QLabel(engine.label)
        name.setMinimumWidth(120)
        state = QLabel("…")
        state.setWordWrap(True)
        state.setToolTip(engine.detail)
        start = QPushButton("Load")
        reload = QPushButton("Reload")
        stop = QPushButton("Stop")
        for button, action in ((start, "start"), (reload, "restart"), (stop, "stop")):
            button.setMaximumWidth(78)
            button.clicked.connect(
                lambda _checked=False, e=engine, a=action: self._act(e, a))
        row.addWidget(name)
        row.addWidget(state, 1)
        row.addWidget(start)
        row.addWidget(reload)
        row.addWidget(stop)
        self._rows[engine.key] = (name, state, start, reload, stop)
        return row

    def _act(self, engine: Engine, action: str) -> None:
        _, state, start, reload, stop = self._rows[engine.key]
        state.setText(f"{action}…")
        for button in (start, reload, stop):
            button.setEnabled(False)

        def work() -> None:
            error = control(engine.unit, action)
            # Give the service a moment to bind its port before judging it.
            QTimer.singleShot(0, self.refresh)
            if error:
                QTimer.singleShot(0, lambda: state.setText(f"failed: {error}"))

        threading.Thread(target=work, daemon=True).start()

    def _act_all(self, action: str) -> None:
        for engine in ENGINES:
            self._act(engine, action)

    def refresh(self) -> None:
        for engine in ENGINES:
            _, state, start, reload, stop = self._rows[engine.key]
            ok, why = probe(engine.health)
            active = unit_active(engine.unit)
            if ok:
                state.setText("● running")
                state.setStyleSheet("color: #34d399;")
            elif active:
                state.setText(f"○ starting / not answering ({why})")
                state.setStyleSheet("color: #fbbf24;")
            else:
                state.setText(f"○ stopped ({why})")
                state.setStyleSheet("color: #f87171;")
            start.setEnabled(not active)
            reload.setEnabled(active)
            stop.setEnabled(active)
