"""The update dialog: what's new (the release notes, formatted), and Install and Restart.

Installing (selfupdate.py) downloads and checks the update in the background, with progress and Cancel; then
Wick quits and the update is installed as it closes (MainWindow.closeEvent starts it), and Wick opens again.
A copy installed by a package manager gets its update command instead, and one that can't update itself (from
source, or a folder it can't write to) the download page.
"""

from __future__ import annotations

import threading
from typing import Any

from PySide6.QtCore import Qt, QThread, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QGuiApplication
from PySide6.QtWidgets import QDialog, QProgressBar, QPushButton, QTextBrowser, QWidget

from .. import APP_NAME, __version__, selfupdate, updates
from ..log import log
from .dialogs import DIALOG_TEXT_WIDTH, dialog_buttons, dialog_layout, primary_button
from .style import Type, ui_font
from .widgets import text


class _Download(QThread):
    progress = Signal(int, int)
    done = Signal(object, str)          # (selfupdate.Ready or None, what went wrong)

    def __init__(self, release: updates.Release, how: str, parent: Any = None) -> None:
        super().__init__(parent)
        self.release, self.how = release, how
        self.cancel = threading.Event()

    def run(self) -> None:
        try:
            ready = selfupdate.prepare(self.release, self.how, self.progress.emit, self.cancel)
        except selfupdate.Cancelled:
            self.done.emit(None, "")
        except selfupdate.UpdateFailed as e:
            self.done.emit(None, str(e))
        except Exception as e:  # noqa: BLE001 - say it failed (the download page stays the way out)
            log.exception("Preparing the update failed")
            self.done.emit(None, f"The update couldn't be prepared ({type(e).__name__}: {e}).")
        else:
            self.done.emit(ready, "")


def _megabytes(n: int) -> str:
    return f"{n / 1e6:.1f} MB" if n < 10e6 else f"{n / 1e6:.0f} MB"


class UpdateDialog(QDialog):
    """``installed`` is called with the selfupdate.Ready once the update is downloaded and checked."""

    def __init__(self, parent: QWidget | None, release: updates.Release, how: str, installed: Any = None) -> None:
        super().__init__(parent)
        self.release, self.how, self.installed = release, how, installed
        self.download: _Download | None = None
        self.setWindowTitle(APP_NAME)
        intro = f"You have {__version__}."
        if release.security:
            intro += " It includes security fixes for components that open your files, so it's worth installing soon."
        lay = dialog_layout(self, f"{APP_NAME} {release.version} is available", intro)
        notes = updates.display_notes(release.notes)
        if notes:
            self.notes = QTextBrowser()
            self.notes.setOpenExternalLinks(True)
            self.notes.setFont(ui_font(Type.BODY))
            self.notes.setMarkdown(notes)
            self.notes.setAccessibleName("What's new")
            self.notes.setMinimumSize(int(DIALOG_TEXT_WIDTH * 1.4), 240)
            lay.addWidget(self.notes, 1)
        if how == "manager":
            manager, self.command = updates.PACKAGE_MANAGERS[updates.install_source()]
            lay.addWidget(text(f"You installed {APP_NAME} with {manager}, so update it there:", wrap=True))
            command = text(self.command, Type.BODY, bold=True)
            command.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            lay.addWidget(command)
            action = ("Copy Command", self.copy_command)
        elif how in ("installer", "files"):
            action = ("Install and Restart", self.install)
        else:
            action = ("Open Download Page", self.open_page)
        self.status = text("", Type.BODY, secondary=True, wrap=True)
        self.status.hide()
        self.bar = QProgressBar(textVisible=False, maximum=1000)
        self.bar.setAccessibleName("Download progress")
        self.bar.hide()
        lay.addWidget(self.bar)
        lay.addWidget(self.status)
        lay.addLayout(dialog_buttons(self, primary=action, cancel="Later"))
        self.go = primary_button(self)
        self.later = next(b for b in self.findChildren(QPushButton) if b.text() == "Later")

    # ----- the three ways
    def copy_command(self) -> None:
        QGuiApplication.clipboard().setText(self.command)
        self.accept()

    def open_page(self) -> None:
        QDesktopServices.openUrl(QUrl(self.release.url or updates.PAGE))
        self.accept()

    def install(self) -> None:
        self.go.setEnabled(False)
        self.later.setText("Cancel")
        self.bar.setMaximum(0)                   # (busy until the size is known)
        self.bar.show()
        self.say("Checking which files changed…" if self.how == "files" else "Downloading…")
        self.download = _Download(self.release, self.how, self)
        self.download.progress.connect(self.show_progress)
        self.download.done.connect(self.downloaded)
        self.download.start()

    # ----- progress
    def say(self, message: str) -> None:
        self.status.setText(message)
        self.status.show()

    def show_progress(self, done: int, total: int) -> None:
        if total > 0:
            self.bar.setMaximum(1000)
            self.bar.setValue(min(1000, int(done * 1000 / total)))
            self.say(f"Downloading… {_megabytes(done)} of {_megabytes(total)}")

    def downloaded(self, ready: selfupdate.Ready | None, error: str) -> None:
        self.bar.hide()
        if ready is not None:
            log.info("Update %s ready (%s, %d bytes downloaded)", self.release.version, ready.kind, ready.downloaded)
            self.say("Restarting…")
            if self.installed is not None:
                self.installed(ready)
            self.accept()
            return
        self.go.setEnabled(True)
        self.later.setText("Later")
        if not error:                          # (cancelled)
            self.status.hide()
            return
        self.say(error)
        self.go.setText("Open Download Page")
        self.go.clicked.disconnect()
        self.go.clicked.connect(self.open_page)

    def reject(self) -> None:
        """Later (Cancel while downloading): stop the download, keeping what's installed."""
        if self.download is not None and self.download.isRunning():
            self.download.cancel.set()
            self.download.wait(10_000)
        super().reject()


__all__ = ["UpdateDialog"]
