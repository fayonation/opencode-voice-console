#!/usr/bin/env python3
"""Install the Joker-card app icon into the user's hicolor icon theme.

The scalable SVG is the source of truth; PNG sizes are rendered from it so
shells that do not load SVG icons still show a proper app icon.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QByteArray, QRectF  # noqa: E402
from PySide6.QtGui import QImage, QPainter  # noqa: E402
from PySide6.QtSvg import QSvgRenderer  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
SOURCE = (
    REPO / "src" / "opencode_voice_console" / "assets" / "icons" / "app-icon.svg"
)
ICON_NAME = "opencode-voice-console"
SIZES = (16, 22, 24, 32, 48, 64, 128, 256)


def main() -> int:
    root = Path.home() / ".local" / "share" / "icons" / "hicolor"
    scalable = root / "scalable" / "apps"
    scalable.mkdir(parents=True, exist_ok=True)
    (scalable / f"{ICON_NAME}.svg").write_bytes(SOURCE.read_bytes())

    markup = QByteArray(SOURCE.read_bytes())
    for size in SIZES:
        image = QImage(size, size, QImage.Format.Format_ARGB32_Premultiplied)
        image.fill(0)
        renderer = QSvgRenderer(markup)
        painter = QPainter(image)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        renderer.render(painter, QRectF(0, 0, size, size))
        painter.end()
        target = root / f"{size}x{size}" / "apps" / f"{ICON_NAME}.png"
        target.parent.mkdir(parents=True, exist_ok=True)
        image.save(str(target), "PNG")
    print(f"Installed {ICON_NAME} icon (SVG + {len(SIZES)} PNG sizes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
