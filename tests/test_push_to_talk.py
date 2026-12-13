import time

from opencode_voice_console.push_to_talk import (
    KEY_LEFTMETA,
    KEY_RIGHTMETA,
    KEY_SPACE,
    SuperHold,
)


def test_super_alone_never_starts_a_turn():
    hold = SuperHold()
    assert hold.feed(KEY_LEFTMETA, 1, 10.0) is None
    assert hold.feed(KEY_LEFTMETA, 0, 10.4) is None
    assert hold.active is False


def test_super_plus_space_starts_and_releasing_either_key_stops():
    hold = SuperHold()
    assert hold.feed(KEY_LEFTMETA, 1, 10.0) is None
    assert hold.feed(KEY_SPACE, 1, 10.1) == "start"
    assert hold.active is True
    # Releasing Meta ends the turn even with Space still down.
    assert hold.feed(KEY_LEFTMETA, 0, 11.0) == "stop"
    assert hold.active is False


def test_space_then_super_also_works_and_autorepeat_is_ignored():
    hold = SuperHold()
    hold.feed(KEY_SPACE, 1, 5.0)
    assert hold.feed(KEY_RIGHTMETA, 1, 5.2) == "start"
    assert hold.feed(KEY_SPACE, 2, 5.3) is None, "autorepeat must not restart"
    assert hold.feed(KEY_SPACE, 0, 5.4) == "stop"


def test_a_bouncing_release_does_not_restart_the_same_turn():
    hold = SuperHold()
    hold.feed(KEY_LEFTMETA, 1, 1.0)
    assert hold.feed(KEY_SPACE, 1, 1.1) == "start"
    assert hold.feed(KEY_SPACE, 0, 1.2) == "stop"
    assert hold.feed(KEY_SPACE, 1, 1.25) is None, "too soon after release"
    assert hold.feed(KEY_SPACE, 1, 2.0) == "start"


def test_unrelated_keys_are_ignored():
    hold = SuperHold()
    assert hold.feed(30, 1, 1.0) is None  # KEY_A
    assert hold.feed(30, 0, 1.1) is None
    assert hold.active is False


def test_click_toggles_and_hold_talks_without_a_phantom_release():
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication

    from opencode_voice_console.ptt_button import PushToTalkButton

    app = QApplication.instance() or QApplication([])
    button = PushToTalkButton(compact=True)
    started, ended, toggles = [], [], []
    button.hold_started.connect(lambda: started.append(1))
    button.hold_ended.connect(lambda: ended.append(1))
    button.clicked.connect(lambda: toggles.append(1))
    button.set_armed(True)

    button.click()
    assert toggles == [1] and ended == [], "a click toggles, it is not a hold"
    assert started == []

    button._timer.setInterval(20)
    QTest.mousePress(button, Qt.MouseButton.LeftButton)
    QTest.qWait(120)
    assert started == [1] and ended == [] and button.property("ptt") == "talking"
    QTest.mouseRelease(button, Qt.MouseButton.LeftButton)
    assert ended == [1] and toggles == [1], "releasing a hold must not toggle"
    assert not button.isDown()
    assert button.property("ptt") == "armed"
    expanded = PushToTalkButton()
    expanded.set_armed(True)
    assert "Meta+Alt" in expanded.text()


def test_the_two_views_share_the_state():
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    from opencode_voice_console.ptt_button import PushToTalkButton

    QApplication.instance() or QApplication([])
    expanded, compact = PushToTalkButton(), PushToTalkButton(compact=True)
    for button in (expanded, compact):
        button.set_armed(True)
        button.begin_talking()
    assert expanded.property("ptt") == compact.property("ptt") == "talking"
    assert expanded.text().startswith("Talking")
    for button in (expanded, compact):
        button.end_talking()
    assert expanded.property("ptt") == compact.property("ptt") == "armed"
    for button in (expanded, compact):
        button.set_armed(False)
    assert expanded.property("ptt") == compact.property("ptt") == "off"


def test_typing_and_spaces_are_blocked_while_the_mic_is_held():
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from unittest.mock import patch

    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication

    from opencode_voice_console.config import load_config
    from opencode_voice_console.ui import MainWindow

    app = QApplication.instance() or QApplication([])
    with patch.object(MainWindow, "refresh_sessions"), patch.object(MainWindow, "_install_timers"):
        window = MainWindow(load_config())
    window.show()
    app.processEvents()
    field = window.search
    field.setText("existing")
    field.setFocus()
    app.processEvents()

    window._begin_talking_guard()
    app.processEvents()
    assert not field.hasFocus(), "focus leaves the field so typing cannot land"
    QTest.keyClick(field, Qt.Key.Key_Space)
    QTest.keyClicks(field, "abc")
    QTest.keyClicks(window.composer, "composer")
    app.processEvents()
    assert field.text() == "existing", "the chord's space must not be typed"
    assert window.composer.text() == ""

    window._end_talking_guard()
    app.processEvents()
    QTest.qWait(40)
    assert field.hasFocus(), "focus returns after the turn"
    QTest.keyClicks(field, " x")
    assert field.text() == "existing x"
    window.close()


