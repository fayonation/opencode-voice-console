from __future__ import annotations

import html
import hashlib
import json
import os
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

from PySide6.QtCore import (QEvent, QEasingCurve, QPoint, QPropertyAnimation,
                           QRectF, QSettings, QSize, Qt, QTimer)
from PySide6.QtGui import (
    QActionGroup, QColor, QFont, QGuiApplication, QKeySequence, QPainter, QShortcut,
)
from PySide6.QtWidgets import (
    QSizePolicy,
    QApplication,
    QComboBox,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenuBar,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QStackedWidget,
    QToolButton,
    QTextBrowser,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from .assets import BODY_FONT, DISPLAY_FONT, MONO_FONT, chevron_path, icon
from .compact import (CARD_HEIGHT_BASE, CARD_HEIGHT_EXT, CARD_WIDTH,
                     PIN_ROW_HEIGHT, PIN_ROW_TOP, LokiCard, ParticleSphere,
                     SessionCombo, StatusPill)
from .local_voice import LocalVoice
from .config import Config
from .mic_handoff import MicrophoneWatcher
from .opencode import Message, OpenCodeClient, OpenCodeError, Session, order_sessions
from .pending_prompts import choices_for, is_voice_answerable
from . import session_notices
from .prompts import (
    HARU_SEED,
    HARU_VOICES,
    build_instructions,
    haru_card,
    looks_like_leaked_reasoning,
    sanitize_for_speech,
    session_digest,
)
from .state import SessionState
from .talker import HaruReadbackTalker, TalkerClient, TurnCoordinator
from .tools import ToolExecutor
from .haru_voice import (
    HaruVoiceClient,
    haru_dialogue_ready,
    haru_fits_beside_loaded_gpu,
    haru_log_path,
    haru_log_tail,
    haru_server_pids,
    process_rss_mib,
    stop_haru_server,
)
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
    LFM3_DEFAULT_VOICE,
    LFM3_VOICES,
    is_lfm3_voice,
    lfm3_voice_label,
    speed_label,
    lfm3_persona,
    voice_option,
)
from .voice_stats import (
    VoiceStatsPoller,
    badge_stylesheet,
    fmt_bytes,
    fmt_tokens,
    stats_tooltip,
)


HARU_DEVICE_LABELS = {"Vulkan1": "Intel", "Vulkan0": "NVIDIA", "gpu": "NVIDIA", "CPU": "CPU"}


def wake_failure_label(detail: str) -> str:
    """Short cause for the compact pill. Never the idle 'Voice off' line."""
    text = " ".join((detail or "").split())
    lowered = text.lower()
    if not text:
        return "Voice failed"
    if "device unavailable" in lowered or "portaudio" in lowered:
        return "Mic: Device unavailable"
    if lowered.startswith("mic:") or "invalid input device" in lowered or "microphone" in lowered:
        return "Mic: Device unavailable"
    if (
        "vulkan1" in lowered
        or "intel" in lowered
        or "mib free" in lowered
        or "mib is free" in lowered
        or "gpu busy" in lowered
    ):
        return "Intel GPU busy"
    if "8080" in lowered or "no haru" in lowered or "haru-4b" in lowered:
        return "No Haru on :8080"
    if len(text) > 42:
        text = text[:42].rsplit(" ", 1)[0]
    return text or "Voice failed"


@dataclass


class UtteranceStrip(QFrame):
    """Everything heard, with what was done with it, newest last."""

    COLOURS = {"sent": "#34d399", "heard": "#fbbf24", "combined": "#60a5fa"}

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("uttStrip")
        self._row = QHBoxLayout(self)
        self._row.setContentsMargins(4, 2, 4, 2)
        self._row.setSpacing(6)
        self._items: list[QFrame] = []
        self._hint = QLabel("Nothing heard yet")
        self._hint.setStyleSheet("color: #6b7280; font-size: 11px;")
        self._row.addWidget(self._hint)
        self._row.addStretch(1)

    def add(self, text: str, decision: str, when: str, detail: str = "") -> None:
        text = " ".join(str(text or "").split())
        if not text:
            return
        if self._hint.isVisible():
            self._hint.hide()
        card = QFrame()
        card.setObjectName("uttCard")
        card.setToolTip((detail or decision) + " — " + text)
        box = QVBoxLayout(card)
        box.setContentsMargins(7, 3, 7, 3)
        box.setSpacing(1)
        head = QLabel(f"{when} · {decision}")
        head.setStyleSheet(
            f"color: {self.COLOURS.get(decision, '#9ca3af')}; font-size: 10px;")
        body = QLabel(text[:70] + ("…" if len(text) > 70 else ""))
        body.setStyleSheet("font-size: 11px;")
        box.addWidget(head)
        box.addWidget(body)
        self._row.insertWidget(max(0, self._row.count() - 2), card)
        self._items.append(card)
        while len(self._items) > 6:
            old = self._items.pop(0)
            old.setParent(None)
            old.deleteLater()

    def clear_session(self) -> None:
        for card in self._items:
            card.setParent(None)
            card.deleteLater()
        self._items.clear()
        self._hint.show()


