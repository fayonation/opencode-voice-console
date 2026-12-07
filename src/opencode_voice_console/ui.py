from __future__ import annotations

import html
import queue
import subprocess
import time
from dataclasses import dataclass
from typing import Any

from PySide6.QtCore import QRectF, QSettings, Qt, QTimer
from PySide6.QtGui import QColor, QPainter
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
    QSplitter,
    QStackedWidget,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from .config import Config
from .opencode import Message, OpenCodeClient, OpenCodeError, Session
from .prompts import build_instructions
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


class WaveformWidget(QWidget):
    """A small decaying bar waveform fed by mic/audio level events."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._levels = [0.0] * 42
        self._muted = False
        self.setMinimumHeight(54)
        self._timer = QTimer(self)
        self._timer.setInterval(70)
        self._timer.timeout.connect(self._decay)
        self._timer.start()

    def set_level(self, value: float) -> None:
        level = max(0.0, min(1.0, float(value)))
        self._levels.append(level)
        self._levels = self._levels[-42:]
        self.update()

    def set_muted(self, muted: bool) -> None:
        self._muted = bool(muted)
        self.update()

    def _decay(self) -> None:
        self._levels = [max(0.0, value * 0.90 - 0.005) for value in self._levels]
        self._levels.append(0.0)
        self._levels = self._levels[-42:]
        self.update()

    def paintEvent(self, _event: Any) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        width = max(1, self.width())
        height = max(1, self.height())
        count = len(self._levels)
        gap = 3.0
        bar_width = max(2.0, (width - (count - 1) * gap) / count)
        color = QColor("#6b7280") if self._muted else QColor("#34d399")
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(color)
        for index, level in enumerate(self._levels):
            bar_height = max(2.0, level * (height - 10))
            x = index * (bar_width + gap)
            y = (height - bar_height) / 2
            painter.drawRoundedRect(QRectF(x, y, bar_width, bar_height), bar_width / 2, bar_width / 2)
        painter.end()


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
        self._assistant_live = False
        self._last_assistant: dict[str, Message] = {}
        self._voice_retries = 0
        self._voice_retry_pending = False
        self.settings = QSettings("opencode-voice-console", "voice-console")
        self.muted = False
        self._compact = False
        self._normal_size = None
        self._normal_pos = None

        self.setWindowTitle("OpenCode Voice Console")
        self.resize(1180, 760)
        self.setMinimumSize(900, 560)
        self._build_ui()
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
        self.voice_status = QLabel("Voice idle")
        self.voice_status.setStyleSheet("color: #9ca3af;")
        controls.addWidget(self.start_voice_btn)
        controls.addWidget(self.stop_voice_btn)
        controls.addWidget(self.mute_btn)
        controls.addWidget(self.compact_btn)
        controls.addWidget(self.voice_status, 1)
        right_layout.addLayout(controls)

        voice_row = QHBoxLayout()
        self.voice_input = QLineEdit()
        self.voice_input.setPlaceholderText("Ask by text (voice fallback)…")
        self.voice_input.returnPressed.connect(self.send_voice_text)
        voice_send = QPushButton("Send to voice")
        voice_send.clicked.connect(self.send_voice_text)
        voice_row.addWidget(self.voice_input, 1)
        voice_row.addWidget(voice_send)
        right_layout.addLayout(voice_row)

        direct_row = QHBoxLayout()
        self.direct_input = QLineEdit()
        self.direct_input.setPlaceholderText("Message the selected session directly…")
        self.direct_input.returnPressed.connect(self.send_direct)
        direct_send = QPushButton("Send to session")
        direct_send.clicked.connect(self.send_direct)
        direct_row.addWidget(self.direct_input, 1)
        direct_row.addWidget(direct_send)
        right_layout.addLayout(direct_row)

        root.addWidget(left)
        root.addWidget(right)
        root.setSizes([340, 840])
        self.full_widget = root
        self.compact_widget = self._build_compact()
        self.stack = QStackedWidget(self)
        self.stack.addWidget(self.full_widget)
        self.stack.addWidget(self.compact_widget)
        self.setCentralWidget(self.stack)
        self.stack.setCurrentWidget(self.full_widget)

        self._render_voice()
        self._render_session(None, [])

    def _build_compact(self) -> QWidget:
        box = QWidget()
        box.setObjectName("compactBox")
        layout = QVBoxLayout(box)
        layout.setContentsMargins(10, 8, 10, 8)
        layout.setSpacing(6)

        top = QHBoxLayout()
        self.compact_combo = QComboBox()
        self.compact_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.compact_combo.currentIndexChanged.connect(self._on_compact_combo)
        expand = QPushButton("Expand")
        expand.clicked.connect(lambda: self.set_compact(False))
        top.addWidget(self.compact_combo, 1)
        top.addWidget(expand)
        layout.addLayout(top)

        self.wave = WaveformWidget()
        layout.addWidget(self.wave, 1)

        bottom = QHBoxLayout()
        self.compact_status = QLabel("Voice idle")
        self.compact_status.setStyleSheet("color: #9ca3af;")
        self.compact_mute = QPushButton("Mute")
        self.compact_mute.clicked.connect(self.toggle_mute)
        bottom.addWidget(self.compact_status, 1)
        bottom.addWidget(self.compact_mute)
        layout.addLayout(bottom)
        return box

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

    # -- compact window / mute -------------------------------------

    def set_compact(self, compact: bool) -> None:
        if compact == self._compact:
            return
        self._compact = compact
        if compact:
            self._normal_size = self.size()
            self._normal_pos = self.pos()
            self.stack.setCurrentWidget(self.compact_widget)
            self.statusBar().hide()
            self.setMinimumSize(420, 150)
            self.resize(500, 195)
            self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)
            self.show()
        else:
            self.stack.setCurrentWidget(self.full_widget)
            self.statusBar().show()
            self.setMinimumSize(900, 560)
            if self._normal_size is not None:
                self.resize(self._normal_size)
            if self._normal_pos is not None:
                self.move(self._normal_pos)
            self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, False)
            self.show()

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
        self.compact_mute.setText(label)
        self.wave.set_muted(self.muted)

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
            item.setForeground(QColor("#fbbf24" if session.busy else "#4ade80"))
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
        self._render_session(session, messages)

    def _refresh_active_messages(self) -> None:
        session = self._active_session()
        if session is None:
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
        messages = sorted(merged.values(), key=lambda message: message.created)
        self._render_session(session, messages[-12:])

    def _render_session(self, session: Session | None, messages: list[Message]) -> None:
        if session is None:
            self.session_view.setHtml(
                "<div style='color:#6b7280;font-style:italic'>Select a session.</div>"
            )
            return
        at_bottom = self._at_bottom(self.session_view)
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
        self.voice_status.setText("Connecting…")
        self.voice.start()
        self._status("Voice starting…")

    def stop_voice(self) -> None:
        if self.voice is not None:
            self.voice.stop()
            self.voice = None
        self.muted = False
        self._update_mute_buttons()
        self._set_voice_state(False)
        self.voice_status.setText("Voice stopped")

    def _set_voice_state(self, running: bool) -> None:
        self.start_voice_btn.setEnabled(not running)
        self.stop_voice_btn.setEnabled(running)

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

    def send_voice_text(self) -> None:
        text = self.voice_input.text().strip()
        if not text:
            return
        if self.voice is None or not self.voice.running:
            self._status("Start voice first.", error=True)
            return
        self.voice.send_text(text)
        self._append_voice("user", text)
        self.voice_input.clear()
        self._set_voice_status("Thinking…")

    def _drain_voice(self) -> None:
        while True:
            try:
                event = self.voice_events.get_nowait()
            except queue.Empty:
                return
            kind = event.get("type")
            if kind in ("mic_level", "audio_level"):
                self.wave.set_level(float(event.get("value") or 0.0))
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
        at_bottom = self._at_bottom(self.voice_view)
        if not self.voice_history:
            self.voice_view.setHtml(
                "<div style='color:#6b7280;font-style:italic'>Start voice and talk, "
                "or use the text fallback.</div>"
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
        self.voice_status.setStyleSheet("color: #f87171;" if error else "color: #9ca3af;")
        self.compact_status.setText(text)
        self.compact_status.setStyleSheet(
            "color: #f87171;" if error else "color: #9ca3af;"
        )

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
                self.voice.announce(
                    f'Session "{pending.title}" finished. Its latest reply: "{text}" '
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

    # -- direct send ------------------------------------------------

    def send_direct(self) -> None:
        text = self.direct_input.text().strip()
        if not text:
            return
        session = self._active_session()
        if session is None:
            self._status("Select a session first.", error=True)
            return
        try:
            sent = self.client.prompt(session.id, text, delivery="queue")
        except (OpenCodeError, Exception) as exc:
            self._status(f"Send failed: {exc}", error=True)
            return
        sent_ms = int((sent.get("time") or {}).get("created") or (time.time() * 1000))
        prompt_id = str(sent.get("id") or "")
        self.pending[session.id] = PendingSend(
            session_id=session.id,
            title=session.title,
            sent_ms=sent_ms,
            prompt_id=prompt_id,
            created_at=time.monotonic(),
        )
        self.direct_input.clear()
        self._status(f"Sent directly to {session.title}")
        self._refresh_active_messages()

    # -- helpers ----------------------------------------------------

    def _status(self, text: str, *, error: bool = False) -> None:
        self.statusBar().showMessage(text)
        if error:
            self.voice_status.setStyleSheet("color: #f87171;")
        else:
            self.voice_status.setStyleSheet("color: #9ca3af;")

    @staticmethod
    def _at_bottom(browser: QTextBrowser) -> bool:
        bar = browser.verticalScrollBar()
        return bar.value() >= bar.maximum() - 24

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
QGroupBox { border: 1px solid #2a2a2a; border-radius: 8px; margin-top: 10px; padding-top: 8px; }
QGroupBox::title { subcontrol-origin: margin; left: 10px; padding: 0 4px; color: #9ca3af; }
QListWidget { background: #0b0b0b; border: 1px solid #262626; border-radius: 8px; padding: 4px; }
QListWidget::item { padding: 7px 6px; border-radius: 5px; }
QListWidget::item:selected { background: #1d4ed8; color: white; }
QTextBrowser { background: #0b0b0b; border: 1px solid #262626; border-radius: 8px; padding: 6px; }
QLineEdit { background: #0b0b0b; border: 1px solid #333; border-radius: 7px; padding: 7px; color: #e5e7eb; }
QLineEdit:focus { border-color: #3b82f6; }
QPushButton { background: #1f2937; border: 1px solid #374151; border-radius: 7px; padding: 7px 12px; }
QPushButton:hover { border-color: #3b82f6; }
QPushButton:disabled { color: #6b7280; background: #151515; }
QStatusBar { color: #9ca3af; }
QSplitter::handle { background: #1f1f1f; }
#compactBox { background: #0b0b0b; border: 1px solid #333; border-radius: 10px; }
QComboBox { background: #0b0b0b; border: 1px solid #333; border-radius: 7px; padding: 6px; color: #e5e7eb; }
QComboBox QAbstractItemView { background: #0b0b0b; color: #e5e7eb; selection-background-color: #1d4ed8; }
"""
