"""Voice lab dialog, offscreen: voice/accent toggles, samples, one generator."""
from __future__ import annotations

import io
import time
import wave

import pytest
from PySide6.QtWidgets import QApplication

from opencode_voice_console.voice_lab import (
    DEFAULT_PHRASE,
    FALLBACK_GENDERS,
    NOTICE_SAMPLE,
    VoiceLabDialog,
    engine_genders,
)
from opencode_voice_console.voices import (
    LFM3_LANGUAGES,
    is_lfm3_voice,
    lfm3_voice_label,
)


def _wav() -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setparams((1, 2, 24000, 0, "NONE", ""))
        handle.writeframes(b"\x00\x00" * 2400)
    return buffer.getvalue()


class FakePlayer:
    def __init__(self) -> None:
        self.played: list[bytes] = []
        self.stopped = 0

    def play(self, wav: bytes) -> None:
        self.played.append(wav)

    def stop(self) -> None:
        self.stopped += 1


@pytest.fixture()
def app():
    application = QApplication.instance() or QApplication([])
    yield application


def _wait(predicate, timeout=5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        QApplication.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    return False


def _make_dialog(**kwargs):
    kwargs.setdefault("genders", ("male", "female"))
    kwargs.setdefault("synth", lambda lang, gender, text: _wav())
    kwargs.setdefault("player", FakePlayer())
    return VoiceLabDialog(None, **kwargs)


def test_voice_and_accent_toggles_drive_the_preview(app):
    calls: list[tuple[str, str, str]] = []
    player = FakePlayer()

    def synth(language: str, gender: str, text: str) -> bytes:
        calls.append((language, gender, text))
        return _wav()

    dialog = _make_dialog(
        current_voice="da:male", on_use=None, synth=synth, player=player
    )
    # The toggles default to the live voice's accent and gender.
    assert dialog.accent_combo.currentData() == "da"
    assert dialog.voice_combo.currentData() == "male"

    # Switch both toggles and hear the result.
    dialog.voice_combo.setCurrentIndex(dialog.voice_combo.findData("female"))
    dialog.accent_combo.setCurrentIndex(dialog.accent_combo.findData("fr"))
    dialog.phrase_edit.setText("Hello there.")
    dialog.hear_btn.click()
    assert _wait(lambda: player.played)
    assert calls == [("fr", "female", "Hello there.")]
    assert "French · Female" in dialog.status_label.text()


def test_use_promotes_the_selected_voice(app):
    used: list[str] = []
    dialog = _make_dialog(current_voice="da:male", on_use=used.append)
    dialog.accent_combo.setCurrentIndex(dialog.accent_combo.findData("fr"))
    dialog.voice_combo.setCurrentIndex(dialog.voice_combo.findData("female"))
    dialog.hear_btn.click()
    assert _wait(lambda: dialog.status_label.text().startswith("Heard"))
    dialog.use_btn.click()
    assert used == ["fr:female"]
    assert "live voice" in dialog.status_label.text()
    assert "French · Female" in dialog.status_label.text()


def test_sample_dropdown_fills_the_notice_text(app):
    dialog = _make_dialog(current_voice="da:male", on_use=None)
    assert NOTICE_SAMPLE.startswith(dialog.phrase_edit.text())
    assert 60 < len(dialog.phrase_edit.text()) < 150
    dialog.sample_combo.setCurrentIndex(1)  # Session notice — the weird one
    assert dialog.phrase_edit.text() == NOTICE_SAMPLE
    dialog.sample_combo.setCurrentIndex(0)  # back to the casual reply
    assert dialog.phrase_edit.text() == DEFAULT_PHRASE


def test_empty_phrase_falls_back_to_default(app):
    calls: list[tuple[str, str, str]] = []
    player = FakePlayer()

    def synth(language: str, gender: str, text: str) -> bytes:
        calls.append((language, gender, text))
        return _wav()

    dialog = _make_dialog(current_voice="da:male", on_use=None,
                          synth=synth, player=player)
    dialog.phrase_edit.setText("   ")
    dialog.hear_btn.click()
    assert _wait(lambda: player.played)
    assert calls == [("da", "male", DEFAULT_PHRASE)]


def test_refresh_current_moves_the_toggles(app):
    dialog = _make_dialog(current_voice="da:male", on_use=None)
    dialog.refresh_current("fr:female")
    assert dialog.accent_combo.currentData() == "fr"
    assert dialog.voice_combo.currentData() == "female"
    assert "French · Female" in dialog.status_label.text()


def test_voice_helpers():
    assert is_lfm3_voice("da:male")
    assert is_lfm3_voice("fr:female")
    assert not is_lfm3_voice("bm_fable")
    assert not is_lfm3_voice("xx:male")
    assert not is_lfm3_voice("da:soprano")
    assert not is_lfm3_voice("da")
    assert lfm3_voice_label("da:male") == "Danish · Male"
    assert lfm3_voice_label("fr:female") == "French · Female"
    assert lfm3_voice_label("en-gb:male") == "British · Male"
    # Every accent in the catalogue is hearable through the toggles.
    codes = {code for code, _ in LFM3_LANGUAGES}
    assert "da" in codes and "fr" in codes and "en-gb" in codes


def test_engine_genders_falls_back_without_server():
    # An unreachable engine must not break the lab; it falls back to the
    # two timbres LFM3-Audio ships with.
    assert engine_genders("http://127.0.0.1:9/props") == FALLBACK_GENDERS
