"""Compress for Discord: the picture or video in the clipboard, made to fit Discord's upload limit, put back on the
clipboard ready to paste (a system-wide shortcut, the menu bar panel and the tray menu start it).

What's in the clipboard: files copied in Finder or Explorer, or a picture (a screenshot copied to the clipboard).
The originals are never changed; results go to a folder in Wick's data folder and are removed a day later.
A small panel near the top of the screen shows progress when it takes more than a moment, and says when the result
is ready to paste or why it couldn't be made.
"""

from __future__ import annotations

import threading
import time
from pathlib import Path

from PySide6.QtCore import QMimeData, QObject, Qt, QThread, QTimer, QUrl, Signal
from PySide6.QtGui import QCursor, QGuiApplication, QImage
from PySide6.QtWidgets import QProgressBar, QVBoxLayout, QWidget

from .. import share
from ..formats import plural
from ..journal import data_dir
from ..log import log
from .style import Space
from .widgets import Card, text

SHOW_AFTER_MS = 400          # a result faster than this needs no progress, only "ready to paste"


def clipboard_media(folder: Path) -> list[Path]:
    """The files to compress: local files in the clipboard, or its picture saved into ``folder`` as a PNG."""
    data = QGuiApplication.clipboard().mimeData()
    if data is None:
        return []
    if data.hasUrls():
        files = [Path(u.toLocalFile()) for u in data.urls() if u.isLocalFile()]
        return [f for f in files if f.is_file()]
    if data.hasImage():
        image = QImage(data.imageData())
        if not image.isNull():
            out = folder / f"Pasted image {time.strftime('%H.%M.%S')}.png"
            if image.save(str(out)):              # (PNG, from the name)
                return [out]
    return []


def put_files(paths: list[Path]) -> None:
    """The files on the clipboard, as Finder or Explorer copies them (Discord uploads them on paste)."""
    data = QMimeData()
    data.setUrls([QUrl.fromLocalFile(str(p)) for p in paths])
    QGuiApplication.clipboard().setMimeData(data)


class _Worker(QThread):
    progress = Signal(float, str)
    finished_ok = Signal(object)          # list[share.Shared]
    failed = Signal(str)

    def __init__(self, files: list[Path], folder: Path, limit: int):
        super().__init__()
        self.files, self.folder, self.limit = files, folder, limit
        self.cancel = threading.Event()

    def run(self) -> None:
        done: list[share.Shared] = []
        n = len(self.files)
        try:
            for i, f in enumerate(self.files):
                name = f.name if n == 1 else f"{f.name} ({i + 1} of {n})"

                def say(fraction: float, message: str, i: int = i, name: str = name) -> None:
                    self.progress.emit((i + max(0.0, min(1.0, fraction))) / n, message or name)

                say(0.0, name)
                done.append(share.fit(f, self.folder, self.limit, say, self.cancel))
        except share.ShareError as e:
            self.failed.emit(str(e))
            return
        except Exception as e:  # noqa: BLE001 - untrusted files and ffmpeg: anything can go wrong
            log.exception("Compress for Discord failed")
            self.failed.emit(f"Couldn't compress it: {e}")
            return
        self.finished_ok.emit(done)


class SharePanel(QWidget):
    """A small floating panel at the top right of the screen the pointer is on: never takes the focus, so
    ⌘V still goes to the app in front."""

    def __init__(self):
        super().__init__(None, Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint
                         | Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.WindowDoesNotAcceptFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WidgetAttribute.WA_MacAlwaysShowToolWindow)    # (shown while another app is in front)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        card = Card(padding=Space.L, spacing=Space.S)
        outer.addWidget(card)
        lay = card.lay
        self.title = text(bold=True)
        lay.addWidget(self.title)
        self.detail = text(secondary=True, wrap=True)
        lay.addWidget(self.detail)
        self.bar = QProgressBar(textVisible=False, maximum=1000)
        lay.addWidget(self.bar)
        self.setFixedWidth(340)
        self.setAccessibleName("Compress for Discord")
        self._hide = QTimer(self, singleShot=True)
        self._hide.timeout.connect(self.hide)

    def working(self, title: str, detail: str, fraction: float | None) -> None:
        self._hide.stop()
        self.title.setText(title)
        self.detail.setText(detail)
        self.bar.setVisible(True)
        if fraction is None:
            self.bar.setMaximum(0)            # (busy, no fraction yet)
        else:
            self.bar.setMaximum(1000)
            self.bar.setValue(int(fraction * 1000))
        self._place()

    def result(self, title: str, detail: str, seconds: float = 3.0) -> None:
        self.title.setText(title)
        self.detail.setText(detail)
        self.bar.setVisible(False)
        self._place()
        self._hide.start(int(seconds * 1000))

    def _place(self) -> None:
        self.adjustSize()
        screen = QGuiApplication.screenAt(QCursor.pos()) or QGuiApplication.primaryScreen()
        area = screen.availableGeometry()
        self.move(area.right() - self.width() - Space.L, area.top() + Space.L)
        if not self.isVisible():
            self.show()
        self.raise_()

    def mousePressEvent(self, _e) -> None:      # (a click dismisses it)
        self.hide()


class ClipboardShare(QObject):
    """Runs one Compress for Discord at a time; ``limit_key`` is a share.LIMITS key."""

    def __init__(self, parent: QObject | None = None):
        super().__init__(parent)
        self.panel: SharePanel | None = None
        self.worker: _Worker | None = None
        self.limit_key = "discord"
        self._shown = QTimer(self, singleShot=True)
        self._shown.timeout.connect(self._show_progress)
        self._last: tuple[float, str] = (0.0, "")

    def _panel(self) -> SharePanel:
        if self.panel is None:
            self.panel = SharePanel()
        return self.panel

    def busy(self) -> bool:
        return self.worker is not None and self.worker.isRunning()

    def run(self) -> None:
        if self.busy():
            self._show_progress()
            return
        folder = share.prepare_dir(data_dir() / "for-discord")
        files = clipboard_media(folder)
        if not files:
            self._panel().result("Nothing to compress", "Copy a picture or video first (in Finder, Explorer or an "
                                 "app), then press the shortcut again.", 4)
            return
        limit = share.LIMITS.get(self.limit_key, share.LIMITS["discord"])
        self._started = time.monotonic()
        self._last = (0.0, files[0].name)
        self.worker = _Worker(files, folder, limit)
        self.worker.progress.connect(self._progress)
        self.worker.finished_ok.connect(self._done)
        self.worker.failed.connect(lambda why: self._panel().result("Couldn't compress for Discord", why, 6))
        self.worker.start()
        self._shown.start(SHOW_AFTER_MS)

    def _progress(self, fraction: float, message: str) -> None:
        self._last = (fraction, message)
        if self.panel is not None and self.panel.isVisible() and not self._shown.isActive():
            self._show_progress()

    def _show_progress(self) -> None:
        fraction, message = self._last
        self._panel().working("Compressing for Discord…", message, fraction or None)

    def _done(self, results: list[share.Shared]) -> None:
        self._shown.stop()
        put_files([r.path for r in results])
        detail = results[0].note if len(results) == 1 else plural(len(results), "file")
        self._panel().result("Ready to paste", detail, 2.5)


__all__ = ["ClipboardShare", "clipboard_media", "put_files"]
