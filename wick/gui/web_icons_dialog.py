"""Make Website Icons: the icons shown as people will see them (a browser tab, light and dark; an iPhone's home
screen; an installed web app) before they're saved, and the colour behind the iPhone and iPad icon."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QFont, QImage, QLinearGradient, QPainter, QPainterPath, QPixmap
from PySide6.QtWidgets import QColorDialog, QComboBox, QDialog, QGridLayout, QLabel

from .. import icons
from .dialogs import dialog_buttons, dialog_layout
from .style import Space, Type, ui_font
from .widgets import text

TILE = 168              # each preview's size (logical pixels)
BACKGROUNDS = [         # (label, value): icons.AUTO, an RGB colour, None (transparent) or "pick"
    ("Matched to the picture", icons.AUTO),
    ("White", (255, 255, 255)),
    ("Black", (0, 0, 0)),
    ("Transparent (iOS shows it on black)", None),
    ("Other Colour…", "pick"),
]


def to_pixmap(img: Any, dpr: float = 1.0) -> QPixmap:
    """A Pillow image as a QPixmap (``dpr``: how many of its pixels make one logical pixel)."""
    rgba = img.convert("RGBA")
    data = rgba.tobytes("raw", "RGBA")
    pm = QPixmap.fromImage(QImage(data, rgba.width, rgba.height, rgba.width * 4,
                                  QImage.Format.Format_RGBA8888).copy())
    pm.setDevicePixelRatio(dpr)
    return pm


def _canvas(dpr: float) -> QPixmap:
    pm = QPixmap(int(TILE * dpr), int(TILE * dpr))
    pm.setDevicePixelRatio(dpr)
    pm.fill(Qt.GlobalColor.transparent)
    return pm


def browser_tabs(favicon: Any, dpr: float) -> QPixmap:
    """The favicon in a browser tab, in a light and a dark window."""
    pm = _canvas(dpr)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
    icon = to_pixmap(favicon, 2.0)                     # (the 32-pixel one, drawn at 16: sharp on any screen)
    font = ui_font(Type.FOOTNOTE)
    p.setFont(font)
    for i, (frame, tab, ink) in enumerate((("#dfe1e5", "#ffffff", "#202124"), ("#202124", "#35363a", "#e8eaed"))):
        top = 16 + i * 76
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(frame))
        p.drawRoundedRect(QRectF(4, top, TILE - 8, 60), 10, 10)
        shape = QPainterPath()
        shape.addRoundedRect(QRectF(14, top + 14, TILE - 28, 46), 8, 8)
        p.setBrush(QColor(tab))
        p.drawPath(shape)
        p.drawRect(QRectF(14, top + 44, TILE - 28, 16))         # (the tab runs into the page below)
        p.drawPixmap(26, top + 29, icon)
        p.setPen(QColor(ink))
        p.drawText(QRectF(50, top + 26, TILE - 70, 22), Qt.AlignmentFlag.AlignVCenter, "Your website")
    p.end()
    return pm


def home_screen(touch: Any, transparent: bool, dpr: float) -> QPixmap:
    """The Apple icon as an iPhone shows it: corners rounded, on a wallpaper (black behind any transparency)."""
    pm = _canvas(dpr)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
    wall = QLinearGradient(0, 0, TILE, TILE)
    wall.setColorAt(0, QColor("#5b7cfa"))
    wall.setColorAt(1, QColor("#c86dd7"))
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(wall)
    p.drawRoundedRect(QRectF(0, 0, TILE, TILE), 14, 14)
    side = 92
    rect = QRectF((TILE - side) / 2, 24, side, side)
    clip = QPainterPath()
    clip.addRoundedRect(rect, side * 0.225, side * 0.225)
    p.setClipPath(clip)
    if transparent:
        p.fillRect(rect, QColor("black"))
    p.drawPixmap(rect, to_pixmap(touch), QRectF(0, 0, touch.width, touch.height))
    p.setClipping(False)
    p.setPen(QColor("white"))
    p.setFont(ui_font(Type.FOOTNOTE, QFont.Weight.Medium))
    p.drawText(QRectF(0, rect.bottom() + 8, TILE, 20), Qt.AlignmentFlag.AlignHCenter, "Your website")
    p.end()
    return pm


def installed_app(icon: Any, dpr: float) -> QPixmap:
    """icon-192 as an installed web app or Android shows it."""
    pm = _canvas(dpr)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor("#eef0f3"))
    p.drawRoundedRect(QRectF(0, 0, TILE, TILE), 14, 14)
    side = 96
    p.drawPixmap(QRectF((TILE - side) / 2, (TILE - side) / 2, side, side), to_pixmap(icon),
                 QRectF(0, 0, icon.width, icon.height))
    p.end()
    return pm


class WebIconsDialog(QDialog):
    def __init__(self, src: Path, parent=None) -> None:
        super().__init__(parent)
        self.src = src
        self.color: tuple[int, int, int] = (255, 255, 255)        # (the last colour picked with Other Colour…)
        lay = dialog_layout(self, "Make Website Icons",
                            f"From “{src.name}”: favicon.ico, the iPhone and iPad icon, the icons for installed web "
                            "apps, and site.webmanifest, in a new folder next to the picture.")
        grid = QGridLayout()
        grid.setHorizontalSpacing(Space.XL)
        grid.setVerticalSpacing(Space.S)
        self.tabs, self.phone, self.app = QLabel(), QLabel(), QLabel()
        captions = ("Browser tabs", "iPhone and iPad home screen", "Installed web apps and Android")
        for col, (label, caption) in enumerate(zip((self.tabs, self.phone, self.app), captions, strict=True)):
            label.setFixedSize(TILE, TILE)
            label.setAccessibleName(caption)
            grid.addWidget(label, 0, col, Qt.AlignmentFlag.AlignHCenter)
            grid.addWidget(text(caption, Type.FOOTNOTE, secondary=True), 1, col, Qt.AlignmentFlag.AlignHCenter)
        lay.addLayout(grid)
        self.background = QComboBox()
        for name, value in BACKGROUNDS:
            self.background.addItem(name, value)
        self.background.setAccessibleName("Behind the iPhone and iPad icon")
        self.background.activated.connect(self._background_chosen)
        row = QGridLayout()
        row.addWidget(text("Behind the iPhone and iPad icon", Type.BODY), 0, 0)
        row.addWidget(self.background, 0, 1)
        row.setColumnStretch(2, 1)
        lay.addLayout(row)
        self.note = text("", Type.FOOTNOTE, secondary=True, wrap=True)
        lay.addWidget(self.note)
        lay.addLayout(dialog_buttons(self, primary=("Save Icons", self.accept)))
        self.images: dict[str, Any] = {}
        self._render()

    def chosen(self) -> tuple[int, int, int] | str | None:
        """The background for icons.web_icons: icons.AUTO, an RGB colour, or None (transparent)."""
        value = self.background.currentData()
        return self.color if value == "pick" else value

    def _background_chosen(self, _index: int) -> None:
        if self.background.currentData() == "pick":
            picked = QColorDialog.getColor(QColor(*self.color), self, "Behind the iPhone and iPad icon")
            if picked.isValid():
                self.color = (picked.red(), picked.green(), picked.blue())
            elif not self.images:
                self.background.setCurrentIndex(0)
        self._render()

    def _render(self) -> None:
        background = self.chosen()
        self.images = icons.web_icon_images(self.src, background)
        dpr = self.devicePixelRatioF()
        self.tabs.setPixmap(browser_tabs(self.images["favicon-32"], dpr))
        self.phone.setPixmap(home_screen(self.images["apple-touch-icon.png"], background is None, dpr))
        self.app.setPixmap(installed_app(self.images["icon-192.png"], dpr))
        self.note.setText(
            "iPhones and iPads fill a transparent icon with black, so a colour usually looks better."
            if background is None else
            "The square takes the colour around the picture's edges, so the picture seems to fill the icon."
            if self.background.currentData() == icons.AUTO else
            "iPhones and iPads round the icon's corners themselves.")


__all__ = ["WebIconsDialog", "browser_tabs", "home_screen", "installed_app", "to_pixmap"]
