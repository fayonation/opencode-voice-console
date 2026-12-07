from __future__ import annotations

import html
import math
import queue
import shutil
import socket
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from PySide6.QtCore import QRectF, QSettings, Qt, QTimer
from PySide6.QtGui import QColor, QFont, QGuiApplication, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QStackedWidget,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from .config import Config
from .opencode import Message, OpenCodeClient, OpenCodeError, Session
from .prompts import build_instructions, sanitize_for_speech
from .state import SessionState
from .tools import ToolExecutor
from .voice import VoiceClient


@dataclass
class PendingSend:
    session_id: str
    title: str
    sent_ms: int
    prompt_id: str
    created_at: float


class LokiOrb(QWidget):
    """A dotted sphere that breathes with the microphone or the voice."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._level = 0.0
        self._phase = 0.0
        self._active = False
        self._muted = False
        self._dark = True
        self.setMinimumSize(190, 190)
        self.setMaximumSize(260, 260)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self._timer = QTimer(self)
        self._timer.setInterval(60)
        self._timer.timeout.connect(self._tick)
        self._timer.start()

    def set_level(self, value: float) -> None:
        self._level = min(1.0, max(self._level, float(value)))

    def set_muted(self, muted: bool) -> None:
        self._muted = bool(muted)
        self.update()

    def set_active(self, active: bool) -> None:
        self._active = bool(active)
        self.update()

    def set_dark(self, dark: bool) -> None:
        self._dark = bool(dark)
        self.update()

    def _tick(self) -> None:
        self._level = max(0.0, self._level * 0.92 - 0.002)
        self._phase += 0.05
        self.update()

    def paintEvent(self, _event: Any) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        width = max(1, self.width())
        height = max(1, self.height())
        cx = width / 2
        cy = height / 2
        radius = min(width, height) * 0.46
        if self._active:
            color = QColor("#f5f5f5") if self._dark else QColor("#111111")
        else:
            color = QColor("#6b7280") if self._dark else QColor("#9ca3af")
        for row in range(-4, 5):
            y = row / 4.6
            half = math.sqrt(max(0.0, 1.0 - y * y))
            count = max(1, int(round(9 * half)))
            for column in range(count):
                x = 0.0 if count == 1 else -half + (2 * half * column / (count - 1))
                base = radius * 0.072 * (0.65 + 0.35 * (1.0 - abs(y)))
                pulse = 1.0 + self._level * 0.35 + 0.04 * math.sin(
                    self._phase + row * 0.7 + column * 0.9
                )
                rx = max(1.2, base * pulse)
                ry = max(1.2, rx * (0.72 + 0.28 * (1.0 - abs(x))))
                px = cx + x * radius
                py = cy + y * radius
                if self._muted:
                    painter.setBrush(Qt.BrushStyle.NoBrush)
                    painter.setPen(QPen(color, 1.6))
                else:
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.setBrush(color)
                painter.drawEllipse(QRectF(px - rx, py - ry, rx * 2, ry * 2))
        painter.end()


class LokiCard(QWidget):
    """The compact card: border, corner ornaments and a draggable surface."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("compactCard")
        self._dark = True
        self._drag_offset = None

    def set_dark(self, dark: bool) -> None:
        self._dark = bool(dark)
        self.update()

    def paintEvent(self, _event: Any) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        background = QColor("#050505") if self._dark else QColor("#ffffff")
        foreground = QColor("#f5f5f5") if self._dark else QColor("#111111")
        rect = QRectF(self.rect()).adjusted(1, 1, -2, -2)
        painter.setBrush(background)
        painter.setPen(QPen(foreground, 2))
        painter.drawRoundedRect(rect, 26, 26)
        inner = rect.adjusted(10, 10, -10, -10)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(foreground, 1))
        painter.drawRoundedRect(inner, 18, 18)

        self._draw_star(painter, rect.right() - 28, rect.top() + 28, 10, foreground)
        self._draw_star(painter, rect.left() + 28, rect.bottom() - 28, 10, foreground)
        self._draw_jester(painter, rect.left() + 38, rect.top() + 40, 0.8, foreground)
        self._draw_jester(
            painter, rect.right() - 38, rect.bottom() - 40, -0.8, foreground
        )
        painter.end()

    @staticmethod
    def _draw_star(painter: QPainter, cx: float, cy: float, r: float, color: QColor) -> None:
        path = QPainterPath()
        path.moveTo(cx, cy - r)
        path.quadTo(cx + r * 0.15, cy - r * 0.15, cx + r, cy)
        path.quadTo(cx + r * 0.15, cy + r * 0.15, cx, cy + r)
        path.quadTo(cx - r * 0.15, cy + r * 0.15, cx - r, cy)
        path.quadTo(cx - r * 0.15, cy - r * 0.15, cx, cy - r)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(color)
        painter.drawPath(path)

    @staticmethod
    def _draw_jester(
        painter: QPainter, cx: float, cy: float, scale: float, color: QColor
    ) -> None:
        path = QPainterPath()
        path.moveTo(cx - 12 * scale, cy + 8 * scale)
        path.cubicTo(
            cx - 22 * scale,
            cy + 2 * scale,
            cx - 18 * scale,
            cy - 10 * scale,
            cx - 7 * scale,
            cy - 6 * scale,
        )
        path.cubicTo(
            cx - 8 * scale,
            cy - 16 * scale,
            cx + 2 * scale,
            cy - 18 * scale,
            cx + 5 * scale,
            cy - 6 * scale,
        )
        path.cubicTo(
            cx + 12 * scale,
            cy - 12 * scale,
            cx + 22 * scale,
            cy - 2 * scale,
            cx + 12 * scale,
            cy + 8 * scale,
        )
        path.closeSubpath()
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(color)
        painter.drawPath(path)
        for dx, dy in ((-12, -8), (0, -16), (12, -8)):
            painter.drawEllipse(
                QRectF(
                    cx + dx * scale - 2 * scale,
                    cy + dy * scale - 2 * scale,
                    4 * scale,
                    4 * scale,
                )
            )

    def mousePressEvent(self, event: Any) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_offset = (
                event.globalPosition().toPoint() - self.window().frameGeometry().topLeft()
            )
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: Any) -> None:  # noqa: N802
        if self._drag_offset is not None and event.buttons() & Qt.MouseButton.LeftButton:
            self.window().move(event.globalPosition().toPoint() - self._drag_offset)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: Any) -> None:  # noqa: N802
        self._drag_offset = None
        super().mouseReleaseEvent(event)


