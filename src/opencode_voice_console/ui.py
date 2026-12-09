from __future__ import annotations

import html
import json
import queue
import shutil
import socket
import sys
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from PySide6.QtCore import QEvent, QSettings, QSize, Qt, QTimer
from PySide6.QtGui import QActionGroup, QColor, QFont, QGuiApplication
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
    QMenu,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QStackedWidget,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from .assets import BODY_FONT, DISPLAY_FONT, MONO_FONT, chevron_path, icon
from .compact import CARD_HEIGHT, CARD_WIDTH, LokiCard, ParticleSphere, SessionCombo, StatusPill
from .config import Config
from .hex_mic import HexMicWatcher
from .opencode import Message, OpenCodeClient, OpenCodeError, Session
from .prompts import (
    build_instructions,
    looks_like_leaked_reasoning,
    sanitize_for_speech,
    session_digest,
)
from .state import SessionState
from .talker import TalkerClient, TurnCoordinator
from .tools import ToolExecutor
from .voice import VoiceClient
from .voice_preview import (
    ACK_PHRASES,
    ensure_ack_phrases,
    generate_preview,
    phrase_path,
    play_preview,
    preview_path,
)
from .voice_profile import (
    apply_voice_profile,
    running_lang,
    running_speed,
    running_voice,
    unit_speed,
    unit_voice,
)
from .voices import (
    DEFAULT_SPEED,
    DEFAULT_VOICE,
    SPEED_OPTIONS,
    VOICE_BY_ID,
    VOICE_OPTIONS,
    speed_label,
    voice_option,
)
from .voice_stats import (
    VoiceStatsPoller,
    badge_stylesheet,
    fmt_bytes,
    fmt_tokens,
    stats_tooltip,
)


