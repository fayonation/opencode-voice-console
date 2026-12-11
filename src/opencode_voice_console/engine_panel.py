"""What the app needs to run, with load / reload / stop controls.

Plan B spreads across three local services. When one is down the window can
look broken with no way back. This panel shows each one's real health and can
start, restart or stop it, so a failure is visible and recoverable in the app.
"""
from __future__ import annotations

import os
import subprocess
import threading
import urllib.error
import urllib.request
from dataclasses import dataclass, replace

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QTextEdit,
    QVBoxLayout,
)


@dataclass(frozen=True)
class Engine:
    key: str
    label: str
    model: str
    unit: str      # empty for something the app can only check, not control
    health: str
    detail: str


ENGINES: tuple[Engine, ...] = (
    Engine("voice", "Voice", "LFM3-Audio", "loki-plan-b-tts.service",
           "http://127.0.0.1:8082/health", "Speaks: LFM3-Audio on llama.cpp, port 8082"),
    Engine("recognition", "Hearing", "Nemotron", "loki-plan-b-asr.service",
           "http://127.0.0.1:8083/health", "Turns your speech into text, port 8083"),
    Engine("backend", "Backend", "port 8792", "loki-plan-b-web.service",
           "http://127.0.0.1:8792/api/health",
           "Loki's own service: conversation turns, routing to the worker, session binding"),
    Engine("thinker", "Thinking", "LFM3 1.7B", "loki-plan-b-chat.service",
           "http://127.0.0.1:8084/health",
           "Voice brain: LFM3-1.7B on CPU, its own model so the worker cannot starve it"),
)

if kokoro_url := os.environ.get("LOKI_KOKORO_URL", "").rstrip("/"):
    voice, recognition, backend, thinker = ENGINES
    backend_url = os.environ.get("LOKI_BACKEND_URL", "http://127.0.0.1:8793").rstrip("/")
    if os.environ.get("LOKI_SHARED_QWEN") == "1":
        thinker = replace(thinker, model="Qwen4", health=f"{backend_url}/api/thinker",
                          detail="Voice and coding share the resident Qwen4 through local admission")
    if os.environ.get("LOKI_STREAMING_ASR") != "1" and not os.environ.get("LOKI_STREAMING_ASR_URL"):
        recognition = replace(recognition, model="Parakeet", health=f"{kokoro_url}/api/health",
                              detail="Parakeet TDT with Silero and Smart Turn on the local CPU audio service")
    ENGINES = (
        replace(voice, model="Kokoro-82M", unit="", health=f"{kokoro_url}/api/health",
                detail="Kokoro-82M from the shared local CPU audio service"),
        replace(recognition, unit=""),
        replace(backend, model=f"port {backend_url.rsplit(':', 1)[-1]}",
                unit=os.environ.get("LOKI_BACKEND_UNIT", "loki-plan-c-web.service"),
                health=f"{backend_url}/api/health"),
        replace(thinker, unit=""),
    )


def probe(url: str, timeout: float = 1.5) -> tuple[bool, str]:
    """Return "is it answering" plus a short reason when it is not."""
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            return response.status == 200, f"HTTP {response.status}"
    except Exception as exc:  # connection refused, timeout, 5xx
        return False, f"{type(exc).__name__}: {exc}"[:120]


def served_model(url: str, timeout: float = 1.5) -> tuple[bool, str, str]:
    """(ok, model name, error) for the conversation model behind the backend."""
    import json as _json

    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            body = _json.loads(response.read() or b"{}")
        if isinstance(body.get("data"), list):  # OpenAI /v1/models shape
            first = (body["data"] or [{}])[0].get("id") or ""
            return True, str(first).split("/")[-1], ""
        model = str(body.get("model") or "")
        return bool(body.get("ok")), model.split("/")[-1], str(body.get("error") or "")
    except urllib.error.HTTPError as exc:
        try:
            body = _json.loads(exc.read() or b"{}")
        except Exception:
            body = {}
        return False, "", str(body.get("error") or f"HTTP {exc.code}")[:120]
    except Exception as exc:
        return False, "", f"{type(exc).__name__}: {exc}"[:120]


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


