"""One status text: the header pill owns it, the wave only adds new wording."""
import os
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from opencode_voice_console.config import load_config
from opencode_voice_console.ui import MainWindow


def make_window():
    app = QApplication.instance() or QApplication([])
    with patch.object(MainWindow, "refresh_sessions"), patch.object(MainWindow, "_install_timers"):
        window = MainWindow(load_config())
    window.show()
    app.processEvents()
    return app, window


def test_the_same_status_is_not_printed_twice():
    app, window = make_window()
    for text in ("Hearing you…", "Thinking…", "Listening", "Preparing audio…",
                 "Buffering audio…", "Speaking…"):
        window.voice_events.put({"type": "status", "text": text})
        window._drain_voice()
        app.processEvents()
        assert window.voice_status.text() == text
        assert not window.wave_status.isVisible(), f"{text} was shown twice"
        if "audio…" in text:
            assert window.compact_status.text() == f"● {text}"
            assert window.orb.state == "thinking"
    window.close()


def test_a_second_wording_beside_the_wave_still_appears():
    app, window = make_window()
    window.voice_events.put({"type": "status", "text": "Hearing you…"})
    window._drain_voice()
    window._mirror_status("No microphone signal")
    app.processEvents()
    assert window.wave_status.isVisible()
    assert window.wave_status.text() == "No microphone signal"
    window.close()