def test_switching_between_live_and_push_to_talk_needs_no_off_step():
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from unittest.mock import patch

    from PySide6.QtWidgets import QApplication

    from opencode_voice_console.config import load_config
    from opencode_voice_console.ui import MainWindow

    app = QApplication.instance() or QApplication([])
    with patch.object(MainWindow, "refresh_sessions"), patch.object(MainWindow, "_install_timers"):
        window = MainWindow(load_config())

    class Voice:
        running = True

        def __init__(self):
            self.modes = []

        def set_mode(self, mode):
            self.modes.append(mode)

        def push_start(self):
            pass

        def push_stop(self):
            pass

        def cancel_response(self):
            pass

        def stop(self):
            pass

        def set_muted(self, muted):
            pass

    voice = Voice()
    window.voice = voice
    window._voice_mode = "live"
    window._set_voice_state(True)

    window.voice_ptt_btn.click()
    assert voice.modes == ["ptt"]
    assert window.voice_ptt_btn.property("live") is True
    assert window.compact_mode["ptt"].property("live") is True

    window.compact_mode["live"].click()
    assert voice.modes == ["ptt", "live"]
    assert window.voice_live_btn.property("live") is True
    assert window.voice_live_btn.isEnabled() and window.voice_ptt_btn.isEnabled()
    window.close()


def test_the_third_button_is_the_only_hold_control_and_turns_red():
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from unittest.mock import patch

    from PySide6.QtWidgets import QApplication

    from opencode_voice_console.config import load_config
    from opencode_voice_console.ui import MainWindow

    app = QApplication.instance() or QApplication([])
    with patch.object(MainWindow, "refresh_sessions"), patch.object(MainWindow, "_install_timers"):
        window = MainWindow(load_config())
    window.show()
    app.processEvents()

    # No separate hold button: the mode button is the hold control.
    assert not hasattr(window, "ptt_btn")
    assert not hasattr(window, "compact_ptt")
    assert "Meta+Alt" in window.voice_ptt_btn.text()
    assert window.compact_mode["ptt"].text() == "ptt"

    window.voice_ptt_btn.set_selected(True)
    assert window.voice_ptt_btn.property("ptt") == "armed", "green when selected"
    window.voice_ptt_btn.begin_talking()
    assert window.voice_ptt_btn.property("ptt") == "talking", "red while talking"
    window.voice_ptt_btn.end_talking()
    assert window.voice_ptt_btn.property("ptt") == "armed"
    window.close()


def test_ptt_key_only_works_when_push_to_talk_is_the_selected_mode():
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from unittest.mock import patch

    from PySide6.QtWidgets import QApplication

    from opencode_voice_console.config import load_config
    from opencode_voice_console.ui import MainWindow

    app = QApplication.instance() or QApplication([])
    with patch.object(MainWindow, "refresh_sessions"), patch.object(MainWindow, "_install_timers"):
        window = MainWindow(load_config())

    class Voice:
        running = True

        def __init__(self):
            self.calls = []

        def set_mode(self, mode):
            self.calls.append(("mode", mode))

        def push_start(self):
            self.calls.append(("talk", None))

        def push_stop(self):
            self.calls.append(("stop", None))

        def cancel_response(self):
            pass

        def stop(self):
            self.calls.append(("off", None))

        def set_muted(self, muted):
            pass

    voice = Voice()
    window.voice = voice
    window.start_voice(mode="live")
    assert window._ptt_armed is False
    window._ptt_events.put({"type": "ptt_start"})
    window._ptt_events.put({"type": "ptt_stop"})
    window._drain_ptt()
    assert ("talk", None) not in voice.calls, "Live mode must ignore the push-to-talk key"
    assert ("stop", None) not in voice.calls, "Release must not finalize a Live turn"

    window.start_voice(mode="ptt")
    assert window._ptt_armed is True
    window._ptt_events.put({"type": "ptt_start"})
    window._drain_ptt()
    assert ("talk", None) in voice.calls
    window._ptt_events.put({"type": "ptt_stop"})
    window._drain_ptt()
    assert ("stop", None) in voice.calls
    assert window.voice_ptt_btn.property("ptt") == "armed"
    window._ptt_events.put({"type": "ptt_start"})
    window._drain_ptt()
    window.start_voice(mode="live")
    assert not window._ptt_talking
    window._ptt_events.put({"type": "ptt_stop"})
    window._drain_ptt()
    assert voice.calls.count(("stop", None)) == 1
    window.close()