class ProfilesPanel(QDialog):
    """Switch the whole voice stack between experiment plans.

    Each plan is a set of units. Switching stops the other plans' units first,
    loads the resident model when the plan needs it, then starts the target and
    opens its window. Errors keep their full text so they can be copied.
    """

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        from .profiles import BY_ID, PROFILES, current_profile

        self.setWindowTitle("Plan profiles")
        self.setModal(False)
        self.resize(680, 380)
        self._current = current_profile()
        layout = QVBoxLayout(self)
        intro = QLabel(
            "Switch the voice stack between plans. Other plans are stopped first, "
            "the model is loaded if the plan needs it, then the plan's own window opens."
        )
        intro.setWordWrap(True)
        layout.addWidget(intro)
        self._state: dict[str, QLabel] = {}
        for profile in PROFILES:
            row = QHBoxLayout()
            name = QLabel(profile.label)
            name.setMinimumWidth(300)
            name.setToolTip(profile.note)
            state = QLabel("…")
            state.setMinimumWidth(90)
            self._state[profile.id] = state
            switch = QPushButton("Switch to this plan")
            switch.clicked.connect(lambda _checked=False, p=profile: self._go(p))
            load = QPushButton("Load")
            load.setToolTip("Start this plan's services without closing the current plan")
            load.clicked.connect(lambda _checked=False, p=profile: self._start_only(p))
            stop = QPushButton("Stop plan")
            stop.clicked.connect(lambda _checked=False, p=profile: self._stop_plan(p))
            row.addWidget(name)
            row.addWidget(state, 1)
            row.addWidget(switch)
            row.addWidget(load)
            row.addWidget(stop)
            layout.addLayout(row)
        self.log = QTextEdit()
        self.log.setReadOnly(True)
        self.log.setPlaceholderText("Steps appear here. Copy an error from this box.")
        self.log.setMinimumHeight(120)
        layout.addWidget(self.log, 1)
        footer = QHBoxLayout()
        copy = QPushButton("Copy log")
        copy.clicked.connect(self._copy)
        self.status = QLabel("")
        self.status.setStyleSheet("font-size: 11px;")
        close = QPushButton("Close")
        close.clicked.connect(self.close)
        footer.addWidget(copy)
        footer.addWidget(self.status, 1)
        footer.addWidget(close)
        layout.addLayout(footer)
        self._timer = QTimer(self)
        self._timer.timeout.connect(self.refresh)
        self._timer.start(3000)
        self.refresh()

    # -- state -----------------------------------------------------
    def refresh(self) -> None:
        from .profiles import PROFILES, already_there, unit_active

        for profile in PROFILES:
            running = [unit for unit in profile.units if unit_active(unit)]
            here = already_there(profile)
            label = "● this plan" if profile.id == self._current else (
                "● running" if running else "○ stopped")
            self._state[profile.id].setText(label)
            colour = "#34d399" if here or running else "#f87171"
            if profile.id != self._current and running:
                colour = "#fbbf24"
            self._state[profile.id].setStyleSheet(f"color: {colour};")

    def _write(self, text: str) -> None:
        self.log.append(text)
        self.log.verticalScrollBar().setValue(self.log.verticalScrollBar().maximum())

    def _copy(self) -> None:
        from PySide6.QtWidgets import QApplication

        QApplication.clipboard().setText(self.log.toPlainText())
        self.status.setText("Log copied.")

    # -- actions ---------------------------------------------------
    def _go(self, profile) -> None:
        from .profiles import switch, summary

        self.log.clear()
        self.status.setText(f"Switching to {profile.label}…")
        self._write(f"Switch → {profile.label}")

        def work() -> None:
            results = switch(profile, on_step=lambda step: self._queued(step.label))
            self._queued(summary(results))
            context = "\n".join(f"{r.step.action} {r.step.unit}: {r.detail or 'ok'}" for r in results)
            self._queued(f"---\n{context}")

        self._run(work)

    def _start_only(self, profile) -> None:
        """Start a plan without opening its window, still stopping the others."""
        from .profiles import switch, summary

        self.status.setText(f"Loading {profile.label}…")
        self._write(f"Load → {profile.label} (other plans stop first)")

        def work() -> None:
            results = switch(profile, open_window=False,
                             on_step=lambda step: self._queued(step.label))
            self._queued(summary(results))
            context = "\n".join(f"{r.step.action} {r.step.unit}: {r.detail or 'ok'}" for r in results)
            self._queued(f"---\n{context}")

        self._run(work)

    def _stop_plan(self, profile) -> None:
        from .profiles import run_systemctl, unit_active

        self.status.setText(f"Stopping {profile.label}…")
        self._write(f"Stop → {profile.label}")

        def work() -> None:
            for unit in (*profile.units, profile.desktop):
                if unit_active(unit):
                    self._queued(f"{unit}: {run_systemctl('stop', unit) or 'stopped'}")
            self._queued("Stopped.")

        self._run(work)

    def _queued(self, text: str) -> None:
        QTimer.singleShot(0, lambda: self._write(text))

    def _run(self, work) -> None:
        def wrapped() -> None:
            try:
                work()
            except Exception as exc:  # never leave the panel silent
                self._queued(f"{type(exc).__name__}: {exc}")
            QTimer.singleShot(0, self.status.setText if False else self.refresh)

        threading.Thread(target=wrapped, daemon=True).start()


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
        from .housekeeping import clean as clean_data, human, sizes

        self._clean_data, self._human, self._sizes = clean_data, human, sizes
        self.storage = QLabel("")
        self.storage.setStyleSheet("font-size: 11px;")
        clean_now = QPushButton("Clean now")
        clean_now.setToolTip("Delete audio older than 2 days and trim logs")
        clean_now.clicked.connect(self._clean)
        reload_all = QPushButton("Reload all")
        reload_all.clicked.connect(lambda: self._act_all("restart"))
        footer.addWidget(reload_all)
        footer.addWidget(self.storage)
        footer.addWidget(clean_now)
        footer.addStretch(1)
        close = QPushButton("Close")
        close.clicked.connect(self.close)
        footer.addWidget(close)
        layout.addLayout(footer)
        self._timer = QTimer(self)
        self._timer.timeout.connect(self.refresh)
        self._timer.start(2000)
        self.refresh()

    def _clean(self) -> None:
        self.storage.setText("cleaning…")
        result = {}

        def work() -> None:
            result.update(self._clean_data())

        threading.Thread(target=work, daemon=True).start()
        QTimer.singleShot(600, self.refresh)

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
        if not engine.unit:
            start.setText("Check")
            reload.hide()
            stop.hide()
        for button, action in ((start, "check" if not engine.unit else "start"),
                               (reload, "restart"), (stop, "stop")):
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
        if action == "check":
            state.setText("checking…")
            QTimer.singleShot(0, self.refresh)
            return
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
            self._act(engine, action if engine.unit else "check")

    def refresh(self) -> None:
        try:
            total = sum(self._sizes().values())
            self.storage.setText(f"Debug data {self._human(total)}")
        except Exception:
            pass
        for engine in ENGINES:
            name, state, start, reload, stop = self._rows[engine.key]
            ok, why = probe(engine.health)
            active = bool(engine.unit) and unit_active(engine.unit)
            if engine.key == "thinker":
                ok, model, error = served_model(
                    engine.health.replace('/health', '/v1/models'))
                name.setText(f"Thinking · {model or 'none loaded'}")
            if ok:
                state.setText("● running")
                state.setStyleSheet("color: #34d399;")
            elif active:
                state.setText(f"○ starting / not answering ({why})")
                state.setStyleSheet("color: #fbbf24;")
            else:
                state.setText(f"○ stopped ({why})")
                state.setStyleSheet("color: #f87171;")
            if not engine.unit:
                start.setEnabled(True)
                reload.setEnabled(False)
                stop.setEnabled(False)
            else:
                start.setEnabled(not active)
                reload.setEnabled(active)
                stop.setEnabled(active)


