from __future__ import annotations

import os
import sys

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication

from .config import load_config
from .ui import DARK_QSS, MainWindow


def main() -> None:
    app = QApplication(sys.argv)
    app.setApplicationName("OpenCode Voice Console")
    app.setApplicationDisplayName("OpenCode Voice Console")
    app.setStyle("Fusion")
    app.setStyleSheet(DARK_QSS)
    config = load_config()
    window = MainWindow(config)
    window.show()
    autostart = "--voice" in sys.argv or os.environ.get("OPENCODE_VOICE_AUTOSTART") == "1"
    if autostart:
        QTimer.singleShot(700, window.start_voice)
    if "--compact" in sys.argv:
        QTimer.singleShot(900, lambda: window.set_compact(True))
    raise SystemExit(app.exec())
