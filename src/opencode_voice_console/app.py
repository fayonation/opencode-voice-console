from __future__ import annotations

import os
import sys

from PySide6.QtCore import QIODevice, QTimer
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import QApplication

from .assets import app_icon, load_fonts
from .config import load_config
from .ui import DARK_QSS, MainWindow

# Main keeps the default name. This branch's launcher sets VOICE_INSTANCE so
# its window does not raise, or get raised by, the main-branch console.
_instance = os.environ.get("VOICE_INSTANCE", "opencode-voice-console")
SOCKET_NAME = f"{_instance}-{os.getuid()}"


def _send_show() -> bool:
    """Raise a live instance. A stale socket file must NOT count as live."""
    socket = QLocalSocket()
    socket.connectToServer(SOCKET_NAME, QIODevice.OpenModeFlag.ReadWrite)
    if not socket.waitForConnected(250):
        return False
    socket.write(b"show")
    socket.waitForBytesWritten(500)
    # A live instance answers; a leftover socket file never does.
    live = bool(socket.waitForReadyRead(400))
    if not live:
        socket.abort()
        return False
    socket.disconnectFromServer()
    return True


def main() -> None:
    show_only = "--show" in sys.argv
    if show_only:
        raise SystemExit(0 if _send_show() else 1)
    if _send_show():
        raise SystemExit(0)

    # Probe failed: any socket file left behind is stale. Clear it before
    # listening so a crashed/stopped instance cannot lock out new launches.
    QLocalServer.removeServer(SOCKET_NAME)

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
            # Answer the probe so the caller knows this instance is alive.
            connection.write(b"ok")
            connection.waitForBytesWritten(200)
            connection.disconnectFromServer()
            connection.deleteLater()

        server.newConnection.connect(on_connection)

    start_compact = "--full" not in sys.argv
    if "--restore-layout" in sys.argv:
        start_compact = start_compact and window.settings.value("window/compact", False, type=bool)
    if start_compact:
        window.set_compact(True)
    else:
        window.show()

    autostart = "--voice" in sys.argv or os.environ.get("OPENCODE_VOICE_AUTOSTART") == "1"
    if autostart:
        QTimer.singleShot(700, window.start_voice)
    raise SystemExit(app.exec())