class EngineChip(QFrame):
    """One engine at the top of the window: state, model, reload and stop."""

    def __init__(self, engine: Engine, parent=None) -> None:
        super().__init__(parent)
        self.engine = engine
        self.setObjectName("engChip")
        self.setFrameShape(QFrame.Shape.NoFrame)
        row = QHBoxLayout(self)
        row.setContentsMargins(8, 1, 6, 1)
        row.setSpacing(4)
        self.dot = QLabel("○")
        self.dot.setObjectName("engDot")
        self.text = QLabel(f"{engine.label} · {engine.model}")
        self.text.setObjectName("engName")
        self.text.setToolTip(engine.detail)
        # Words, not icon glyphs: the desktop font here has no reliable glyphs
        # for ↻ / ⏻, and a missing glyph reads as a broken control.
        self.reload = QPushButton("Reload")
        self.reload.setObjectName("engBtn")
        self.reload.setToolTip(f"Reload {engine.label.lower()} ({engine.unit})")
        self.stop = QPushButton("Stop")
        self.stop.setObjectName("engBtn")
        self.stop.setToolTip(f"Stop {engine.label.lower()} ({engine.unit})")
        for label in (self.dot, self.text):
            row.addWidget(label)
        row.addWidget(self.reload)
        row.addWidget(self.stop)
        if not engine.unit:
            self.reload.hide()
            self.stop.hide()


