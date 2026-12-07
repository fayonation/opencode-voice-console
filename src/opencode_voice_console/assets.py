from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from PySide6.QtCore import QByteArray, QRectF, Qt
from PySide6.QtGui import QFontDatabase, QIcon, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import QApplication

ASSET_ROOT = Path(__file__).resolve().parent / "assets"
FONT_DIR = ASSET_ROOT / "fonts"
ICON_DIR = ASSET_ROOT / "icons"

FONT_FILES = (
    FONT_DIR / "PirataOne-Regular.ttf",
    FONT_DIR / "Inter-Variable.ttf",
    FONT_DIR / "SpaceMono-Regular.ttf",
)

DISPLAY_FONT = "Pirata One"
BODY_FONT = "Inter"
MONO_FONT = "Space Mono"


def load_fonts() -> None:
    """Register the bundled OFL fonts once, before any widget is built."""
    if not QApplication.instance():
        return
    for path in FONT_FILES:
        if path.exists():
            QFontDatabase.addApplicationFont(str(path))


def icon_path(name: str) -> Path:
    return ICON_DIR / f"{name}.svg"


def svg_markup(name: str, color: str) -> bytes:
    text = icon_path(name).read_text(encoding="utf-8")
    text = text.replace('stroke="#000"', f'stroke="{color}"')
    text = text.replace('fill="#000"', f'fill="{color}"')
    text = text.replace('stroke="currentColor"', f'stroke="{color}"')
    text = text.replace('fill="currentColor"', f'fill="{color}"')
    return text.encode("utf-8")


@lru_cache(maxsize=8)
def app_icon() -> QIcon:
    """The Joker-card app icon, used for the window and the desktop launcher."""
    if not QApplication.instance():
        return QIcon()
    scale = 3
    pixels = 64 * scale
    pixmap = QPixmap(pixels, pixels)
    pixmap.fill(Qt.GlobalColor.transparent)
    renderer = QSvgRenderer(icon_path("app-icon").read_bytes())
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    renderer.render(painter, QRectF(0, 0, pixels, pixels))
    painter.end()
    pixmap.setDevicePixelRatio(float(scale))
    return QIcon(pixmap)


@lru_cache(maxsize=64)
def icon(name: str, color: str, size: int = 18) -> QIcon:
    """Render a bundled SVG in the requested ink colour at high DPI."""
    if not QApplication.instance():
        return QIcon()
    scale = 2
    pixels = max(1, int(size * scale))
    pixmap = QPixmap(pixels, pixels)
    pixmap.fill(Qt.GlobalColor.transparent)
    renderer = QSvgRenderer(QByteArray(svg_markup(name, color)))
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    renderer.render(painter, QRectF(0, 0, pixels, pixels))
    painter.end()
    pixmap.setDevicePixelRatio(float(scale))
    return QIcon(pixmap)


def chevron_path(color: str) -> str:
    """A real file path for QComboBox::down-arrow stylesheet rules."""
    cache = Path.home() / ".cache" / "opencode-voice-console"
    cache.mkdir(parents=True, exist_ok=True)
    tag = "light" if color.lower() in ("#111111", "#000000", "#000") else "dark"
    target = cache / f"chevron-{tag}.svg"
    text = (
        icon_path("chevron-down")
        .read_text(encoding="utf-8")
        .replace('stroke="#000"', f'stroke="{color}"')
        .replace('stroke="currentColor"', f'stroke="{color}"')
    )
    if not target.exists() or target.read_text(encoding="utf-8") != text:
        target.write_text(text, encoding="utf-8")
    return str(target)
