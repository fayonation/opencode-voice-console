from __future__ import annotations

import math
from typing import Any

from PySide6.QtCore import QElapsedTimer, QRectF, Qt, QTimer, Slot, Signal
from PySide6.QtGui import (
    QColor,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPalette,
    QPen,
    QPixmap,
)
from PySide6.QtWidgets import (
    QComboBox,
    QPushButton,
    QSizePolicy,
    QStyle,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionComboBox,
    QStylePainter,
    QWidget,
)

CARD_WIDTH = 300
CARD_HEIGHT_BASE = 420  # body height with no pinned sessions
CARD_HEIGHT_EXT = 460   # body height while the pin row is shown
PIN_ROW_HEIGHT = 36     # pin button height
PIN_ROW_TOP = 376       # just below the mic / expand row
_RING_POINTS = tuple(
    (phi, math.cos(phi), math.sin(phi))
    for phi in (math.tau * index / 72 for index in range(72))
)


class ParticleSphere(QWidget):
    """The dotted globe from the Loki handoff.

    Call ``set_activity`` with a normalised 0..1 envelope from the microphone or
    the outgoing speech stream. The widget only reads it on the GUI thread.
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setMinimumSize(180, 180)
        self.setMaximumSize(180, 180)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.state = "ready"
        self.target = 0.0
        self.level = 0.0
        self.angle = 0.0
        self.time = 0.0
        self.dark = True
        self._points = []
        suits = (
            self._heart_path(),
            self._diamond_path(),
            self._club_path(),
            self._spade_path(),
        )
        self._suits = suits
        index = 0
        for row in range(10):
            lat = -1.45 + row * 2.9 / 9
            count = max(3, round(18 * math.cos(lat)))
            for column in range(count):
                lon = 2 * math.pi * column / count
                sin_lat, cos_lat = math.sin(lat), math.cos(lat)
                sin_lon, cos_lon = math.sin(lon), math.cos(lon)
                self._points.append(
                    (
                        cos_lat * sin_lon,
                        sin_lat,
                        cos_lat * cos_lon,
                        -sin_lat * sin_lon,
                        -sin_lat * cos_lon,
                        cos_lat,
                        lat,
                        lon,
                        index % len(suits),
                    )
                )
                index += 1
        self.clock = QElapsedTimer()
        self.clock.start()
        self.timer = QTimer(self)
        self.timer.setTimerType(Qt.TimerType.PreciseTimer)
        self.timer.timeout.connect(self.tick)

    # -- compatibility / control API -------------------------------

    @Slot(float)
    def set_activity(self, value: float) -> None:
        self.target = max(0.0, min(1.0, float(value)))

    def set_level(self, value: float) -> None:
        self.set_activity(value)

    @Slot(str)
    def set_state(self, state: str) -> None:
        state = str(state).lower()
        if self.state == state:
            return
        self.state = state
        if self.state not in ("listening", "speaking"):
            self.target = 0.0
        self.clock.restart()
        self._sync_timer()
        self.update()

    def _sync_timer(self) -> None:
        if not self.isVisible():
            self.timer.stop()
            return
        interval = {
            "ready": 32,
            "connecting": 32,
            "listening": 16,
            "speaking": 16,
            "thinking": 16,
            "muted": 0,
            "error": 0,
        }.get(self.state, 80)
        if interval <= 0:
            self.timer.stop()
        elif not self.timer.isActive() or self.timer.interval() != interval:
            self.timer.start(interval)

    def set_muted(self, muted: bool) -> None:
        self.set_state("muted" if muted else "ready")

    def set_active(self, active: bool) -> None:
        if active:
            if self.state in ("ready", "muted", "error"):
                self.set_state("listening")
        elif self.state not in ("muted", "error"):
            self.set_state("ready")

    def set_dark(self, dark: bool) -> None:
        self.dark = bool(dark)
        self.update()

    def showEvent(self, event: Any) -> None:  # noqa: N802
        self.clock.restart()
        self._sync_timer()
        super().showEvent(event)

    def hideEvent(self, event: Any) -> None:  # noqa: N802
        self.timer.stop()
        super().hideEvent(event)

    # -- animation -------------------------------------------------

    def tick(self) -> None:
        if not self.isVisible():
            return
        dt = self.clock.restart() / 1000
        if self.state in ("muted", "error"):
            return
        self.time += dt
        speed = {
            "ready": 7,
            "listening": 10,
            "speaking": 16,
            "thinking": 40,
            "connecting": 7,
        }.get(self.state, 7)
        self.angle = (self.angle + math.radians(speed) * dt) % math.tau
        target = self.target if self.state in ("listening", "speaking") else 0.0
        tau = 0.045 if target > self.level else 0.18
        self.level += (target - self.level) * (1 - math.exp(-dt / tau))
        self.update()

    # -- suit glyphs -----------------------------------------------

    @staticmethod
    def _heart_path() -> QPainterPath:
        path = QPainterPath()
        path.moveTo(0, 0.92)
        path.cubicTo(-0.5, 0.4, -1.1, -0.05, -1.0, -0.55)
        path.cubicTo(-0.92, -0.95, -0.35, -1.02, 0, -0.55)
        path.cubicTo(0.35, -1.02, 0.92, -0.95, 1.0, -0.55)
        path.cubicTo(1.1, -0.05, 0.5, 0.4, 0, 0.92)
        path.closeSubpath()
        return path

    @staticmethod
    def _diamond_path() -> QPainterPath:
        path = QPainterPath()
        path.moveTo(0, -1)
        path.lineTo(0.78, 0)
        path.lineTo(0, 1)
        path.lineTo(-0.78, 0)
        path.closeSubpath()
        return path

    @staticmethod
    def _club_path() -> QPainterPath:
        path = QPainterPath()
        path.addEllipse(QRectF(-0.9, -0.2, 0.86, 0.86))
        path.addEllipse(QRectF(0.04, -0.2, 0.86, 0.86))
        path.addEllipse(QRectF(-0.43, -1.0, 0.86, 0.86))
        path.addRect(QRectF(-0.2, 0.36, 0.4, 0.9))
        path.setFillRule(Qt.FillRule.WindingFill)
        return path

    @staticmethod
    def _spade_path() -> QPainterPath:
        path = QPainterPath()
        path.moveTo(0, -1.02)
        path.cubicTo(0.55, -0.45, 1.05, -0.1, 0.98, 0.32)
        path.cubicTo(0.92, 0.7, 0.45, 0.8, 0, 0.48)
        path.cubicTo(-0.45, 0.8, -0.92, 0.7, -0.98, 0.32)
        path.cubicTo(-1.05, -0.1, -0.55, -0.45, 0, -1.02)
        path.closeSubpath()
        stem = QPainterPath()
        stem.moveTo(-0.24, 0.3)
        stem.lineTo(0.24, 0.3)
        stem.lineTo(0.13, 1.0)
        stem.lineTo(-0.13, 1.0)
        stem.closeSubpath()
        path.addPath(stem)
        path.setFillRule(Qt.FillRule.WindingFill)
        return path

    # -- painting --------------------------------------------------

    def _draw_wave_ring(
        self,
        painter: QPainter,
        ink: QColor,
        activity: float,
        breathe: float,
        swallow: float,
        squash: float,
    ) -> None:
        path = QPainterPath()
        for index, (phi, cosine, sine) in enumerate(_RING_POINTS):
            wave = activity * (
                0.095 * math.sin(phi * 3 + self.time * 9)
                + 0.05 * math.sin(phi * 5 - self.time * 7)
                + 0.024 * math.sin(phi * 9 + self.time * 12)
            ) if activity else 0.0
            radius = 66 * (1 + breathe + swallow + wave)
            radius = max(54.0, min(80.0, radius))
            px = radius * cosine * squash
            py = radius * sine
            if index == 0:
                path.moveTo(px, py)
            else:
                path.lineTo(px, py)
        path.closeSubpath()
        ring = QColor(ink)
        ring.setAlpha(48)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(ring, 0.9))
        painter.drawPath(path)

    def paintEvent(self, _event: Any) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.translate(self.width() / 2, self.height() / 2)
        scale = min(self.width(), self.height()) / 180
        painter.scale(scale, scale)
        ink = QColor("#f5f5f5") if self.dark else QColor("#000000")
        cosine, sine = math.cos(self.angle), math.sin(self.angle)
        active = self.state in ("speaking", "listening")
        if active:
            gain = 5.0 if self.state == "speaking" else 4.0
            activity = min(1.0, self.level * gain)
            if self.state == "speaking":
                # Never let the cards go slack between syllables.
                activity = max(0.34, activity)
        else:
            activity = 0.0
        breathe = 0.018 * math.sin(self.time * 1.6)
        swallow = activity * 0.10 * math.sin(self.time * 9.0)
        squash = 1.0 + activity * 0.075 * math.sin(self.time * 4.5)
        self._draw_wave_ring(
            painter,
            ink,
            activity,
            breathe,
            swallow,
            squash,
        )
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(ink)
        for x, y, z, dlat_x, dlat_z, dlat_y, lat, lon, suit in self._points:
            xx, zz = x * cosine + z * sine, z * cosine - x * sine
            if zz <= 0:
                continue
            ripple = activity * (
                0.17 * math.sin(lat * 5 + lon * 2 + self.time * 9)
                + 0.08 * math.sin(lat * 9 - self.time * 13 + lon * 3)
                + 0.04 * math.sin(lon * 7 + self.time * 15)
            ) if activity else 0.0
            if self.state == "thinking":
                ripple += 0.02 * math.sin(self.time * 4 + lat * 4)
            radius = 66 * (1 + breathe + swallow + ripple)
            radius = max(54.0, min(80.0, radius))
            px = radius * xx * squash
            py = radius * y
            if activity:
                px += activity * 7.2 * math.sin(lat * 6 + self.time * 11)
                py += activity * 5.0 * math.sin(lon * 3 + self.time * 8)
            size = (1.2 + 4.4 * zz) * (1 + 0.55 * activity)
            size *= 1 + 0.12 * math.sin(self.time * 4.5 + lat * 3 + lon * 2)
            size = max(0.7, size)
            sx = size * (0.42 + 0.58 * zz)
            screen_dx = dlat_x * cosine + dlat_z * sine
            tilt = math.degrees(math.atan2(-screen_dx, dlat_y)) * 0.55
            if activity:
                tilt += activity * 18.0 * math.sin(lat * 4 + lon * 3 + self.time * 10)
            painter.save()
            painter.translate(px, py)
            painter.rotate(tilt)
            painter.scale(max(0.1, sx), max(0.1, size))
            painter.drawPath(self._suits[suit])
            painter.restore()
        painter.end()


class PinDelegate(QStyledItemDelegate):
    """Draws a pin toggle at the right of each session row.

    QListView has no per-row widgets that stay laid out, so the toggle is
    painted here; a click on it is reported to the combo, which owns the
    pin state. Row 0 ("New session") gets no toggle.
    """

    WIDTH = 26

    def __init__(self, combo: "SessionCombo") -> None:
        super().__init__(combo)
        self._combo = combo

    @staticmethod
    def icon_rect(rect) -> QRectF:
        return QRectF(rect.right() - PinDelegate.WIDTH + 4, rect.top() + 4,
                      PinDelegate.WIDTH - 10, rect.height() - 8)

    def paint(self, painter, option, index):
        super().paint(painter, option, index)
        if index.row() == 0 or not index.isValid():
            return
        from .assets import icon
        pinned = bool(index.data(Qt.ItemDataRole.UserRole + 1))
        ink = option.palette.color(
            QPalette.ColorRole.HighlightedText
            if option.state & QStyle.StateFlag.State_Selected
            else QPalette.ColorRole.Text)
        icon(pinned and "star" or "pin", ink.name(), 14).paint(
            painter, self.icon_rect(option.rect).toRect())


class SessionCombo(QComboBox):
    """Compact combo: short closed label, full scrollable titles when open."""

    pinRowToggled = Signal(int, bool)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setMaxVisibleItems(7)
        self.setItemDelegate(PinDelegate(self))
        view = self.view()
        view.setMinimumWidth(280)
        view.setTextElideMode(Qt.TextElideMode.ElideRight)
        view.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        # QListView does not hand mouse releases to the delegate, so the
        # pin-toggle hit test lives here instead.
        view.viewport().installEventFilter(self)

    def eventFilter(self, obj, event):  # noqa: N802
        from PySide6.QtCore import QEvent
        if (event.type() == QEvent.Type.MouseButtonRelease
                and obj is self.view().viewport()):
            view = self.view()
            pos = event.position().toPoint()
            index = view.indexAt(pos)
            if (index.isValid() and index.row() > 0
                    and PinDelegate.icon_rect(
                        view.visualRect(index)).contains(pos)):
                self.pinRowToggled.emit(
                    index.row(),
                    not bool(index.data(Qt.ItemDataRole.UserRole + 1)))
                return True  # stay open; do not activate the row
        return super().eventFilter(obj, event)

    def showPopup(self) -> None:  # noqa: N802
        super().showPopup()
        QTimer.singleShot(0, self._fit_popup)

    def _fit_popup(self) -> None:
        view = self.view()
        popup = view.window()
        if popup is None or not popup.isVisible():
            return
        width = 300
        frame = max(2, view.frameWidth() * 2)
        rows = view.model().rowCount() if view.model() is not None else 0
        row = 26
        height = min(260, max(140, row * (rows + 1) + frame + 10))
        popup.setFixedSize(width, height)
        view.setFixedSize(width - frame, height - frame)
        view.scrollToTop()
        screen = self.screen()
        if screen is not None:
            area = screen.availableGeometry()
            x = max(area.left(), min(popup.x(), area.right() - width + 1))
            y = popup.y()
            if y + height > area.bottom():
                y = max(
                    area.top(),
                    self.mapToGlobal(self.rect().topLeft()).y() - height,
                )
            popup.move(x, y)

    def paintEvent(self, event: Any) -> None:  # noqa: N802
        painter = QStylePainter(self)
        option = QStyleOptionComboBox()
        self.initStyleOption(option)
        field = self.style().subControlRect(
            QStyle.ComplexControl.CC_ComboBox,
            option,
            QStyle.SubControl.SC_ComboBoxEditField,
            self,
        )
        available = field.width()
        icon_size = self.iconSize()
        if not option.currentIcon.isNull() and not icon_size.isEmpty():
            available -= icon_size.width() + 6
        option.currentText = self.fontMetrics().elidedText(
            option.currentText,
            Qt.TextElideMode.ElideRight,
            max(0, available),
        )
        painter.drawComplexControl(QStyle.ComplexControl.CC_ComboBox, option)
        painter.drawControl(QStyle.ControlElement.CE_ComboBoxLabel, option)


class StatusPill(QPushButton):
    """The outlined status control. When idle it offers 'Wake up' on hover."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._idle = True
        self._base = "○ Voice off"
        self.setText(self._base)

    def set_pill(self, text: str, *, idle: bool) -> None:
        self._base = text
        self._idle = idle
        self.setText("Wake up" if idle and self.underMouse() else text)

    def enterEvent(self, event: Any) -> None:  # noqa: N802
        if self._idle:
            self.setText("Wake up")
        super().enterEvent(event)

    def leaveEvent(self, event: Any) -> None:  # noqa: N802
        if self._idle:
            self.setText(self._base)
        super().leaveEvent(event)