class WaveMeter(QWidget):
    """A live sound wave for the expanded view: mic in, thinking, voice out."""

    COLOURS = {
        "idle": "#4b5563",
        "listening": "#34d399",
        "thinking": "#60a5fa",
        "speaking": "#e5e7eb",
    }

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setMinimumHeight(42)
        self.setMaximumHeight(42)
        self.mode = "idle"
        self.last_mic_at = 0.0
        self.levels = [0.0] * 64
        self.phase = 0.0
        self.timer = QTimer(self)
        self.timer.setInterval(40)
        self.timer.timeout.connect(self._tick)
        self.timer.start()

    def set_mode(self, mode: str) -> None:
        if mode != self.mode:
            self.mode = mode
            if mode in ("idle", "listening"):
                self.levels = [0.0] * 64
            self.update()

    def add_level(self, value: float, source: str) -> None:
        amplitude = min(1.0, max(0.0, float(value) * 9.0))
        self.levels.append(amplitude)
        self.levels.pop(0)
        if source == "mic":
            # Your voice stays visible even while the model composes a reply:
            # "thinking" must not look like "not listening".
            self.last_mic_at = time.monotonic()
            if self.mode not in ("speaking", "thinking"):
                self.set_mode("listening")
        elif source == "out":
            self.set_mode("speaking")

    def _tick(self) -> None:
        self.phase += 0.25
        mic_recent = time.monotonic() - getattr(self, "last_mic_at", 0.0) < 0.4
        if self.mode in ("thinking", "speaking", "idle") and not (
                self.mode == "thinking" and mic_recent):
            # Synthetic motion so the wave still moves without fresh samples.
            floor = 0.12 if self.mode == "thinking" else 0.05
            self.levels.append(floor)
            self.levels.pop(0)
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        colour = QColor(self.COLOURS.get(self.mode, "#4b5563"))
        painter.setPen(Qt.PenStyle.NoPen)
        width = self.width()
        height = self.height()
        count = len(self.levels)
        gap = 3
        bar = max(2.0, (width - gap * (count - 1)) / count)
        mid = height / 2
        import math

        for index, level in enumerate(self.levels):
            if self.mode in ("thinking", "idle") and level <= 0.0:
                level = 0.05
            wobble = 1.0
            if self.mode in ("thinking", "speaking"):
                wobble = 0.65 + 0.35 * abs(math.sin(self.phase + index * 0.35))
            amplitude = max(0.04, level * wobble) * (height * 0.46)
            x = index * (bar + gap)
            alpha = 0.35 + 0.65 * min(1.0, level * 2.2)
            color = QColor(colour)
            color.setAlphaF(min(1.0, alpha))
            painter.setBrush(color)
            painter.drawRoundedRect(QRectF(x, mid - amplitude, bar, amplitude * 2), bar / 2, bar / 2)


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
        # Native local voice (VOICE_TALKER=local): the same durable CPU
        # pipeline the browser client uses, without a browser or Haru.
        self._local_audio = None
        self._local_loading = False
        self._local_generation = ""
        self._local_browser = "desktop"
        self._local_backend = None
        self._qwen_audio = None
        self._kokoro_url = os.environ.get("LOKI_KOKORO_URL", "").rstrip("/")
        self._shared_qwen = os.environ.get("LOKI_SHARED_QWEN") == "1"
        if config.voice_talker == "local":
            from .backend_link import HttpBackend, Lfm3Audio, QwenAudio

            self._local_backend = HttpBackend(fast_readback=bool(self._kokoro_url))
            if self._kokoro_url:
                self._local_browser = "desktop-plan-d" if self._shared_qwen else "desktop-plan-c"
            elif os.environ.get("LOKI_LFM3_TTS") == "1":
                self._local_browser = "desktop-plan-b"
                self._qwen_audio = Lfm3Audio()
            elif os.environ.get("LOKI_QWEN_TTS") == "1":
                self._local_browser = "desktop-plan-c"
                self._qwen_audio = QwenAudio()
        # One Loki conversation per selected session, created lazily and
        # restored from persistent storage on selection.
        self.voice_histories: dict[str, list[dict[str, str]]] = {}
        self._selection_generation = 0
        self._list_signature: tuple[Any, ...] = ()
        self._session_poll_active = False
        self._session_poll_generation = 0
        self._session_notices: dict[str, dict[str, Any]] = {}
        self._session_updated: dict[str, int] = {}
        self._session_busy: dict[str, bool] = {}
        self._noticed_keys: set[tuple[str, str]] = set()
        self._pending_poll_active = False
        self._compact_combo_signature: tuple[Any, ...] = ()
        self._session_signature: tuple[Any, ...] | None = None
        self._assistant_live = False
        self._leak_retried = False
        self._last_assistant: dict[str, Message] = {}
        self._voice_retries = 0
        self._voice_retry_pending = False
        self._model_loading = False
        self._last_mic_at = 0.0
        self._spoken_notes: list[tuple[float, str]] = []
        self._mic_warned = False
        self._last_session_render: tuple[Session | None, list[Message]] = (None, [])
        self.settings = QSettings("opencode-voice-console", "voice-console")
        self._pinned = set()
        self._load_pins()
        try:
            heard = json.loads(str(self.settings.value("heard_replies", "{}") or "{}"))
            self._heard_replies: dict[str, str] = heard if isinstance(heard, dict) else {}
        except (TypeError, ValueError):
            self._heard_replies = {}
        # Armed only while the Push to talk mode owns the microphone.
        self._ptt_armed = False
        saved_mode = str(self.settings.value("voice_mode", "live"))
        self._voice_mode = "ptt" if saved_mode == "ptt" else "live"
        self._ptt_armed = self._voice_mode == "ptt"
        self._ptt_pending = False
        self._ptt_talking = False
        self._ptt_interrupted = False
        self._ptt_restore_focus = None
        self._ptt_filter_installed = False
        configured_voice = str(self.settings.value("voice_name", "") or "")
        self.voice_name = (
            configured_voice if configured_voice in VOICE_BY_ID else DEFAULT_VOICE
        )
        if self._engine_voices():
            chosen = str(self.settings.value("lfm3_voice", LFM3_DEFAULT_VOICE) or "")
            # Any language:gender the engine speaks is valid, not just the two
            # house voices — the voice lab may have chosen another accent.
            if chosen not in dict(LFM3_VOICES) and not is_lfm3_voice(chosen):
                chosen = LFM3_DEFAULT_VOICE
            self._qwen_audio.voice = chosen
            self.voice_name = lfm3_persona(self._qwen_audio.voice)
        # Plan B's accent is independent of the conversation language.
        self.voice_lang = "b" if self._engine_voices() else voice_option(self.voice_name).lang
        try:
            saved_speed = float(self.settings.value("voice_speed", DEFAULT_SPEED))
        except (TypeError, ValueError):
            saved_speed = DEFAULT_SPEED
        self.voice_speed = max(0.5, min(2.0, saved_speed))
        self._voice_switching = False
        self._voice_restart_after_switch = False
        self._previewing = False
        self._preview_process: subprocess.Popen[bytes] | None = None
        self._voice_lab = None
        self.hex_mic_busy = False
        self.manual_muted = False
        self._hex_stop = threading.Event()
        self._hex_watcher = MicrophoneWatcher(
            self.ui_events, self._hex_stop, other_apps=True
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
        # Haru acknowledges by itself; its talker only reads the gist of each
        # finished OpenCode reply aloud through the speech server.
        self.coordinator: TurnCoordinator | None = None
        if self.config.voice_talker in ("convfill", "haru"):
            self.coordinator = TurnCoordinator(
                self.client,
                HaruReadbackTalker(
                    self.config.haru_readback_url,
                    self.config.haru_readback_voice,
                )
                if self.config.voice_talker == "haru"
                else TalkerClient(self.config.convfill_url),
                first_filler_ms=self.config.convfill_first_filler_ms,
                repeat_filler_ms=self.config.convfill_repeat_filler_ms,
                progress_relay=self.config.convfill_progress_relay,
                ui_events=self.ui_events,
            )
        self._stats_poller = None
        if self.config.voice_talker != "haru":
            # Plan B speaks through llama-server on :8082; the V1 badge read
            # the old voice service, which shows nothing here.
            chat = os.environ.get("LOKI_CHAT_URL", "")
            if chat and ":18081" not in chat:
                # A private voice brain reports its own tokens/second.
                engine_stats = chat
            else:
                engine_stats = ({"Lfm3Audio": "http://127.0.0.1:8082",
                                 "QwenAudio": "http://127.0.0.1:8081"}
                                .get(type(self._qwen_audio).__name__))
            self._stats_poller = VoiceStatsPoller(
                self.stats_events,
                self._stats_stop,
                llm_url=engine_stats or self.config.voice_llm_url,
                unit=self.config.voice_model_unit,
            )
        self._haru_seed = HARU_SEED
        self._haru_gender = ""
        self._haru_unloaded = False
        self._haru_unloading = False
        self._haru_greeted = False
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
        if self.config.voice_talker == "haru":
            self._haru_state_timer = QTimer(self)
            self._haru_state_timer.timeout.connect(self._refresh_haru_state)
            self._haru_state_timer.start(1500)
            self._refresh_haru_state()
        self._set_voice_state(False)
        self._update_mute_buttons()
        self.refresh_sessions()
        self._hex_watcher.start()
        if self._stats_poller is not None:
            self._stats_poller.start()
        self._start_ptt_watcher()
        QTimer.singleShot(1500, self._warm_engines)
        QTimer.singleShot(4000, self._clean_debug_data)

    # -- layout -----------------------------------------------------

    def _build_ui(self) -> None:
        root = QSplitter(Qt.Orientation.Horizontal)
        root.setChildrenCollapsible(False)
        root.setHandleWidth(6)

        left = QWidget()
        left.setMinimumWidth(170)
        left.setMaximumWidth(520)
        left_layout = QVBoxLayout(left)
        left_layout.setContentsMargins(10, 10, 10, 10)
        left_layout.setSpacing(8)
        title = QLabel("Sessions")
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

        self.session_combo = QComboBox()
        self.session_combo.setToolTip("Selected session")
        self.session_combo.setPlaceholderText("Select session")
        self.session_combo.setMinimumWidth(0)
        self.session_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.session_combo.setMinimumContentsLength(6)
        self.session_combo.activated.connect(
            lambda index: self._activate_session_item(self.session_combo, index))
        left_layout.addWidget(self.session_combo)

        self.list = QListWidget()
        self.list.setMinimumWidth(0)
        self.list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.list.setAlternatingRowColors(False)
        self.list.setWordWrap(False)
        self.list.itemSelectionChanged.connect(self._on_selection)
        left_layout.addWidget(self.list, 1)

        refresh = QPushButton("Refresh")
        refresh.clicked.connect(self.refresh_sessions)
        self.next_answer = QPushButton("Next answer")
        self.next_answer.setToolTip(
            "Jump to the next session that has an answer or needs your answer "
            "(Ctrl+Shift+U)")
        self.next_answer.clicked.connect(self._next_notice)
        self.next_answer.setEnabled(False)
        actions = QHBoxLayout()
        actions.addWidget(refresh)
        actions.addWidget(self.next_answer)
        left_layout.addLayout(actions)

        right = QWidget()
        right.setMinimumWidth(420)
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(12, 10, 12, 10)
        right_layout.setSpacing(8)

        self.header = QLabel("No session selected")
        self.header.setWordWrap(True)
        self.header.setStyleSheet("font-size: 17px; font-weight: 600;")

        self.meta = QLabel("")
        self.meta.setWordWrap(True)
        self.meta.setStyleSheet("color: #9ca3af;")

        titles = QVBoxLayout()
        titles.setContentsMargins(0, 0, 0, 0)
        titles.setSpacing(2)
        titles.addWidget(self.header)
        titles.addWidget(self.meta)
        from .engine_panel import EngineStrip

        head = QHBoxLayout()
        head.setSpacing(16)
        head.addLayout(titles, 1)
        self.engine_strip = EngineStrip(on_open=self.show_engines)
        engine_row = QHBoxLayout()
        engine_row.setContentsMargins(0, 2, 0, 2)
        engine_row.addStretch(1)
        engine_row.addWidget(self.engine_strip)

        panes = QSplitter(Qt.Orientation.Vertical)
        panes.setChildrenCollapsible(False)
        panes.setHandleWidth(6)

        session_box = QGroupBox("Session activity")
        session_layout = QVBoxLayout(session_box)
        self.session_view = QTextBrowser()
        self.session_view.setOpenExternalLinks(False)
        session_layout.addWidget(self.session_view)
        session_box.hide()
        self._session_box = session_box

        voice_box = QGroupBox("Conversation")
        voice_layout = QVBoxLayout(voice_box)

        self.pending_box = QGroupBox("Waiting for your answer")
        pending_layout = QVBoxLayout(self.pending_box)
        self.pending_label = QLabel("")
        self.pending_label.setWordWrap(True)
        self.pending_answer = QLineEdit()
        self.pending_answer.setPlaceholderText("Answer this exact request…")
        self.pending_send = QPushButton("Answer this request")
        self.pending_send.clicked.connect(self._answer_pending)
        self.pending_choices_box = QWidget()
        self.pending_choices = QHBoxLayout(self.pending_choices_box)
        self.pending_choices.setContentsMargins(0, 0, 0, 0)
        self.pending_choices.setSpacing(6)
        self.pending_choices_box.hide()
        pending_row = QHBoxLayout()
        pending_row.addWidget(self.pending_answer, 1)
        pending_row.addWidget(self.pending_send)
        pending_layout.addWidget(self.pending_label)
        pending_layout.addWidget(self.pending_choices_box)
        pending_layout.addLayout(pending_row)
        self.pending_box.hide()
        voice_layout.addWidget(self.pending_box)

        self.voice_view = QTextBrowser()
        self.voice_view.setOpenExternalLinks(False)
        self.voice_view.verticalScrollBar().rangeChanged.connect(self._on_thread_range)
        self.voice_view.verticalScrollBar().actionTriggered.connect(self._on_thread_user_action)
        # The stretch only takes space the thread does not need: a short
        # conversation leaves it at the composer, a long one fills the pane.
        voice_layout.addStretch(1)
        voice_layout.addWidget(self.voice_view, 100)

        self.composer = QLineEdit()
        self.composer.setPlaceholderText("Talk to Loki or type here…")
        self.composer.returnPressed.connect(self._send_typed)
        self.route_combo = QComboBox()
        self.route_combo.addItem("Conversation · auto route", "chat")
        self.route_combo.addItem("Ask worker to act", "action")
        self.composer_send = QPushButton("Send")
        self.composer_send.clicked.connect(self._send_typed)
        compose_row = QHBoxLayout()
        compose_row.addWidget(self.composer, 1)
        compose_row.addWidget(self.route_combo)
        compose_row.addWidget(self.composer_send)
        voice_layout.addLayout(compose_row)

        self.latest_btn = QPushButton("Latest ↓")
        self.latest_btn.setToolTip("Jump to the newest conversation entry")
        self.latest_btn.clicked.connect(
            lambda: self.voice_view.verticalScrollBar().setValue(
                self.voice_view.verticalScrollBar().maximum())
        )
        thread_head = QHBoxLayout()
        thread_head.addStretch(1)
        thread_head.addWidget(self.latest_btn)
        voice_layout.insertLayout(1, thread_head)

        panes.addWidget(voice_box)
        panes.addWidget(session_box)
        panes.setSizes([560, 0])
        self._panes = panes
        self.activity_toggle = QPushButton("Session activity")
        self.activity_toggle.setCheckable(True)
        self.activity_toggle.setChecked(False)
        self.activity_toggle.toggled.connect(self._toggle_activity)

        # Off / Live / Push to talk: the microphone mode is explicit.
        self.voice_off_btn = QPushButton("Off")
        self.voice_off_btn.setToolTip("Release the microphone; accepted work continues")
        self.voice_off_btn.clicked.connect(self.stop_voice)
        self.voice_live_btn = QPushButton("Live")
        self.voice_live_btn.setToolTip("Listen continuously, ending turns on silence")
        self.voice_live_btn.clicked.connect(lambda: self.start_voice(mode="live"))
        from .ptt_button import PushToTalkButton

        self.voice_ptt_btn = PushToTalkButton()
        self.voice_ptt_btn.chosen.connect(lambda: self.start_voice(mode="ptt"))
        self.voice_ptt_btn.hold_started.connect(self._push_start)
        self.voice_ptt_btn.hold_ended.connect(self._push_stop)
        self.start_voice_btn = self.voice_live_btn  # older code paths keep working
        self.stop_voice_btn = QPushButton("Stop")
        self.stop_voice_btn.clicked.connect(self.stop_voice)
        self.end_voice_btn = QPushButton("End voice")
        self.end_voice_btn.setToolTip("Release the microphone; accepted work continues")
        self.end_voice_btn.clicked.connect(self.stop_voice)
        self.finish_btn = QPushButton("Send now")
        self.finish_btn.setEnabled(False)
        self.finish_btn.setToolTip("Send what you have said so far, without waiting for silence")
        self.finish_btn.clicked.connect(self._finish_speaking)
        self.hush_btn = QPushButton("Stop talking")
        self.hush_btn.setToolTip("Silence Loki now without cancelling work")
        self.hush_btn.clicked.connect(self._hush_voice)
        self.mute_btn = QPushButton("Mute")
        self.mute_btn.clicked.connect(self.toggle_mute)
        self.voice_combo = QComboBox()
        self.voice_combo.setToolTip(
            "Kokoro voice. Changing it restarts the voice service when Loki is awake."
        )
        if self._engine_voices():
            for voice_id, label in LFM3_VOICES:
                self.voice_combo.addItem(label, voice_id)
            engine_voice = str(getattr(self._qwen_audio, "voice", "") or "")
            if engine_voice and engine_voice not in dict(LFM3_VOICES):
                # A voice-lab choice outside the two house voices still shows.
                self.voice_combo.addItem(lfm3_voice_label(engine_voice), engine_voice)
            self.voice_combo.setToolTip("Engine voice. Changes the accent now; no restart.")
        else:
            for option in VOICE_OPTIONS:
                self.voice_combo.addItem(option.label, option.id)
        # Size to the longest name rather than a fixed width; short labels like
        # "Luna" and "Loki" should not reserve a 200 px box.
        metrics = self.voice_combo.fontMetrics()
        widest = max(metrics.horizontalAdvance(self.voice_combo.itemText(i))
                     for i in range(self.voice_combo.count()))
        self.voice_combo.setMinimumWidth(max(88, widest + 44))
        self.voice_combo.currentIndexChanged.connect(self._on_voice_combo)
        self.speed_combo = QComboBox()
        synth = self._synth_name()
        self.speed_combo.setToolTip(f"{synth} speaking speed")
        self.speed_combo.setMinimumWidth(72)
        for speed in SPEED_OPTIONS:
            self.speed_combo.addItem(speed_label(speed), speed)
        self.speed_combo.currentIndexChanged.connect(self._on_speed_combo)
        self.preview_btn = QPushButton("Preview")
        self.preview_btn.setToolTip(f"Hear the selected {synth} voice and speed")
        self.preview_btn.clicked.connect(lambda: self._preview_voice(self.voice_name))
        self.lab_btn = QPushButton("Voices & accents")
        self.lab_btn.setToolTip(
            "Hear every LFM3-Audio accent on one phrase and choose the live voice"
        )
        self.lab_btn.clicked.connect(self._open_voice_lab)
        self.engines_btn = QPushButton("Engines")
        self.engines_btn.setToolTip("See what the app needs, and load, reload or stop it")
        self.engines_btn.clicked.connect(self.show_engines)
        self.compact_btn = QPushButton("Compact")
        self.compact_btn.clicked.connect(lambda: self.set_compact(True))
        self.theme_btn = QPushButton("Light")
        self.theme_btn.clicked.connect(self.toggle_theme)
        self.stats_label = QLabel("–")
        self.stats_label.setToolTip("Voice model stats")
        self.voice_status = QLabel("Voice idle")
        self.voice_status.setStyleSheet("color: #9ca3af;")

        # One bar, three groups: microphone control, voice choice, window.
        # Grouping is what makes it readable; the buttons themselves are the
        # same handlers as before.
        self.voice_off_btn.setObjectName("model")
        self.voice_live_btn.setObjectName("model")
        self.voice_ptt_btn.setObjectName("model")
        transport = self._group(self.voice_off_btn, self.voice_live_btn,
                                self.voice_ptt_btn,
                                self.mute_btn, self.finish_btn,
                                self.hush_btn, self.end_voice_btn)
        voice_pick = self._group(self.voice_combo, self.speed_combo, self.preview_btn,
                                 self.lab_btn)
        self.engines_btn.hide()
        window = self._group(self.compact_btn, self.theme_btn, self.activity_toggle)
        transport_row = QHBoxLayout()
        transport_row.setSpacing(10)
        transport_row.addWidget(transport)
        transport_row.addStretch(1)

        voice_row = QHBoxLayout()
        voice_row.setSpacing(10)
        voice_row.addWidget(voice_pick)
        voice_row.addStretch(1)
        voice_row.addWidget(self.voice_status)
        voice_row.addWidget(window)

        status_row = QHBoxLayout()
        status_row.setSpacing(10)
        self.worker_status = QLabel("Worker unknown")
        self.worker_status.setStyleSheet("color: #9ca3af;")
        self.activity_status = QLabel("Ready")
        self.activity_status.setStyleSheet("color: #9ca3af;")
        for label in (self.worker_status, self.activity_status):
            label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        status_row.addWidget(self.worker_status, 3)
        status_row.addWidget(self.activity_status, 2)
        if self.config.voice_talker == "haru":
            head.addWidget(self._build_haru_bar(), 0, Qt.AlignmentFlag.AlignTop)
        right_layout.addLayout(head)
        right_layout.addLayout(engine_row)
        right_layout.addLayout(transport_row)
        right_layout.addLayout(voice_row)
        right_layout.addLayout(status_row)
        wave_row = QHBoxLayout()
        wave_row.setSpacing(10)
        self.wave = WaveMeter()
        self.wave.setFixedWidth(170)
        self.utterances = UtteranceStrip()
        self.wave_status = QLabel("Voice off")
        self.wave_status.setStyleSheet("color: #9ca3af;")
        wave_row.addWidget(self.wave, 0)
        wave_row.addWidget(self.utterances, 1)
        wave_row.addWidget(self.wave_status, 0, Qt.AlignmentFlag.AlignVCenter)
        right_layout.addLayout(wave_row)
        right_layout.addWidget(panes, 1)

        root.addWidget(left)
        root.addWidget(right)
        root.setStretchFactor(0, 0)
        root.setStretchFactor(1, 1)
        root.setSizes([260, 920])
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

    def _refresh_local_pending(self) -> None:
        if not self.active_id or self._local_backend is None:
            self.pending_box.hide()
            return
        if self._pending_poll_active:
            return
        self._pending_poll_active = True
        session_id = self.active_id
        generation = self._selection_generation
        backend = self._local_backend

        def fetch() -> None:
            try:
                data = backend.state(session_id)
            except Exception:
                data = None
            self.ui_events.put({"type": "pending_snapshot", "generation": generation, "data": data})

        threading.Thread(target=fetch, name="loki-pending-poll", daemon=True).start()

    WORKER_STATE_LABELS = {
        "ready": "Worker ready",
        "busy": "Worker active",
        "unavailable": "Worker unavailable",
        "blocked": "Worker blocked",
    }

    def _apply_local_pending(self, data: dict) -> None:
        rows = list(data.get("history") or [])
        pending = list(data.get("pending") or [])
        worker = data.get("worker") if isinstance(data.get("worker"), dict) else {}
        state = str(worker.get("state") or "").strip().lower()
        model = worker.get("model") or ""
        reason = str(worker.get("reason") or "").strip()
        if pending:
            label = "Awaiting your answer"
        elif any(row.get("state") == "uncertain" for row in rows):
            label = "Worker receipt uncertain · not retried"
        else:
            label = self.WORKER_STATE_LABELS.get(state, "Worker active" if data.get("busy") else "Worker idle")
            if model:
                label += " · " + (model[:29] + "…" if len(model) > 30 else model)
        self.worker_status.setText(label)
        self.worker_status.setToolTip("\n".join(filter(None, (model, reason))))
        messages = data.get("messages") or []
        self._render_local_history(rows, messages)
        signature = hashlib.sha256(json.dumps(
            [[m.get("role"), m.get("text")] for m in messages]).encode()).hexdigest()
        if signature != getattr(self, "_worker_sig", None):
            self._worker_sig = signature
            self.session_view.setHtml("".join(
                f"<p><b>{html.escape(str(m.get('role')))}</b><br>{html.escape(str(m.get('text'))[:1200])}</p>"
                for m in messages) or "<p>No recent session messages.</p>")
        if not pending:
            self._pending_prompt = None
            self._pending_prompt_id = None
            self.pending_box.hide()
            self._clear_pending_choices()
            self._update_notice_ui()
            return
        if len(pending) != 1:
            self._pending_prompt = None
            self._pending_prompt_id = None
            self.pending_label.setText(
                f"{len(pending)} requests are waiting in this session. "
                "Answer them in OpenCode on screen.")
            self.pending_choices_box.hide()
            self.pending_answer.setEnabled(False)
            self.pending_send.setEnabled(False)
            self.pending_box.show()
            self._update_notice_ui()
            return
        prompt = pending[0]
        self._pending_prompt = {
            "id": prompt["id"], "fingerprint": prompt["fingerprint"]}
        identity = (prompt["id"], prompt["fingerprint"])
        if getattr(self, "_pending_prompt_id", None) != identity:
            self._pending_prompt_id = identity
            spoken = prompt.get("spoken") or "A request is waiting."
            self.pending_answer.clear()
            self.pending_label.setText(spoken)
            answerable = is_voice_answerable(prompt)
            self.pending_answer.setEnabled(answerable)
            self.pending_send.setEnabled(answerable)
            if not answerable:
                self.pending_answer.setPlaceholderText(
                    "This form has several fields; answer it in OpenCode.")
            else:
                self.pending_answer.setPlaceholderText(
                    "Answer this exact request…")
            self._render_pending_choices(prompt)
            self.pending_box.show()
            if self.voice is not None and self.voice.running and not self.muted:
                self._speak_text(spoken)
        self._update_notice_ui()

    def _session_history_html(self, messages) -> str:
        """Readable session history when no Loki voice turn exists yet.

        The journal only holds turns Loki submitted. A session worked in
        OpenCode still has real messages; show them in the main conversation
        instead of the empty "Start voice and talk" state.
        """
        dark = self.dark
        page = "#080808" if dark else "#f1f2f4"
        ink = "#e8e8e8" if dark else "#151515"
        muted = "#8b8b8b" if dark else "#6b6b6b"
        you_bg = "#202020" if dark else "#ffffff"
        you_border = "#3d3d3d" if dark else "#c9ccd2"
        reply_bg = "#2a2a2a" if dark else "#e6edf8"
        blocks = [
            f"<body style='background:{page};color:{ink}'>",
            f"<p style='color:{muted};font-size:11px'>Recent session history</p>",
        ]
        for message in messages[-8:]:
            role = str(message.get("role") or "").strip().lower()
            text = str(message.get("text") or "").strip()
            if not text:
                continue
            body = html.escape(text[:4000]).replace("\n", "<br>")
            if role == "user":
                blocks.append(
                    f"<table width='100%' cellspacing='0' cellpadding='9' bgcolor='{you_bg}'>"
                    f"<tr><td style='border:1px solid {you_border}'>{body}</td></tr></table>")
            else:
                label = "Worker" if role == "assistant" else role.title()
                blocks.append(
                    f"<p style='margin:8px 0 3px 0;color:{muted};font-size:11px'>"
                    f"{html.escape(label)}</p>"
                    f"<table width='100%' cellspacing='0' cellpadding='9' bgcolor='{reply_bg}'>"
                    f"<tr><td style='padding:9px'>{body}</td></tr></table>")
        blocks.append("</body>")
        return "".join(blocks)

    def _render_local_history(self, rows, messages=None) -> None:
        messages = list(messages or [])
        if not rows and messages:
            signature = (self.dark, "session", json.dumps(
                [[m.get("role"), m.get("text")] for m in messages]))
            if signature == getattr(self, "_local_history_sig", None):
                return
            self._local_history_sig = signature
            bar = self.voice_view.verticalScrollBar()
            position = bar.value()
            if not getattr(self, "_user_scrolled_up", False):
                position = -1
            self._conversation_rows = []
            self.voice_view.setHtml(self._session_history_html(messages))
            QTimer.singleShot(0, self._anchor_conversation_bottom)
            self.latest_btn.setVisible(self.voice_view.verticalScrollBar().maximum() > 0)
            if position >= 0:
                bar.setValue(position)
            QTimer.singleShot(0, lambda: self._settle_thread_scroll(position))
            return
        signature = (self.dark, json.dumps(
            [[r["id"], r["state"], r.get("result", "")] for r in rows[-40:]]
        ))
        if signature == getattr(self, "_local_history_sig", None):
            return
        self._local_history_sig = signature
        bar = self.voice_view.verticalScrollBar()
        position = bar.value()
        if not getattr(self, "_user_scrolled_up", False):
            position = -1  # follow the newest entry
        self._conversation_rows = list(rows)
        self.voice_view.setHtml(self._conversation_html(rows))
        QTimer.singleShot(0, self._anchor_conversation_bottom)
        self.latest_btn.setVisible(self.voice_view.verticalScrollBar().maximum() > 0)
        if position >= 0:
            bar.setValue(position)
        QTimer.singleShot(0, lambda: self._settle_thread_scroll(position))

    def _anchor_conversation_bottom(self) -> None:
        """Short chats grow upward from the composer, not from the header."""
        rows = getattr(self, "_conversation_rows", None)
        if not rows:
            return
        height = int(self.voice_view.document().size().height()) + 18
        if height < self.voice_view.viewport().height():
            self.voice_view.setMaximumHeight(height)
        else:
            self.voice_view.setMaximumHeight(16777215)

    def _conversation_html(self, rows, *, spacer: int = 0) -> str:
        """Chat-style cards: who spoke, when, and the state as a coloured chip."""
        dark = self.dark
        page = "#080808" if dark else "#f1f2f4"
        you_bg = "#202020" if dark else "#ffffff"
        you_border = "#3d3d3d" if dark else "#c9ccd2"
        reply_bg = "#2a2a2a" if dark else "#e6edf8"
        muted = "#8b8b8b" if dark else "#6b6b6b"
        ink = "#e8e8e8" if dark else "#151515"
        chips = {
            "done": ("#34d399", "done"),
            "accepted": ("#fbbf24", "accepted"),
            "queued": ("#fbbf24", "queued"),
            "running": ("#fbbf24", "working"),
            "conversing": ("#60a5fa", "thinking"),
            "error": ("#f87171", "failed"),
            "uncertain": ("#f87171", "unconfirmed"),
            "ambiguous": ("#94a3b8", "unclear"),
            "cancelled": ("#94a3b8", "cancelled"),
        }
        blocks = [f"<body style='background:{page};color:{ink}'>"]
        if spacer > 0:
            blocks.append(f"<div style='height:{spacer}px'></div>")
        if not rows:
            blocks.append(f"<p style='color:{muted}'><i>Start voice and talk, or type below.</i></p>")
        newest = rows[-1]["id"] if rows else None
        for row in rows[-40:]:
            action = row["route"] == "action"
            stored = str(row.get("voice") or DEFAULT_VOICE)
            if ":" in stored:  # Plan B stores "lang:gender"
                stored = lfm3_persona(stored)
            name = "Worker" if action else voice_option(stored).label
            speaker = "You → worker" if action else "You"
            when = ""
            try:
                when = time.strftime("%H:%M", time.localtime(float(row.get("created_at") or 0)))
            except (TypeError, ValueError):
                pass
            state = row["state"]
            colour, label = chips.get(state, (muted, state))
            if state in ("error", "uncertain", "ambiguous") and row["id"] != newest:
                colour, label = muted, f"{label} (earlier)"
            head = f"<span style='color:{muted};font-size:11px'>{html.escape(speaker)}"
            if when:
                head += f" · {when}"
            head += "</span>"
            blocks.append(f"<p style='margin:10px 0 3px 0'>{head}</p>")
            blocks.append(
                f"<table width='100%' cellspacing='0' cellpadding='9' bgcolor='{you_bg}'>"
                f"<tr><td style='border:1px solid {you_border}'>{html.escape(row['text'])}</td></tr></table>")
            if row.get("result") and state != "conversing":
                blocks.append(
                    f"<p style='margin:8px 0 3px 0'><span style='color:{muted};font-size:11px'>"
                    f"{html.escape(name)}</span> <span style='color:{colour};font-size:11px'>· {label}</span></p>")
                blocks.append(
                    f"<table width='100%' cellspacing='0' cellpadding='0' bgcolor='{reply_bg}'>"
                    f"<tr><td width='4' bgcolor='{colour}'></td>"
                    f"<td style='padding:9px'>{html.escape(row['result'])}</td></tr></table>")
            elif action:
                blocks.append(
                    f"<p style='margin:6px 0 0 2px'><span style='color:{colour};font-size:11px'>{label}</span></p>")
        for when, note in getattr(self, "_spoken_notes", [])[-3:]:
            stamp = time.strftime("%H:%M", time.localtime(when))
            blocks.append(
                f"<p style='margin:6px 0 0 2px;color:{muted};font-size:11px'>"
                f"Spoken {stamp} · “{html.escape(note)}”</p>")
        blocks.append("</body>")
        return "".join(blocks)

    def _force_thread_bottom(self) -> None:
        self._user_scrolled_up = False
        for delay in (0, 60, 250):
            QTimer.singleShot(delay, self._snap_thread_bottom)

    def _snap_thread_bottom(self) -> None:
        if getattr(self, "_user_scrolled_up", False):
            return
        bar = self.voice_view.verticalScrollBar()
        bar.setValue(bar.maximum())

    def _settle_thread_scroll(self, position: int) -> None:
        bar = self.voice_view.verticalScrollBar()
        if getattr(self, "_user_scrolled_up", False):
            if position >= 0:
                bar.setValue(min(position, bar.maximum()))
        else:
            bar.setValue(bar.maximum())

    def _on_thread_range(self, _minimum: int, maximum: int) -> None:
        # Content grew (new message, or layout finishing). Follow the end
        # unless the reader deliberately scrolled up. A short conversation has
        # nothing to jump to, so the hint is hidden rather than left floating.
        self.latest_btn.setVisible(maximum > 0)
        if not getattr(self, "_user_scrolled_up", False):
            self.voice_view.verticalScrollBar().setValue(maximum)

    def _on_thread_user_action(self, _action: int) -> None:
        def after() -> None:
            bar = self.voice_view.verticalScrollBar()
            self._user_scrolled_up = bar.value() < bar.maximum() - 48
        QTimer.singleShot(0, after)

    def _toggle_activity(self, shown: bool) -> None:
        self._session_box.setVisible(shown)
        if shown:
            self._panes.setSizes([420, 160])
        else:
            self._panes.setSizes([560, 0])

    def _finish_speaking(self) -> None:
        if getattr(self.voice, "can_finish", False):
            self.finish_btn.setEnabled(False)
            self.voice.finish_now()
            self._set_voice_status("Transcribing…")

    def _hush_voice(self) -> None:
        if self.voice is not None:
            self.voice.cancel_response()
        self._set_voice_status(("Push to talk · hold Meta+Alt" if self._ptt_armed else "Listening")
                               if self.voice else "Voice idle")

    # -- push to talk ---------------------------------------------
    def _toggle_ptt(self) -> None:
        """A click arms or disarms push to talk; the choice is remembered."""
        self._ptt_armed = not self._ptt_armed
        self.settings.setValue("push_to_talk", "1" if self._ptt_armed else "0")
        self._update_ptt_ui()
        self._set_voice_status(
            "Push to talk on · hold Meta+Alt" if self._ptt_armed
            else "Push to talk off · normal listening")

    def _ptt_buttons(self) -> tuple:
        return (self.voice_ptt_btn, self.compact_mode.get("ptt"))

    def _begin_talking_guard(self) -> None:
        """While the mic is held open, typing must not land in the app."""
        app = QApplication.instance()
        focused = app.focusWidget() if app is not None else None
        self._ptt_talking = True
        if isinstance(focused, (QLineEdit, QTextEdit, QPlainTextEdit, QComboBox)):
            self._ptt_restore_focus = focused
            focused.clearFocus()
        else:
            self._ptt_restore_focus = None
        if app is not None and not getattr(self, "_ptt_filter_installed", False):
            app.installEventFilter(self)
            self._ptt_filter_installed = True

    def _end_talking_guard(self) -> None:
        self._ptt_talking = False
        focused = getattr(self, "_ptt_restore_focus", None)
        self._ptt_restore_focus = None
        if focused is not None:
            QTimer.singleShot(0, focused.setFocus)

    def _push_start(self) -> None:
        if self.muted:
            for button in self._ptt_buttons():
                if button is not None:
                    button.end_talking()
            self._set_voice_status("Muted · press Mute to talk", error=True)
            return
        if self.voice is None or not getattr(self.voice, "running", False):
            # Push to talk is an explicit request: bring voice up, then talk.
            self._ptt_pending = True
            self._set_voice_status("Starting voice for push to talk…")
            self._log_ptt("hold with voice off; starting voice")
            if not getattr(self, "_model_loading", False) and not self._voice_retry_pending:
                self.start_voice()
            return
        # Both views show the same state, whichever control started the turn.
        self._ptt_interrupted = False
        self._begin_talking_guard()
        self._set_voice_status("Release to send")
        for button in self._ptt_buttons():
            if button is not None:
                button.begin_talking()
        if hasattr(self.voice, "push_start"):
            self.voice.push_start()

    def _push_stop(self) -> None:
        self._end_talking_guard()
        if getattr(self, "_ptt_pending", False):
            self._ptt_pending = False
            self._log_ptt("released before voice was ready")
        for button in self._ptt_buttons():
            if button is not None:
                button.end_talking()
        if self.voice is not None and hasattr(self.voice, "push_stop"):
            self.voice.push_stop()

    def _resume_pending_ptt(self) -> None:
        """A Super hold arrived while voice was still starting: talk now."""
        if getattr(self, "_ptt_pending", False) and self.voice is not None:
            self._ptt_pending = False
            self._log_ptt("voice ready; starting the held turn")
            self._push_start()

    def _log_ptt(self, message: str) -> None:
        print(f"[ptt] {message}", file=sys.stderr, flush=True)

    def _start_ptt_watcher(self) -> str:
        """Watch the push-to-talk key even when the window is not focused."""
        if getattr(self, "_ptt_watcher", None) is not None:
            return ""
        from .push_to_talk import PTT_LABEL, SuperWatcher

        self._ptt_events: "queue.Queue[dict]" = queue.Queue()
        self._ptt_watcher = SuperWatcher(self._ptt_events)
        self._ptt_watcher.start()
        self._log_ptt(f"watching {PTT_LABEL}")
        self._ptt_timer = QTimer(self)
        self._ptt_timer.timeout.connect(self._drain_ptt)
        self._ptt_timer.start(60)
        return ""

    def _drain_ptt(self) -> None:
        while True:
            try:
                event = self._ptt_events.get_nowait()
            except queue.Empty:
                return
            kind = event.get("type")
            if kind == "ptt_start":
                self._log_ptt(f"meta+alt held (armed={self._ptt_armed})")
                if self._ptt_armed or self._voice_mode == "ptt":
                    self._push_start()
            elif kind == "ptt_stop":
                self._log_ptt("meta+alt released")
                if ((self._ptt_armed or self._voice_mode == "ptt")
                        and (self._ptt_talking or self._ptt_pending)):
                    self._push_stop()
            elif kind == "ptt_unavailable":
                self._ptt_watcher = None
                self._set_voice_status(
                    f"Meta+Alt unavailable: {event.get('text')}", error=True)
                self.voice_ptt_btn.setToolTip(
                    "Meta+Alt could not be read; the button still works.\n"
                    + str(event.get("text")))


    def _local_ready(self) -> bool:
        if self._local_backend is None:
            self._status("Local mode is not enabled.", error=True)
            return False
        if not self.active_id:
            self._status("Select a session first.", error=True)
            return False
        if not self._local_generation:
            self._bind_local_session()
        return bool(self._local_generation)

    def _save_heard_replies(self) -> None:
        try:
            self.settings.setValue("heard_replies", json.dumps(self._heard_replies))
        except (TypeError, ValueError):
            pass

    @staticmethod
    def _text_heard_key(text: str) -> str:
        return "text:" + hashlib.sha256(
            " ".join(str(text or "").split()).encode()).hexdigest()[:16]

    def _remember_heard_text(self, session_id: str, text: str) -> None:
        if not session_id or not text.strip():
            return
        self._heard_replies[session_id] = self._text_heard_key(text)
        self._save_heard_replies()

    def _mark_latest_assistant_heard(self, session_id: str) -> None:
        if not session_id:
            return
        message = self._last_assistant.get(session_id)
        if message is None:
            for candidate in reversed(getattr(self, "_active_messages", [])):
                if candidate.role == "assistant" and candidate.text.strip():
                    message = candidate
                    break
        if message is None:
            return
        self._heard_replies[session_id] = (
            message.id or self._text_heard_key(message.text))
        self._save_heard_replies()

    def _session_has_pending(self, session_id: str) -> bool:
        if not session_id:
            return False
        try:
            if self._local_backend is not None:
                return bool(self._local_backend.pending(session_id))
            return bool(self.client.pending_prompts(session_id))
        except Exception:
            return False

    def _speak_latest_unheard(self, session: Session) -> None:
        """Read the newest answer when arriving at a session.

        The compact view is the orchestrator: switching back should play the
        answer that has not been heard, not require asking for a summary.
        """
        if self.config.voice_talker != "local":
            return
        if self.voice is None or not self.voice.running or self.muted:
            return
        if self._session_has_pending(session.id):
            # The pending question is the thing to hear; the answer can wait.
            return
        message = None
        for candidate in reversed(getattr(self, "_active_messages", [])):
            if candidate.role == "assistant" and candidate.text.strip():
                message = candidate
                break
        if message is None:
            message = self._last_assistant.get(session.id)
        if message is None or not message.text.strip():
            return
        text = " ".join(message.text.split())
        text_key = self._text_heard_key(text)
        heard = self._heard_replies.get(session.id)
        if heard == (message.id or text_key) or heard == text_key:
            return
        spoken = sanitize_for_speech(text)
        if not spoken:
            return
        self._speak_text(f"Answer in {session.title}: {spoken[:1200]}")
        self._heard_replies[session.id] = message.id or text_key
        self._save_heard_replies()
        self._status(f"Reading latest answer in {session.title}…")

    def _speak_text(self, text: str) -> None:
        if not text or self.voice is None or self.muted:
            return
        import threading

        threading.Thread(target=self.voice._say, args=(text,), daemon=True).start()

    def _send_typed(self) -> None:
        text = self.composer.text().strip()
        if not text or not self._local_ready():
            return
        import uuid

        self.composer.clear()
        self._append_voice("user", text)
        route = self.route_combo.currentData() or "chat"
        payload = {"browser": self._local_browser, "session": self.active_id,
                   "generation": self._local_generation,
                   "turn_id": "ui-" + uuid.uuid4().hex, "text": text, "route": route,
                   "voice": self.voice_name}
        try:
            turn = self._local_backend.submit(**payload)
        except Exception as exc:
            self._status(str(exc), error=True)
            return
        self._set_voice_status("Thinking…")
        self.activity_status.setText(turn.get("state") or "submitted")
        if isinstance(self.voice, LocalVoice) and self.voice.running:
            self.voice.watch_turn(payload["session"], turn)
            return

        def watch() -> None:
            import time

            for _ in range(600):
                time.sleep(.8)
                try:
                    if payload["session"] != self.active_id:
                        return
                    row = next((r for r in self._local_backend.history(payload["session"])
                                if r["id"] == turn["id"]), None)
                except Exception:
                    continue
                if row is None:
                    continue
                if row["state"] in ("done", "answered") and row.get("result"):
                    text_out = row["result"]
                    if row.get("route") == "action" and row["state"] == "done":
                        text_out = self._local_backend.gist(payload["session"], turn["id"], text_out)
                    self.ui_events.put({"type": "local_result", "text": text_out, "session": payload["session"],
                                        "voice": row.get("voice") if row["route"] == "chat" else None})
                    return
                if row["state"] in ("error", "uncertain", "ambiguous"):
                    self.ui_events.put({"type": "local_error", "session": payload["session"],
                                        "text": row.get("result") or row["state"]})
                    return

        import threading

        threading.Thread(target=watch, daemon=True).start()

    def _clear_pending_choices(self) -> None:
        if not hasattr(self, "pending_choices"):
            return
        while self.pending_choices.count():
            item = self.pending_choices.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()

    def _render_pending_choices(self, prompt: dict[str, Any]) -> None:
        self._clear_pending_choices()
        rows = choices_for(prompt)
        for label, value in rows:
            button = QPushButton(label)
            button.setToolTip(value)
            button.clicked.connect(
                lambda _checked=False, chosen=value: self._answer_choice(chosen))
            self.pending_choices.addWidget(button)
        if rows:
            self.pending_choices.addStretch(1)
        self.pending_choices_box.setVisible(bool(rows))

    def _answer_choice(self, value: str) -> None:
        self.pending_answer.setText(value)
        self._answer_pending()

    def _answer_pending(self) -> None:
        if not self._local_ready():
            return
        text = self.pending_answer.text().strip()
        if not text:
            return
        prompt = getattr(self, "_pending_prompt", None)
        if not prompt:
            self._status("No pending request is showing.", error=True)
            return
        import uuid

        payload = {"browser": self._local_browser, "session": self.active_id,
                   "generation": self._local_generation,
                   "turn_id": "ans-" + uuid.uuid4().hex, "text": text, "route": "answer",
                   "prompt_id": prompt["id"], "fingerprint": prompt["fingerprint"]}
        try:
            self._local_backend.submit(**payload)
        except Exception as exc:
            self._status(str(exc), error=True)
            return
        self.pending_answer.clear()
        self.pending_box.hide()
        self._clear_pending_choices()
        self._pending_prompt = None
        self._update_notice_ui()

    def _build_haru_bar(self) -> QWidget:
        self.voice_combo.hide()
        self.speed_combo.hide()
        self.preview_btn.hide()
        for button in (self.voice_off_btn, self.voice_live_btn, self.voice_ptt_btn):
            button.hide()
        bar = QWidget()
        layout = QVBoxLayout(bar)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)

        chips = QHBoxLayout()
        chips.setSpacing(6)
        card = HARU_DEVICE_LABELS.get(self.config.haru_device, self.config.haru_device)
        self.haru_chip = QLabel(f"Haru Q8 · {card}")
        self.haru_chip.setToolTip(
            f"{self.config.haru_model} on {self.config.haru_device}. "
            "Nemotron ASR listens on the same server."
        )
        self.reload_btn = QPushButton("Reload")
        self.reload_btn.setToolTip("Restart the Haru voice server")
        self.reload_btn.clicked.connect(self.reload_haru)
        self.unload_btn = QPushButton("Unload")
        self.unload_btn.clicked.connect(self._toggle_haru_loaded)
        self.haru_state = QLabel()
        self.haru_state.setToolTip("Read from the running process every 1.5 s")
        chips.addWidget(self.haru_chip)
        chips.addWidget(self.reload_btn)
        chips.addWidget(self.unload_btn)
        chips.addWidget(self.haru_state)

        self.model_chip = QLabel("Coding model · NVIDIA")
        self.model_chip.setStyleSheet("color: #9ca3af;")
        self.model_chip.setToolTip(
            "Resident coding model. This bar does not unload it."
        )
        self.model_state = QLabel("resident")
        self.model_state.setStyleSheet("color: #9ca3af;")
        model_row = QHBoxLayout()
        model_row.setSpacing(8)
        model_row.addWidget(self.model_chip)
        model_row.addWidget(self.model_state)
        model_row.addStretch(1)

        self.seed_combo = QComboBox()
        self.seed_combo.setToolTip(
            "Haru's own voices. Default, male, and female are the speakers it has."
        )
        for gender, label in HARU_VOICES:
            self.seed_combo.addItem(label, gender)
        self.seed_combo.currentIndexChanged.connect(self._on_haru_seed)
        actions = QHBoxLayout()
        actions.setSpacing(6)
        actions.addWidget(self.seed_combo)
        actions.addWidget(self.mute_btn)
        actions.addWidget(self.stop_voice_btn)
        actions.addWidget(self.compact_btn)
        actions.addWidget(self.theme_btn)

        layout.addLayout(chips)
        layout.addLayout(model_row)
        layout.addLayout(actions)
        layout.addWidget(self.voice_status)
        return bar

    def _haru_card(self, session: Session | None) -> dict[str, str | int]:
        return haru_card(
            session,
            seed=self._haru_seed,
            gender=self._haru_gender,
            user_name=self.config.haru_user_name,
        )

    def _coding_model_name(self, session: Session) -> str:
        model = session.model or ""
        if "qwen" in model.lower():
            return "Qwen4 · NVIDIA"
        short = model.split("/")[-1] or "model"
        if len(short) > 22:
            short = short[:20] + "…"
        return f"{short} · NVIDIA"

    def reload_haru(self) -> None:
        self.unload_haru(reload=True)

    def unload_haru(self, *, reload: bool = False) -> None:
        """Drop the Haru process off the UI thread; reload starts it again."""
        if self._haru_unloading:
            return
        self._haru_unloaded = True
        self._haru_unloading = True
        self._model_loading = False
        self._voice_retry_pending = False
        self._stop_preview_process()
        self.stop_voice()
        self._set_voice_status("Unloading Haru…")
        self._refresh_haru_state()
        threading.Thread(
            target=self._finish_unload, args=(reload,), name="haru-unload", daemon=True
        ).start()

    def _finish_unload(self, reload: bool) -> None:
        gone = stop_haru_server()
        self.ui_events.put({"type": "haru_unloaded", "ok": gone, "reload": reload})

    def _toggle_haru_loaded(self) -> None:
        if haru_server_pids():
            self.unload_haru()
        else:
            self.start_voice()
        self._refresh_haru_state()

    def _refresh_haru_state(self) -> None:
        """Dot and buttons from the real process, not from the last click."""
        if not hasattr(self, "haru_state"):
            return
        pids = haru_server_pids()
        busy = self._haru_unloading or self._model_loading
        if self._haru_unloading:
            label, color = "Unloading…", "#d97706"
        elif self._model_loading:
            label, color = "Loading…", "#d97706"
        elif pids:
            label, color = f"Loaded · {process_rss_mib(pids) / 1024:.1f} GB", "#16a34a"
        else:
            label, color = "Unloaded", "#dc2626"
        self.haru_state.setText(f"● {label}")
        self.haru_state.setStyleSheet(f"color: {color}; font-weight: 600;")
        self.unload_btn.setText("Unload" if pids else "Load")
        self.unload_btn.setToolTip(
            "Unload Haru. The coding model stays loaded."
            if pids
            else "Load Haru on Intel graphics and start listening"
        )
        self.unload_btn.setEnabled(not busy)
        self.reload_btn.setEnabled(bool(pids) and not busy)

    def _on_haru_seed(self, index: int) -> None:
        if index < 0:
            return
        gender = str(self.seed_combo.itemData(index) or "")
        if gender == self._haru_gender:
            return
        self._haru_gender = gender
        if self.voice is None or not self.voice.running:
            return
        active = self._active_session()
        self.voice.set_session_label(active.title if active is not None else "")
        self.voice.set_card(self._haru_card(active))

    def _build_compact(self) -> QWidget:
        from .profiles import current_profile
        from .ptt_button import PushToTalkButton

        card = LokiCard()
        self.compact_card = card

        self.orb = ParticleSphere(card)
        self.orb.setGeometry(60, 42, 180, 180)

        self.compact_plan = QPushButton("Plan · " + (current_profile().upper() or "?"), card)
        self.compact_plan.setAccessibleName("Voice plan profiles")
        self.compact_plan.setGeometry(116, 10, 68, 22)
        self.compact_plan.setCursor(Qt.CursorShape.PointingHandCursor)
        self.compact_plan.clicked.connect(self.engine_strip.show_profiles)
        self.engine_strip.readiness_changed.connect(self._plan_readiness)
        self._plan_readiness(self.engine_strip.readiness)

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

        self.compact_mode = {}
        for index, (mode, label, tip) in enumerate((
            ("off", "Off", "Release the microphone"),
            ("live", "Live", "Listen continuously; turns end on silence"),
            ("ptt", "PTT", "Hold to talk; also Meta+Alt"),
        )):
            button = (PushToTalkButton(card, compact=True) if mode == "ptt"
                      else QPushButton(label, card))
            button.setObjectName("compactMode")
            button.setAccessibleName(f"Voice mode {label}")
            button.setToolTip(tip)
            button.setGeometry(75 + index * 51, 314, 48, 18)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            if mode == "ptt":
                button.chosen.connect(lambda: self._compact_mode("ptt"))
                button.hold_started.connect(self._push_start)
                button.hold_ended.connect(self._push_stop)
            else:
                button.clicked.connect(
                    lambda _checked=False, chosen=mode: self._compact_mode(chosen))
            self.compact_mode[mode] = button

        self.compact_combo = SessionCombo(card)
        self.compact_combo.setObjectName("compactCombo")
        self.compact_combo.setAccessibleName("Active session")
        self.compact_combo.setPlaceholderText("Select session")
        self.compact_combo.setGeometry(30, 334, 144, 34)
        self.compact_combo.setIconSize(QSize(16, 16))
        self.compact_combo.setCursor(Qt.CursorShape.PointingHandCursor)
        self.compact_combo.activated.connect(
            lambda index: self._activate_session_item(self.compact_combo, index))
        self.compact_combo.pinRowToggled.connect(self._combo_pin_toggled)

        # Bell button next to the speed readout; the menu lists the
        # sessions waiting with an answer or question.
        self.compact_bell = QPushButton(card)
        self.compact_bell.setObjectName("compactBell")
        self.compact_bell.setAccessibleName("Notifications")
        self.compact_bell.setGeometry(172, 40, 24, 24)
        self.compact_bell.setCursor(Qt.CursorShape.PointingHandCursor)
        self.compact_bell.setToolTip("Notifications")
        self.notice_menu = QMenu(self.compact_bell)
        self.notice_menu.setStyleSheet(
            f"QMenu {{ background: {self._card}; color: {self._ink}; "
            f"border: 1px solid {self._ink}; border-radius: 8px; padding: 4px; }}"
            f"QMenu::item {{ padding: 6px 18px; border-radius: 6px; }}"
            f"QMenu::item:selected {{ background: {self._ink}; color: {self._card}; }}"
        )
        self.notice_menu.aboutToShow.connect(self._fill_notice_menu)
        self.compact_bell.clicked.connect(self._open_notice_menu)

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
        self.compact_theme.setGeometry(230, 40, 24, 24)
        self.compact_theme.setCursor(Qt.CursorShape.PointingHandCursor)
        self.compact_theme.setToolTip("Switch theme")
        self.compact_theme.clicked.connect(self.toggle_theme)

        self.compact_power = QPushButton(card)
        self.compact_power.setObjectName("compactPower")
        self.compact_power.setAccessibleName("Start or stop voice")
        self.compact_power.setGeometry(258, 40, 24, 24)
        self.compact_power.setCursor(Qt.CursorShape.PointingHandCursor)
        self.compact_power.setToolTip("Start voice")
        self.compact_power.clicked.connect(self.toggle_voice_power)

        self.compact_stats = QLabel(card)
        self.compact_stats.setObjectName("compactStats")
        self.compact_stats.setAccessibleName("Voice model speed and status")
        # Same box as the theme/power buttons (24x24 at y=30) so the
        # ring's edges and center line up exactly with them.
        self.compact_stats.setGeometry(200, 40, 24, 24)
        self.compact_stats.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.pin_row = QWidget(card)
        self.pin_row.setObjectName("compactPins")
        self.pin_row.setGeometry(10, PIN_ROW_TOP, CARD_WIDTH - 20, PIN_ROW_HEIGHT)
        self.pin_row.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.pin_row.setStyleSheet("background: transparent;")
        self.pin_row.hide()
        self.pin_buttons: list[QPushButton] = []

        for widget in (
            self.orb,
            self.compact_title,
            self.compact_status,
            self.compact_combo,
            self.compact_bell,
            *self.compact_mode.values(),
            self.compact_mic,
            self.compact_expand,
            self.compact_theme,
            self.compact_power,
            self.compact_stats,
            self.compact_plan,
        ):
            widget.raise_()
        card.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        card.customContextMenuRequested.connect(self._show_compact_menu)
        card.setToolTip(
            "Drag to move · Haru Q8, no reference voice"
            if self.config.voice_talker == "haru"
            else "Drag to move · Right-click for voice and actions"
        )
        return card

    def _plan_readiness(self, status: str) -> None:
        plan = self.engine_strip._plan_id().upper()
        label = "Plan · " + plan if status == "Ready" else (
            f"{plan} · Wait" if status.startswith("Starting") else f"{plan} · Check")
        self.compact_plan.setText(label)
        self.compact_plan.setAccessibleName(f"Plan {plan}: {status}")
        self.compact_plan.setToolTip(status + " · Open plans to recheck")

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
        self.session_timer.timeout.connect(self._poll_sessions)
        self.session_timer.start()

        self.activity_timer = QTimer(self)
        self.activity_timer.setInterval(2500)
        self.activity_timer.timeout.connect(self._tick_activity)
        self.activity_timer.timeout.connect(self._mic_watchdog)
        self.activity_timer.start()

        self.stats_timer = QTimer(self)
        self.stats_timer.setInterval(1000)
        self.stats_timer.timeout.connect(self._drain_stats)
        self.stats_timer.start()

        self.housekeep_timer = QTimer(self)
        self.housekeep_timer.setInterval(24 * 60 * 60 * 1000)
        self.housekeep_timer.timeout.connect(self._clean_debug_data)
        self.housekeep_timer.start()

        self.next_answer_shortcut = QShortcut(QKeySequence("Ctrl+Shift+U"), self)
        self.next_answer_shortcut.activated.connect(self._next_notice)

        if self.config.voice_talker == "local":
            self.pending_timer = QTimer(self)
            self.pending_timer.setInterval(1500)
            self.pending_timer.timeout.connect(self._refresh_local_pending)
            self.pending_timer.start()

    def _group(self, *widgets) -> QFrame:
        """A tight, rounded cluster so related controls read as one unit."""
        frame = QFrame()
        frame.setObjectName("seg")
        layout = QHBoxLayout(frame)
        layout.setContentsMargins(3, 3, 3, 3)
        layout.setSpacing(6)
        for widget in widgets:
            if isinstance(widget, QPushButton):
                widget.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
                widget.installEventFilter(self)
                # Style padding is not in the size hint; reserve the text.
                widget.setMinimumWidth(
                    widget.fontMetrics().horizontalAdvance(widget.text()) + 26)
            layout.addWidget(widget)
        return frame

    def show_engines(self) -> None:
        from .engine_panel import EnginePanel

        if getattr(self, "_engines", None) is None:
            self._engines = EnginePanel(self, dark=self.dark)
        self._engines.show()
        self._engines.raise_()
        self._engines.refresh()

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
        self.compact_bell.setIcon(icon("bell", self._bell_ink(), 14))
        self.compact_expand.setIcon(icon("maximize-2", self._ink, 18))
        self._style_compact()
        if self.sessions:
            self._rebuild_list()
            self._rebuild_compact_sessions()
        session, messages = self._last_session_render
        if session is not None or messages:
            self._render_session(session, messages)
        if self.config.voice_talker == "local" and self.active_id:
            self._render_local_history(getattr(self, "_conversation_rows", None) or [])
        else:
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
        selected_bg, selected_fg = ("#ffffff", "#000000") if self.dark else ("#000000", "#ffffff")
        mode_font = QFont(MONO_FONT)
        mode_font.setPixelSize(9)
        for button in self.compact_mode.values():
            button.setFont(mode_font)
            button.setStyleSheet(
                f"""
                QPushButton {{
                    background: transparent;
                    color: {foreground};
                    border: 1px solid {foreground};
                    border-radius: 6px;
                    padding: 0;
                    font-family: "{MONO_FONT}";
                    font-size: 9px;
                }}
                QPushButton:hover {{ background: {hover}; }}
                QPushButton:disabled {{ color: #4b5563; border-color: #4b5563; }}
                QPushButton[live="true"], QPushButton[live="true"]:disabled,
                QPushButton[ptt="armed"], QPushButton[ptt="talking"] {{
                    background: {selected_bg};
                    color: {selected_fg};
                    border-color: {selected_bg};
                }}
                """
            )
        for button in (self.compact_bell, self.compact_theme,
                       self.compact_power, self.compact_plan):
            button.setIconSize(QSize(14, 14))
            # Qt drops a QSS border-radius larger than half the button's
            # short edge (it paints square corners), so clamp per button.
            radius = min(12, button.height() // 2)
            button.setStyleSheet(
                f"""
                QPushButton {{
                    background: transparent;
                    color: {foreground};
                    border: 1.2px solid {foreground};
                    border-radius: {radius}px;
                    padding: 0;
                }}
                QPushButton:hover {{ background: {hover}; }}
                QPushButton:pressed {{ background: {pressed}; }}
                QPushButton:focus {{ border: 2px solid {foreground}; }}
                QPushButton[notify="true"] {{
                    background: {selected_bg};
                    border-color: {selected_bg};
                }}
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
        self.settings.setValue("window/compact", compact)
        self.hide()

        if compact:
            self._normal_size = self.size()
            self._normal_pos = self.pos()
            self.stack.setCurrentWidget(self.compact_card)
            self.statusBar().hide()
            for child in self.findChildren(QMenuBar):
                child.hide()
            self.setWindowTitle(self.compact_title.text())
            self.setWindowFlags(
                Qt.WindowType.FramelessWindowHint
                | Qt.WindowType.WindowStaysOnTopHint
            )
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
            target = CARD_HEIGHT_EXT if self._pinned else CARD_HEIGHT_BASE
            self.setMinimumSize(CARD_WIDTH, min(target, CARD_HEIGHT_BASE))
            self.setMaximumSize(CARD_WIDTH, max(target, CARD_HEIGHT_BASE))
            self.resize(CARD_WIDTH, target)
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
            self._sync_voice_widgets()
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
            # The thread was laid out while hidden (no scroll range); jump it
            # to the newest message now that the expanded view has geometry.
            self._force_thread_bottom()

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
                min(y, available.bottom() - self.height() + 1),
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

    def _hover_paint(self, obj: Any, entered: bool) -> None:
        if not isinstance(obj, QPushButton):
            return
        obj.setProperty("hovered", "true" if entered else "false")
        obj.style().unpolish(obj)
        obj.style().polish(obj)

    def eventFilter(self, obj: Any, event: Any) -> bool:  # noqa: N802
        if getattr(self, "_ptt_talking", False) and event.type() in (
                QEvent.Type.KeyPress, QEvent.Type.KeyRelease, QEvent.Type.ShortcutOverride):
            # While the mic is held open nothing may be typed into the app: the
            # chord's space must not land in a field, and neither should the
            # words being spoken reach the filter box. Escape still gets through.
            if event.type() != QEvent.Type.KeyRelease and event.key() == Qt.Key.Key_Escape:
                return False
            event.accept()
            return True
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
            return
        if self._model_loading:
            self._set_voice_status("Waking Haru…")
            return
        self.start_voice()

    def _compact_mode(self, mode: str) -> None:
        if mode == "off":
            self.stop_voice()
        else:
            self.start_voice(mode=mode)

    def _compact_mic_click(self) -> None:
        if self.voice is not None and self.voice.running:
            self.toggle_mute()
            return
        if self._model_loading:
            self._set_voice_status("Waking Haru…")
            return
        self.start_voice()

    def toggle_mute(self) -> None:
        if self.voice is None or not self.voice.running:
            self._status("Start voice first.", error=True)
            return
        if self.hex_mic_busy:
            self._set_voice_status("Microphone in use")
            self._status("Another app is using the microphone. Loki will resume automatically.")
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
            self._set_voice_status("Microphone in use")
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
            self._ptt_interrupted = self._ptt_talking or self._ptt_pending
            self._ptt_pending = False
            self._end_talking_guard()
            for button in self._ptt_buttons():
                if button is not None:
                    button.end_talking()
        running = self.voice is not None and self.voice.running
        if self.voice is not None and hasattr(self.voice, "set_hex_busy"):
            # The capture loop checks this flag; without it Loki keeps listening
            # while Hex dictates and transcribes the owner's words.
            self.voice.set_hex_busy(busy)
        if busy and running and self.voice is not None:
            if not hasattr(self.voice, "set_hex_busy"):
                self.voice.cancel_response()
            already = any(
                entry.get("role") == "system"
                and entry.get("text") == "Microphone in use; Loki paused."
                for entry in self._current_history()[-4:]
            )
            if not already:
                self._append_voice(
                    "system", "Microphone in use; Loki paused."
                )
        self._apply_mute_state()
        if busy:
            self.wave.set_mode("idle")
            self._mirror_status("Microphone in use")
            self._status("Microphone in use; Loki paused.")
        elif not self.manual_muted:
            waiting = running and self._voice_mode == "ptt"
            if waiting and self._ptt_interrupted:
                self._set_voice_status("Interrupted · please repeat")
            elif running and getattr(self.voice, "playing", False):
                self.wave.set_mode("speaking")
                self._set_voice_status("Speaking…")
            elif not (running and self._assistant_live):
                self.wave.set_mode("listening" if running and not waiting else "idle")
                self._mirror_status("Push to talk · hold Meta+Alt" if waiting else
                                    "Listening" if running else "Voice off")
            self._status("Microphone available.")

    def _update_mute_buttons(self) -> None:
        running = self.voice is not None and self.voice.running
        self.mute_btn.setText("Unmute" if self.manual_muted else "Mute")
        if not running:
            self.compact_mic.setIcon(icon("mic", self._card, 18))
            self.compact_mic.setToolTip("Wake up")
            self.compact_status.setToolTip("Wake up")
        elif self.hex_mic_busy:
            self.compact_mic.setIcon(icon("mic-off", self._ink, 18))
            self.compact_mic.setToolTip("Microphone in use")
            self.compact_status.setToolTip("Microphone in use")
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
            tuple(sorted(self._pinned)),
            tuple(
                (session.id, session.title, session.viewed,
                 self._session_notices.get(session.id, {}).get("fingerprint"))
                for session in self.sessions
            ),
        )
        if signature == self._compact_combo_signature and combo.count():
            self._sync_session_selection(combo)
            return
        self._compact_combo_signature = signature
        combo.blockSignals(True)
        combo.clear()
        combo.addItem("New session")
        for session in self.sessions:
            notice = self._session_notices.get(session.id)
            mark = session_notices.marker(notice)
            combo.addItem(
                icon("layers", self._ink, 16),
                f"{mark} {session.title}".strip(),
                session.id,
            )
            combo.setItemData(
                combo.count() - 1, session.id in self._pinned,
                Qt.ItemDataRole.UserRole + 1)
            index = combo.count() - 1
            detail = ("needs your answer" if notice and notice.get("kind") == "question"
                      else "has an answer" if notice else "")
            combo.setItemData(
                index,
                f"{session.title}\n{detail}\n{self._last_opened_label(session.viewed)}".strip(),
                Qt.ItemDataRole.ToolTipRole,
            )
        combo.setCurrentIndex(combo.findData(self.active_id) if self.active_id else -1)
        combo.blockSignals(False)

    # -- voice selection -------------------------------------------

    def _synth_name(self) -> str:
        name = type(self._qwen_audio).__name__ if self._qwen_audio is not None else "Kokoro"
        return {"Lfm3Audio": "LFM3-Audio", "QwenAudio": "Qwen3-TTS"}.get(name, name)

    def _sync_voice_widgets(self) -> None:
        if self._engine_voices():
            index = self.voice_combo.findData(self._qwen_audio.voice)
        else:
            index = self.voice_combo.findData(self.voice_name)
        if index >= 0 and self.voice_combo.currentIndex() != index:
            self.voice_combo.blockSignals(True)
            self.voice_combo.setCurrentIndex(index)
            self.voice_combo.blockSignals(False)
        option = voice_option(self.voice_name)
        if self.config.voice_talker == "local":
            self.compact_title.setText(option.label)
            suffix = ""
            if self._kokoro_url:
                suffix = " (Plan D · Shared)" if self._shared_qwen else " (Plan C · Kokoro)"
            if self._qwen_audio is not None:
                suffix = f" (Plan B · {self._synth_name()})"
            self.setWindowTitle(option.label if self._compact else f"{option.label} — OpenCode Voice Console{suffix}")
            self.composer.setPlaceholderText(f"Talk to {option.label} or type here…")
            self.hush_btn.setToolTip(f"Silence {option.label} now without cancelling work")
            label = dict(LFM3_VOICES).get(self._qwen_audio.voice, option.label) if self._engine_voices() else option.label
            self.voice_combo.setToolTip(f"{label}. Engine voice; changes accent now, no restart." if self._engine_voices()
                                        else f"{option.label}. Switches the voice and personality.")
        else:
            language = "Replies in French." if option.lang == "f" else "British English voice."
            self.voice_combo.setToolTip(
                f"{option.label}. {language} Changing it restarts the voice service when Loki is awake."
            )
        speed_index = self.speed_combo.findData(self.voice_speed)
        if speed_index < 0:
            speed_index = self.speed_combo.findData(DEFAULT_SPEED)
        if speed_index >= 0 and self.speed_combo.currentIndex() != speed_index:
            self.speed_combo.blockSignals(True)
            self.speed_combo.setCurrentIndex(speed_index)
            self.speed_combo.blockSignals(False)

    def _engine_voices(self) -> bool:
        """Plan B exposes the engine's own accents instead of Kokoro's voices."""
        return type(self._qwen_audio).__name__ == "Lfm3Audio"

    def _set_engine_voice(self, voice_id: str) -> None:
        self._qwen_audio.voice = voice_id
        self.voice_name = lfm3_persona(voice_id)
        self.voice_lang = "b"
        self.settings.setValue("lfm3_voice", voice_id)
        self.settings.setValue("voice_name", self.voice_name)
        index = self.voice_combo.findData(voice_id)
        if index < 0:
            # A voice-lab accent outside the house list still shows in the combo.
            self.voice_combo.addItem(lfm3_voice_label(voice_id), voice_id)
            index = self.voice_combo.findData(voice_id)
        if index >= 0 and self.voice_combo.currentIndex() != index:
            self.voice_combo.setCurrentIndex(index)
        self.compact_title.setText(voice_option(self.voice_name).label)
        self.setWindowTitle(f"{voice_option(self.voice_name).label} — OpenCode Voice Console"
                            f" (Plan B · {self._synth_name()})")
        if isinstance(self.voice, LocalVoice):
            self.voice.set_voice(self.voice_name)
            self.voice.hush()
        label = dict(LFM3_VOICES).get(voice_id, voice_id)
        self._status(f"Voice set to {label}.")

    def _on_voice_combo(self, index: int) -> None:
        if index < 0:
            return
        voice_id = str(self.voice_combo.itemData(index) or "")
        if not voice_id:
            return
        if self._engine_voices():
            if voice_id != self._qwen_audio.voice:
                self._set_engine_voice(voice_id)
            return
        if voice_id != self.voice_name:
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
        if self._qwen_audio is not None:
            if isinstance(self.voice, LocalVoice):
                self.voice.speed = speed
                self.voice.hush()
            return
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

        if self.config.voice_talker == "local":
            if isinstance(self.voice, LocalVoice):
                self.voice.set_voice(voice_id)
            self._status(f"Switched to {option.label}.")
            return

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

    def _open_voice_lab(self) -> None:
        """The voice lab: every engine accent on one phrase, then pick one."""
        if self._qwen_audio is None:
            self._status("The voice lab needs the Plan B LFM3-Audio engine.", error=True)
            return
        from .voice_lab import VoiceLabDialog

        current = str(getattr(self._qwen_audio, "voice", "") or "")
        if self._voice_lab is None:
            self._voice_lab = VoiceLabDialog(
                self, current_voice=current, on_use=self._set_engine_voice
            )
        else:
            self._voice_lab.refresh_current(current)
        self._voice_lab.show()
        self._voice_lab.raise_()
        self._voice_lab.activateWindow()

    def _stop_preview_process(self) -> None:
        if self._preview_process is not None and self._preview_process.poll() is None:
            try:
                self._preview_process.terminate()
            except OSError:
                pass
        self._preview_process = None

    def _preview_local(self, voice_id: str) -> None:
        audio = self._local_audio or self._qwen_audio
        if audio is None:
            if not self._ensure_voice_ready():
                self._status("Preparing the local voice; choose Preview again in a moment.")
                return
            self._status("Preparing the local voice; choose Preview again in a moment.")
            return
        text = ("Hi, I’m Luna. I’m glad you’re here. What can I help you with today?"
                if voice_id == "ff_siwis" else
                "Well, hello. Loki here. A little mischief, a little brilliance. "
                "Shall we make something interesting?")
        if self.voice is not None:
            self.voice.cancel_response()

        def work() -> None:
            try:
                wav = audio.speech(text, self.voice_speed, voice_id)
            except Exception as exc:
                self.ui_events.put({"type": "local_error", "text": f"Preview failed: {exc}"})
                return
            self.ui_events.put({"type": "local_preview", "wav": wav})

        threading.Thread(target=work, daemon=True).start()

    def _play_wav(self, wav: bytes) -> None:
        import io
        import wave

        import sounddevice as sd

        with wave.open(io.BytesIO(wav), "rb") as handle:
            rate = handle.getframerate()
            raw = handle.readframes(handle.getnframes())
        with sd.RawOutputStream(samplerate=rate, channels=1, dtype="int16") as out:
            out.write(raw)

    def _preview_voice(self, voice_id: str) -> None:
        option = VOICE_BY_ID.get(voice_id)
        if option is None:
            return
        if self.config.voice_talker == "local":
            self._preview_local(voice_id)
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
        if self.config.voice_talker == "haru":
            current = menu.addAction("Haru Q8, no reference voice")
            current.setEnabled(False)
            menu.addSeparator()
            running = self.voice is not None and self.voice.running
            if self.hex_mic_busy:
                paused = menu.addAction("Microphone in use")
                paused.setEnabled(False)
            elif running:
                menu.addAction(
                    "Unmute" if self.manual_muted else "Mute", self.toggle_mute
                )
            else:
                menu.addAction("Wake voice", self.start_voice)
            if running:
                menu.addAction("Stop voice", self.stop_voice)
            menu.addAction("Reload Haru", self.reload_haru)
            menu.addAction("Unload Haru", self.unload_haru)
            menu.addSeparator()
            menu.addAction("Engines…", self.show_engines)
            menu.addAction("Expand", lambda: self.set_compact(False))
            menu.addAction("Switch theme", self.toggle_theme)
            menu.exec(self.compact_card.mapToGlobal(position))
            return
        voice_menu = menu.addMenu("Voice")
        group = QActionGroup(voice_menu)
        group.setExclusive(True)
        if self._engine_voices():
            for voice_id, label in LFM3_VOICES:
                action = voice_menu.addAction(label)
                action.setCheckable(True)
                action.setChecked(voice_id == self._qwen_audio.voice)
                action.triggered.connect(
                    lambda _checked=False, chosen=voice_id: self._set_engine_voice(chosen)
                )
                group.addAction(action)
        for option in () if self._engine_voices() else VOICE_OPTIONS:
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
            paused = menu.addAction("Microphone in use")
            paused.setEnabled(False)
        elif running:
            menu.addAction("Unmute" if self.manual_muted else "Mute", self.toggle_mute)
        else:
            menu.addAction("Wake voice", self.start_voice)
        if running:
            menu.addAction("Stop voice", self.stop_voice)
        menu.addAction("Engines…", self.show_engines)
        menu.addAction("Expand", lambda: self.set_compact(False))
        menu.addAction("Switch theme", self.toggle_theme)
        menu.exec(self.compact_card.mapToGlobal(position))

    def _sync_session_selection(self, combo: QComboBox) -> None:
        combo.setCurrentIndex(combo.findData(self.active_id) if self.active_id else -1)

    def _activate_session_item(self, combo: QComboBox, index: int) -> None:
        if index < 0:
            return
        if index == 0:
            self._sync_session_selection(combo)
            self._create_new_session()
            return
        session = self._find_session(combo.itemData(index))
        if session is not None and session.id != self.active_id:
            self.select_session(session)

    # -- sessions ---------------------------------------------------

    def refresh_sessions(self) -> None:
        self._session_poll_generation += 1
        try:
            sessions = self.client.list_sessions(limit=100)
        except (OpenCodeError, Exception) as exc:
            self._status(f"OpenCode: {exc}", error=True)
            return
        self._apply_sessions(sessions)

    def _poll_sessions(self) -> None:
        if self._session_poll_active:
            return
        self._session_poll_active = True
        generation = self._session_poll_generation

        previous_updated = dict(self._session_updated)
        previous_busy = dict(self._session_busy)
        active = self.active_id
        first = not previous_updated

        def fetch() -> None:
            # The interactive client owns its HTTP session on the GUI thread.
            client = OpenCodeClient(self.config.opencode_url, self.config.opencode_password)
            event = {"type": "session_snapshot", "generation": generation}
            notices: list[dict[str, Any]] = []
            try:
                sessions = client.list_sessions(limit=100)
                event["sessions"] = sessions
                if not first:
                    candidates = [
                        s for s in sessions
                        if s.id != active and (
                            s.busy
                            or s.updated != previous_updated.get(s.id)
                            or s.busy != previous_busy.get(s.id))
                    ]
                    candidates.sort(key=lambda s: s.updated, reverse=True)
                    for session in candidates[:6]:
                        try:
                            pending = client.pending_prompts(session.id)
                        except Exception:
                            pending = []
                        last = None
                        if not pending:
                            try:
                                rows = client.messages(
                                    session.id, limit=5, message_type="assistant")
                                last = next(
                                    (m for m in reversed(rows) if m.completed), None)
                            except Exception:
                                last = None
                        notice = session_notices.detect(
                            session, previous_updated=previous_updated,
                            previous_busy=previous_busy, pending=pending,
                            last_message=last, active_id=active, first=False)
                        if notice is not None:
                            notices.append(notice)
            except Exception as exc:
                event["error"] = str(exc)
                print(f"[poll] {exc}", file=sys.stderr, flush=True)
            finally:
                client.close()
            if notices:
                event["notices"] = notices
            self.ui_events.put(event)

        threading.Thread(target=fetch, name="loki-session-poll", daemon=True).start()

    def _apply_sessions(self, sessions: list[Session], *, select: Session | None = None,
                        notices: list[dict[str, Any]] | None = None) -> None:
        self.sessions = order_sessions(list(sessions))
        self._session_updated = {s.id: s.updated for s in sessions}
        self._session_busy = {s.id: s.busy for s in sessions}
        current = {s.id for s in sessions}
        self._session_notices = {
            key: value for key, value in self._session_notices.items()
            if key in current
        }
        if notices:
            self._merge_notices(notices)
        # A question answered elsewhere is no longer a pending notice.
        for session in sessions:
            notice = self._session_notices.get(session.id)
            if notice and notice.get("kind") == "question" and not session.busy:
                self._session_notices.pop(session.id, None)
        signature = tuple(
            (s.id, s.title, s.busy, s.updated,
             self._session_notices.get(s.id, {}).get("fingerprint"))
            for s in sessions
        )
        if signature != self._list_signature:
            self._list_signature = signature
            self._rebuild_list()

        active = self._find_session(self.active_id)
        if select is not None:
            self.select_session(select)
        elif active is None and sessions:
            saved = str(self.settings.value("active_session_id", "") or "")
            saved_session = self._find_session(saved) if saved else None
            self.select_session(saved_session or sessions[0])
        elif active is not None:
            self._update_header(active)

        self._rebuild_compact_sessions()
        self._update_notice_ui()
        self._rebuild_pin_row()
        self._status(f"OpenCode connected · {len(sessions)} sessions")

    def _merge_notices(self, notices: list[dict[str, Any]]) -> None:
        fresh: list[dict[str, Any]] = []
        for notice in notices:
            session_id = str(notice.get("session_id") or "")
            key = (session_id, str(notice.get("fingerprint") or ""))
            if not session_id or key in self._noticed_keys:
                continue
            self._noticed_keys.add(key)
            self._session_notices[session_id] = dict(notice)
            fresh.append(notice)
        if len(self._noticed_keys) > 200:
            self._noticed_keys = set(list(self._noticed_keys)[-100:])
        if fresh:
            self._announce_notices(fresh)
        self._update_notice_ui()
        self._rebuild_pin_row()

    def _announce_notices(self, notices: list[dict[str, Any]]) -> None:
        spoken: list[str] = []
        for notice in notices:
            if str(notice.get("session_id") or "") == self.active_id:
                continue
            text = str(notice.get("spoken") or "").strip()
            if not text:
                continue
            self._append_voice(
                "system", text, str(notice.get("session_id") or ""))
            self._status(text)
            spoken.append(text)
        if not spoken:
            return
        # One announcement even when several sessions finish together; two
        # concurrent _say calls would talk over each other.
        if self.voice is not None and self.voice.running and not self.muted:
            self._speak_text(" ".join(spoken[:3]))
        self._desktop_notify(spoken)
        QApplication.alert(self, 0)

    def _desktop_notify(self, spoken: list[str]) -> None:
        if not spoken or shutil.which("notify-send") is None:
            return
        title = ("Loki — session needs you" if len(spoken) == 1
                 else f"Loki — {len(spoken)} sessions need you")
        try:
            subprocess.Popen(
                ["notify-send", "--app-name=Loki", "--urgency=normal",
                 "--expire-time=8000", title, "\n".join(spoken[:3])[:600]],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            pass

    def _combo_pin_toggled(self, row: int, pinned: bool) -> None:
        session_id = self.compact_combo.itemData(row)
        if session_id:
            self._toggle_pin(str(session_id), pinned)
            # Keep the row's icon in sync until the next full rebuild.
            self.compact_combo.setItemData(
                row, pinned, Qt.ItemDataRole.UserRole + 1)

    def _load_pins(self) -> None:
        # Settings exist only after _build_ui; skip when called early.
        if not hasattr(self, "settings"):
            return
        try:
            raw = self.settings.value("pinned_sessions", []) or []
            self._pinned = set(raw if isinstance(raw, list)
                               else str(raw).split(","))
        except Exception:
            self._pinned = set()

    def _pinned_ids(self) -> list[str]:
        return [sid for sid in self._pinned if self._find_session(sid)]

    def _toggle_pin(self, session_id: str, checked: bool) -> None:
        if checked:
            self._pinned.add(session_id)
        else:
            self._pinned.discard(session_id)
        self.settings.setValue("pinned_sessions", sorted(self._pinned))
        self._rebuild_pin_row()

    def _sync_card_height(self, pinned: bool) -> None:
        """Grow or shrink the compact card when the pin row appears/vanishes."""
        # Expanded windows are user-resizable; the card height limits must
        # never leak into them (set_compact owns those constraints).
        if not self._compact:
            return
        target = CARD_HEIGHT_EXT if pinned else CARD_HEIGHT_BASE
        self.setMinimumHeight(min(target, CARD_HEIGHT_BASE))
        self.setMaximumHeight(max(target, CARD_HEIGHT_BASE))
        current = self.size()
        if current == QSize(CARD_WIDTH, target):
            return
        anim = QPropertyAnimation(self, b"size", self)
        anim.setDuration(240)
        anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        anim.setStartValue(QSize(CARD_WIDTH, current.height()))
        anim.setEndValue(QSize(CARD_WIDTH, target))
        anim.start()
        self._height_anim = anim

    def _rebuild_pin_row(self) -> None:
        if not hasattr(self, "pin_row"):
            return
        for button in self.pin_buttons:
            button.setParent(None)
            button.deleteLater()
        self.pin_buttons = []
        self._pinned = {sid for sid in self._pinned if self._find_session(sid)}
        pinned = self._pinned_ids()
        self.pin_row.setVisible(bool(pinned))
        self._sync_card_height(bool(pinned))
        count = len(pinned) or 1
        width = CARD_WIDTH - 20
        gap = 6
        size = min(84, (width - gap * (count - 1)) // count)
        for index, session_id in enumerate(pinned):
            session = self._find_session(session_id)
            notice = self._session_notices.get(session_id)
            button = QToolButton(self.pin_row)
            button.setObjectName("compactPin")
            button.setArrowType(Qt.ArrowType.NoArrow)
            button.setText(session.title)
            button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
            button.setIcon(icon("layers" if notice is None else
                                ("star" if notice.get("kind") == "question" else "star"),
                                self._ink, 16))
            button.setIconSize(QSize(16, 16))
            button.setFixedSize(size, PIN_ROW_HEIGHT - 4)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.setToolTip(
                ("Needs your answer" if notice and notice.get("kind") == "question"
                 else "Has an answer" if notice else "Idle") + f" · {session.title}")
            button.setStyleSheet(
                f"QToolButton {{ border: 1px solid {self._ink}; border-radius: 8px; }}"
                "QToolButton:hover { background: rgba(128, 128, 128, 0.25); }")
            if session_id == self.active_id:
                button.setStyleSheet(
                    button.styleSheet() + f"QToolButton {{ background: {self._ink}; color: {self._card}; }}")
            button.clicked.connect(
                lambda checked=False, sid=session_id: self._pin_clicked(sid))
            button.move(index * (size + gap), 0)
            self.pin_buttons.append(button)
            button.show()

    def _pin_clicked(self, session_id: str) -> None:
        session = self._find_session(session_id)
        if session is not None and session.id != self.active_id:
            self.select_session(session, read_notice=True)

    def _bell_ink(self) -> str:
        """Bell icon colour: contrast colour while the bell is filled."""
        if self.compact_bell.property("notify"):
            return "#000000" if self.dark else "#ffffff"
        return self._ink

    def _update_notice_ui(self) -> None:
        count = len(self._session_notices)
        if hasattr(self, "next_answer"):
            self.next_answer.setEnabled(count > 0)
            self.next_answer.setText(
                f"Next answer ({count})" if count else "Next answer")
        if not hasattr(self, "compact_bell"):
            return
        entries = self._notice_entries()
        has = bool(entries)
        if self.compact_bell.property("notify") != has:
            # Fill the bell like the selected mode buttons while anything
            # is waiting; the icon flips to the contrasting colour.
            self.compact_bell.setProperty("notify", has)
            self.compact_bell.setIcon(icon("bell", self._bell_ink(), 14))
            style = self.compact_bell.style()
            style.unpolish(self.compact_bell)
            style.polish(self.compact_bell)
        # The bell stays on the card in both states: filled while something
        # waits, plain outline when the inbox is empty.
        self.compact_bell.setVisible(True)
        if entries:
            mark = "?" if any(question for _, question in entries) else "✉"
            count = len(entries)
            word = "notification" if count == 1 else "notifications"
            self.compact_bell.setToolTip(f"{mark} {count} {word} — open the list")
        else:
            self.compact_bell.setToolTip("No notifications waiting")

    def _notice_entries(self):
        return [(s, True) for s in self.sessions
                if s.id == self.active_id and getattr(self, "_pending_prompt", None)] + [
            (s, self._session_notices[s.id]["kind"] == "question")
            for s in self.sessions if s.id != self.active_id and s.id in self._session_notices]

    def _fill_notice_menu(self) -> None:
        self.notice_menu.clear()
        for session, question in self._notice_entries():
            label = "? Question" if question else "✉ Answer"
            action = self.notice_menu.addAction(f"{label} · {session.title.replace('&', '&&')}")
            action.triggered.connect(lambda checked=False, sid=session.id: self._hear_notice(sid))

    def _open_notice_menu(self) -> None:
        """Show the waiting-sessions list under the bell, right-aligned.

        The button has no setMenu() on purpose: Qt would reserve space for
        a menu arrow and push the bell icon off-centre in its round frame.
        """
        self._fill_notice_menu()
        bell = self.compact_bell
        width = self.notice_menu.sizeHint().width()
        anchor = bell.mapToGlobal(bell.rect().bottomRight())
        self.notice_menu.popup(anchor - QPoint(width, -6))

    def _hear_notice(self, session_id: str) -> None:
        if session_id == self.active_id:
            if self._pending_prompt:
                self._speak_text(self.pending_label.text())
            return
        session = self._find_session(session_id)
        if session and session_id in self._session_notices:
            self.select_session(session, read_notice=True)

    def _next_notice(self) -> None:
        if getattr(self, "_pending_prompt", None) is not None:
            # The active session is waiting on this prompt; bring its choices
            # into view instead of claiming nothing is waiting.
            if self._compact:
                self.set_compact(False)
            self.pending_box.show()
            if self.pending_answer.isEnabled():
                self.pending_answer.setFocus()
            return
        session_id = session_notices.next_session_id(
            self.sessions, self._session_notices, self.active_id or "")
        if not session_id:
            self._status("No answers or questions waiting.")
            return
        session = self._find_session(session_id)
        if session is None:
            self._status("That session is no longer listed.")
            return
        self.select_session(session)
        if self._compact:
            self.set_compact(False)

    def _open_next_notice(self) -> None:
        self._next_notice()

    def _create_new_session(self) -> None:
        try:
            if self.config.voice_talker == "local":
                session = self.client.create_local_session()
            else:
                session = self.client.create_session()
        except OpenCodeError as exc:
            self._status(f"OpenCode: {exc}", error=True)
            return
        self._session_poll_generation += 1
        self._apply_sessions([session, *self.sessions], select=session)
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
            notice = self._session_notices.get(session.id)
            mark = session_notices.marker(notice)
            model = session.model_label.split("/")[-1]
            if len(model) > 20:
                model = model[:19] + "…"
            title = session.title.replace("\n", " ").strip()
            if len(title) > 34:
                title = title[:33] + "…"
            prefix = f"{dot} {mark} " if mark else f"{dot} "
            text = f"{prefix}{title}   ·   {session.project_name}   ·   {model}"
            item = QListWidgetItem(text)
            item.setData(Qt.ItemDataRole.UserRole, session.id)
            item.setForeground(QColor("#9ca3af" if self.dark else "#6b7280"))
            if notice and session.id != self.active_id:
                item.setForeground(QColor(
                    "#f59e0b" if notice.get("kind") == "question" else "#22c55e"))
            if session.id == self.active_id:
                item.setForeground(QColor("#111111" if self.dark else "#ffffff"))
                font = item.font()
                font.setBold(True)
                item.setFont(font)
            state_line = "needs your answer" if notice and notice.get("kind") == "question" else (
                "has an answer" if notice else ("working" if session.busy else "idle"))
            item.setToolTip(
                f"{session.title}\n{session.directory}\n{session.model_label}\n"
                f"{state_line}\n"
                f"{self._last_opened_label(session.viewed)}"
            )
            self.list.addItem(item)
            if session.id == self.active_id:
                selected_item = item
        if selected_item is not None:
            self.list.setCurrentItem(selected_item)
        self.list.blockSignals(False)
        self._sync_session_combo()

    def _sync_session_combo(self) -> None:
        combo = getattr(self, "session_combo", None)
        if combo is None:
            return
        combo.blockSignals(True)
        combo.clear()
        combo.addItem("New session")
        for session in self.sessions:
            mark = session_notices.marker(self._session_notices.get(session.id))
            combo.addItem(f"{mark} {session.title}".strip(), session.id)
        self._sync_session_selection(combo)
        combo.blockSignals(False)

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
        if turn is not None and turn.dead:
            return  # A final from before a selection switch must not be rebound.
        if turn is None or turn.submitted:
            turn = self.coordinator.begin_utterance(self._main_session())
        if turn is None:
            self._append_voice(
                "system",
                "No session is selected. Pick one and Loki forwards it.",
            )
            return
        voice = self.voice
        # Haru already speaks; a cached Kokoro ack must not talk over it.
        haru = self.config.voice_talker == "haru"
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
            play_cache=(lambda: None) if haru else self._maybe_speak_ack,
        )

    def select_session(self, session: Session, *, read_notice: bool = False) -> None:
        # Atomic switch: persist the outgoing conversation, invalidate any
        # in-progress voice turn, then switch session and conversation.
        if session.is_subagent:
            self._status("Sub-agent sessions are hidden; select a session you started.")
            return
        self._selection_generation += 1
        previous_id = self.active_id
        notice = self._session_notices.pop(session.id, None)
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
            if self.config.voice_talker == "haru":
                self.voice.set_card(self._haru_card(session))
            else:
                self.voice.set_instructions(self._voice_instructions(session))
        if self.coordinator is not None and self.coordinator.current is not None:
            # Invalidate old-session speech and cancel stale filler generation;
            # the running main-session work is preserved by OpenCode itself.
            self.coordinator.on_session_change()
        if (
            self.coordinator is not None
            and previous_id
            and previous_id != session.id
        ):
            # Fresh sidecar dialogue state for the session we are leaving so
            # the next visit starts clean (no stale history bleed-over).
            self.coordinator.reset_session(previous_id)
        if previous_id != session.id:
            # A pending question or receipt belongs to the session we left.
            self.worker_status.setText("Checking worker…")
            self.worker_status.setToolTip("")
        self._update_header(session)
        if previous_id != session.id:
            # A compact picker or New session can change the binding without
            # the expanded list ever receiving a selection event.
            self._rebuild_list()
            if self.config.voice_talker == "local":
                self._spoken_notes.clear()
                self._pending_prompt = self._pending_prompt_id = None
                self.pending_answer.clear()
                self.pending_box.hide()
                self._render_local_history([])
                self._worker_sig = None
                self.session_view.clear()
        else:
            self._sync_session_selection(self.session_combo)
        self._force_thread_bottom()
        if self.config.voice_talker == "local":
            # New binding invalidates queued speech; accepted work keeps
            # running in the session that owns it.
            self._bind_local_session()
            self._refresh_local_pending()
            if self.voice is not None:
                self.voice.hush()
        self._sync_session_selection(self.compact_combo)
        if notice and notice.get("kind") == "question":
            self._status(f"Question in {session.title}")
        self._update_notice_ui()
        suffix = ""
        spoke_notice = False
        if notice:
            suffix = " · answer" if notice.get("kind") == "answer" else " · question"
        if read_notice and notice and notice.get("kind") == "answer":
            # The caller came from the notice list: read that answer now,
            # even before the conversation view has reloaded messages.
            text = " ".join(str(notice.get("text") or "").split())
            if text:
                self._speak_text(f"Answer in {session.title}: {text[:1200]}")
                spoke_notice = True
        self._status(f"Active session: {session.title}{suffix}")
        if (previous_id is not None and not spoke_notice
                and not (notice and notice.get("kind") == "question")):
            self._speak_latest_unheard(session)

    def _update_header(self, session: Session) -> None:
        status = "working" if session.busy else "idle"
        self.header.setText(session.title)
        self.meta.setText(
            f"{session.project_name}  ·  {status}"
        )
        if self.config.voice_talker != "local" and getattr(self, "worker_status", None) is not None:
            self.worker_status.setText("Worker active" if session.busy else "Worker idle")
        chip = getattr(self, "model_chip", None)
        if chip is not None:
            chip.setText(self._coding_model_name(session))
            chip.setToolTip(
                f"{session.model_label} is the resident coding model. "
                "This bar does not unload it."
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

    def start_voice(self, *, mode: str | None = None) -> None:
        # Calls that do not name a mode (retry, model ready, wake) keep the mode
        # the person already chose instead of falling back to Live.
        mode = mode or getattr(self, "_voice_mode", "live")
        self._voice_mode = "ptt" if mode == "ptt" else "live"
        self._ptt_armed = self._voice_mode == "ptt"
        if not self._ptt_armed:
            self._ptt_interrupted = False
            self._ptt_pending = False
            self._end_talking_guard()
        self.settings.setValue("voice_mode", self._voice_mode)
        self._haru_unloaded = False
        if self.voice is not None and self.voice.running:
            # Already live: switching mode must take effect immediately, not
            # require going Off first.
            if hasattr(self.voice, "set_mode"):
                self.voice.set_mode(self._voice_mode)
            self._set_voice_state(True)
            self._set_voice_status(
                "Push to talk · hold Meta+Alt" if self._voice_mode == "ptt"
                else "Listening")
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
        if (
            self.config.voice_talker not in ("haru", "local")
            and not self._ensure_voice_profile()
        ):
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
        if self.config.voice_talker == "local":
            self._bind_local_session()
            self.voice = LocalVoice(
                self._local_audio,
                self._local_backend,
                self._local_browser,
                self.voice_events,
                self._local_binding,
                voice=self.voice_name,
                speed=self.voice_speed,
                microphone_state=lambda: self._hex_watcher.state,
            )
            if hasattr(self.voice, "set_hex_busy"):
                self.voice.set_hex_busy(self.hex_mic_busy)
        elif self.config.voice_talker == "haru":
            label = active.title if active is not None else ""
            self.voice = HaruVoiceClient(
                self.config.haru_url,
                self.voice_events,
                session_label=label,
                sample_rate=self.config.haru_sample_rate,
                temperature=self.config.haru_temperature,
                top_k=self.config.haru_top_k,
                top_p=self.config.haru_top_p,
                guidance_scale=self.config.haru_guidance_scale,
                speak_first=self.config.haru_speak_first,
                max_seconds=self.config.haru_max_seconds,
                language="en",
                card=self._haru_card(active),
                greet=not self._haru_greeted,
                turn_silence_ms=self.config.haru_turn_silence_ms,
            )
            self._haru_greeted = True
        else:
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
        if self.config.voice_talker not in ("haru", "local"):
            self._prefetch_ack_phrases()
            self._ensure_convfill_sidecar()
        self._voice_retry_pending = False
        self._set_voice_state(True)
        self._set_voice_status(
            "Microphone in use" if self.hex_mic_busy else "Connecting…"
        )
        if hasattr(self.voice, "set_mode"):
            self.voice.set_mode(getattr(self, "_voice_mode", "live"))
        self.voice.start()
        self._resume_pending_ptt()
        self.statusBar().showMessage("Voice starting…", 1800)

    def stop_voice(self) -> None:
        if self.voice is not None:
            self.voice.stop()
            self.voice = None
        self.manual_muted = False
        self.muted = False
        self._ptt_armed = False
        self._ptt_interrupted = False
        self._ptt_pending = False
        # Stopping voice must not leave the keyboard-swalling guard on.
        self._end_talking_guard()
        for button in self._ptt_buttons():
            if button is not None:
                button.end_talking()
                button.set_selected(False)
        self._voice_retry_pending = False
        self._set_voice_state(False)
        self._set_voice_status("Voice off")

    def _set_voice_state(self, running: bool) -> None:
        mode = getattr(self, "_voice_mode", "live")
        chosen = {"live": self.voice_live_btn, "ptt": self.voice_ptt_btn}.get(
            mode, self.voice_live_btn) if running else self.voice_off_btn
        for button in (self.voice_off_btn, self.voice_live_btn, self.voice_ptt_btn):
            button.setProperty("live", button is chosen)
            button.style().unpolish(button)
            button.style().polish(button)
        if hasattr(self.voice_ptt_btn, "set_selected"):
            self.voice_ptt_btn.set_selected(running and mode == "ptt")
        if getattr(self, "compact_mode", None):
            ptt = self.compact_mode.get("ptt")
            if ptt is not None:
                ptt.set_selected(running and mode == "ptt")
        if not running:
            self.wave.set_mode("idle")
            self._mirror_status("Voice off")
        # Separate loop variable: reusing `mode` here made the PTT button look
        # selected in every mode.
        for key, button in getattr(self, "compact_mode", {}).items():
            chosen_compact = (key == mode) if running else (key == "off")
            button.setProperty("live", chosen_compact)
            button.style().unpolish(button)
            button.style().polish(button)
            button.setEnabled(running if key == "off" else True)
        self.voice_off_btn.setEnabled(running)
        self.end_voice_btn.setEnabled(running)
        self.hush_btn.setEnabled(running)
        self.finish_btn.setEnabled(running and bool(getattr(self.voice, "can_finish", False)))
        self.voice_live_btn.setEnabled(True)
        self.voice_ptt_btn.setEnabled(True)
        self.stop_voice_btn.setEnabled(running)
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
        if self.config.voice_talker == "local":
            if self._local_audio is not None:
                return True
            self._model_loading = True
            self._local_loading = True
            self._set_voice_status("Loading local voice…")
            self._status("Loading cached CPU recognition and speech…")
            threading.Thread(target=self._load_local_audio, daemon=True).start()
            return False
        if self.config.voice_talker == "haru":
            return self._ensure_haru_ready()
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

    def _bind_local_session(self) -> None:
        if self._local_backend is None or not self.active_id:
            self._local_generation = ""
            return
        try:
            self._local_generation = self._local_backend.select(
                self._local_browser, self.active_id
            )
        except Exception as exc:
            self._local_generation = ""
            self._status(f"Could not bind session: {exc}", error=True)

    def _local_binding(self):
        if not self.active_id or not self._local_generation:
            return None
        return self.active_id, self._local_generation

    def _load_local_audio(self) -> None:
        try:
            from .backend_link import HttpAudio, KokoroAudio, healthy

            if not healthy() and (self._qwen_audio is not None or self._kokoro_url):
                # Recover before complaining: the backend is a systemd unit.
                from .engine_panel import control
                from .backend_link import _base

                self._status("Backend is down; starting it…")
                control(os.environ.get("LOKI_BACKEND_UNIT", "loki-plan-b-web.service"), "start")
                for _ in range(20):
                    if healthy():
                        break
                    time.sleep(1)
                if not healthy():
                    self._backend_unavailable(_base())
                    raise RuntimeError(f"The backend at {_base()} did not start.")
            if not healthy():
                script = Path(__file__).resolve().parents[2] / "scripts" / "loki-web.sh"
                log = Path.home() / ".local/state/opencode-voice-console/web-host.log"
                log.parent.mkdir(parents=True, exist_ok=True)
                with log.open("ab") as handle:
                    subprocess.Popen(["bash", str(script), "--audio"],
                                     stdout=handle, stderr=subprocess.STDOUT,
                                     start_new_session=True)
                for _ in range(90):
                    if healthy():
                        break
                    time.sleep(1)
                else:
                    raise RuntimeError(
                        "Loki's local backend did not start; see web-host.log."
                    )
            audio = KokoroAudio(self._kokoro_url) if self._kokoro_url else self._qwen_audio or HttpAudio()
        except Exception as exc:
            self._model_loading = False
            self._local_loading = False
            self.ui_events.put(
                {"type": "model_failed", "detail": f"{type(exc).__name__}: {exc}"}
            )
            return
        self._local_audio = audio
        self._local_loading = False
        self.ui_events.put({"type": "model_ready"})

    def _ensure_haru_ready(self) -> bool:
        """speech.cpp on :8080, on the Intel iGPU beside the loaded coding model."""
        if self._port_open(self.config.haru_port):
            ok, detail = haru_dialogue_ready(self.config.haru_url)
            if ok:
                return True
            self.ui_events.put({"type": "model_failed", "detail": detail})
            return False
        fits, detail = haru_fits_beside_loaded_gpu(self.config.haru_device)
        if not fits:
            self.ui_events.put({"type": "model_failed", "detail": detail})
            return False
        self._model_loading = True
        self._set_voice_status("Waking Haru…")
        self._status("Waking Haru beside the loaded model…")
        threading.Thread(target=self._load_haru, daemon=True).start()
        return False

    def _load_haru(self) -> None:
        script = Path(__file__).resolve().parents[2] / "scripts" / "haru-serve.sh"
        log_path = haru_log_path()
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            log_file = log_path.open("ab")
        except OSError as exc:
            self.ui_events.put(
                {"type": "model_failed", "detail": f"Could not open Haru log: {exc}"}
            )
            return
        try:
            subprocess.Popen(
                ["sh", str(script), self.config.haru_device],
                stdout=log_file,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        except OSError as exc:
            self.ui_events.put(
                {"type": "model_failed", "detail": f"Could not start Haru: {exc}"}
            )
            return
        finally:
            log_file.close()
        for _ in range(90):
            if self._haru_unloaded:
                stop_haru_server()
                return
            if haru_dialogue_ready(self.config.haru_url)[0]:
                self.ui_events.put({"type": "model_ready"})
                return
            time.sleep(1)
        tail = haru_log_tail()
        detail = "No Haru on :8080"
        if tail:
            detail = f"{detail}: {tail}"
        self.ui_events.put({"type": "model_failed", "detail": detail})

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

    def _mirror_status(self, text: str) -> None:
        """Show a status beside the wave only when the header does not say it.

        Both used to print the same words ("Hearing you…"), which read as
        duplicated state.
        """
        self.wave_status.setText(text)
        self.wave_status.setVisible(text.strip() != self.voice_status.text().strip())

    def _drain_voice(self) -> None:
        self.finish_btn.setEnabled(bool(self.voice and self.voice.running and
                                        getattr(self.voice, "can_finish", False)))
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
                value = float(event.get("value") or 0.0)
                self.orb.set_activity(value)
                self.wave.add_level(value, "mic" if kind == "mic_level" else "out")
                if kind == "mic_level":
                    self._last_mic_at = time.monotonic()
                    self._mic_warned = False
            elif kind == "status":
                text = str(event.get("text") or "")
                failed = bool(event.get("error"))
                self._set_voice_status(text, error=failed)
                lowered = text.lower()
                if "speaking" in lowered:
                    self.wave.set_mode("speaking")
                elif any(word in lowered for word in (
                    "thinking", "waiting", "checking", "hearing", "preparing audio", "buffering audio"
                )):
                    self.wave.set_mode("thinking")
                elif "listening" in lowered:
                    self.wave.set_mode("listening")
                elif "voice off" in lowered or "stopped" in lowered:
                    self.wave.set_mode("idle")
                self._mirror_status(self.voice_status.text())
                if text == "Listening":
                    self._voice_retries = 0
                    self._voice_retry_pending = False
                elif text == "Voice stopped" or failed:
                    self._set_voice_state(False)
                    self.voice = None
                    if self._voice_retry_pending and self._voice_retries < 5:
                        self._voice_retries += 1
                        self._voice_retry_pending = False
                        self._set_voice_status("Retrying voice…")
                        QTimer.singleShot(2500, self.start_voice)
            elif kind == "utterance":
                self.utterances.add(
                    str(event.get("text") or ""),
                    str(event.get("decision") or "heard"),
                    time.strftime("%H:%M:%S"),
                    str(event.get("audio") or ""))
            elif kind == "spoken_note":
                text = str(event.get("text") or "").strip()
                if text:
                    self._spoken_notes.append((time.time(), text))
                    self._spoken_notes = self._spoken_notes[-8:]
                    if self.active_id:
                        self._local_history_sig = None
                        self._render_local_history(self._conversation_rows or [])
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
                self._hearing_token = getattr(self, "_hearing_token", 0) + 1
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
                    if self._looks_like_stop_talking(text):
                        if self.voice is not None and hasattr(self.voice, "hush"):
                            self.voice.hush()
                        self._set_voice_status("Listening")
                    elif self.coordinator is not None:
                        self._coordinator_user_final(text)
                    elif self.config.voice_talker == "convfill":
                        self._maybe_speak_ack()
            elif kind == "assistant_start":
                self._leak_retried = False
                if self.hex_mic_busy:
                    if self.voice is not None and not hasattr(self.voice, "set_hex_busy"):
                        self.voice.cancel_response()
                    self._assistant_live = False
                    self._set_voice_status("Microphone in use")
                else:
                    self._assistant_live = True
                    self._append_voice("assistant", "")
                    if self.config.voice_talker != "local":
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
                    self._set_voice_status("Microphone in use")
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
                self._arm_hearing_timeout()
                if self.coordinator is not None:
                    # Immutable binding: the turn locks onto the selection
                    # that was active when speech started (REQ-2.1).
                    self.coordinator.begin_utterance(self._main_session())
                if self.hex_mic_busy:
                    if self.voice is not None:
                        self.voice.cancel_response()
                    self._set_voice_status("Microphone in use")
                else:
                    self._set_voice_status("Hearing you…")
            elif kind == "done":
                if getattr(self, "_voice_mode", "live") == "ptt":
                    # The microphone is closed between holds; do not pretend
                    # to be listening.
                    self.wave.set_mode("idle")
                    self._set_voice_status("Push to talk · hold Meta+Alt")
                else:
                    self.wave.set_mode("listening" if self.voice else "idle")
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
                # Haru must not retry into a full GPU while Qwen4 stays loaded.
                if self.config.voice_talker != "haru":
                    self._voice_retry_pending = True
            elif kind == "system":
                self._append_voice("system", str(event.get("text") or ""))
            else:
                continue

    @staticmethod
    def _looks_like_stop_talking(text: str) -> bool:
        clean = " ".join(text.lower().replace(",", " ").split()).strip(" .!?")
        for prefix in ("okay ", "ok ", "hey ", "loki ", "please "):
            if clean.startswith(prefix):
                clean = clean[len(prefix) :].strip()
        return clean in ("stop talking", "stop", "quiet", "be quiet", "shut up")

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

    def _current_history(self, key: str | None = None) -> list[dict[str, str]]:
        """Lazily restore the conversation for an explicit or active session."""
        key = key or self._history_key()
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

    def _append_voice(self, role: str, text: str, session_id: str | None = None) -> None:
        key = session_id or self._history_key()
        history = self._current_history(key)
        history.append({"role": role, "text": text})
        if len(history) > 60:
            del history[: len(history) - 60]
        self._persist_history(key)
        if key == self._history_key():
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
        if self.config.voice_talker == "local" and self.active_id:
            # The backend thread is the record; never shadow it with a
            # separate local list.
            return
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
                "assistant": "Loki",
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

    def _arm_hearing_timeout(self) -> None:
        """Leave Hearing you if the recognizer never closes the turn."""
        self._hearing_token = getattr(self, "_hearing_token", 0) + 1
        token = self._hearing_token

        def release() -> None:
            if token != self._hearing_token:
                return
            if "hearing" not in self.voice_status.text().lower():
                return
            if (getattr(self, "_voice_mode", "live") == "ptt"
                    and self.voice is not None
                    and getattr(self.voice, "_push", False)):
                # Still holding the key: the turn ends on release, not on a
                # pause, so the status must stay in "Hearing you".
                return
            label = ""
            if self.voice is not None and getattr(self.voice, "_session_label", ""):
                label = " · " + str(self.voice._session_label)
            self._set_voice_status(f"Listening{label}")

        QTimer.singleShot(4000, release)

    def _set_voice_status(self, text: str, *, error: bool = False) -> None:
        if "hearing" not in text.lower():
            self._hearing_token = getattr(self, "_hearing_token", 0) + 1
        display = text
        if (getattr(self, "_voice_mode", "live") == "ptt"
                and self.voice is not None and self.voice.running
                and not getattr(self.voice, "_push", False)
                and text in ("Listening", "Voice connected")):
            display = "Push to talk · hold Meta+Alt"
        if self.hex_mic_busy and self.voice is not None and not error:
            display = "Microphone in use"
        elif self._ptt_talking and not error:
            display = "Release to send"
        elif self._ptt_interrupted and display.startswith("Push to talk"):
            display = "Interrupted · please repeat"
        elif self.manual_muted and text in ("Listening", "Voice connected"):
            display = "Microphone muted"
        self.voice_status.setText(display)
        color = "#dc2626" if error else ("#9ca3af" if self.dark else "#6b7280")
        self.voice_status.setStyleSheet(f"color: {color};")
        compact = self._compact_status_text(display, error=error)
        running = self.voice is not None and self.voice.running
        loading = self._model_loading or display.startswith(("Waking", "Loading"))
        idle = error or (
            not running
            and not loading
            and display in ("Voice idle", "Voice stopped", "Voice off")
        )
        self.compact_status.set_pill(compact, idle=idle)
        self.compact_status.setAccessibleName(compact)
        self.voice_status.setAccessibleName(display)
        self.compact_status.setToolTip(display)
        self._status_pill_style(error)
        self.orb.set_state(self._sphere_state(display, error=error))

    def _sphere_state(self, text: str, *, error: bool = False) -> str:
        if error:
            return "error"
        lowered = text.lower()
        if "microphone in use" in lowered:
            return "muted"
        if "error" in lowered or "failed" in lowered or "closed" in lowered:
            return "error"
        if "speaking" in lowered or "announc" in lowered:
            return "speaking"
        if "release to send" in lowered or "hearing" in lowered or "listening" in lowered or "connected" in lowered:
            return "listening"
        if "please continue" in lowered or "please try again" in lowered:
            return "listening"
        if "muted" in lowered:
            return "muted"
        if any(
            word in lowered
            for word in ("got it", "waiting for", "checking if", "transcribing", "thinking",
                         "working", "using", "muting", "unmuting", "preparing audio", "buffering audio")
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
    def _compact_status_text(text: str, *, error: bool = False) -> str:
        if error:
            return "○ " + wake_failure_label(text)
        lowered = text.lower()
        if "unloading" in lowered:
            return "○ Unloading Haru…"
        if "unloaded" in lowered:
            return "○ Haru unloaded"
        if "waking haru" in lowered:
            return "○ Waking Haru…"
        if "microphone in use" in lowered:
            return "○ Mic in use"
        if "release to send" in lowered:
            return "● Release to send"
        if "please repeat" in lowered:
            return "○ Please repeat"
        if "shared model" in lowered:
            return "● Waiting · model"
        if "uncertain" in lowered:
            return "○ Check worker"
        if lowered.startswith("push to talk"):
            return "○ Hold Meta+Alt"
        if "transcribing" in lowered:
            return "● Transcribing…"
        if lowered.startswith(("no speech recognized", "didn't hear anything")):
            return "○ No speech heard"
        if "hearing" in lowered:
            return "● Hearing you..."
        if "checking if" in lowered:
            return "● Checking pause"
        if "please continue" in lowered:
            return "● Please continue"
        if "please try again" in lowered:
            return "● Please try again"
        if lowered.startswith("got it"):
            return "● Got it"
        if "waiting for a reply" in lowered:
            return "● Waiting for reply"
        if "preparing audio" in lowered:
            return "● Preparing audio…"
        if "buffering audio" in lowered:
            return "● Buffering audio…"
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

    def _clean_debug_data(self) -> None:
        from . import housekeeping

        threading.Thread(target=housekeeping.clean, daemon=True).start()

    def _warm_engines(self) -> None:
        """Load model kernels once so the first real sentence is not cold."""
        if self._qwen_audio is None:
            return
        voice = self.voice_name

        def work() -> None:
            try:
                self._qwen_audio.speech("Ready.", 1.0, voice)
            except Exception:
                pass  # the engines header already reports a dead voice engine

        threading.Thread(target=work, daemon=True).start()

    def _mic_watchdog(self) -> None:
        """Silence you can see: report when the mic sends nothing, then clears."""
        if self.voice is None or not self.voice.running:
            return
        if getattr(self, "hex_mic_busy", False):
            return
        capturing = getattr(self.voice, "_capturing", None)
        if callable(capturing) and not capturing():
            # Push to talk keeps the microphone closed between holds; that is
            # not a dead microphone. A genuinely dead device still reports.
            return
        last = getattr(self, "_last_mic_at", 0.0)
        quiet_for = time.monotonic() - last if last else 999
        if quiet_for > 3.0 and not getattr(self, "_mic_warned", False):
            self._mic_warned = True
            self._mirror_status("No microphone signal")
            self._status("No microphone signal yet — check the input device.", error=True)
        elif quiet_for < 1.0 and getattr(self, "_mic_warned", False):
            self._mic_warned = False
            self._mirror_status("Listening")

    def _tick_activity(self) -> None:
        # Local mode already receives conversation snapshots through the
        # pending poll; the compact view doesn't display the message pane.
        if not self._compact or self._local_backend is None:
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
            if kind == "session_snapshot":
                self._session_poll_active = False
                if event["generation"] == self._session_poll_generation:
                    if "error" in event:
                        self._status(f"OpenCode: {event['error']}", error=True)
                    else:
                        self._apply_sessions(
                            event["sessions"], notices=event.get("notices"))
            elif kind == "pending_snapshot":
                self._pending_poll_active = False
                if event["generation"] == self._selection_generation and event["data"] is not None:
                    self._apply_local_pending(event["data"])
            elif kind == "select":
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
                        self._set_voice_status("Microphone in use")
                        self._append_voice(
                            "system",
                            "Microphone in use; Loki is already paused.",
                        )
                    else:
                        self.manual_muted = desired
                        self._apply_mute_state()
                        self._append_voice(
                            "system",
                            "Microphone muted." if desired else "Microphone live.",
                        )
            elif kind == "mic_handoff":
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
                if not self._haru_unloaded:
                    self.start_voice()
            elif kind == "local_result":
                if event.get("session", self.active_id) != self.active_id:
                    continue
                text = str(event.get("text") or "")
                self._append_voice("assistant", text)
                if event.get("voice") in (None, self.voice_name):
                    self._speak_text(text)
                    if self.voice is not None and self.voice.running and not self.muted:
                        session_id = str(event.get("session") or self.active_id or "")
                        self._remember_heard_text(session_id, text)
                        self._mark_latest_assistant_heard(session_id)
                self._set_voice_status("Listening" if self.voice else "Voice idle")
            elif kind == "local_error":
                if event.get("session", self.active_id) != self.active_id:
                    continue
                self._status(str(event.get("text") or "Local turn failed"), error=True)
                self._set_voice_status("Voice idle")
            elif kind == "local_preview":
                wav = event.get("wav") or b""
                if wav:
                    threading.Thread(target=self._play_wav, args=(wav,), daemon=True).start()
            elif kind == "haru_unloaded":
                self._haru_unloading = False
                if not event.get("ok"):
                    self._set_voice_status("Haru is still in memory", error=True)
                    self._status("Haru did not exit.", error=True)
                elif event.get("reload"):
                    self.start_voice()
                else:
                    self._set_voice_status("Haru unloaded")
                    self._status("Haru is out of memory. Load starts it again.")
                self._refresh_haru_state()
            elif kind == "model_failed":
                # A missing engine must be recoverable from the window itself.
                self.show_engines()
                self._model_loading = False
                detail = str(event.get("detail") or "model did not start")
                self._set_voice_status(detail, error=True)
                self._status(f"Voice model: {detail}", error=True)
            elif kind == "voice_event":
                ev = event.get("event") or {}
                etype = str(ev.get("type") or "")
                text = str(ev.get("text") or "")
                if isinstance(self.voice, HaruVoiceClient):
                    self.voice.log(
                        f"opencode {etype} [{ev.get('sessionTitle') or '?'}] "
                        f"{' '.join(text.split())[:160]}"
                    )
                origin = str(ev.get("sessionId") or "")
                if origin != self.active_id:
                    if etype in ("reasoner.question", "reasoner.completed", "dispatch.failed") and text:
                        self._append_voice("system", text, origin)
                    continue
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

    def _backend_unavailable(self, base: str) -> None:
        """A dead backend is recoverable in the window, not a dead end."""
        self._status(f"Backend {base} is unavailable.", error=True)
        self.show_engines()
        self._engines.refresh()

    def _status(self, text: str, *, error: bool = False) -> None:
        self.statusBar().showMessage(text)
        color = "#dc2626" if error else ("#9ca3af" if self.dark else "#6b7280")
        self.voice_status.setStyleSheet(f"color: {color};")

    @staticmethod
    def _scroll_bottom(browser: QTextBrowser) -> None:
        bar = browser.verticalScrollBar()
        bar.setValue(bar.maximum())

    def resizeEvent(self, event: Any) -> None:  # noqa: N802
        super().resizeEvent(event)
        QTimer.singleShot(0, self._anchor_conversation_bottom)

    def closeEvent(self, event: Any) -> None:  # noqa: N802
        try:
            self._remember_compact_position()
            self._hex_stop.set()
            if getattr(self, "_ptt_watcher", None) is not None:
                self._ptt_watcher.stop()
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

QScrollBar:vertical { background: transparent; width: 10px; margin: 2px; }
QScrollBar::handle:vertical { background: #3a3a3a; border-radius: 4px; min-height: 28px; }
QScrollBar::handle:vertical:hover { background: #555555; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background: transparent; }
QScrollBar:horizontal { background: transparent; height: 10px; margin: 2px; }
QScrollBar::handle:horizontal { background: #3a3a3a; border-radius: 4px; min-width: 28px; }
QScrollBar::handle:horizontal:hover { background: #555555; }
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal { width: 0; }
QFrame#engDivider { background: #2c2c2c; border: none; }
QFrame#uttStrip { background: transparent; }
QFrame#uttCard { background: #141414; border: 1px solid #2c2c2c; border-radius: 8px; }
QFrame#engChip { background: transparent; }
QLabel#engName { color: #cfcfcf; font-size: 11px; }
QLabel#engDot { font-size: 11px; }
QFrame#seg QPushButton#engBtn { color: #9a9a9a; padding: 2px 6px; font-size: 10px; background: transparent; }
QFrame#seg QPushButton#engBtn:hover { color: #ffffff; background: #000000; }
QFrame#seg { border: 1px solid #2c2c2c; border-radius: 10px; background: #141414; }
QFrame#seg QPushButton { border: none; border-radius: 7px; background: transparent; padding: 6px 10px; }
QPushButton[hovered="true"] { background: #000000; color: #ffffff; }
QFrame#seg QPushButton:hover { background: #000000; }
QFrame#seg QPushButton#primary { background: #f5f5f5; color: #111111; font-weight: 600; }
QFrame#seg QPushButton#primary[live="true"] { background: #16a34a; color: #06170c; }
QFrame#seg QPushButton#model[live="true"] { background: #16a34a; color: #06170c; font-weight: 600; }
QFrame#seg QPushButton[ptt="armed"] { background: #16a34a; color: #06170c; font-weight: 600; }
QFrame#seg QPushButton[ptt="talking"] { background: #dc2626; color: #ffffff; font-weight: 600; }
QFrame#seg QPushButton#primary:hover { background: #ffffff; }
QFrame#seg QComboBox { border: none; background: transparent; }
QPushButton:hover { background: #000000; border-color: #f5f5f5; }
QPushButton:disabled { color: #6b7280; background: #101010; }
QStatusBar { color: #9ca3af; }
QSplitter::handle { background: #3a3a3a; }
QSplitter::handle:hover { background: #60a5fa; }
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

QScrollBar:vertical { background: transparent; width: 10px; margin: 2px; }
QScrollBar::handle:vertical { background: #c4c4c4; border-radius: 4px; min-height: 28px; }
QScrollBar::handle:vertical:hover { background: #9a9a9a; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background: transparent; }
QScrollBar:horizontal { background: transparent; height: 10px; margin: 2px; }
QScrollBar::handle:horizontal { background: #c4c4c4; border-radius: 4px; min-width: 28px; }
QScrollBar::handle:horizontal:hover { background: #9a9a9a; }
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal { width: 0; }
QFrame#engDivider { background: #dcdcdc; border: none; }
QFrame#uttStrip { background: transparent; }
QFrame#uttCard { background: #ffffff; border: 1px solid #dcdcdc; border-radius: 8px; }
QFrame#engChip { background: transparent; }
QLabel#engName { color: #2c2c2c; font-size: 11px; }
QLabel#engDot { font-size: 11px; }
QFrame#seg QPushButton#engBtn { color: #6b6b6b; padding: 2px 6px; font-size: 10px; background: transparent; }
QFrame#seg QPushButton#engBtn:hover { color: #ffffff; background: #111111; }
QFrame#seg { border: 1px solid #d9d9d9; border-radius: 10px; background: #ffffff; }
QFrame#seg QPushButton { border: none; border-radius: 7px; background: transparent; padding: 6px 10px; }
QPushButton[hovered="true"] { background: #111111; color: #ffffff; }
QFrame#seg QPushButton:hover { background: #111111; color: #ffffff; }
QFrame#seg QPushButton#primary { background: #111111; color: #ffffff; font-weight: 600; }
QFrame#seg QPushButton#primary[live="true"] { background: #16a34a; color: #ffffff; }
QFrame#seg QPushButton#model[live="true"] { background: #047857; color: #ffffff; font-weight: 600; }
QFrame#seg QPushButton[ptt="armed"] { background: #047857; color: #ffffff; font-weight: 600; }
QFrame#seg QPushButton[ptt="talking"] { background: #b91c1c; color: #ffffff; font-weight: 600; }
QFrame#seg QComboBox { border: none; background: transparent; padding: 4px 6px; }
QPushButton:hover { background: #111111; color: #ffffff; }
QPushButton:disabled { color: #9ca3af; background: #eeeeee; }
QStatusBar { color: #555555; }
QSplitter::handle { background: #cfcfcf; }
QSplitter::handle:hover { background: #3b82f6; }
QComboBox { background: #ffffff; border: 1px solid #c8c8c8; border-radius: 7px; padding: 6px; color: #111111; }
QComboBox QAbstractItemView { background: #ffffff; color: #111111; selection-background-color: #111111; selection-color: #ffffff; }
"""

COMPACT_QSS = """
QMainWindow, #stack, #lokiCard { background: transparent; border: none; }
QToolTip { background: #111111; color: #f5f5f5; border: 1px solid #f5f5f5; padding: 4px 7px; }
"""
