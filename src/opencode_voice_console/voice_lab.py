"""Voice & accent lab: pick an engine voice by hearing its real accent.

The main voice combo only offers the two house voices (Loki and Luna), and
the old Preview button went through paths that could speak British English.
This lab synthesizes one phrase through the engine's streaming generator —
the exact path the app speaks with — in any LFM3-Audio accent and voice,
and promotes the chosen voice to the live one.

Compare the same notice opening by itself and in the full report.
"""
from __future__ import annotations

import io
import threading
import wave
from collections.abc import Callable

import requests
from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from .backend_link import Lfm3Audio
from .voices import DEFAULT_SPEED, LFM3_LANGUAGES, lfm3_voice_label

DEFAULT_PHRASE = (
    "Well, hello! I have been working on your sessions all afternoon. "
    "Shall we make something interesting together?"
)

# The exact text the app read at the session switch whose audio sounded
# unusual (truncated to 1200 characters, like the real notice).
NOTICE_SAMPLE = (
    "Answer in Engine switcher and VRAM monitoring: Investigation done — "
    "all read-only. Here's what I verified, with evidence: What I checked "
    "1. The code path. Every sound the Loki app makes — conversation "
    "replies, \"One moment\" cues, background announcements, the bell "
    "notice read, and the session-switch summary — goes through one "
    "function ( say) into one audio object (Lfm3Audio) with a single "
    "voice setting. There is no second voice anywhere in the app. "
    "Conversation replies and session summaries are literally the same "
    "pipeline. 2. The running app. One desktop process (Plan B), started "
    "19:25. Its config says lfm3 voice=da:male — the Danish male voice "
    "you chose — and that value is loaded at startup. Plan C and D "
    "desktops are dead, no browser is connected to either web backend "
    "(Brave history shows no visits to localhost:8791/8792), and Kokoro "
    "is not loaded in the Plan B desktop. So there is no competing voice "
    "source on this machine. 3. The TTS engine itself (LFM3-Audio on "
    "llama.cpp, port 8082). I generated test speech with the exact "
    "payloads the app sends, in Danish/male, British/female and "
    "French/female, both streaming and batch. The engine honors the "
    "requested language and voice every time — no silent fallback to a "
    "default. Pitch meas"
)

SHORT_NOTICE = NOTICE_SAMPLE.split(" What I checked")[0]
SAMPLES: tuple[tuple[str, str], ...] = (
    ("Casual reply", DEFAULT_PHRASE),
    ("Session notice — the weird one", NOTICE_SAMPLE),
    ("Short notice — accent check", SHORT_NOTICE),
)

# The voices an LFM3-Audio server offers, read live from the engine. The
# model has exactly two timbres (male and female) and no voice cloning;
# other audio models may expose more, so the dropdown follows /props.
FALLBACK_GENDERS: tuple[str, ...] = ("male", "female")


def props_url() -> str:
    return Lfm3Audio.URL.split("/v1/")[0] + "/props"


def engine_genders(url: str | None = None) -> tuple[str, ...]:
    """The voice names the live engine actually offers (GET /props voices)."""
    try:
        response = requests.get(url or props_url(), timeout=3.0)
        response.raise_for_status()
        voices = response.json().get("voices") or []
    except Exception:
        return FALLBACK_GENDERS
    genders = tuple(str(voice) for voice in voices if str(voice))
    return genders or FALLBACK_GENDERS


def default_synth(language: str, gender: str, text: str) -> bytes:
    """One WAV through the engine's streaming generator.

    This is the very path the app speaks with — and the one that produced
    the session-notice audio. It is identical to the batch path (verified:
    same text and seed give byte-identical audio), but using it here means
    the lab can never drift from what the app actually says.
    """
    audio = Lfm3Audio(f"{language}:{gender}")
    pcm = b"".join(audio.speech_chunks(text, DEFAULT_SPEED))
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setparams((1, 2, audio.RATE, 0, "NONE", ""))
        handle.writeframes(pcm)
    return buffer.getvalue()