class LokiCard(QWidget):
    """300x420 playing-card surface with transparent rounded corners."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("lokiCard")
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setAutoFillBackground(False)
        self.setStyleSheet("background: transparent;")
        self._dark = True
        self._art: QPixmap | None = None
        self.pins: list = []

    def set_dark(self, dark: bool) -> None:
        if self._dark == bool(dark):
            return
        self._dark = bool(dark)
        self._art = None
        self.update()

    # -- painting --------------------------------------------------

    def resizeEvent(self, event: Any) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._art = None

    def paintEvent(self, _event: Any) -> None:  # noqa: N802
        ratio = self.devicePixelRatioF()
        height = max(1, self.height())
        key = (ratio, height)
        if self._art is None or getattr(self, "_art_key", None) != key:
            art = QPixmap(math.ceil(CARD_WIDTH * ratio), math.ceil(height * ratio))
            art.setDevicePixelRatio(ratio)
            art.fill(Qt.GlobalColor.transparent)
            self._paint_art(art)
            self._art = art
            self._art_key = key
        painter = QPainter(self)
        painter.drawPixmap(0, 0, self._art)
        painter.end()

    def _surface_colour(self) -> QColor:
        return QColor("#050505") if self._dark else QColor("#ffffff")

    def _paint_art(self, art: QPixmap) -> None:
        painter = QPainter(art)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        ink = QColor("#f5f5f5") if self._dark else QColor("#111111")
        card = QColor("#050505") if self._dark else QColor("#ffffff")

        height = max(1, art.height() / art.devicePixelRatio())
        drop = height - CARD_HEIGHT_BASE  # extra room when pins are shown

        body = QPainterPath()
        body.addRoundedRect(QRectF(0, 0, CARD_WIDTH, height), 20, 20)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(card)
        painter.drawPath(body)

        self._draw_border(painter, ink, drop)
        self._draw_divider(painter, ink)
        self._draw_star(painter, 37, 63, 10, ink)
        self._draw_star(painter, 272, height - 43, 6, ink)
        self._draw_star(painter, 68, 232, 10, ink)
        self._draw_star(painter, 232, 232, 10, ink)
        self._draw_jester(painter, 8, 8, 38, 28, ink, rotate=False)
        self._draw_jester(painter, 252, height - 35, 38, 28, ink, rotate=True)
        painter.end()

    @staticmethod
    def _fading_line(
        painter: QPainter,
        start: tuple[float, float],
        end: tuple[float, float],
        ink: QColor,
        *,
        solid_at_start: bool,
    ) -> None:
        gradient = QLinearGradient(start[0], start[1], end[0], end[1])
        solid = QColor(ink)
        clear = QColor(ink)
        clear.setAlpha(0)
        if solid_at_start:
            gradient.setColorAt(0.0, solid)
            gradient.setColorAt(0.35, solid)
            gradient.setColorAt(1.0, clear)
        else:
            gradient.setColorAt(0.0, clear)
            gradient.setColorAt(0.65, solid)
            gradient.setColorAt(1.0, solid)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(gradient, 1.1))
        painter.drawLine(
            int(round(start[0])),
            int(round(start[1])),
            int(round(end[0])),
            int(round(end[1])),
        )

    def _draw_border(self, painter: QPainter, ink: QColor, drop: float = 0.0) -> None:
        # Top-right long bracket: horizontal, concave corner, vertical.
        self._fading_line(painter, (215, 11), (276, 11), ink, solid_at_start=False)
        path = QPainterPath()
        path.moveTo(276, 11)
        path.quadTo(276, 25, 289, 25)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(ink, 1.1))
        painter.drawPath(path)
        self._fading_line(painter, (289, 25), (289, 120), ink, solid_at_start=True)

        # Top-left short strokes.
        self._fading_line(painter, (81, 11), (51, 11), ink, solid_at_start=True)
        self._fading_line(painter, (10, 60), (10, 120), ink, solid_at_start=True)

        # Bottom-left long bracket, anchored to the body bottom.
        b1 = 395 + drop
        self._fading_line(painter, (11, b1), (11, 305), ink, solid_at_start=True)
        path = QPainterPath()
        path.moveTo(11, b1)
        path.quadTo(24, b1, 24, b1 + 14)
        painter.setPen(QPen(ink, 1.1))
        painter.drawPath(path)
        self._fading_line(painter, (24, b1 + 14), (83, b1 + 14), ink, solid_at_start=True)

        # Bottom-right short strokes, stopping before the jester hat.
        self._fading_line(painter, (289, 305), (289, 370), ink, solid_at_start=True)
        self._fading_line(painter, (246, b1 + 14), (217, b1 + 14), ink, solid_at_start=True)

    def _draw_divider(self, painter: QPainter, ink: QColor) -> None:
        self._fading_line(painter, (103, 266), (141, 266), ink, solid_at_start=False)
        self._fading_line(painter, (159, 266), (197, 266), ink, solid_at_start=True)
        self._draw_star(painter, 150, 266, 7, ink)

    @staticmethod
    def _draw_star(
        painter: QPainter, cx: float, cy: float, radius: float, ink: QColor
    ) -> None:
        path = QPainterPath()
        path.moveTo(cx, cy - radius)
        path.quadTo(cx + radius * 0.15, cy - radius * 0.15, cx + radius, cy)
        path.quadTo(cx + radius * 0.15, cy + radius * 0.15, cx, cy + radius)
        path.quadTo(cx - radius * 0.15, cy + radius * 0.15, cx - radius, cy)
        path.quadTo(cx - radius * 0.15, cy - radius * 0.15, cx, cy - radius)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(ink)
        painter.drawPath(path)

    @staticmethod
    def _draw_jester(
        painter: QPainter,
        x: float,
        y: float,
        width: float,
        height: float,
        ink: QColor,
        *,
        rotate: bool,
    ) -> None:
        painter.save()
        if rotate:
            painter.translate(x + width, y + height)
            painter.scale(-1, -1)
        else:
            painter.translate(x, y)
        painter.scale(width / 40.0, height / 30.0)
        path = QPainterPath()
        path.moveTo(9, 24)
        path.quadTo(7, 13, 3, 20)
        path.quadTo(0, 6, 12, 10)
        path.lineTo(17, 15)
        path.quadTo(17, -3, 29, 3)
        path.quadTo(23, 5, 25, 15)
        path.quadTo(36, 5, 38, 20)
        path.quadTo(31, 13, 29, 24)
        path.closeSubpath()
        path.addRect(10, 26, 18, 3)
        for cx, cy, radius in ((3, 21, 2), (29, 3, 2), (38, 21, 2)):
            path.addEllipse(QRectF(cx - radius, cy - radius, radius * 2, radius * 2))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(ink)
        painter.drawPath(path)
        painter.restore()