def test_stopping_voice_mid_hold_does_not_swallow_the_keyboard():
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from unittest.mock import patch

    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication

    from opencode_voice_console.config import load_config
    from opencode_voice_console.ui import MainWindow

    app = QApplication.instance() or QApplication([])
    with patch.object(MainWindow, "refresh_sessions"), patch.object(MainWindow, "_install_timers"):
        window = MainWindow(load_config())
    window.show()
    app.processEvents()

    class Voice:
        running = True

        def set_mode(self, mode):
            pass

        def push_start(self):
            pass

        def push_stop(self):
            pass

        def cancel_response(self):
            pass

        def stop(self):
            pass

        def set_muted(self, muted):
            pass

    window.voice = Voice()
    window.start_voice(mode="ptt")
    window._push_start()
    assert window._ptt_talking is True
    window.voice = None
    window.stop_voice()
    app.processEvents()
    assert window._ptt_talking is False
    assert window.voice_ptt_btn.property("ptt") == "off"
    field = window.search
    field.setText("x")
    field.setFocus()
    QTest.keyClicks(field, " y")
    assert field.text() == "x y"
    window.close()


def test_exactly_one_voice_mode_is_selected_at_a_time():
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from unittest.mock import patch

    from PySide6.QtWidgets import QApplication

    from opencode_voice_console.config import load_config
    from opencode_voice_console.ui import MainWindow

    app = QApplication.instance() or QApplication([])
    with patch.object(MainWindow, "refresh_sessions"), patch.object(MainWindow, "_install_timers"):
        window = MainWindow(load_config())
    window.show()
    app.processEvents()

    class Voice:
        running = True

        def set_mode(self, mode):
            pass

        def push_start(self):
            pass

        def push_stop(self):
            pass

        def cancel_response(self):
            pass

        def stop(self):
            pass

        def set_muted(self, muted):
            pass

    window.voice = Voice()
    buttons = {"live": window.voice_live_btn, "ptt": window.voice_ptt_btn}

    def selected():
        return [name for name, button in
                (("off", window.voice_off_btn), ("live", window.voice_live_btn),
                 ("ptt", window.voice_ptt_btn)) if button.property("live")]

    def compact_selected():
        return [name for name, button in window.compact_mode.items() if button.property("live")]

    for mode in ("live", "ptt", "live", "ptt"):
        window.start_voice(mode=mode)
        app.processEvents()
        assert selected() == [mode], selected()
        assert compact_selected() == [mode], compact_selected()
        assert buttons[mode].property("live") is True

    window.stop_voice()
    app.processEvents()
    assert selected() == ["off"] and compact_selected() == ["off"]
    window.close()


def test_choosing_push_to_talk_from_off_does_not_fall_back_to_live():
    """Regression: the model-ready path called start_voice() with no mode."""
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from unittest.mock import patch

    from PySide6.QtWidgets import QApplication

    from opencode_voice_console.config import load_config
    from opencode_voice_console.ui import MainWindow

    app = QApplication.instance() or QApplication([])
    with patch.object(MainWindow, "refresh_sessions"), patch.object(MainWindow, "_install_timers"):
        window = MainWindow(load_config())

    # Do not start real models: stop right after the mode is decided.
    window._ensure_voice_ready = lambda: False
    window._voice_mode = "live"

    window.voice_ptt_btn.chosen.emit()      # what a click emits
    assert window._voice_mode == "ptt"
    assert window._ptt_armed is True

    # The load and retry paths call start_voice() without a mode.
    window.start_voice()
    assert window._voice_mode == "ptt", "an unnamed start must keep the chosen mode"
    assert window._ptt_armed is True

    window.start_voice(mode="live")
    assert window._voice_mode == "live" and window._ptt_armed is False
    window.close()


def test_the_chosen_mode_survives_a_restart():
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from unittest.mock import patch

    from PySide6.QtWidgets import QApplication

    from opencode_voice_console.config import load_config
    from opencode_voice_console.ui import MainWindow

    app = QApplication.instance() or QApplication([])
    with patch.object(MainWindow, "refresh_sessions"), patch.object(MainWindow, "_install_timers"):
        first = MainWindow(load_config())
    first._ensure_voice_ready = lambda: False
    first.start_voice(mode="ptt")
    first.settings.setValue("voice_mode", "ptt")

    with patch.object(MainWindow, "refresh_sessions"), patch.object(MainWindow, "_install_timers"):
        second = MainWindow(load_config())
    assert second._voice_mode == "ptt", "a restart must not silently drop to Live"
    second.close()
    first.close()


def test_right_ctrl_starts_and_stops_without_typing():
    from opencode_voice_console.push_to_talk import RightCtrlHold

    hold = RightCtrlHold()
    assert hold.feed(97, 1, 1.0) == "start"
    assert hold.feed(97, 2, 1.1) is None
    assert hold.feed(97, 0, 1.2) == "stop"
    assert hold.feed(97, 1, 1.6) == "start"


def test_left_meta_and_left_alt_start_and_stop():
    from opencode_voice_console.push_to_talk import MetaAltHold

    hold = MetaAltHold()
    assert hold.feed(125, 1, 1.0) is None
    assert hold.feed(56, 1, 1.1) == "start"
    assert hold.feed(56, 2, 1.2) is None
    assert hold.feed(56, 0, 1.3) == "stop"
    assert hold.feed(125, 0, 1.4) is None
    assert hold.feed(125, 1, 1.7) is None
    assert hold.feed(56, 1, 1.8) == "start"