class EngineStrip(QFrame):
    """Top-right summary of everything the app needs to run."""

    def __init__(self, parent=None, *, on_open=None) -> None:
        super().__init__(parent)
        self._on_open = on_open
        # Same rounded cluster as the control bar, so the header reads as one
        # design instead of a separate toolbar.
        self.setObjectName("seg")
        row = QHBoxLayout(self)
        row.setContentsMargins(3, 2, 3, 2)
        row.setSpacing(0)
        self.chips: dict[str, EngineChip] = {}
        for index, engine in enumerate(ENGINES):
            if index:
                divider = QFrame()
                divider.setObjectName("engDivider")
                divider.setFrameShape(QFrame.Shape.VLine)
                divider.setFixedWidth(1)
                row.addWidget(divider)
            chip = EngineChip(engine, self)
            chip.reload.clicked.connect(
                lambda _checked=False, e=engine: self._act(e, "restart"))
            chip.stop.clicked.connect(
                lambda _checked=False, e=engine: self._act(e, "stop"))
            self.chips[engine.key] = chip
            row.addWidget(chip)
        divider = QFrame()
        divider.setObjectName("engDivider")
        divider.setFrameShape(QFrame.Shape.VLine)
        divider.setFixedWidth(1)
        row.addWidget(divider)
        more = QPushButton("All")
        more.setObjectName("engBtn")
        more.setToolTip("All engines, with load and reload")
        more.clicked.connect(lambda: self._on_open and self._on_open())
        row.addWidget(more)
        plan = QPushButton("Plan · " + (self._plan_id().upper() or "?"))
        plan.setObjectName("engBtn")
        plan.setToolTip("Switch the whole voice stack between experiment plans")
        plan.clicked.connect(self._open_profiles)
        row.addWidget(plan)
        self._timer = QTimer(self)
        self._timer.timeout.connect(self.refresh)
        self._timer.start(2500)
        self.refresh()

    def _open_profiles(self) -> None:
        self._profiles = ProfilesPanel(self)
        self._profiles.show()

    def _plan_id(self) -> str:
        from .profiles import current_profile

        return current_profile()

    def _act(self, engine: Engine, action: str) -> None:
        chip = self.chips[engine.key]
        chip.dot.setText("…")
        chip.dot.setToolTip(f"{action} {engine.unit}…")
        threading.Thread(target=lambda: control(engine.unit, action),
                         daemon=True).start()
        QTimer.singleShot(1200, self.refresh)

    def refresh(self) -> None:
        for engine in ENGINES:
            chip = self.chips[engine.key]
            ok, why = probe(engine.health, timeout=0.8)
            active = bool(engine.unit) and unit_active(engine.unit)
            if engine.key == "thinker":
                ok, model, error = served_model(
                    engine.health.replace('/health', '/v1/models'), timeout=0.8)
                chip.text.setText(f"Thinking · {model[:22]}" if ok and model else "Thinking · none loaded")
                chip.text.setToolTip(engine.detail if ok else f"No conversation model: {error}")
            if ok:
                chip.dot.setText("●")
                chip.dot.setStyleSheet("color: #34d399;")
                chip.dot.setToolTip(f"{engine.label} running")
            elif active:
                chip.dot.setText("◐")
                chip.dot.setStyleSheet("color: #fbbf24;")
                chip.dot.setToolTip(f"{engine.label} starting or not answering: {why}")
            else:
                chip.dot.setText("○")
                chip.dot.setStyleSheet("color: #f87171;")
                chip.dot.setToolTip(f"{engine.label} is stopped: {why}")
            if not engine.unit:
                chip.reload.setEnabled(False)
                chip.stop.setEnabled(False)
            else:
                chip.reload.setEnabled(active)
                chip.stop.setEnabled(active)
