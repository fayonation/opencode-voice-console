from __future__ import annotations

import os
import sys

from PySide6.QtCore import QIODevice, QTimer
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import QApplication

from .assets import app_icon, load_fonts
from .config import load_config
from .ui import DARK_QSS, MainWindow

SOCKET_NAME = f"opencode-voice-console-{os.getuid()}"


def _send_show() -> bool:
    socket = QLocalSocket()
    socket.connectToServer(SOCKET_NAME, QIODevice.OpenModeFlag.WriteOnly)
    if not socket.waitForConnected(250):
        return False
    socket.write(b"show")
    socket.waitForBytesWritten(500)
    socket.disconnectFromServer()
    return True


def main() -> None:
    show_only = "--show" in sys.argv
    if show_only:
        raise SystemExit(0 if _send_show() else 1)
    if _send_show():
        raise SystemExit(0)

    app = QApplication(sys.argv)
    app.setApplicationName("OpenCode Voice Console")
    app.setApplicationDisplayName("OpenCode Voice Console")
    app.setWindowIcon(app_icon())
    app.setStyle("Fusion")
    app.setStyleSheet(DARK_QSS)
    load_fonts()
    config = load_config()
    window = MainWindow(config)

    server = QLocalServer(app)
    QLocalServer.removeServer(SOCKET_NAME)
    if server.listen(SOCKET_NAME):
        def on_connection() -> None:
            connection = server.nextPendingConnection()
            if connection is None:
                return
            connection.waitForReadyRead(250)
            connection.readAll()
            window.present()
            connection.disconnectFromServer()
            connection.deleteLater()

        server.newConnection.connect(on_connection)

    start_compact = "--full" not in sys.argv
    if start_compact:
        window.set_compact(True)
    else:
        window.show()

    autostart = "--voice" in sys.argv or os.environ.get("OPENCODE_VOICE_AUTOSTART") == "1"
    if autostart:
        QTimer.singleShot(700, window.start_voice)
    raise SystemExit(app.exec())
