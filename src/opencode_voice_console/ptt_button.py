"""A push-to-talk button that is a toggle and a hold control at once.

A short click arms or disarms push to talk; holding it talks. The same widget is
used in the expanded bar and on the compact card, so both show the same state:
off, armed, or talking.
"""
from __future__ import annotations

from PySide6.QtCore import QTimer, Signal
from PySide6.QtWidgets import QPushButton

HOLD_MS = 320


class PushToTalkButton(QPushButton):
    """One control for the push-to-talk mode: click selects it, hold talks.

    Qt emits pressed/released itself, so the hold signals have their own names.
    """
    hold_started = Signal()
    hold_ended = Signal()
    chosen = Signal()

    def __init__(self, parent=None, *, compact: bool = False) -> None:
        super().__init__(parent)
        self.compact = compact
        self._holding = False
        self._armed = False
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(HOLD_MS)
        self._timer.timeout.connect(self._begin)
        # A short click selects this mode; a hold never reaches `clicked`
        # because the release is swallowed.
        self.clicked.connect(self.chosen.emit)
        self.setProperty("ptt", "off")

    # -- state -----------------------------------------------------
    def set_selected(self, selected: bool) -> None:
        """Select this mode; the display theme controls its colors."""
        self.set_armed(selected)

    def set_armed(self, armed: bool) -> None:
        self._armed = bool(armed)
        if not self._armed:
            # Losing the mode must also end a stale "talking" look.
            self._holding = False
        self._apply("armed" if self._armed else "off")

    @property
    def armed(self) -> bool:
        return self._armed

    @property
    def talking(self) -> bool:
        return self._holding

    def _apply(self, state: str) -> None:
        self.setProperty("ptt", state)
        self.setAccessibleName("Release to send" if state == "talking" else "Push to talk · Super+Space")
        self.style().unpolish(self)
        self.style().polish(self)
        if self.compact:
            self.setText({"off": "ptt", "armed": "ptt", "talking": "…"}[state])
        else:
            self.setText({
                "off": "Push to talk · Super+Space",
                "armed": "Push to talk · Super+Space",
                "talking": "Talking… release to send",
            }[state])
        self.setToolTip(
            "Click to use push to talk; hold it (or Super+Space) to talk."
            if state != "off" else
            "Push to talk is off for the button and the Super key. Click to turn it on."
        )

    # -- interaction ------------------------------------------------
    def _begin(self) -> None:
        if not self._armed or not self.isEnabled():
            return
        self._holding = True
        self._apply("talking")
        self.hold_started.emit()

    def mousePressEvent(self, event) -> None:  # noqa: N802 (Qt naming)
        if event.button() == event.button().LeftButton:
            self._timer.start()
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802 (Qt naming)
        self._timer.stop()
        if self._holding:
            self.setDown(False)
            self._holding = False
            self._apply("armed" if self._armed else "off")
            self.hold_ended.emit()
            event.accept()
            return  # swallow the click: a hold is not a toggle
        super().mouseReleaseEvent(event)

    def begin_talking(self) -> None:
        """Another control started the turn; show the same state here."""
        self._holding = True
        self._apply("talking")

    def end_talking(self) -> None:
        self._holding = False
        self._apply("armed" if self._armed else "off")

    def release(self) -> None:
        """The Super key ended the turn while the button was not pressed."""
        if self._holding:
            self._holding = False
            self._apply("armed" if self._armed else "off")