@dataclass
class PendingSend:
    session_id: str
    title: str
    sent_ms: int
    prompt_id: str
    created_at: float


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
        # One Loki conversation per selected session, created lazily and
        # restored from persistent storage on selection.
        self.voice_histories: dict[str, list[dict[str, str]]] = {}
        self._selection_generation = 0
        self._list_signature: tuple[Any, ...] = ()
        self._compact_combo_signature: tuple[Any, ...] = ()
        self._session_signature: tuple[Any, ...] | None = None
        self._assistant_live = False
        self._leak_retried = False
        self._last_assistant: dict[str, Message] = {}
        self._voice_retries = 0
        self._voice_retry_pending = False
        self._model_loading = False
        self._last_session_render: tuple[Session | None, list[Message]] = (None, [])
        self.settings = QSettings("opencode-voice-console", "voice-console")
        configured_voice = str(self.settings.value("voice_name", "") or "")
        self.voice_name = (
            configured_voice if configured_voice in VOICE_BY_ID else DEFAULT_VOICE
        )
        self.voice_lang = voice_option(self.voice_name).lang
        try:
            saved_speed = float(self.settings.value("voice_speed", DEFAULT_SPEED))
        except (TypeError, ValueError):
            saved_speed = DEFAULT_SPEED
        self.voice_speed = max(0.5, min(2.0, saved_speed))
        self._voice_switching = False
        self._voice_restart_after_switch = False
        self._previewing = False
        self._preview_process: subprocess.Popen[bytes] | None = None
        self.hex_mic_busy = False
        self.manual_muted = False
        self._hex_stop = threading.Event()
        self._hex_watcher = HexMicWatcher(
            self.ui_events, self._hex_stop, interval=3.0
        )
        self.stats_events: "queue.Queue[dict[str, Any]]" = queue.Queue()
        self._stats_stop = threading.Event()
        self._last_stats: dict[str, Any] | None = None
        # Recent messages of the active session, cached for the voice
        # prompt's session digest (orientation after a session switch).
        self._active_messages: list[Message] = []
        # Immediate spoken acknowledgements while the main session works.
        self._ack_proc: subprocess.Popen[bytes] | None = None
        self._ack_last_ts = 0.0
        self._ack_index = 0
        # ConvFill talker path (VOICE_TALKER=convfill): deterministic
        # verbatim dispatch + warm sidecar acks/fillers/knowledge.
        self.coordinator: TurnCoordinator | None = None
        if self.config.voice_talker == "convfill":
            self.coordinator = TurnCoordinator(
                self.client,
                TalkerClient(self.config.convfill_url),
                first_filler_ms=self.config.convfill_first_filler_ms,
                repeat_filler_ms=self.config.convfill_repeat_filler_ms,
                progress_relay=self.config.convfill_progress_relay,
                ui_events=self.ui_events,
            )
        self._stats_poller = VoiceStatsPoller(
            self.stats_events,
            self._stats_stop,
            llm_url=self.config.voice_llm_url,
            unit=self.config.voice_model_unit,
        )
        self.dark = self._initial_dark()
        self.muted = False
        self._compact = False
        self._normal_size = None
        self._normal_pos = None
        self._compact_pos = None
        self._drag_filter_installed = False

        self.setWindowTitle("OpenCode Voice Console")
        self.resize(1180, 760)
        self.setMinimumSize(900, 560)
        self._build_ui()
        self._sync_voice_widgets()
        self.apply_theme(self.dark, save=False)
        self._install_timers()
        self._set_voice_state(False)
        self._update_mute_buttons()
        self.refresh_sessions()
        self._hex_watcher.start()
        self._stats_poller.start()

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

        new_session_btn = QPushButton("New session")
        new_session_btn.setToolTip("Create a fresh OpenCode session")
        new_session_btn.clicked.connect(self._create_new_session)
        left_layout.addWidget(new_session_btn)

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
        self.voice_combo = QComboBox()
        self.voice_combo.setToolTip(
            "Kokoro voice. Changing it restarts the voice service when Loki is awake."
        )
        self.voice_combo.setMinimumWidth(158)
        for option in VOICE_OPTIONS:
            self.voice_combo.addItem(option.label, option.id)
        self.voice_combo.currentIndexChanged.connect(self._on_voice_combo)
        self.speed_combo = QComboBox()
        self.speed_combo.setToolTip("Kokoro speaking speed")
        self.speed_combo.setMinimumWidth(72)
        for speed in SPEED_OPTIONS:
            self.speed_combo.addItem(speed_label(speed), speed)
        self.speed_combo.currentIndexChanged.connect(self._on_speed_combo)
        self.preview_btn = QPushButton("Preview")
        self.preview_btn.setToolTip("Hear the selected Kokoro voice and speed")
        self.preview_btn.clicked.connect(lambda: self._preview_voice(self.voice_name))
        self.compact_btn = QPushButton("Compact")
        self.compact_btn.clicked.connect(lambda: self.set_compact(True))
        self.theme_btn = QPushButton("Light")
        self.theme_btn.clicked.connect(self.toggle_theme)
        self.stats_label = QLabel("–")
        self.stats_label.setToolTip("Voice model stats")
        self.voice_status = QLabel("Voice idle")
        self.voice_status.setStyleSheet("color: #9ca3af;")
        controls.addWidget(self.start_voice_btn)
        controls.addWidget(self.stop_voice_btn)
        controls.addWidget(self.mute_btn)
        controls.addWidget(self.voice_combo)
        controls.addWidget(self.speed_combo)
        controls.addWidget(self.preview_btn)
        controls.addWidget(self.compact_btn)
        controls.addWidget(self.stats_label)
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

        self.orb = ParticleSphere(card)
        self.orb.setGeometry(60, 42, 180, 180)

        self.compact_title = QLabel("Loki", card)
        self.compact_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.compact_title.setAttribute(
            Qt.WidgetAttribute.WA_TransparentForMouseEvents, True
        )
        self.compact_title.setGeometry(40, 202, 220, 58)

        self.compact_status = StatusPill(card)
        self.compact_status.setObjectName("compactStatus")
        self.compact_status.setAccessibleName("Voice status and wake control")
        self.compact_status.setToolTip("Wake up")
        self.compact_status.clicked.connect(self._compact_status_click)
        self.compact_status.setGeometry(75, 282, 150, 28)

        self.compact_combo = SessionCombo(card)
        self.compact_combo.setObjectName("compactCombo")
        self.compact_combo.setAccessibleName("Active session")
        self.compact_combo.setGeometry(30, 334, 144, 34)
        self.compact_combo.setIconSize(QSize(16, 16))
        self.compact_combo.setCursor(Qt.CursorShape.PointingHandCursor)
        self.compact_combo.currentIndexChanged.connect(self._on_compact_combo)

        self.compact_mic = QPushButton(card)
        self.compact_mic.setObjectName("compactMic")
        self.compact_mic.setAccessibleName("Wake, mute, or unmute voice")
        self.compact_mic.setGeometry(184, 334, 38, 34)
        self.compact_mic.setCursor(Qt.CursorShape.PointingHandCursor)
        self.compact_mic.setToolTip("Wake up")
        self.compact_mic.clicked.connect(self._compact_mic_click)

        self.compact_expand = QPushButton(card)
        self.compact_expand.setObjectName("compactExpand")
        self.compact_expand.setAccessibleName("Expand voice console")
        self.compact_expand.setGeometry(232, 334, 38, 34)
        self.compact_expand.setCursor(Qt.CursorShape.PointingHandCursor)
        self.compact_expand.setToolTip("Expand")
        self.compact_expand.clicked.connect(lambda: self.set_compact(False))

        self.compact_theme = QPushButton(card)
        self.compact_theme.setObjectName("compactTheme")
        self.compact_theme.setAccessibleName("Switch light or dark theme")
        self.compact_theme.setGeometry(230, 30, 24, 24)
        self.compact_theme.setCursor(Qt.CursorShape.PointingHandCursor)
        self.compact_theme.setToolTip("Switch theme")
        self.compact_theme.clicked.connect(self.toggle_theme)

        self.compact_power = QPushButton(card)
        self.compact_power.setObjectName("compactPower")
        self.compact_power.setAccessibleName("Start or stop voice")
        self.compact_power.setGeometry(258, 30, 24, 24)
        self.compact_power.setCursor(Qt.CursorShape.PointingHandCursor)
        self.compact_power.setToolTip("Start voice")
        self.compact_power.clicked.connect(self.toggle_voice_power)

        self.compact_stats = QLabel(card)
        self.compact_stats.setObjectName("compactStats")
        self.compact_stats.setAccessibleName("Voice model speed and status")
        # Same box as the theme/power buttons (24x24 at y=30) so the
        # ring's edges and center line up exactly with them.
        self.compact_stats.setGeometry(200, 30, 24, 24)
        self.compact_stats.setAlignment(Qt.AlignmentFlag.AlignCenter)

        for widget in (
            self.orb,
            self.compact_title,
            self.compact_status,
            self.compact_combo,
            self.compact_mic,
            self.compact_expand,
            self.compact_theme,
            self.compact_power,
            self.compact_stats,
        ):
            widget.raise_()
        card.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        card.customContextMenuRequested.connect(self._show_compact_menu)
        card.setToolTip("Drag to move · Right-click for voice and actions")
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

        self.stats_timer = QTimer(self)
        self.stats_timer.setInterval(1000)
        self.stats_timer.timeout.connect(self._drain_stats)
        self.stats_timer.start()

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
            if self._compact:
                app.setStyleSheet(COMPACT_QSS)
            else:
                app.setStyleSheet(DARK_QSS if self.dark else LIGHT_QSS)
        self.theme_btn.setText("Light" if self.dark else "Dark")
        self.meta.setStyleSheet(
            f"color: {'#9ca3af' if self.dark else '#555555'};"
        )
        self.voice_status.setStyleSheet(
            f"color: {'#9ca3af' if self.dark else '#555555'};"
        )
        self.compact_card.set_dark(self.dark)
        self.orb.set_dark(self.dark)
        self.compact_theme.setIcon(
            icon("sun" if self.dark else "moon", self._ink, 14)
        )
        self.compact_power.setIcon(icon("power", self._ink, 14))
        self.compact_expand.setIcon(icon("maximize-2", self._ink, 18))
        self._style_compact()
        if self.sessions:
            self._rebuild_list()
            self._rebuild_compact_sessions()
        session, messages = self._last_session_render
        if session is not None or messages:
            self._render_session(session, messages)
        self._render_voice()
        if self._last_stats is not None:
            self._apply_stats(self._last_stats)
        if save:
            self.settings.setValue("theme", "dark" if self.dark else "light")

    @property
    def _ink(self) -> str:
        return "#f5f5f5" if self.dark else "#111111"

    @property
    def _card(self) -> str:
        return "#050505" if self.dark else "#ffffff"

    def _style_compact(self) -> None:
        foreground = self._ink
        background = self._card
        hover = "#1c1c1c" if self.dark else "#f2f2f2"
        pressed = "#2a2a2a" if self.dark else "#e5e5e5"
        arrow = chevron_path(foreground)

        title_font = QFont(DISPLAY_FONT)
        title_font.setPixelSize(48)
        title_font.setWeight(QFont.Weight.Normal)
        self.compact_title.setFont(title_font)
        self.compact_title.setStyleSheet(
            f"color: {foreground}; background: transparent;"
        )

        status_font = QFont(MONO_FONT)
        status_font.setPixelSize(12)
        self.compact_status.setFont(status_font)
        self._status_pill_style(False, hover=hover, pressed=pressed)

        control_font = QFont(BODY_FONT)
        control_font.setPixelSize(13)
        control_font.setWeight(QFont.Weight.Medium)
        for control in (self.compact_combo, self.compact_mic, self.compact_expand):
            control.setFont(control_font)

        self.compact_combo.setStyleSheet(
            f"""
            QComboBox {{
                background: transparent;
                color: {foreground};
                border: 1.2px solid {foreground};
                border-radius: 8px;
                padding: 0 4px 0 8px;
                font-family: "{BODY_FONT}";
                font-size: 13px;
                font-weight: 500;
            }}
            QComboBox:hover {{ background: {hover}; }}
            QComboBox:pressed {{ background: {pressed}; }}
            QComboBox:focus {{ border: 2px solid {foreground}; }}
            QComboBox::drop-down {{ border: none; width: 22px; }}
            QComboBox::down-arrow {{ image: url("{arrow}"); width: 14px; height: 14px; }}
            QComboBox QAbstractItemView {{
                background: {background};
                color: {foreground};
                border: 1px solid {foreground};
                border-radius: 8px;
                padding: 4px;
                selection-background-color: {foreground};
                selection-color: {background};
                outline: none;
            }}
            QComboBox QAbstractItemView QScrollBar:vertical {{
                background: transparent;
                width: 8px;
                margin: 2px;
            }}
            QComboBox QAbstractItemView QScrollBar::handle:vertical {{
                background: {foreground};
                border-radius: 3px;
                min-height: 24px;
            }}
            QComboBox QAbstractItemView QScrollBar::add-line:vertical,
            QComboBox QAbstractItemView QScrollBar::sub-line:vertical {{
                height: 0;
            }}
            QComboBox QAbstractItemView QScrollBar::add-page:vertical,
            QComboBox QAbstractItemView QScrollBar::sub-page:vertical {{
                background: transparent;
            }}
            """
        )

        self.compact_expand.setStyleSheet(
            f"""
            QPushButton {{
                background: transparent;
                border: 1.2px solid {foreground};
                border-radius: 8px;
                padding: 0;
            }}
            QPushButton:hover {{ background: {hover}; }}
            QPushButton:pressed {{ background: {pressed}; }}
            QPushButton:focus {{ border: 2px solid {foreground}; }}
            """
        )
        for button in (self.compact_theme, self.compact_power):
            button.setIconSize(QSize(14, 14))
            button.setStyleSheet(
                f"""
                QPushButton {{
                    background: transparent;
                    border: 1.2px solid {foreground};
                    border-radius: 12px;
                    padding: 0;
                }}
                QPushButton:hover {{ background: {hover}; }}
                QPushButton:pressed {{ background: {pressed}; }}
                QPushButton:focus {{ border: 2px solid {foreground}; }}
                """
            )
        self._update_mute_buttons()

    def _status_pill_style(
        self,
        error: bool,
        *,
        hover: str | None = None,
        pressed: str | None = None,
    ) -> None:
        foreground = "#dc2626" if error else self._ink
        hover = hover or ("#1c1c1c" if self.dark else "#f2f2f2")
        pressed = pressed or ("#2a2a2a" if self.dark else "#e5e5e5")
        self.compact_status.setStyleSheet(
            f"""
            QPushButton {{
                background: transparent;
                color: {foreground};
                border: 1.2px solid {foreground};
                border-radius: 14px;
                padding: 0 12px;
                font-family: "{MONO_FONT}";
                font-size: 12px;
                font-weight: 400;
            }}
            QPushButton:hover {{ background: {hover}; }}
            QPushButton:pressed {{ background: {pressed}; }}
            QPushButton:focus {{ border: 2px solid {foreground}; }}
            """
        )

    def set_compact(self, compact: bool) -> None:
        if compact == self._compact:
            if compact:
                self.present()
            return

        # Save the floating card where the user put it before switching away.
        if self._compact:
            self._remember_compact_position()
        self._compact = compact
        self.hide()

        if compact:
            self._normal_size = self.size()
            self._normal_pos = self.pos()
            self.stack.setCurrentWidget(self.compact_card)
            self.statusBar().hide()
            self.setWindowTitle("Loki")
            self.setWindowFlags(
                Qt.WindowType.FramelessWindowHint
                | Qt.WindowType.WindowStaysOnTopHint
            )
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
            self.setMinimumSize(CARD_WIDTH, CARD_HEIGHT)
            self.setMaximumSize(CARD_WIDTH, CARD_HEIGHT)
            self.resize(CARD_WIDTH, CARD_HEIGHT)
            self.stack.setStyleSheet("background: transparent; border: none;")
            self.setStyleSheet(
                "QMainWindow { background: transparent; border: none; }"
            )
            self.compact_card.setCursor(Qt.CursorShape.OpenHandCursor)
            self._install_drag_filter(True)
            self._place_compact()
            self.apply_theme(self.dark, save=False)
            self.show()
            self.present()
        else:
            self._install_drag_filter(False)
            self.stack.setCurrentWidget(self.full_widget)
            self.statusBar().show()
            self.setWindowTitle("OpenCode Voice Console")
            self.setWindowFlags(Qt.WindowType.Window)
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, False)
            self.setMinimumSize(900, 560)
            self.setMaximumSize(16777215, 16777215)
            if self._normal_size is not None:
                self.resize(self._normal_size)
            if self._normal_pos is not None:
                self.move(self._normal_pos)
            self.stack.setStyleSheet("")
            self.setStyleSheet("")
            self.apply_theme(self.dark, save=False)
            self.show()
            self.present()

    def _place_compact(self) -> None:
        screen = self.screen() or QGuiApplication.primaryScreen()
        if screen is None:
            return
        available = screen.availableGeometry()
        saved_x = self.settings.value("compact_x", None)
        saved_y = self.settings.value("compact_y", None)
        if saved_x is not None and saved_y is not None:
            x, y = int(saved_x), int(saved_y)
            x = max(
                available.left(),
                min(x, available.right() - CARD_WIDTH + 1),
            )
            y = max(
                available.top(),
                min(y, available.bottom() - CARD_HEIGHT + 1),
            )
            self.move(x, y)
            return
        self.move(
            available.right() - CARD_WIDTH - 40,
            available.top() + 50,
        )

    def _remember_compact_position(self) -> None:
        if not self._compact:
            return
        self.settings.setValue("compact_x", self.x())
        self.settings.setValue("compact_y", self.y())

    def present(self) -> None:
        self.show()
        self.raise_()
        self.activateWindow()
        handle = self.windowHandle()
        if handle is not None:
            handle.requestActivate()

    # -- frameless drag --------------------------------------------

    def _install_drag_filter(self, enabled: bool) -> None:
        app = QApplication.instance()
        if app is None:
            return
        if enabled and not self._drag_filter_installed:
            app.installEventFilter(self)
            self._drag_filter_installed = True
        elif not enabled and self._drag_filter_installed:
            app.removeEventFilter(self)
            self._drag_filter_installed = False

    def eventFilter(self, obj: Any, event: Any) -> bool:  # noqa: N802
        if (
            self._compact
            and event.type() == QEvent.Type.MouseButtonPress
            and event.button() == Qt.MouseButton.LeftButton
            and isinstance(obj, QWidget)
        ):
            inside_card = (
                obj is self.compact_card or self.compact_card.isAncestorOf(obj)
            )
            if inside_card:
                widget: QWidget | None = obj
                while widget is not None and widget is not self.compact_card:
                    if isinstance(
                        widget,
                        (
                            QPushButton,
                            QComboBox,
                            QLineEdit,
                            QTextBrowser,
                            QListWidget,
                        ),
                    ):
                        return super().eventFilter(obj, event)
                    widget = widget.parentWidget()
                handle = self.windowHandle()
                if handle is not None and handle.startSystemMove():
                    return True
        return super().eventFilter(obj, event)

    def toggle_voice_power(self) -> None:
        if self.voice is not None and self.voice.running:
            self.stop_voice()
        else:
            self.start_voice()

    def _compact_status_click(self) -> None:
        if self.voice is not None and self.voice.running:
            self.toggle_mute()
        elif not self._model_loading:
            self.start_voice()

    def _compact_mic_click(self) -> None:
        if self.voice is not None and self.voice.running:
            self.toggle_mute()
        elif not self._model_loading:
            self.start_voice()

    def toggle_mute(self) -> None:
        if self.voice is None or not self.voice.running:
            self._status("Start voice first.", error=True)
            return
        if self.hex_mic_busy:
            self._set_voice_status("Hex has the microphone")
            self._status("Hex is using the microphone. Loki will resume automatically.")
            return
        self.manual_muted = not self.manual_muted
        self._apply_mute_state()
        self._status(
            "Microphone muted" if self.manual_muted else "Microphone live"
        )

    def _apply_mute_state(self) -> None:
        running = self.voice is not None and self.voice.running
        effective = self.manual_muted or self.hex_mic_busy
        changed = effective != self.muted
        self.muted = effective
        if running and self.voice is not None:
            self.voice.set_muted(effective)
        self._update_mute_buttons()
        if not running:
            return
        if self.hex_mic_busy:
            self.orb.set_state("muted")
            self._set_voice_status("Hex has the microphone")
        elif self.manual_muted:
            self.orb.set_state("muted")
            self._set_voice_status("Microphone muted")
        elif changed:
            if self._assistant_live:
                self.orb.set_state("speaking")
                self._set_voice_status("Speaking…")
            else:
                self.orb.set_state("listening")
                self._set_voice_status("Listening")

    def _on_hex_mic(self, busy: bool) -> None:
        if busy == self.hex_mic_busy:
            return
        self.hex_mic_busy = busy
        if busy:
            self._stop_preview_process()
        running = self.voice is not None and self.voice.running
        if busy and running and self.voice is not None:
            self.voice.cancel_response()
            already = any(
                entry.get("role") == "system"
                and entry.get("text") == "Hex has the microphone; Loki paused."
                for entry in self._current_history()[-4:]
            )
            if not already:
                self._append_voice(
                    "system", "Hex has the microphone; Loki paused."
                )
        self._apply_mute_state()
        if busy:
            self._status("Hex has the microphone; Loki paused.")
        elif not self.manual_muted:
            self._status("Hex released the microphone; Loki listening.")

    def _update_mute_buttons(self) -> None:
        running = self.voice is not None and self.voice.running
        self.mute_btn.setText("Unmute" if self.manual_muted else "Mute")
        if not running:
            self.compact_mic.setIcon(icon("mic", self._card, 18))
            self.compact_mic.setToolTip("Wake up")
            self.compact_status.setToolTip("Wake up")
        elif self.hex_mic_busy:
            self.compact_mic.setIcon(icon("mic-off", self._ink, 18))
            self.compact_mic.setToolTip("Hex has the mic")
            self.compact_status.setToolTip("Hex has the mic")
        elif self.muted:
            self.compact_mic.setIcon(icon("mic-off", self._ink, 18))
            self.compact_mic.setToolTip("Unmute")
            self.compact_status.setToolTip("Unmute")
        else:
            self.compact_mic.setIcon(icon("mic", self._card, 18))
            self.compact_mic.setToolTip("Mute")
            self.compact_status.setToolTip("Mute")
        self.compact_mic.setIconSize(QSize(18, 18))
        foreground = self._ink
        background = self._card
        hover = "#1c1c1c" if self.dark else "#f2f2f2"
        pressed = "#2a2a2a" if self.dark else "#e5e5e5"
        if running and self.muted:
            self.compact_mic.setStyleSheet(
                f"""
                QPushButton {{
                    background: transparent;
                    border: 1.2px solid {foreground};
                    border-radius: 8px;
                    padding: 0;
                }}
                QPushButton:hover {{ background: {hover}; }}
                QPushButton:pressed {{ background: {pressed}; }}
                QPushButton:focus {{ border: 2px solid {foreground}; }}
                """
            )
        else:
            self.compact_mic.setStyleSheet(
                f"""
                QPushButton {{
                    background: {foreground};
                    border: 1.2px solid {foreground};
                    border-radius: 8px;
                    padding: 0;
                }}
                QPushButton:hover {{
                    background: {foreground if self.dark else '#333333'};
                }}
                QPushButton:pressed {{ background: {pressed}; }}
                QPushButton:focus {{ border: 2px solid {background}; }}
                """
            )

    @staticmethod
    def _last_opened_label(ms: int) -> str:
        """Short relative label for the last time a session was opened in the UI."""
        if ms <= 0:
            return "never opened here"
        seconds = max(0, int(time.time() - ms / 1000))
        if seconds < 60:
            return "opened just now"
        if seconds < 3600:
            return f"opened {seconds // 60}m ago"
        if seconds < 86400:
            return f"opened {seconds // 3600}h ago"
        return f"opened {seconds // 86400}d ago"

    def _rebuild_compact_sessions(self) -> None:
        combo = self.compact_combo
        signature = (
            self._ink,
            tuple(
                (session.id, session.title, session.viewed)
                for session in self.sessions
            ),
        )
        if signature == self._compact_combo_signature and combo.count():
            self._sync_compact_selection()
            return
        self._compact_combo_signature = signature
        combo.blockSignals(True)
        combo.clear()
        for session in self.sessions:
            combo.addItem(
                icon("layers", self._ink, 16),
                session.title,
                session.id,
            )
            index = combo.count() - 1
            combo.setItemData(
                index,
                f"{session.title}\n{self._last_opened_label(session.viewed)}",
                Qt.ItemDataRole.ToolTipRole,
            )
        index = combo.findData(self.active_id)
        if index < 0 and combo.count():
            index = 0
        combo.setCurrentIndex(index)
        combo.blockSignals(False)

    # -- voice selection -------------------------------------------

    def _sync_voice_widgets(self) -> None:
        index = self.voice_combo.findData(self.voice_name)
        if index >= 0 and self.voice_combo.currentIndex() != index:
            self.voice_combo.blockSignals(True)
            self.voice_combo.setCurrentIndex(index)
            self.voice_combo.blockSignals(False)
        option = voice_option(self.voice_name)
        self.voice_combo.setToolTip(
            f"{option.label}. "
            + (
                "Replies in French."
                if option.lang == "f"
                else "British English voice."
            )
            + " Changing it restarts the voice service when Loki is awake."
        )
        speed_index = self.speed_combo.findData(self.voice_speed)
        if speed_index < 0:
            speed_index = self.speed_combo.findData(DEFAULT_SPEED)
        if speed_index >= 0 and self.speed_combo.currentIndex() != speed_index:
            self.speed_combo.blockSignals(True)
            self.speed_combo.setCurrentIndex(speed_index)
            self.speed_combo.blockSignals(False)

    def _on_voice_combo(self, index: int) -> None:
        if index < 0:
            return
        voice_id = str(self.voice_combo.itemData(index) or "")
        if voice_id and voice_id != self.voice_name:
            self._select_voice(voice_id)

    def _on_speed_combo(self, index: int) -> None:
        if index < 0:
            return
        try:
            speed = float(self.speed_combo.itemData(index))
        except (TypeError, ValueError):
            return
        self._select_speed(speed)

    def _select_speed(self, speed: float) -> None:
        speed = max(0.5, min(2.0, round(float(speed), 2)))
        if abs(speed - self.voice_speed) < 0.001:
            self._sync_voice_widgets()
            return
        if self._voice_switching:
            self._sync_voice_widgets()
            self._status("A voice change is already in progress.", error=True)
            return
        was_running = self.voice is not None and self.voice.running
        self.voice_speed = speed
        self.settings.setValue("voice_speed", speed)
        self._sync_voice_widgets()
        if was_running:
            self.stop_voice()
            self._voice_restart_after_switch = True
            self._switch_voice_profile()
        else:
            self._voice_restart_after_switch = False
            self._status(
                f"Voice speed set to {speed_label(speed)}. Wake Loki to use it."
            )

    def _select_voice(self, voice_id: str) -> None:
        option = VOICE_BY_ID.get(voice_id)
        if option is None:
            return
        if self._voice_switching:
            self._sync_voice_widgets()
            self._status("A voice change is already in progress.", error=True)
            return
        if voice_id == self.voice_name:
            self._sync_voice_widgets()
            return

        was_running = self.voice is not None and self.voice.running
        self.voice_name = voice_id
        self.voice_lang = option.lang
        self.settings.setValue("voice_name", voice_id)
        self._sync_voice_widgets()

        if was_running:
            self.stop_voice()
            self._voice_restart_after_switch = True
            self._switch_voice_profile()
        else:
            self._voice_restart_after_switch = False
            self._status(f"Voice set to {option.label}. Wake Loki to use it.")

    def _ensure_voice_profile(self) -> bool:
        """Return True when the service is running or configured with this voice."""
        desired = self.voice_name
        live = running_voice()
        live_lang = running_lang() if live else None
        live_speed = running_speed() if live else None
        if live is not None and live_speed is None:
            live_speed = 1.0
        speed_matches = live_speed is None or abs(live_speed - self.voice_speed) < 0.005
        if live == desired and (live_lang in (None, self.voice_lang)) and speed_matches:
            return True
        if live is None:
            configured = unit_voice()
            configured_speed = unit_speed()
            if configured is not None and configured_speed is None:
                configured_speed = 1.0
            if configured in (None, desired) and (
                configured_speed is None
                or abs(configured_speed - self.voice_speed) < 0.005
            ):
                return True
        if self._voice_switching:
            return False
        self._voice_restart_after_switch = True
        self._switch_voice_profile()
        return False

    def _switch_voice_profile(self) -> None:
        if self._voice_switching:
            return
        self._voice_switching = True
        self.voice_combo.setEnabled(False)
        self.speed_combo.setEnabled(False)
        self._set_voice_status("Switching voice…")
        port = urlparse(self.config.voice_url).port or 8766
        threading.Thread(
            target=self._voice_profile_worker,
            args=(self.voice_name, self.voice_lang, self.voice_speed, port),
            name="voice-profile",
            daemon=True,
        ).start()

    def _voice_profile_worker(
        self, voice: str, lang: str, speed: float, port: int
    ) -> None:
        try:
            ok, detail = apply_voice_profile(voice, lang, port, speed=speed)
        except Exception as exc:
            ok, detail = False, f"{type(exc).__name__}: {exc}"
        self.ui_events.put(
            {"type": "voice_profile", "ok": ok, "detail": str(detail)[-500:]}
        )

    # -- voice previews -------------------------------------------

    def _stop_preview_process(self) -> None:
        if self._preview_process is not None and self._preview_process.poll() is None:
            try:
                self._preview_process.terminate()
            except OSError:
                pass
        self._preview_process = None

    def _preview_voice(self, voice_id: str) -> None:
        option = VOICE_BY_ID.get(voice_id)
        if option is None:
            return
        self._stop_preview_process()
        if self.voice is not None and self.voice.running:
            self.voice.cancel_response()
        path = preview_path(voice_id, self.voice_speed)
        if path.exists() and path.stat().st_size > 1000:
            self._play_preview(str(path), option)
            return
        if self._previewing:
            self._status("A voice preview is already being prepared.", error=True)
            return
        self._previewing = True
        self._status(f"Preparing {option.label} preview…")
        threading.Thread(
            target=self._preview_worker,
            args=(voice_id, option.lang, self.voice_speed),
            name="voice-preview",
            daemon=True,
        ).start()

    def _preview_worker(self, voice_id: str, lang: str, speed: float) -> None:
        try:
            ok, detail = generate_preview(voice_id, lang, speed)
        except Exception as exc:
            ok, detail = False, f"{type(exc).__name__}: {exc}"
        self.ui_events.put(
            {
                "type": "voice_preview",
                "ok": ok,
                "voice": voice_id,
                "detail": str(detail)[-500:],
            }
        )

    def _play_preview(self, path: str, option: Any) -> None:
        process = play_preview(path)
        if process is None:
            self._status(
                "No local WAV player found (paplay, pw-play, or aplay).",
                error=True,
            )
            return
        self._preview_process = process
        self._status(f"Playing {option.label} preview…")
        threading.Thread(target=process.wait, name="voice-preview-play", daemon=True).start()

    def _show_compact_menu(self, position: Any) -> None:
        menu = QMenu(self)
        menu.setStyleSheet(
            f"""
            QMenu {{
                background: {self._card};
                color: {self._ink};
                border: 1px solid {self._ink};
                padding: 4px;
            }}
            QMenu::item {{ padding: 6px 22px 6px 18px; }}
            QMenu::item:selected {{
                background: {self._ink};
                color: {self._card};
            }}
            QMenu::separator {{ height: 1px; background: {self._ink}; margin: 4px 8px; }}
            """
        )
        voice_menu = menu.addMenu("Voice")
        group = QActionGroup(voice_menu)
        group.setExclusive(True)
        for option in VOICE_OPTIONS:
            action = voice_menu.addAction(option.label)
            action.setCheckable(True)
            action.setChecked(option.id == self.voice_name)
            action.triggered.connect(
                lambda _checked=False, voice_id=option.id: self._select_voice(voice_id)
            )
            group.addAction(action)
        preview_menu = menu.addMenu("Preview voice")
        for option in VOICE_OPTIONS:
            preview_menu.addAction(
                option.label,
                lambda _checked=False, voice_id=option.id: self._preview_voice(
                    voice_id
                ),
            )
        speed_menu = menu.addMenu("Speed")
        speed_group = QActionGroup(speed_menu)
        speed_group.setExclusive(True)
        for speed in SPEED_OPTIONS:
            action = speed_menu.addAction(speed_label(speed))
            action.setCheckable(True)
            action.setChecked(abs(speed - self.voice_speed) < 0.005)
            action.triggered.connect(
                lambda _checked=False, value=speed: self._select_speed(value)
            )
            speed_group.addAction(action)
        menu.addSeparator()
        running = self.voice is not None and self.voice.running
        if self.hex_mic_busy:
            paused = menu.addAction("Hex is using the mic")
            paused.setEnabled(False)
        elif running:
            menu.addAction("Unmute" if self.manual_muted else "Mute", self.toggle_mute)
        else:
            menu.addAction("Wake voice", self.start_voice)
        if running:
            menu.addAction("Stop voice", self.stop_voice)
        menu.addAction("Expand", lambda: self.set_compact(False))
        menu.addAction("Switch theme", self.toggle_theme)
        menu.exec(self.compact_card.mapToGlobal(position))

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

    def _create_new_session(self) -> None:
        try:
            session = self.client.create_session("New session")
        except (OpenCodeError, Exception) as exc:
            self._status(f"OpenCode: {exc}", error=True)
            return
        self.refresh_sessions()
        self.select_session(session)
        self._status(f"Created session: {session.title}")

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
                f"{'working' if session.busy else 'idle'}\n"
                f"{self._last_opened_label(session.viewed)}"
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

    def _main_session(self) -> Session | None:
        """The session work gets forwarded to.

        Configured via VOICE_MAIN_SESSION (session id or title substring);
        falls back to the active session.
        """
        want = self.config.voice_main_session.strip()
        if want:
            for session in self.sessions:
                if session.id == want or want.lower() in session.title.lower():
                    return session
        return self._active_session()

    def _voice_instructions(self, session: Session | None) -> str:
        """Build the voice system prompt, including the session digest.

        The digest of the active session's recent conversation lets Loki
        orient right after a session switch instead of answering blind.
        """
        digest = session_digest(self._active_messages) if session else ""
        main = self._main_session()
        return build_instructions(
            session,
            language=self.voice_lang,
            digest=digest,
            main_title=main.title if main else "",
            auto_relay=self.coordinator is not None,
        )

    def _prefetch_ack_phrases(self) -> None:
        """Generate the short ack WAVs in the background (once per run)."""
        voice_id, lang, speed = self.voice_name, self.voice_lang, self.voice_speed

        def work() -> None:
            try:
                ensure_ack_phrases(voice_id, lang, speed)
            except Exception:
                pass

        threading.Thread(target=work, name="ack-phrases", daemon=True).start()

    def _maybe_speak_ack(self) -> None:
        """Play a canned 'on it' straight off disk when the user finishes
        speaking, so there is no dead air while the main session works.
        Deliberately independent of the voice model: zero latency, and it
        still happens when the model is slow or misbehaving.
        """
        if self.voice is None or not self.voice.running:
            return
        if self.muted or self.hex_mic_busy:
            return
        now = time.monotonic()
        if now - self._ack_last_ts < 2.5:
            return
        if self._ack_proc is not None and self._ack_proc.poll() is None:
            return
        ready = [
            path
            for path in (
                phrase_path(
                    self.voice_name,
                    self.voice_speed,
                    text,
                )
                for text in ACK_PHRASES.get(
                    "f" if self.voice_lang == "f" else "en",
                    ACK_PHRASES["en"],
                )
            )
            if path.exists() and path.stat().st_size > 500
        ]
        if not ready:
            return
        path = ready[self._ack_index % len(ready)]
        self._ack_index += 1
        self._ack_last_ts = now
        self._ack_proc = play_preview(path)

    # -- convfill talker path --------------------------------------

    def _ensure_convfill_sidecar(self) -> None:
        """Start convfill-talker.service if the sidecar is not answering."""
        if self.coordinator is None:
            return
        if self.coordinator.talker.health() is not None:
            return
        try:
            subprocess.run(
                ["systemctl", "--user", "start", "convfill-talker.service"],
                capture_output=True,
                text=True,
                timeout=30,
            )
        except Exception:
            pass

    def _coordinator_user_final(self, text: str) -> None:
        """Dispatch verbatim + start the parallel Talker acknowledgement."""
        turn = self.coordinator.current
        if turn is None or turn.dead:
            turn = self.coordinator.begin_utterance(self._main_session())
        if turn is None:
            self._append_voice(
                "system",
                "No session is selected. Pick one and Loki forwards it.",
            )
            return
        voice = self.voice
        self.coordinator.on_user_final(
            turn,
            text,
            voice=self.voice_name,
            lang=self.voice_lang,
            speed=self.voice_speed,
            playback_active=lambda: bool(
                voice is not None and voice.playback_active()
            ),
            play_pcm=lambda pcm: (
                voice.play_pcm(pcm) if voice is not None else None
            ),
            play_cache=self._maybe_speak_ack,
        )

    def select_session(self, session: Session) -> None:
        # Atomic switch: persist the outgoing conversation, invalidate any
        # in-progress voice turn, then switch session and conversation.
        self._selection_generation += 1
        previous_id = self.active_id
        self._persist_history()
        self.active_id = session.id
        self.state.set(session)
        self.settings.setValue("active_session_id", session.id)
        # Prime first so the digest in the instructions below describes
        # the NEW session, not the one we are leaving.
        self._session_signature = None
        self._prime_active_messages()
        if self.voice is not None and self.voice.running:
            # Stop stale audio and cancel the old turn so it is not delivered
            # into the new session's conversation.
            self.voice.cancel_response()
            self._assistant_live = False
            self.voice.set_instructions(self._voice_instructions(session))
        if self.coordinator is not None and self.coordinator.current is not None:
            # Invalidate old-session speech and cancel stale filler generation;
            # the running main-session work is preserved by OpenCode itself.
            stale = self.coordinator.current
            stale.dead = True
            self.coordinator.talker.cancel(stale.turn_id)
        if (
            self.coordinator is not None
            and previous_id
            and previous_id != session.id
        ):
            # Fresh sidecar dialogue state for the session we are leaving so
            # the next visit starts clean (no stale history bleed-over).
            self.coordinator.reset_session(previous_id)
        self._update_header(session)
        self._sync_compact_selection()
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
            self._active_messages = []
            self._status(f"Session read failed: {exc}", error=True)
            return
        self._active_messages = messages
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
            self._active_messages = []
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
        self._active_messages = messages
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
        self._last_session_render = (session, list(messages))
        body = "#d1d5db" if self.dark else "#111111"
        muted = "#9ca3af" if self.dark else "#555555"
        faint = "#6b7280" if self.dark else "#666666"
        if session is None:
            self.session_view.setHtml(
                f"<div style='color:{faint};font-style:italic'>Select a session.</div>"
            )
            return
        chunks = [
            f"<html><body style='color:{body};font-family:system-ui,sans-serif;font-size:13px'>",
            f"<div style='color:{muted};margin-bottom:8px'>{html.escape(session.directory)}"
            f" · {html.escape(session.model_label)}</div>",
        ]
        if not messages:
            chunks.append(
                f"<div style='color:{faint};font-style:italic'>No messages yet.</div>"
            )
        palette = self._conversation_palette()
        for message in messages:
            color = palette.get(message.role, palette["system"])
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
        self._stop_preview_process()
        if not self.config.opencode_password:
            QMessageBox.warning(
                self,
                "OpenCode password",
                "No OpenCode service password was found. Set OPENCODE_PASSWORD or "
                "check ~/.config/opencode/service.json.",
            )
            return
        if not self._ensure_voice_profile():
            return
        if not self._ensure_voice_ready():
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
            on_app_control=lambda action, value: self.ui_events.put(
                {"type": "app_control", "action": action, "value": value}
            ),
        )
        self.voice = VoiceClient(
            self.config.voice_url,
            self._voice_instructions(active),
            executor.execute,
            self.voice_events,
            send_rate=self.config.send_rate,
            recv_rate=self.config.recv_rate,
            playback_buffer_ms=self.config.playback_buffer_ms,
        )
        self.manual_muted = False
        self.muted = self.hex_mic_busy
        self._update_mute_buttons()
        self.voice.set_muted(self.muted)
        self._prefetch_ack_phrases()
        self._ensure_convfill_sidecar()
        self._voice_retry_pending = False
        self._set_voice_state(True)
        self._set_voice_status(
            "Hex has the microphone" if self.hex_mic_busy else "Connecting…"
        )
        self._hex_watcher.interval = 0.8
        self.voice.start()
        self._status("Voice starting…")

    def stop_voice(self) -> None:
        if self.voice is not None:
            self.voice.stop()
            self.voice = None
        self.manual_muted = False
        self.muted = False
        self._hex_watcher.interval = 3.0
        self._voice_retry_pending = False
        self._set_voice_state(False)
        self._set_voice_status("Voice off")

    def _set_voice_state(self, running: bool) -> None:
        self.start_voice_btn.setEnabled(not running)
        self.stop_voice_btn.setEnabled(running)
        if not running:
            self.orb.set_state("ready")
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
        unit = (
            self.config.voice_model_unit
            or f"local-model@{self.config.voice_model}.service"
        )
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

    def _ensure_voice_ready(self) -> bool:
        if self._model_loading:
            return False
        port = urlparse(self.config.voice_url).port or 8766
        if (
            self._voice_model_loaded()
            and self._voice_service_active()
            and self._port_open(port)
        ):
            return True
        self._model_loading = True
        self._set_voice_status("Waking up…")
        self._status("Waking the local voice model…")
        threading.Thread(target=self._load_voice_model, daemon=True).start()
        return False

    def _load_voice_model(self) -> None:
        if self.config.voice_model_unit:
            self._ensure_voice_llm_unit()
            return
        model = self.config.voice_model
        local_model = shutil.which("local-model") or str(
            Path.home() / ".local" / "bin" / "local-model"
        )
        try:
            was_loaded = self._voice_model_loaded()
            if not was_loaded:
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
            if not self._ensure_voice_service_running(restart=not was_loaded):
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

    def _ensure_voice_llm_unit(self) -> None:
        """Start the dedicated voice LLM unit (VOICE_MODEL_UNIT, e.g. the
        CPU-only LFM service) and the s2s service, then report ready/failed.
        Unlike the legacy local-model@ path this never loads a GPU model —
        the voice LLM is a standalone unit that just needs to be running."""
        unit = self.config.voice_model_unit
        try:
            subprocess.run(
                ["systemctl", "--user", "reset-failed", unit],
                capture_output=True,
                text=True,
                timeout=10,
            )
            subprocess.run(
                ["systemctl", "--user", "start", unit],
                capture_output=True,
                text=True,
                timeout=120,
            )
            active = False
            for _ in range(30):
                result = subprocess.run(
                    ["systemctl", "--user", "is-active", unit],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                if result.stdout.strip() == "active":
                    active = True
                    break
                time.sleep(1)
            if not active:
                self.ui_events.put(
                    {
                        "type": "model_failed",
                        "detail": f"{unit} did not become active.",
                    }
                )
                return
            if not self._ensure_voice_service_running(restart=False):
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

    def _ensure_voice_service_running(self, *, restart: bool = False) -> bool:
        port = urlparse(self.config.voice_url).port or 8766
        if not restart and self._voice_service_active() and self._port_open(port):
            return True
        try:
            subprocess.run(
                ["systemctl", "--user", "reset-failed", self.config.voice_service],
                capture_output=True,
                text=True,
                timeout=10,
            )
            action = "restart" if restart else "start"
            subprocess.run(
                ["systemctl", "--user", action, self.config.voice_service],
                capture_output=True,
                text=True,
                timeout=30,
            )
            if not self._voice_service_active():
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
                if kind == "mic_level" and self.orb.state == "speaking":
                    # Barge-in keeps the mic live; room noise must not flatten
                    # the wave that is driving the sphere during a reply.
                    continue
                self.orb.set_activity(float(event.get("value") or 0.0))
            elif kind == "status":
                text = str(event.get("text") or "")
                self._set_voice_status(text)
                if text == "Listening":
                    self._voice_retries = 0
                    self._voice_retry_pending = False
                elif text == "Voice stopped":
                    self._set_voice_state(False)
                    self.voice = None
                    self._hex_watcher.interval = 3.0
                    if self._voice_retry_pending and self._voice_retries < 5:
                        self._voice_retries += 1
                        self._voice_retry_pending = False
                        self._set_voice_status("Retrying voice…")
                        QTimer.singleShot(2500, self.start_voice)
            elif kind == "user":
                text = str(event.get("text") or "")
                t_recv = float(event.get("_t_recv") or 0.0)
                if t_recv:
                    print(
                        f"[voice-latency] user event drained {time.monotonic() - t_recv:.3f}s "
                        f"after ws recv: {text[:40]!r}",
                        file=sys.stderr,
                        flush=True,
                    )
                self._append_voice("user", text)
                if (
                    not self.muted
                    and self.voice is not None
                    and self.voice.running
                    and self._looks_like_mute_command(text)
                ):
                    self.toggle_mute()
                else:
                    self._set_voice_status("Thinking…")
                    if self.coordinator is not None:
                        self._coordinator_user_final(text)
                    else:
                        self._maybe_speak_ack()
            elif kind == "assistant_start":
                self._leak_retried = False
                if self.hex_mic_busy:
                    if self.voice is not None:
                        self.voice.cancel_response()
                    self._assistant_live = False
                    self._set_voice_status("Hex has the microphone")
                else:
                    self._assistant_live = True
                    self._append_voice("assistant", "")
                    self._set_voice_status("Speaking…")
            elif kind == "assistant_delta":
                text = str(event.get("text") or "")
                if (
                    not self._leak_retried
                    and self.voice is not None
                    and self.voice.running
                    and looks_like_leaked_reasoning(text)
                ):
                    # The brain is writing its private reasoning aloud. Cut it
                    # off once and ask for the finished answer only.
                    self._leak_retried = True
                    self.voice.cancel_response()
                    self.voice.send_text(
                        "Give only your final spoken answer to my last "
                        "message. No reasoning, no notes."
                    )
                    self._status("Loki cut off mid-thought; asking again.")
                    continue
                if self.hex_mic_busy:
                    self._set_voice_status("Hex has the microphone")
                else:
                    self._update_last_assistant(text)
                    self._set_voice_status("Speaking…")
            elif kind == "assistant":
                if not self.hex_mic_busy:
                    self._update_last_assistant(str(event.get("text") or ""))
                self._assistant_live = False
            elif kind == "tool_call":
                self._set_voice_status("Thinking…")
            elif kind == "tool_result":
                self._set_voice_status("Working…")
            elif kind == "speech_started":
                if self.coordinator is not None:
                    # Immutable binding: the turn locks onto the selection
                    # that was active when speech started (REQ-2.1).
                    self.coordinator.begin_utterance(self._main_session())
                if self.hex_mic_busy:
                    if self.voice is not None:
                        self.voice.cancel_response()
                    self._set_voice_status("Hex has the microphone")
                else:
                    self._set_voice_status("Hearing you…")
            elif kind == "done":
                self._set_voice_status("Listening")
            elif kind == "warning":
                self._status(str(event.get("text") or ""), error=True)
            elif kind == "error":
                message = str(event.get("text") or "Voice error")
                self._set_voice_status(message, error=True)
                # Any voice-side error (service restart, closed socket, session
                # slots) arms the retry: when the voice thread ends with
                # "Voice stopped", start_voice re-checks the service and wakes
                # it if needed. Only a fresh "Listening" resets the counter.
                self._voice_retry_pending = True
            else:
                continue

    @staticmethod
    def _looks_like_mute_command(text: str) -> bool:
        clean = " ".join(text.lower().split())
        clean = clean.strip(" .!?,")
        if not clean:
            return False
        prefixes = (
            "please ",
            "hey loki, ",
            "hey loki ",
            "loki, ",
            "loki ",
            "hey, ",
            "hey ",
            "okay ",
        )
        changed = True
        while changed:
            changed = False
            for prefix in prefixes:
                if clean.startswith(prefix):
                    clean = clean[len(prefix) :].strip()
                    changed = True
        for prefix in ("can you ", "could you ", "would you ", "will you "):
            if clean.startswith(prefix):
                clean = clean[len(prefix) :].strip()
        verbs = (
            "mute",
            "be quiet",
            "shut up",
            "stop listening",
            "hush",
            "silence",
            "quiet down",
        )
        targets = {
            "",
            "please",
            "now",
            "please now",
            "for now",
            "for a bit",
            "yourself",
            "yourself please",
            "yourself now",
            "the mic",
            "the mic please",
            "the microphone",
            "the microphone please",
            "the app",
            "the app please",
            "it",
            "it please",
            "it now",
        }
        for verb in verbs:
            if clean == verb:
                return True
            if clean.startswith(verb + " "):
                rest = clean[len(verb) + 1 :].strip()
                if rest in targets:
                    return "unmute" not in rest
        return False

    def _history_key(self) -> str:
        return self.active_id or "global"

    def _current_history(self) -> list[dict[str, str]]:
        """The active session's Loki conversation, lazily created or restored
        from persistent storage. One conversation per selected session."""
        key = self._history_key()
        history = self.voice_histories.get(key)
        if history is None:
            saved = str(self.settings.value(f"voice_history_{key}", "") or "")
            history = []
            if saved:
                try:
                    history = json.loads(saved)
                except (TypeError, ValueError):
                    history = []
            self.voice_histories[key] = history
        return history

    def _persist_history(self, key: str | None = None) -> None:
        key = key or self._history_key()
        history = self.voice_histories.get(key)
        if history is None:
            return
        self.settings.setValue(f"voice_history_{key}", json.dumps(history))

    def _append_voice(self, role: str, text: str) -> None:
        history = self._current_history()
        history.append({"role": role, "text": text})
        if len(history) > 60:
            del history[: len(history) - 60]
        self._persist_history()
        self._render_voice()

    def _update_last_assistant(self, text: str) -> None:
        # Captions are screen text, but they must not show leaked reasoning
        # or raw screen-only material either.
        text = sanitize_for_speech(text)
        history = self._current_history()
        if history and history[-1]["role"] == "assistant":
            history[-1]["text"] = text
        else:
            history.append({"role": "assistant", "text": text})
        self._persist_history()
        self._render_voice()

    def _render_voice(self) -> None:
        body = "#d1d5db" if self.dark else "#111111"
        history = self._current_history()
        if not history:
            empty = "#6b7280" if self.dark else "#555555"
            self.voice_view.setHtml(
                f"<div style='color:{empty};font-style:italic'>Start voice and talk.</div>"
            )
            return
        chunks = [
            f"<html><body style='color:{body};font-family:system-ui,sans-serif;font-size:13px'>"
        ]
        palette = self._conversation_palette()
        for turn in history[-40:]:
            role = turn["role"]
            color = palette.get(role, palette["system"])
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

    def _conversation_palette(self) -> dict[str, str]:
        if self.dark:
            return {
                "user": "#93c5fd",
                "assistant": "#86efac",
                "system": "#f87171",
                "tool": "#fbbf24",
            }
        return {
            "user": "#1d4ed8",
            "assistant": "#047857",
            "system": "#b91c1c",
            "tool": "#a16207",
        }

    def _set_voice_status(self, text: str, *, error: bool = False) -> None:
        display = text
        if self.hex_mic_busy and text in ("Listening", "Voice connected"):
            display = "Hex has the microphone"
        elif self.manual_muted and text in ("Listening", "Voice connected"):
            display = "Microphone muted"
        self.voice_status.setText(display)
        color = "#dc2626" if error else ("#9ca3af" if self.dark else "#6b7280")
        self.voice_status.setStyleSheet(f"color: {color};")
        compact = self._compact_status_text(display)
        running = self.voice is not None and self.voice.running
        loading = self._model_loading or display.startswith(("Waking", "Loading"))
        idle = error or (
            not running
            and not loading
            and display in ("Voice idle", "Voice stopped", "Voice off")
        )
        self.compact_status.set_pill(compact, idle=idle)
        self._status_pill_style(error)
        self.orb.set_state(self._sphere_state(display))

    def _sphere_state(self, text: str) -> str:
        lowered = text.lower()
        if "hex has the microphone" in lowered:
            return "muted"
        if "error" in lowered or "failed" in lowered or "closed" in lowered:
            return "error"
        if "speaking" in lowered or "announc" in lowered:
            return "speaking"
        if "hearing" in lowered or "listening" in lowered or "connected" in lowered:
            return "listening"
        if "muted" in lowered:
            return "muted"
        if any(
            word in lowered
            for word in ("thinking", "working", "using", "muting", "unmuting")
        ):
            return "thinking"
        if any(
            word in lowered
            for word in (
                "waking",
                "loading",
                "connecting",
                "retrying",
                "reconnect",
                "switching voice",
            )
        ):
            return "connecting"
        return "ready"

    @staticmethod
    def _compact_status_text(text: str) -> str:
        lowered = text.lower()
        if "hex has the microphone" in lowered:
            return "○ Hex has mic"
        if "hearing" in lowered:
            return "● Hearing you..."
        if "speaking" in lowered or "announc" in lowered:
            return "● Speaking..."
        if any(word in lowered for word in ("thinking", "working", "using")):
            return "● Thinking..."
        if "switching voice" in lowered:
            return "○ Switching voice..."
        if "muted" in lowered:
            return "○ Muted"
        if any(
            word in lowered
            for word in ("waking", "loading", "connecting", "retrying", "reconnect")
        ):
            return "○ Waking up..."
        if "error" in lowered or "failed" in lowered or "closed" in lowered:
            return "○ Voice error"
        if "listening" in lowered or "connected" in lowered:
            return "● Listening..."
        return "○ Voice off"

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
            spoken = sanitize_for_speech(text)
            if pending.session_id == self.active_id:
                # Surface the result in the active conversation, clearly
                # labeled; the originating session is the one in focus.
                self._append_voice(
                    "system",
                    f"Session {pending.title} finished. Latest reply: {spoken}",
                )
                self._set_voice_status("Announcing result…")
            else:
                # Route the late result to its originating session's history
                # without contaminating the active conversation or interrupting
                # its audio.
                history = self.voice_histories.setdefault(pending.session_id, [])
                history.append(
                    {
                        "role": "system",
                        "text": f"Session {pending.title} finished. Latest reply: {spoken}",
                    }
                )
                if len(history) > 60:
                    del history[: len(history) - 60]
                self.settings.setValue(
                    f"voice_history_{pending.session_id}", json.dumps(history)
                )
                self._status(f"Background session {pending.title} finished.")

    # -- voice stats badge ------------------------------------------

    def _drain_stats(self) -> None:
        latest = None
        while True:
            try:
                latest = self.stats_events.get_nowait()
            except queue.Empty:
                break
        if latest is not None:
            self._last_stats = latest
            self._apply_stats(latest)

    def _apply_stats(self, stats: dict[str, Any]) -> None:
        ok = bool(stats.get("ok"))
        tps = stats.get("decode_tps")
        generating = bool(stats.get("generating"))
        unit = self.config.voice_model_unit
        tooltip = stats_tooltip(stats, unit=unit)
        if not ok:
            text, border, color, background = "–", "#dc2626", "#dc2626", "transparent"
        elif generating:
            text = f"{tps:.0f}" if tps else "•"
            border, color, background = self._ink, self._card, self._ink
        elif tps:
            text = f"{tps:.0f}"
            border = "rgba(245, 245, 245, 0.45)" if self.dark else "rgba(17, 17, 17, 0.45)"
            color, background = self._ink, "transparent"
        else:
            text = "–"
            border = "rgba(245, 245, 245, 0.45)" if self.dark else "rgba(17, 17, 17, 0.45)"
            color, background = "#9ca3af", "transparent"
        compact_stats = getattr(self, "compact_stats", None)
        if compact_stats is not None:
            compact_stats.setText(text)
            compact_stats.setStyleSheet(
                badge_stylesheet(
                    background=background, color=color, border=border
                )
            )
        stats_label = getattr(self, "stats_label", None)
        if stats_label is not None:
            if not ok:
                label_text = "voice model down"
            elif tps:
                # The expanded window carries the full detail; the compact
                # card shows only the speed number.
                parts = [f"{tps:.0f} tok/s"]
                prefill = stats.get("prefill_tps")
                if prefill:
                    parts.append(f"prefill {prefill:.0f}/s")
                ctx = int(stats.get("ctx_tokens") or 0)
                ctx_max = int(stats.get("ctx_max") or 0)
                if ctx_max:
                    parts.append(
                        f"ctx {fmt_tokens(ctx)}/{fmt_tokens(ctx_max)}"
                    )
                ram = stats.get("ram_bytes")
                if ram:
                    parts.append(f"RAM {fmt_bytes(ram)}")
                label_text = " · ".join(parts)
            else:
                label_text = "voice model idle"
            stats_label.setText(label_text)
            stats_label.setStyleSheet(
                f"color: {'#dc2626' if not ok else '#9ca3af'};"
            )
            stats_label.setToolTip(tooltip)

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
            elif kind == "app_control":
                action = str(event.get("action") or "")
                if action == "muted" and self.voice is not None and self.voice.running:
                    desired = bool(event.get("value"))
                    if self.hex_mic_busy:
                        self._set_voice_status("Hex has the microphone")
                        self._append_voice(
                            "system",
                            "Hex has the microphone; Loki is already paused.",
                        )
                    else:
                        self.manual_muted = desired
                        self._apply_mute_state()
                        self._append_voice(
                            "system",
                            "Microphone muted." if desired else "Microphone live.",
                        )
            elif kind == "hex_mic":
                self._on_hex_mic(bool(event.get("busy")))
            elif kind == "voice_profile":
                self._voice_switching = False
                self.voice_combo.setEnabled(True)
                self.speed_combo.setEnabled(True)
                ok = bool(event.get("ok"))
                detail = str(event.get("detail") or "")
                if ok:
                    if self._voice_restart_after_switch:
                        self._voice_restart_after_switch = False
                        self.start_voice()
                    else:
                        self._status(f"Voice ready: {detail}")
                else:
                    self._voice_restart_after_switch = False
                    self._set_voice_status("Voice switch failed", error=True)
                    self._status(f"Voice switch: {detail}", error=True)
            elif kind == "voice_preview":
                self._previewing = False
                voice_id = str(event.get("voice") or "")
                option = VOICE_BY_ID.get(voice_id)
                if bool(event.get("ok")) and option is not None:
                    self._play_preview(str(event.get("detail") or ""), option)
                else:
                    self._status(
                        f"Voice preview: {event.get('detail') or 'failed'}",
                        error=True,
                    )
            elif kind == "model_ready":
                self._model_loading = False
                self.start_voice()
            elif kind == "model_failed":
                self._model_loading = False
                detail = str(event.get("detail") or "model did not start")
                self._set_voice_status("Voice model failed", error=True)
                self._status(f"Voice model: {detail}", error=True)
            elif kind == "voice_event":
                ev = event.get("event") or {}
                etype = str(ev.get("type") or "")
                text = str(ev.get("text") or "")
                if etype == "dispatch.queued":
                    self._set_voice_status("Queued behind current work")
                elif etype == "dispatch.failed":
                    self._set_voice_status("Dispatch failed", error=True)
                    self._status(f"Dispatch failed: {text}", error=True)
                elif etype == "reasoner.question" and text:
                    # The main session asked something: relay the real question.
                    self._append_voice("system", text)
                elif etype == "reasoner.completed" and text:
                    # Label completions from a non-active session so the
                    # voice chat never confuses which session finished.
                    title = str(ev.get("sessionTitle") or "")
                    same = str(ev.get("sessionId") or "") == self.active_id
                    label = "" if same or not title else f"[{title}] "
                    self._append_voice("system", f"{label}{text}")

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
            self._remember_compact_position()
            self._hex_stop.set()
            self._stop_preview_process()
            if self.voice is not None:
                self.voice.stop()
            self.client.close()
        finally:
            super().closeEvent(event)


DARK_QSS = """
QMainWindow, QWidget { background: #101010; color: #e5e7eb; }
QLabel { color: #e5e7eb; }
#stack { background: transparent; }
QGroupBox { border: 1px solid #2a2a2a; border-radius: 8px; margin-top: 10px; padding-top: 8px; }
QGroupBox::title { subcontrol-origin: margin; left: 10px; padding: 0 4px; color: #9ca3af; }
QListWidget { background: #0b0b0b; border: 1px solid #262626; border-radius: 8px; padding: 4px; }
QListWidget::item { padding: 7px 6px; border-radius: 5px; }
QListWidget::item:selected { background: #f5f5f5; color: #111111; }
QTextBrowser { background: #0b0b0b; border: 1px solid #262626; border-radius: 8px; padding: 6px; color: #d1d5db; }
QLineEdit { background: #0b0b0b; border: 1px solid #333; border-radius: 7px; padding: 7px; color: #e5e7eb; }
QLineEdit:focus { border-color: #f5f5f5; }
QPushButton { background: #151515; border: 1px solid #444; border-radius: 7px; padding: 7px 12px; color: #e5e7eb; }
QPushButton:hover { border-color: #f5f5f5; }
QPushButton:disabled { color: #6b7280; background: #101010; }
QStatusBar { color: #9ca3af; }
QSplitter::handle { background: #1f1f1f; }
QComboBox { background: #0b0b0b; border: 1px solid #444; border-radius: 7px; padding: 6px; color: #e5e7eb; }
QComboBox QAbstractItemView { background: #0b0b0b; color: #e5e7eb; selection-background-color: #f5f5f5; selection-color: #111111; }
"""

LIGHT_QSS = """
QMainWindow, QWidget { background: #f7f7f7; color: #111111; }
QLabel { color: #111111; }
#stack { background: transparent; }
QGroupBox { border: 1px solid #d4d4d4; border-radius: 8px; margin-top: 10px; padding-top: 8px; }
QGroupBox::title { subcontrol-origin: margin; left: 10px; padding: 0 4px; color: #555555; }
QListWidget { background: #ffffff; border: 1px solid #c8c8c8; border-radius: 8px; padding: 4px; color: #111111; }
QListWidget::item { padding: 7px 6px; border-radius: 5px; }
QListWidget::item:selected { background: #111111; color: #ffffff; }
QTextBrowser { background: #ffffff; border: 1px solid #c8c8c8; border-radius: 8px; padding: 6px; color: #111111; }
QLineEdit { background: #ffffff; border: 1px solid #c8c8c8; border-radius: 7px; padding: 7px; color: #111111; }
QLineEdit:focus { border-color: #111111; }
QPushButton { background: #ffffff; border: 1px solid #111111; border-radius: 7px; padding: 7px 12px; color: #111111; }
QPushButton:hover { background: #111111; color: #ffffff; }
QPushButton:disabled { color: #9ca3af; background: #eeeeee; }
QStatusBar { color: #555555; }
QSplitter::handle { background: #dddddd; }
QComboBox { background: #ffffff; border: 1px solid #c8c8c8; border-radius: 7px; padding: 6px; color: #111111; }
QComboBox QAbstractItemView { background: #ffffff; color: #111111; selection-background-color: #111111; selection-color: #ffffff; }
"""

COMPACT_QSS = """
QMainWindow, #stack, #lokiCard { background: transparent; border: none; }
QToolTip { background: #111111; color: #f5f5f5; border: 1px solid #f5f5f5; padding: 4px 7px; }
"""