class MainWindow(QMainWindow):
    def __init__(self, config: Config) -> None:
        super().__init__()
        self.config = config
        self.client = OpenCodeClient(config.opencode_url, config.opencode_password)
        self.state = SessionState()
        self.sessions: list[Session] = []
        self.active_id: str | None = None
        self.voice: VoiceClient | None = None
        self.voice_events: "queue.Queue[dict[str, Any]]" = queue.Queue()
        self.ui_events: "queue.Queue[dict[str, Any]]" = queue.Queue()
        self.pending: dict[str, PendingSend] = {}
        self.voice_history: list[dict[str, str]] = []
        self._list_signature: tuple[Any, ...] = ()
        self._session_signature: tuple[Any, ...] | None = None
        self._assistant_live = False
        self._last_assistant: dict[str, Message] = {}
        self._voice_retries = 0
        self._voice_retry_pending = False
        self._model_loading = False
        self.settings = QSettings("opencode-voice-console", "voice-console")
        self.dark = self._initial_dark()
        self.muted = False
        self._compact = False
        self._normal_size = None
        self._normal_pos = None

        self.setWindowTitle("OpenCode Voice Console")
        self.resize(1180, 760)
        self.setMinimumSize(900, 560)
        self._build_ui()
        self.apply_theme(self.dark, save=False)
        self._install_timers()
        self._set_voice_state(False)
        self._update_mute_buttons()
        self.refresh_sessions()

    # -- layout -----------------------------------------------------

    def _build_ui(self) -> None:
        root = QSplitter(Qt.Orientation.Horizontal)
        root.setChildrenCollapsible(False)

        left = QWidget()
        left_layout = QVBoxLayout(left)
        left_layout.setContentsMargins(10, 10, 10, 10)
        left_layout.setSpacing(8)
        title = QLabel("OpenCode sessions")
        title.setStyleSheet("font-size: 16px; font-weight: 600;")
        left_layout.addWidget(title)

        self.search = QLineEdit()
        self.search.setPlaceholderText("Filter sessions…")
        self.search.textChanged.connect(self._rebuild_list)
        left_layout.addWidget(self.search)

        self.list = QListWidget()
        self.list.setAlternatingRowColors(False)
        self.list.setWordWrap(False)
        self.list.itemSelectionChanged.connect(self._on_selection)
        left_layout.addWidget(self.list, 1)

        refresh = QPushButton("Refresh")
        refresh.clicked.connect(self.refresh_sessions)
        left_layout.addWidget(refresh)

        right = QWidget()
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(12, 10, 12, 10)
        right_layout.setSpacing(8)

        self.header = QLabel("No session selected")
        self.header.setWordWrap(True)
        self.header.setStyleSheet("font-size: 17px; font-weight: 600;")
        right_layout.addWidget(self.header)

        self.meta = QLabel("")
        self.meta.setWordWrap(True)
        self.meta.setStyleSheet("color: #9ca3af;")
        right_layout.addWidget(self.meta)

        panes = QSplitter(Qt.Orientation.Vertical)
        panes.setChildrenCollapsible(False)

        session_box = QGroupBox("Session activity")
        session_layout = QVBoxLayout(session_box)
        self.session_view = QTextBrowser()
        self.session_view.setOpenExternalLinks(False)
        session_layout.addWidget(self.session_view)
        panes.addWidget(session_box)

        voice_box = QGroupBox("Voice")
        voice_layout = QVBoxLayout(voice_box)
        self.voice_view = QTextBrowser()
        self.voice_view.setOpenExternalLinks(False)
        voice_layout.addWidget(self.voice_view)
        panes.addWidget(voice_box)
        panes.setSizes([380, 260])
        right_layout.addWidget(panes, 1)

        controls = QHBoxLayout()
        self.start_voice_btn = QPushButton("Start voice")
        self.start_voice_btn.clicked.connect(self.start_voice)
        self.stop_voice_btn = QPushButton("Stop")
        self.stop_voice_btn.clicked.connect(self.stop_voice)
        self.mute_btn = QPushButton("Mute")
        self.mute_btn.clicked.connect(self.toggle_mute)
        self.compact_btn = QPushButton("Compact")
        self.compact_btn.clicked.connect(lambda: self.set_compact(True))
        self.theme_btn = QPushButton("Light")
        self.theme_btn.clicked.connect(self.toggle_theme)
        self.voice_status = QLabel("Voice idle")
        self.voice_status.setStyleSheet("color: #9ca3af;")
        controls.addWidget(self.start_voice_btn)
        controls.addWidget(self.stop_voice_btn)
        controls.addWidget(self.mute_btn)
        controls.addWidget(self.compact_btn)
        controls.addWidget(self.theme_btn)
        controls.addWidget(self.voice_status, 1)
        right_layout.addLayout(controls)

        root.addWidget(left)
        root.addWidget(right)
        root.setSizes([340, 840])
        self.full_widget = root
        self.compact_card = self._build_compact()
        self.stack = QStackedWidget(self)
        self.stack.setObjectName("stack")
        self.stack.addWidget(self.full_widget)
        self.stack.addWidget(self.compact_card)
        self.setCentralWidget(self.stack)
        self.stack.setCurrentWidget(self.full_widget)

        self._render_voice()
        self._render_session(None, [])

    def _build_compact(self) -> QWidget:
        card = LokiCard()
        self.compact_card = card
        layout = QVBoxLayout(card)
        layout.setContentsMargins(26, 18, 26, 22)
        layout.setSpacing(8)

        top = QHBoxLayout()
        top.addStretch(1)
        self.compact_theme = QPushButton("☀")
        self.compact_theme.setObjectName("compactTheme")
        self.compact_theme.setFixedSize(30, 30)
        self.compact_theme.setToolTip("Switch theme")
        self.compact_theme.clicked.connect(self.toggle_theme)
        self.compact_power = QPushButton("⏻")
        self.compact_power.setObjectName("compactPower")
        self.compact_power.setFixedSize(30, 30)
        self.compact_power.setToolTip("Start or stop voice")
        self.compact_power.clicked.connect(self.toggle_voice_power)
        top.addWidget(self.compact_theme)
        top.addWidget(self.compact_power)
        layout.addLayout(top)

        self.orb = LokiOrb()
        self.orb.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        layout.addWidget(self.orb, 1, Qt.AlignmentFlag.AlignCenter)

        self.compact_title = QLabel("✦  Loki  ✦")
        self.compact_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.compact_title.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        layout.addWidget(self.compact_title)

        self.compact_status = QLabel("○ Voice off")
        self.compact_status.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.compact_status.setFixedHeight(34)
        self.compact_status.setMinimumWidth(170)
        self.compact_status.setMaximumWidth(250)
        self.compact_status.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        layout.addWidget(self.compact_status, 0, Qt.AlignmentFlag.AlignHCenter)

        bottom = QHBoxLayout()
        self.compact_combo = QComboBox()
        self.compact_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.compact_combo.setMinimumWidth(120)
        self.compact_combo.setMaximumWidth(190)
        self.compact_combo.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed
        )
        self.compact_combo.currentIndexChanged.connect(self._on_compact_combo)
        self.compact_mic = QPushButton("Start")
        self.compact_mic.setObjectName("compactMic")
        self.compact_mic.setFixedSize(58, 58)
        self.compact_mic.setToolTip("Start voice, or mute/unmute")
        self.compact_mic.clicked.connect(self._compact_mic_click)
        self.compact_expand = QPushButton("↗")
        self.compact_expand.setObjectName("compactExpand")
        self.compact_expand.setFixedSize(58, 58)
        self.compact_expand.setToolTip("Expand")
        self.compact_expand.clicked.connect(lambda: self.set_compact(False))
        bottom.addWidget(self.compact_combo, 1)
        bottom.addWidget(self.compact_mic)
        bottom.addWidget(self.compact_expand)
        layout.addLayout(bottom)
        return card

    def _install_timers(self) -> None:
        self.voice_timer = QTimer(self)
        self.voice_timer.setInterval(50)
        self.voice_timer.timeout.connect(self._drain_voice)
        self.voice_timer.start()

        self.ui_timer = QTimer(self)
        self.ui_timer.setInterval(50)
        self.ui_timer.timeout.connect(self._drain_ui)
        self.ui_timer.start()

        self.session_timer = QTimer(self)
        self.session_timer.setInterval(5000)
        self.session_timer.timeout.connect(self.refresh_sessions)
        self.session_timer.start()

        self.activity_timer = QTimer(self)
        self.activity_timer.setInterval(2500)
        self.activity_timer.timeout.connect(self._tick_activity)
        self.activity_timer.start()

    # -- compact window / theme / mute -----------------------------

    def _initial_dark(self) -> bool:
        saved = str(self.settings.value("theme", "") or "")
        if saved in ("dark", "light"):
            return saved == "dark"
        try:
            text = (Path.home() / ".config" / "kdeglobals").read_text()
            in_window = False
            for line in text.splitlines():
                line = line.strip()
                if line == "[Colors:Window]":
                    in_window = True
                    continue
                if line.startswith("["):
                    in_window = False
                    continue
                if in_window and line.startswith("BackgroundNormal="):
                    value = line.split("=", 1)[1]
                    parts = [int(part) for part in value.split(",")[:3]]
                    if len(parts) == 3:
                        return sum(parts) / 3 < 128
        except (OSError, ValueError):
            pass
        try:
            return QGuiApplication.styleHints().colorScheme() == Qt.ColorScheme.Dark
        except Exception:
            return QApplication.palette().window().color().lightness() < 128

    def toggle_theme(self) -> None:
        self.apply_theme(not self.dark, save=True)

    def apply_theme(self, dark: bool, *, save: bool = False) -> None:
        self.dark = bool(dark)
        app = QApplication.instance()
        if app is not None:
            app.setStyleSheet(DARK_QSS if self.dark else LIGHT_QSS)
        self.theme_btn.setText("Light" if self.dark else "Dark")
        self.compact_theme.setText("☀" if self.dark else "☾")
        self.compact_card.set_dark(self.dark)
        self.orb.set_dark(self.dark)
        self._style_compact()
        if self.sessions:
            self._rebuild_list()
        if save:
            self.settings.setValue("theme", "dark" if self.dark else "light")

    def _style_compact(self) -> None:
        foreground = "#f5f5f5" if self.dark else "#111111"
        background = "#050505" if self.dark else "#ffffff"
        self.compact_title.setStyleSheet(
            f"color: {foreground}; background: transparent;"
        )
        self.compact_title.setFont(QFont("DejaVu Serif", 26, QFont.Weight.Bold))
        self.compact_status.setStyleSheet(
            f"color: {foreground}; background: {background}; "
            f"border: 1px solid {foreground}; border-radius: 17px; "
            "padding: 6px 16px;"
        )
        self.compact_mic.setEnabled(True)
        self.compact_mic.setStyleSheet(
            f"QPushButton {{ background: {foreground}; color: {background}; "
            f"border: none; border-radius: 18px; font-weight: 600; }}"
        )
        self.compact_expand.setStyleSheet(
            f"QPushButton {{ background: transparent; color: {foreground}; "
            f"border: 1px solid {foreground}; border-radius: 18px; font-size: 20px; }}"
        )
        for button in (self.compact_theme, self.compact_power):
            button.setStyleSheet(
                f"QPushButton {{ background: transparent; color: {foreground}; "
                f"border: none; font-size: 16px; }}"
            )
        self.compact_combo.setStyleSheet(
            f"QComboBox {{ background: transparent; color: {foreground}; "
            f"border: 1px solid {foreground}; border-radius: 18px; "
            f"padding: 8px 12px; }}"
        )
        self._status_pill_style(False)

    def _status_pill_style(self, error: bool) -> None:
        foreground = "#dc2626" if error else ("#f5f5f5" if self.dark else "#111111")
        background = "#050505" if self.dark else "#ffffff"
        self.compact_status.setStyleSheet(
            f"color: {foreground}; background: {background}; "
            f"border: 1px solid {foreground}; border-radius: 17px; "
            "padding: 6px 16px;"
        )

    def set_compact(self, compact: bool) -> None:
        if compact == self._compact:
            return
        self._compact = compact
        if compact:
            self._normal_size = self.size()
            self._normal_pos = self.pos()
            self.stack.setCurrentWidget(self.compact_card)
            self.statusBar().hide()
            self.setWindowTitle("Loki")
            self.setMinimumSize(360, 480)
            self.resize(390, 500)
            self.setWindowFlag(Qt.WindowType.FramelessWindowHint, True)
            self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
            self.stack.setStyleSheet("background: transparent;")
            self.setStyleSheet("QMainWindow { background: transparent; }")
            screen = self.screen() or QGuiApplication.primaryScreen()
            if screen is not None:
                available = screen.availableGeometry()
                self.move(available.right() - self.width() - 40, available.top() + 50)
            self.show()
        else:
            self.stack.setCurrentWidget(self.full_widget)
            self.statusBar().show()
            self.setWindowTitle("OpenCode Voice Console")
            self.setMinimumSize(900, 560)
            self.setWindowFlag(Qt.WindowType.FramelessWindowHint, False)
            self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, False)
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, False)
            self.stack.setStyleSheet("")
            self.setStyleSheet("")
            if self._normal_size is not None:
                self.resize(self._normal_size)
            if self._normal_pos is not None:
                self.move(self._normal_pos)
            self.show()

    def toggle_voice_power(self) -> None:
        if self.voice is not None and self.voice.running:
            self.stop_voice()
        else:
            self.start_voice()

    def _compact_mic_click(self) -> None:
        if self.voice is not None and self.voice.running:
            self.toggle_mute()
        else:
            self.start_voice()

    def toggle_mute(self) -> None:
        if self.voice is None or not self.voice.running:
            self._status("Start voice first.", error=True)
            return
        self.muted = not self.muted
        self.voice.set_muted(self.muted)
        self._update_mute_buttons()
        self._set_voice_status("Microphone muted" if self.muted else "Listening")
        self._status("Microphone muted" if self.muted else "Microphone live")

    def _update_mute_buttons(self) -> None:
        label = "Unmute" if self.muted else "Mute"
        self.mute_btn.setText(label)
        if self.voice is not None and self.voice.running:
            self.compact_mic.setText(label)
        else:
            self.compact_mic.setText("Start")
        self.orb.set_muted(self.muted)

    def _rebuild_compact_sessions(self) -> None:
        combo = self.compact_combo
        combo.blockSignals(True)
        combo.clear()
        for session in self.sessions:
            combo.addItem(session.title, session.id)
        index = combo.findData(self.active_id)
        if index < 0 and combo.count():
            index = 0
        combo.setCurrentIndex(index)
        combo.blockSignals(False)

    def _sync_compact_selection(self) -> None:
        combo = self.compact_combo
        index = combo.findData(self.active_id)
        if index >= 0 and combo.currentIndex() != index:
            combo.blockSignals(True)
            combo.setCurrentIndex(index)
            combo.blockSignals(False)

    def _on_compact_combo(self, index: int) -> None:
        if index < 0:
            return
        session_id = self.compact_combo.itemData(index)
        session = self._find_session(str(session_id)) if session_id else None
        if session is not None and session.id != self.active_id:
            self.select_session(session)

    # -- sessions ---------------------------------------------------

    def refresh_sessions(self) -> None:
        try:
            sessions = self.client.list_sessions(limit=100)
        except (OpenCodeError, Exception) as exc:
            self._status(f"OpenCode: {exc}", error=True)
            return
        self.sessions = sessions
        signature = tuple((s.id, s.title, s.busy, s.updated) for s in sessions)
        if signature != self._list_signature:
            self._list_signature = signature
            self._rebuild_list()

        active = self._find_session(self.active_id)
        if active is None and sessions:
            saved = str(self.settings.value("active_session_id", "") or "")
            saved_session = self._find_session(saved) if saved else None
            self.select_session(saved_session or sessions[0])
        elif active is not None:
            self._update_header(active)
            self._sync_compact_selection()

        self._rebuild_compact_sessions()
        self._status(f"OpenCode connected · {len(sessions)} sessions")

    def _find_session(self, session_id: str | None) -> Session | None:
        if not session_id:
            return None
        for session in self.sessions:
            if session.id == session_id:
                return session
        return None

    def _rebuild_list(self) -> None:
        query = self.search.text().strip().lower()
        self.list.blockSignals(True)
        self.list.clear()
        selected_item = None
        for session in self.sessions:
            haystack = f"{session.title} {session.project_name} {session.model_label}".lower()
            if query and query not in haystack:
                continue
            dot = "●" if session.busy else "○"
            model = session.model_label.split("/")[-1]
            if len(model) > 20:
                model = model[:19] + "…"
            title = session.title.replace("\n", " ").strip()
            if len(title) > 34:
                title = title[:33] + "…"
            text = f"{dot} {title}   ·   {session.project_name}   ·   {model}"
            item = QListWidgetItem(text)
            item.setData(Qt.ItemDataRole.UserRole, session.id)
            item.setForeground(QColor("#9ca3af" if self.dark else "#6b7280"))
            if session.id == self.active_id:
                item.setForeground(QColor("#111111" if self.dark else "#ffffff"))
                font = item.font()
                font.setBold(True)
                item.setFont(font)
            item.setToolTip(
                f"{session.title}\n{session.directory}\n{session.model_label}\n"
                f"{'working' if session.busy else 'idle'}"
            )
            self.list.addItem(item)
            if session.id == self.active_id:
                selected_item = item
        if selected_item is not None:
            self.list.setCurrentItem(selected_item)
        self.list.blockSignals(False)

    def _on_selection(self) -> None:
        item = self.list.currentItem()
        if item is None:
            return
        session_id = item.data(Qt.ItemDataRole.UserRole)
        session = self._find_session(str(session_id))
        if session is not None and session.id != self.active_id:
            self.select_session(session)

    def select_session(self, session: Session) -> None:
        self.active_id = session.id
        self.state.set(session)
        self.settings.setValue("active_session_id", session.id)
        self._update_header(session)
        self._session_signature = None
        self._prime_active_messages()
        self._sync_compact_selection()
        if self.voice is not None and self.voice.running:
            self.voice.set_instructions(build_instructions(session))
        self._status(f"Active session: {session.title}")

    def _update_header(self, session: Session) -> None:
        status = "working" if session.busy else "idle"
        self.header.setText(session.title)
        self.meta.setText(
            f"{session.directory}  ·  {session.model_label}  ·  {status}"
        )
        self.state.set(session)

    def _active_session(self) -> Session | None:
        session = self._find_session(self.active_id)
        if session is not None:
            return session
        if self.active_id:
            try:
                session = self.client.get_session(self.active_id)
                return session
            except OpenCodeError:
                return None
        return None

    # -- session messages ------------------------------------------

    def _prime_active_messages(self) -> None:
        session = self._active_session()
        if session is None:
            self._render_session(None, [])
            return
        try:
            messages = self.client.recent_text_messages(session.id, limit=12)
        except (OpenCodeError, Exception) as exc:
            self._status(f"Session read failed: {exc}", error=True)
            return
        for message in messages:
            if message.role == "assistant" and message.text:
                self._last_assistant[session.id] = message
        self._session_signature = self._messages_signature(session, messages)
        self._render_session(session, messages)

    def _refresh_active_messages(self) -> None:
        session = self._active_session()
        if session is None:
            self._session_signature = None
            self._render_session(None, [])
            return
        try:
            users = self.client.messages(
                session.id, limit=8, message_type="user"
            )
            assistants = self.client.messages(
                session.id, limit=20, message_type="assistant"
            )
        except (OpenCodeError, Exception) as exc:
            self._status(f"Session read failed: {exc}", error=True)
            return
        assistant_texts = [message for message in assistants if message.text]
        if assistant_texts:
            self._last_assistant[session.id] = assistant_texts[-1]
        merged: dict[str, Message] = {message.id: message for message in users}
        for message in assistant_texts:
            merged[message.id] = message
        cached = self._last_assistant.get(session.id)
        if cached is not None:
            merged.setdefault(cached.id, cached)
        messages = sorted(merged.values(), key=lambda message: message.created)[-12:]
        signature = self._messages_signature(session, messages)
        if signature == self._session_signature:
            return
        self._session_signature = signature
        self._render_session(session, messages)

    @staticmethod
    def _messages_signature(
        session: Session, messages: list[Message]
    ) -> tuple[Any, ...]:
        return (
            session.id,
            tuple((message.id, hash(message.text), message.completed) for message in messages),
        )

    def _render_session(self, session: Session | None, messages: list[Message]) -> None:
        if session is None:
            self.session_view.setHtml(
                "<div style='color:#6b7280;font-style:italic'>Select a session.</div>"
            )
            return
        chunks = [
            "<html><body style='color:#d1d5db;font-family:system-ui,sans-serif;font-size:13px'>",
            f"<div style='color:#9ca3af;margin-bottom:8px'>{html.escape(session.directory)}"
            f" · {html.escape(session.model_label)}</div>",
        ]
        if not messages:
            chunks.append("<div style='color:#6b7280;font-style:italic'>No messages yet.</div>")
        for message in messages:
            color = {
                "user": "#93c5fd",
                "assistant": "#86efac",
                "synthetic": "#fbbf24",
                "system": "#fbbf24",
            }.get(message.role, "#9ca3af")
            label = {
                "user": "You",
                "assistant": "OpenCode",
                "synthetic": "System",
                "system": "System",
            }.get(message.role, message.role)
            text = html.escape(message.text).replace("\n", "<br>")
            chunks.append(
                f"<div style='margin:8px 0 10px 0'>"
                f"<div style='color:{color};font-size:11px;text-transform:uppercase;"
                f"letter-spacing:.06em'>{label}</div>"
                f"<div style='white-space:pre-wrap'>{text}</div></div>"
            )
        chunks.append("</body></html>")
        self.session_view.setHtml("".join(chunks))
        QTimer.singleShot(50, lambda: self._scroll_bottom(self.session_view))

    # -- voice ------------------------------------------------------

    def start_voice(self) -> None:
        if self.voice is not None and self.voice.running:
            return
        if not self.config.opencode_password:
            QMessageBox.warning(
                self,
                "OpenCode password",
                "No OpenCode service password was found. Set OPENCODE_PASSWORD or "
                "check ~/.config/opencode/service.json.",
            )
            return
        if not self._ensure_voice_model():
            return
        if not self._voice_service_active():
            QMessageBox.warning(
                self,
                "Voice service",
                "The speech-to-speech service is not active.\n\n"
                f"Start it with:\nsystemctl --user start {self.config.voice_service}",
            )
            return

        active = self._active_session()
        executor = ToolExecutor(
            self.client,
            self.state,
            on_select=lambda session: self.ui_events.put(
                {"type": "select", "session_id": session.id}
            ),
            on_sent=lambda session, sent_ms, prompt_id: self.ui_events.put(
                {
                    "type": "sent",
                    "session_id": session.id,
                    "title": session.title,
                    "sent_ms": sent_ms,
                    "prompt_id": prompt_id,
                }
            ),
            on_answered=lambda session_id: self.ui_events.put(
                {"type": "answered", "session_id": session_id}
            ),
        )
        self.voice = VoiceClient(
            self.config.voice_url,
            build_instructions(active),
            executor.execute,
            self.voice_events,
            send_rate=self.config.send_rate,
            recv_rate=self.config.recv_rate,
            playback_buffer_ms=self.config.playback_buffer_ms,
        )
        self.muted = False
        self._update_mute_buttons()
        self.voice.set_muted(False)
        self._voice_retry_pending = False
        self._set_voice_state(True)
        self._set_voice_status("Connecting…")
        self.voice.start()
        self._status("Voice starting…")

    def stop_voice(self) -> None:
        if self.voice is not None:
            self.voice.stop()
            self.voice = None
        self.muted = False
        self._set_voice_state(False)
        self._set_voice_status("Voice off")

    def _set_voice_state(self, running: bool) -> None:
        self.start_voice_btn.setEnabled(not running)
        self.stop_voice_btn.setEnabled(running)
        self.orb.set_active(running)
        self.compact_power.setToolTip("Stop voice" if running else "Start voice")
        self._update_mute_buttons()

    def _voice_service_active(self) -> bool:
        try:
            result = subprocess.run(
                ["systemctl", "--user", "is-active", self.config.voice_service],
                capture_output=True,
                text=True,
                timeout=5,
            )
        except Exception:
            return False
        return result.stdout.strip() == "active"

    def _voice_model_loaded(self) -> bool:
        unit = f"local-model@{self.config.voice_model}.service"
        try:
            result = subprocess.run(
                ["systemctl", "--user", "is-active", unit],
                capture_output=True,
                text=True,
                timeout=5,
            )
        except Exception:
            return False
        return result.stdout.strip() == "active"

    def _ensure_voice_model(self) -> bool:
        if self._model_loading:
            return False
        if self._voice_model_loaded():
            return True
        self._model_loading = True
        self._set_voice_status(f"Loading {self.config.voice_model}…")
        self._status("Loading the local voice model…")
        threading.Thread(target=self._load_voice_model, daemon=True).start()
        return False

    def _load_voice_model(self) -> None:
        model = self.config.voice_model
        local_model = shutil.which("local-model") or str(
            Path.home() / ".local" / "bin" / "local-model"
        )
        try:
            if not self._voice_model_loaded():
                running = subprocess.run(
                    [
                        "systemctl",
                        "--user",
                        "list-units",
                        "--type=service",
                        "--state=running",
                        "local-model@*",
                        "--no-legend",
                        "--no-pager",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                any_model = bool(running.stdout.strip())
                command = [local_model, "add" if any_model else "start", model, "--fit"]
                result = subprocess.run(
                    command,
                    capture_output=True,
                    text=True,
                    timeout=300,
                )
                if result.returncode != 0 or not self._voice_model_loaded():
                    detail = (result.stderr or result.stdout or "model did not start").strip()
                    self.ui_events.put(
                        {"type": "model_failed", "detail": detail[-500:]}
                    )
                    return
            if not self._ensure_voice_service_running():
                self.ui_events.put(
                    {
                        "type": "model_failed",
                        "detail": "The voice service did not become ready.",
                    }
                )
                return
            self.ui_events.put({"type": "model_ready"})
        except Exception as exc:
            self.ui_events.put(
                {"type": "model_failed", "detail": f"{type(exc).__name__}: {exc}"}
            )

    def _ensure_voice_service_running(self) -> bool:
        port = urlparse(self.config.voice_url).port or 8766
        if self._voice_service_active() and self._port_open(port):
            return True
        try:
            subprocess.run(
                ["systemctl", "--user", "reset-failed", self.config.voice_service],
                capture_output=True,
                text=True,
                timeout=10,
            )
            subprocess.run(
                ["systemctl", "--user", "start", self.config.voice_service],
                capture_output=True,
                text=True,
                timeout=30,
            )
        except Exception:
            return False
        for _ in range(90):
            if self._port_open(port):
                return True
            time.sleep(1)
        return False

    @staticmethod
    def _port_open(port: int) -> bool:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                return True
        except OSError:
            return False

    def _drain_voice(self) -> None:
        while True:
            try:
                event = self.voice_events.get_nowait()
            except queue.Empty:
                return
            kind = event.get("type")
            if kind in ("mic_level", "audio_level"):
                self.orb.set_level(float(event.get("value") or 0.0))
            elif kind == "status":
                text = str(event.get("text") or "")
                self._set_voice_status(text)
                if text == "Listening":
                    self._voice_retries = 0
                    self._voice_retry_pending = False
                elif text == "Voice stopped":
                    self._set_voice_state(False)
                    self.voice = None
                    if self._voice_retry_pending and self._voice_retries < 5:
                        self._voice_retries += 1
                        self._voice_retry_pending = False
                        self._set_voice_status("Retrying voice…")
                        QTimer.singleShot(2500, self.start_voice)
            elif kind == "user":
                self._append_voice("user", str(event.get("text") or ""))
                self._set_voice_status("Thinking…")
            elif kind == "assistant_start":
                self._assistant_live = True
                self._append_voice("assistant", "")
                self._set_voice_status("Speaking…")
            elif kind == "assistant_delta":
                self._update_last_assistant(str(event.get("text") or ""))
                self._set_voice_status("Speaking…")
            elif kind == "assistant":
                self._update_last_assistant(str(event.get("text") or ""))
                self._assistant_live = False
            elif kind == "tool_call":
                self._set_voice_status(f"Using {event.get('name')}…")
            elif kind == "tool_result":
                self._set_voice_status("Working…")
            elif kind == "speech_started":
                self._set_voice_status("Hearing you…")
            elif kind == "done":
                self._set_voice_status("Listening")
            elif kind == "warning":
                self._status(str(event.get("text") or ""), error=True)
            elif kind == "error":
                message = str(event.get("text") or "Voice error")
                self._set_voice_status(message, error=True)
                if "session slots" in message.lower():
                    self._voice_retry_pending = True
            else:
                continue

    def _append_voice(self, role: str, text: str) -> None:
        self.voice_history.append({"role": role, "text": text})
        if len(self.voice_history) > 60:
            self.voice_history = self.voice_history[-60:]
        self._render_voice()

    def _update_last_assistant(self, text: str) -> None:
        if self.voice_history and self.voice_history[-1]["role"] == "assistant":
            self.voice_history[-1]["text"] = text
        else:
            self.voice_history.append({"role": "assistant", "text": text})
        self._render_voice()

    def _render_voice(self) -> None:
        if not self.voice_history:
            self.voice_view.setHtml(
                "<div style='color:#6b7280;font-style:italic'>Start voice and talk.</div>"
            )
            return
        chunks = [
            "<html><body style='color:#d1d5db;font-family:system-ui,sans-serif;font-size:13px'>"
        ]
        for turn in self.voice_history[-40:]:
            role = turn["role"]
            color = {
                "user": "#93c5fd",
                "assistant": "#86efac",
                "system": "#f87171",
                "tool": "#fbbf24",
            }.get(role, "#9ca3af")
            label = {
                "user": "You",
                "assistant": "OpenCode",
                "system": "System",
                "tool": "Tool",
            }.get(role, role)
            text = html.escape(turn["text"]).replace("\n", "<br>")
            chunks.append(
                f"<div style='margin:6px 0 8px 0'>"
                f"<div style='color:{color};font-size:11px;text-transform:uppercase;"
                f"letter-spacing:.06em'>{label}</div>"
                f"<div>{text}</div></div>"
            )
        chunks.append("</body></html>")
        self.voice_view.setHtml("".join(chunks))
        QTimer.singleShot(50, lambda: self._scroll_bottom(self.voice_view))

    def _set_voice_status(self, text: str, *, error: bool = False) -> None:
        self.voice_status.setText(text)
        color = "#dc2626" if error else ("#9ca3af" if self.dark else "#6b7280")
        self.voice_status.setStyleSheet(f"color: {color};")
        self.compact_status.setText(self._compact_status_text(text))
        self._status_pill_style(error)

    @staticmethod
    def _compact_status_text(text: str) -> str:
        if text == "Listening":
            return "● Listening..."
        if text.startswith("Hearing"):
            return "● Hearing you..."
        if text.startswith("Speaking"):
            return "● Speaking..."
        if text == "Thinking…":
            return "● Thinking..."
        if text.startswith("Loading"):
            return "○ Loading..."
        if "failed" in text.lower():
            return "○ Model error"
        if "Muted" in text:
            return "○ Muted"
        if text in ("Voice idle", "Voice stopped", "Voice off"):
            return "○ Voice off"
        if "Connecting" in text:
            return "○ Connecting..."
        if "Retrying" in text:
            return "○ Reconnecting..."
        return text

    # -- pending / announcements -----------------------------------

    def _tick_activity(self) -> None:
        self._refresh_active_messages()
        self._check_pending()

    def _check_pending(self) -> None:
        if not self.pending:
            return
        now = time.monotonic()
        for pending in list(self.pending.values()):
            if now - pending.created_at > 15 * 60:
                self.pending.pop(pending.session_id, None)
                continue
            try:
                session = self.client.get_session(pending.session_id)
            except Exception:
                continue
            if session.busy:
                continue
            try:
                users = self.client.messages(
                    pending.session_id, limit=10, message_type="user"
                )
            except Exception:
                continue
            if pending.prompt_id and (not users or users[-1].id != pending.prompt_id):
                # Our prompt is still queued behind earlier work, or a newer user
                # message superseded it. Do not announce an older reply for it.
                continue
            try:
                reply = self.client.latest_assistant_reply(
                    pending.session_id, pending.sent_ms
                )
            except Exception:
                continue
            if reply is None:
                continue
            self.pending.pop(pending.session_id, None)
            text = reply.text.strip()
            if len(text) > 1800:
                text = text[:1800].rstrip() + "…"
            if self.voice is not None and self.voice.running:
                spoken = sanitize_for_speech(text)
                self.voice.announce(
                    f'Session "{pending.title}" finished. Its latest reply: "{spoken}" '
                    "Give the gist in one or two conversational sentences. Do not read "
                    "code, paths, IDs, URLs, or long quotes."
                )
                self._append_voice("system", f'Background task finished: {pending.title}')
                self._set_voice_status("Announcing result…")
            else:
                self._append_voice(
                    "system",
                    f'Session "{pending.title}" finished. Open it to read the reply.',
                )
                self._status(f"Session finished: {pending.title}")

    # -- UI events from tools --------------------------------------

    def _drain_ui(self) -> None:
        while True:
            try:
                event = self.ui_events.get_nowait()
            except queue.Empty:
                return
            kind = event.get("type")
            if kind == "select":
                session = self._find_session(str(event.get("session_id") or ""))
                if session is None:
                    try:
                        session = self.client.get_session(str(event.get("session_id") or ""))
                    except Exception:
                        continue
                self.select_session(session)
                self._append_voice("system", f"Active session: {session.title}")
            elif kind == "sent":
                self.pending[str(event["session_id"])] = PendingSend(
                    session_id=str(event["session_id"]),
                    title=str(event.get("title") or "session"),
                    sent_ms=int(event.get("sent_ms") or 0),
                    prompt_id=str(event.get("prompt_id") or ""),
                    created_at=time.monotonic(),
                )
                self._status(f"Sent to {event.get('title')}")
            elif kind == "answered":
                self.pending.pop(str(event.get("session_id") or ""), None)
            elif kind == "model_ready":
                self._model_loading = False
                self.start_voice()
            elif kind == "model_failed":
                self._model_loading = False
                detail = str(event.get("detail") or "model did not start")
                self._set_voice_status("Voice model failed", error=True)
                self._status(f"Voice model: {detail}", error=True)

    # -- direct send ------------------------------------------------

    # -- helpers ----------------------------------------------------

    def _status(self, text: str, *, error: bool = False) -> None:
        self.statusBar().showMessage(text)
        color = "#dc2626" if error else ("#9ca3af" if self.dark else "#6b7280")
        self.voice_status.setStyleSheet(f"color: {color};")

    @staticmethod
    def _scroll_bottom(browser: QTextBrowser) -> None:
        bar = browser.verticalScrollBar()
        bar.setValue(bar.maximum())

    def closeEvent(self, event: Any) -> None:  # noqa: N802
        try:
            if self.voice is not None:
                self.voice.stop()
            self.client.close()
        finally:
            super().closeEvent(event)


DARK_QSS = """
QMainWindow, QWidget { background: #101010; color: #e5e7eb; }
#stack { background: transparent; }
#compactCard, #compactCard QLabel, #compactCard QWidget { background: transparent; }
QGroupBox { border: 1px solid #2a2a2a; border-radius: 8px; margin-top: 10px; padding-top: 8px; }
QGroupBox::title { subcontrol-origin: margin; left: 10px; padding: 0 4px; color: #9ca3af; }
QListWidget { background: #0b0b0b; border: 1px solid #262626; border-radius: 8px; padding: 4px; }
QListWidget::item { padding: 7px 6px; border-radius: 5px; }
QListWidget::item:selected { background: #f5f5f5; color: #111111; }
QTextBrowser { background: #0b0b0b; border: 1px solid #262626; border-radius: 8px; padding: 6px; }
QLineEdit { background: #0b0b0b; border: 1px solid #333; border-radius: 7px; padding: 7px; color: #e5e7eb; }
QLineEdit:focus { border-color: #f5f5f5; }
QPushButton { background: #151515; border: 1px solid #444; border-radius: 7px; padding: 7px 12px; color: #e5e7eb; }
QPushButton:hover { border-color: #f5f5f5; }
QPushButton:disabled { color: #6b7280; background: #101010; }
QStatusBar { color: #9ca3af; }
QSplitter::handle { background: #1f1f1f; }
QComboBox { background: #0b0b0b; border: 1px solid #444; border-radius: 7px; padding: 6px; color: #e5e7eb; }
QComboBox QAbstractItemView { background: #0b0b0b; color: #e5e7eb; selection-background-color: #f5f5f5; selection-color: #111111; }
#compactCard QPushButton#compactMic { background: #f5f5f5; color: #111111; border: none; border-radius: 18px; font-weight: 600; }
#compactCard QPushButton#compactExpand { background: transparent; color: #f5f5f5; border: 1px solid #f5f5f5; border-radius: 18px; font-size: 20px; }
#compactCard QPushButton#compactPower, #compactCard QPushButton#compactTheme { background: transparent; border: none; color: #f5f5f5; font-size: 16px; }
#compactCard QComboBox { background: transparent; color: #f5f5f5; border: 1px solid #f5f5f5; border-radius: 18px; padding: 8px 12px; }
#compactCard QComboBox QAbstractItemView { background: #111111; color: #f5f5f5; selection-background-color: #f5f5f5; selection-color: #111111; }
"""

LIGHT_QSS = """
QMainWindow, QWidget { background: #f7f7f7; color: #111111; }
#stack { background: transparent; }
#compactCard, #compactCard QLabel, #compactCard QWidget { background: transparent; }
QGroupBox { border: 1px solid #d4d4d4; border-radius: 8px; margin-top: 10px; padding-top: 8px; }
QGroupBox::title { subcontrol-origin: margin; left: 10px; padding: 0 4px; color: #555555; }
QListWidget { background: #ffffff; border: 1px solid #c8c8c8; border-radius: 8px; padding: 4px; }
QListWidget::item { padding: 7px 6px; border-radius: 5px; }
QListWidget::item:selected { background: #111111; color: #ffffff; }
QTextBrowser { background: #ffffff; border: 1px solid #c8c8c8; border-radius: 8px; padding: 6px; }
QLineEdit { background: #ffffff; border: 1px solid #c8c8c8; border-radius: 7px; padding: 7px; color: #111111; }
QLineEdit:focus { border-color: #111111; }
QPushButton { background: #ffffff; border: 1px solid #111111; border-radius: 7px; padding: 7px 12px; color: #111111; }
QPushButton:hover { background: #111111; color: #ffffff; }
QPushButton:disabled { color: #9ca3af; background: #eeeeee; }
QStatusBar { color: #555555; }
QSplitter::handle { background: #dddddd; }
QComboBox { background: #ffffff; border: 1px solid #c8c8c8; border-radius: 7px; padding: 6px; color: #111111; }
QComboBox QAbstractItemView { background: #ffffff; color: #111111; selection-background-color: #111111; selection-color: #ffffff; }
#compactCard QPushButton#compactMic { background: #111111; color: #ffffff; border: none; border-radius: 18px; font-weight: 600; }
#compactCard QPushButton#compactExpand { background: transparent; color: #111111; border: 1px solid #111111; border-radius: 18px; font-size: 20px; }
#compactCard QPushButton#compactPower, #compactCard QPushButton#compactTheme { background: transparent; border: none; color: #111111; font-size: 16px; }
#compactCard QComboBox { background: transparent; color: #111111; border: 1px solid #111111; border-radius: 18px; padding: 8px 12px; }
#compactCard QComboBox QAbstractItemView { background: #ffffff; color: #111111; selection-background-color: #111111; selection-color: #ffffff; }
"""
