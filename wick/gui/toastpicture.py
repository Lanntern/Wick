"""The picture on a "finished" notification: up to three of the files just made, side by side. Made in the
background (the thumbnails come from a decoder worker, see thumbs.py) into a small PNG that Windows reads."""

from __future__ import annotations

import time
from collections.abc import Iterable
from pathlib import Path

from PySide6.QtCore import QObject, QRect, QRunnable, Qt, QThreadPool, QTimer, Signal
from PySide6.QtGui import QImage, QPainter

from ..formats import IMAGE_KINDS, JXL, VIDEO, classify
from ..journal import data_dir
from ..log import ignored

WIDTH, HEIGHT = 728, 360        # what Windows shows at the top of a notification (364 × 180, at 200 %)
GAP = 4
MOST = 3
KEEP = 5                        # notifications still in the notification center read their picture again
WAIT_MS = 4000                  # a slow picture mustn't hold up the message


def folder() -> Path:
    return data_dir() / "notifications"


def shown(paths: Iterable[Path]) -> list[tuple[Path, str]]:
    """The first few of ``paths`` that have a picture to show, each with its kind."""
    out: list[tuple[Path, str]] = []
    for p in paths:
        kind = JXL if p.suffix.lower() == ".jxl" else classify(p)
        if kind in (JXL, VIDEO, *IMAGE_KINDS):
            out.append((p, kind))
            if len(out) == MOST:
                break
    return out


def side_by_side(pictures: list[QImage]) -> QImage:
    """The pictures next to each other in equal parts, each filling its part (cropped around its middle)."""
    out = QImage(WIDTH, HEIGHT, QImage.Format.Format_ARGB32_Premultiplied)
    out.fill(Qt.GlobalColor.transparent)
    each = (WIDTH - GAP * (len(pictures) - 1)) // len(pictures)
    painter = QPainter(out)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
    for i, img in enumerate(pictures):
        w = min(img.width(), max(1, img.height() * each // HEIGHT))
        h = min(img.height(), max(1, img.width() * HEIGHT // each))
        part = QRect((img.width() - w) // 2, (img.height() - h) // 2, w, h)
        painter.drawImage(QRect(i * (each + GAP), 0, each, HEIGHT), img, part)
    painter.end()
    return out


def make(files: list[tuple[Path, str]]) -> Path | None:
    """Draw the picture for ``files`` and save it; None if none of them can be shown."""
    from .thumbs import make_thumbnail

    pictures = [QImage.fromData(data) for p, kind in files if (data := make_thumbnail(p, kind, WIDTH))]
    pictures = [img for img in pictures if not img.isNull()]
    if not pictures:
        return None
    place = folder()
    place.mkdir(parents=True, exist_ok=True)
    for old in sorted(place.glob("*.png"))[:-(KEEP - 1)]:
        old.unlink(missing_ok=True)
    out = place / f"{time.time_ns()}.png"
    return out if side_by_side(pictures).save(str(out)) else None


class _Made(QObject):
    done = Signal(str)


class _Make(QRunnable):
    def __init__(self, files: list[tuple[Path, str]], made: _Made):
        super().__init__()
        self.files, self.made = files, made

    def run(self) -> None:
        try:
            out = make(self.files)
        except OSError:
            ignored("gui.toastpicture._Make.run")
            out = None
        self.made.done.emit(str(out or ""))


def then(parent: QObject, files: list[tuple[Path, str]], show) -> None:
    """Call ``show(path)`` once, on this thread, when the picture is ready ("" if there is none in time)."""
    made = _Made(parent)
    late = QTimer(made, singleShot=True, interval=WAIT_MS)

    def ready(path: str) -> None:
        in_time = late.isActive()
        late.stop()
        made.deleteLater()               # (not when late: the drawing still has to say it's done)
        if in_time:
            show(path)

    made.done.connect(ready, Qt.ConnectionType.QueuedConnection)
    late.timeout.connect(lambda: show(""))
    late.start()
    QThreadPool.globalInstance().start(_Make(files, made))


__all__ = ["then", "shown", "folder"]