class _PreviewPlayer:
    """Plays WAV bytes on the default output; a new play stops the old one."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._stream = None

    def play(self, wav: bytes) -> None:
        import sounddevice as sd

        with wave.open(io.BytesIO(wav), "rb") as handle:
            rate = handle.getframerate()
            raw = handle.readframes(handle.getnframes())
        with sd.RawOutputStream(samplerate=rate, channels=1, dtype="int16") as out:
            with self._lock:
                self._stream = out
            try:
                out.write(raw)
            finally:
                with self._lock:
                    self._stream = None

    def stop(self) -> None:
        with self._lock:
            stream = self._stream
        if stream is None:
            return
        try:
            stream.abort()
        except Exception:
            pass


class _Bridge(QObject):
    """Carries worker results back onto the dialog thread."""

    finished = Signal(str, str)  # voice_id, error text ("" on success)


class VoiceLabDialog(QDialog):
    """Hear any engine voice on one phrase; make one of them live."""

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        current_voice: str = "",
        on_use: Callable[[str], None] | None = None,
        synth: Callable[[str, str, str], bytes] = default_synth,
        player: _PreviewPlayer | None = None,
        genders: tuple[str, ...] | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Voices & accents — LFM3-Audio")
        self.setMinimumSize(520, 380)
        self._synth = synth
        self._player = player or _PreviewPlayer()
        self._on_use = on_use
        self._current = current_voice
        self._selected = ""
        self._busy = False
        self._cancel = threading.Event()
        self._bridge = _Bridge()
        self._bridge.finished.connect(self._on_finished)
        self._genders = tuple(genders) if genders else engine_genders()

        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(8)

        intro = QLabel(
            f"This engine has {len(self._genders)} "
            f"voice{'s' if len(self._genders) != 1 else ''} "
            f"({', '.join(self._genders)}) — voice and gender are the same "
            "choice here — across every accent below. Previews run through "
            "the same streaming generator the app speaks with."
        )
        intro.setWordWrap(True)
        layout.addWidget(intro)

        pick_row = QHBoxLayout()
        pick_row.addWidget(QLabel("Voice"))
        self.voice_combo = QComboBox()
        self.voice_combo.setToolTip(
            "The engine's voices, listed live from the server. There is no "
            "voice cloning, so this is the complete voice list."
        )
        for gender in self._genders:
            self.voice_combo.addItem(gender.capitalize(), gender)
        pick_row.addWidget(self.voice_combo)
        pick_row.addSpacing(12)
        pick_row.addWidget(QLabel("Accent"))
        self.accent_combo = QComboBox()
        self.accent_combo.setToolTip("The language the voice speaks in")
        for code, name in LFM3_LANGUAGES:
            self.accent_combo.addItem(name, code)
        pick_row.addWidget(self.accent_combo, 1)
        layout.addLayout(pick_row)

        phrase_row = QHBoxLayout()
        phrase_row.addWidget(QLabel("Phrase"))
        self.phrase_edit = QLineEdit(DEFAULT_PHRASE)
        self.phrase_edit.setToolTip("The phrase the preview reads")
        phrase_row.addWidget(self.phrase_edit, 1)
        self.sample_combo = QComboBox()
        self.sample_combo.setToolTip(
            "Fill the phrase box with a ready-made sample. The session "
            "notice is the dense report read at a session switch — the "
            "audio that sounded weird."
        )
        for label, _ in SAMPLES:
            self.sample_combo.addItem(label)
        self.sample_combo.currentIndexChanged.connect(self._load_sample)
        self.sample_combo.setCurrentIndex(2)
        phrase_row.addWidget(self.sample_combo)
        layout.addLayout(phrase_row)

        hear_row = QHBoxLayout()
        self.hear_btn = QPushButton("▶ Hear")
        self.hear_btn.setToolTip(
            "Speak the phrase through the app's own streaming generator"
        )
        self.hear_btn.clicked.connect(self._preview)
        hear_row.addWidget(self.hear_btn)
        stop_btn = QPushButton("Stop")
        stop_btn.setToolTip("Stop the preview that is playing")
        stop_btn.clicked.connect(self._stop)
        hear_row.addWidget(stop_btn)
        hear_row.addStretch(1)
        layout.addLayout(hear_row)

        bottom = QHBoxLayout()
        self.status_label = QLabel()
        self.status_label.setWordWrap(True)
        bottom.addWidget(self.status_label, 1)
        self.use_btn = QPushButton("Use this voice")
        self.use_btn.setEnabled(False)
        self.use_btn.setToolTip(
            "Make the selected voice and accent the one Loki speaks with, "
            "now and after restart"
        )
        self.use_btn.clicked.connect(self._use)
        bottom.addWidget(self.use_btn)
        close_btn = QPushButton("Close")
        close_btn.clicked.connect(self.accept)
        bottom.addWidget(close_btn)
        layout.addLayout(bottom)

        current_lang, _, current_gender = current_voice.partition(":")
        gender_index = self.voice_combo.findData(current_gender)
        if gender_index >= 0:
            self.voice_combo.setCurrentIndex(gender_index)
        lang_index = self.accent_combo.findData(current_lang)
        if lang_index >= 0:
            self.accent_combo.setCurrentIndex(lang_index)
        self._refresh_live()
        self.voice_combo.currentIndexChanged.connect(self._clear_choice)
        self.accent_combo.currentIndexChanged.connect(self._clear_choice)

    def _clear_choice(self) -> None:
        self._selected = ""
        self.use_btn.setEnabled(False)
        self._refresh_live()

    # -- interactions ------------------------------------------------

    def _load_sample(self, _index: int = 0) -> None:
        self.phrase_edit.setText(SAMPLES[self.sample_combo.currentIndex()][1])

    def _preview(self) -> None:
        if self._busy:
            self.status_label.setText(
                "One moment — the previous preview is still synthesizing."
            )
            return
        text = self.phrase_edit.text().strip() or DEFAULT_PHRASE
        voice = str(self.voice_combo.currentData() or FALLBACK_GENDERS[0])
        accent = str(self.accent_combo.currentData() or "en-gb")
        voice_id = f"{accent}:{voice}"
        self._clear_choice()
        self._cancel.clear()
        self._player.stop()
        self._set_busy(True)
        self.status_label.setText(
            f"Synthesizing {lfm3_voice_label(voice_id)} through the app's "
            "streaming generator… long phrases take a while on the CPU."
        )
        threading.Thread(target=self._work, args=(accent, voice, text),
                         daemon=True).start()

    def _work(self, accent: str, voice: str, text: str) -> None:
        try:
            wav = self._synth(accent, voice, text)
        except Exception as exc:
            self._bridge.finished.emit(f"{accent}:{voice}",
                                       f"{type(exc).__name__}: {exc}")
            return
        if self._cancel.is_set():
            self._bridge.finished.emit(f"{accent}:{voice}", "")
            return
        try:
            self._player.play(wav)
        except Exception as exc:
            self._bridge.finished.emit(
                f"{accent}:{voice}", f"playback {type(exc).__name__}: {exc}"
            )
            return
        self._bridge.finished.emit(f"{accent}:{voice}", "")

    def _on_finished(self, voice_id: str, error: str) -> None:
        self._set_busy(False)
        if error:
            self.status_label.setText(f"Preview failed: {error}")
        elif self._cancel.is_set():
            self.status_label.setText("Stopped.")
        else:
            self._selected = voice_id
            self.use_btn.setEnabled(self._on_use is not None)
            self.status_label.setText(
                f"Heard {lfm3_voice_label(voice_id)}. Choose Use this voice "
                "to keep it."
            )

    def _stop(self) -> None:
        self._cancel.set()
        self._player.stop()

    def _use(self) -> None:
        voice_id = self._selected
        if not voice_id or self._on_use is None:
            return
        self._current = voice_id
        self._on_use(voice_id)
        self._refresh_live()
        self.status_label.setText(f"{lfm3_voice_label(voice_id)} is now the live voice.")

    def refresh_current(self, voice_id: str) -> None:
        """Re-mark the live voice after it changed elsewhere (combo, restart)."""
        self._current = voice_id
        lang, _, gender = voice_id.partition(":")
        gender_index = self.voice_combo.findData(gender)
        if gender_index >= 0:
            self.voice_combo.setCurrentIndex(gender_index)
        lang_index = self.accent_combo.findData(lang)
        if lang_index >= 0:
            self.accent_combo.setCurrentIndex(lang_index)
        self._refresh_live()

    def _refresh_live(self) -> None:
        if self._current:
            self.status_label.setText(f"Live voice: {lfm3_voice_label(self._current)}.")
        else:
            self.status_label.setText("Nothing heard yet — pick a voice and press Hear.")

    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        self.hear_btn.setEnabled(not busy)
        self.voice_combo.setEnabled(not busy)
        self.accent_combo.setEnabled(not busy)

    def closeEvent(self, event) -> None:  # noqa: N802 (Qt naming)
        self._stop()
        super().closeEvent(event)
