"""The panel that drops down from the menu bar icon on a Mac (clicking it): what's running, with its progress; what
Home last found that could be smaller; and the quick actions (Compress Clipboard, Compress Files, Watch Folders).
Clicking anywhere else closes it. The full menu stays on right-click.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtCore import QPoint, Qt, QTimer
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QCheckBox, QFrame, QProgressBar, QPushButton, QVBoxLayout, QWidget

from .. import APP_NAME
from ..formats import human, plural
from .style import Space
from .widgets import Card, clear_layout, hbox, text

if TYPE_CHECKING:
    from .main_window import MainWindow

WIDTH = 320


def _link(label: str, tip: str = "") -> QPushButton:
    b = QPushButton(label)
    b.setObjectName("secondary")
    b.setCursor(Qt.CursorShape.PointingHandCursor)
    if tip:
        b.setToolTip(tip)
    return b


class TrayPanel(QWidget):
    def __init__(self, win: MainWindow):
        super().__init__(None, Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint)
        self.win = win
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setFixedWidth(WIDTH)
        self.setAccessibleName(f"{APP_NAME} menu bar panel")
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        card = Card(padding=Space.L, spacing=Space.M)
        outer.addWidget(card)
        lay = card.lay

        open_app = _link(f"Open {APP_NAME}")
        open_app.clicked.connect(lambda: self._then(win.show_window))
        lay.addLayout(hbox(text(APP_NAME, bold=True), None, open_app))

        lay.addWidget(text("Running", secondary=True))
        self.running = QVBoxLayout()
        self.running.setSpacing(Space.S)
        lay.addLayout(self.running)

        lay.addWidget(self._rule())
        lay.addWidget(text("Suggestion", secondary=True))
        self.suggestion = text(wrap=True)
        self.suggestion_go = _link("Review")
        self.suggestion_go.clicked.connect(self._suggestion_clicked)
        lay.addWidget(self.suggestion)
        lay.addLayout(hbox(self.suggestion_go, None))

        lay.addWidget(self._rule())
        self.discord = QPushButton("Compress Clipboard")
        self.discord.setToolTip("Makes the picture or video you copied fit the app's size limit, ready to paste. "
                                "Choose the app in Settings › Integration.")
        self.discord.clicked.connect(lambda: self._then(lambda: win.compress_clipboard()))
        lay.addWidget(self.discord)
        files = QPushButton("Compress Files…")
        files.clicked.connect(lambda: self._then(lambda: win.open_target("compress-files")))
        lay.addWidget(files)
        self.watch = QCheckBox("Watch Folders")
        self.watch.setToolTip("Compress new files in your watched folders automatically")
        self.watch.toggled.connect(lambda on: win.watch.switch.setChecked(on))
        lay.addWidget(self.watch)

        lay.addWidget(self._rule())
        settings = _link("Settings")
        settings.clicked.connect(lambda: self._then(lambda: win.open_target("settings")))
        quit_app = _link(f"Quit {APP_NAME}")
        quit_app.clicked.connect(lambda: self._then(win.quit))
        lay.addLayout(hbox(settings, None, quit_app))

        self._timer = QTimer(self, interval=500)
        self._timer.timeout.connect(self.refresh)

    @staticmethod
    def _rule() -> QFrame:
        line = QFrame()
        line.setObjectName("separator")
        line.setFrameShape(QFrame.Shape.HLine)
        return line

    def _then(self, action) -> None:
        self.hide()
        action()

    # ---- contents
    def refresh(self) -> None:
        monitor = getattr(self.win, "_activity_monitor", None)
        tasks = list(monitor.tasks) if monitor is not None else []
        clear_layout(self.running)
        if not tasks:
            self.running.addWidget(text("Nothing running", secondary=True))
        for task in tasks[:4]:
            row = QWidget()
            v = QVBoxLayout(row)
            v.setContentsMargins(0, 0, 0, 0)
            v.setSpacing(Space.XS)
            go = _link(task.name, "Go to it")
            go.clicked.connect(lambda _c=False, t=task: self._then(lambda: self._go(t)))
            v.addLayout(hbox(go, None, text("Paused" if task.paused else task.stage[:40], secondary=True)))
            bar = QProgressBar(textVisible=False, maximum=0 if task.fraction is None else 1000)
            if task.fraction is not None:
                bar.setValue(int(task.fraction * 1000))
            v.addWidget(bar)
            self.running.addWidget(row)
        ov = getattr(self.win, "last_overview", None)
        if ov is not None and ov.opportunities:
            self.suggestion.setText(f"About {human(ov.likely)} could be saved in "
                                    f"{plural(len(ov.opportunities), 'file')}.")
            self.suggestion_go.setText("Review")
        elif ov is not None:
            self.suggestion.setText("Nothing worth compressing was found last time.")
            self.suggestion_go.setText("Look Again")
        else:
            self.suggestion.setText("Find the photos and videos that could be smaller.")
            self.suggestion_go.setText("Look Now")
        self.watch.blockSignals(True)
        self.watch.setChecked(bool(self.win.watch.watching))
        self.watch.blockSignals(False)
        from . import hotkey

        key = self.win.discord_shortcut_label() if hotkey.available() else ""
        self.discord.setText(f"Compress Clipboard for {self.win.clipboard_share.app().name}" + (f"   {key}" if key else ""))
        self.adjustSize()

    def _go(self, task) -> None:
        page = getattr(self.win, task.page)
        self.win.show_window()
        self.win.go_to(page)
        if task.page == "cleanup" and task.section is not None:
            page.tabs.setCurrentIndex(task.section)

    def _suggestion_clicked(self) -> None:
        ov = getattr(self.win, "last_overview", None)
        self.hide()
        self.win.show_window()
        self.win.go_to(self.win.home)
        if ov is None or not ov.opportunities:
            self.win.home.analyze()

    # ---- showing
    def show_below(self, anchor: QPoint) -> None:
        """Open with its top centre just under ``anchor`` (the menu bar icon), kept on that screen."""
        self.refresh()
        screen = QGuiApplication.screenAt(anchor) or QGuiApplication.primaryScreen()
        area = screen.availableGeometry()
        x = max(area.left() + Space.S, min(anchor.x() - self.width() // 2, area.right() - self.width() - Space.S))
        y = max(area.top(), anchor.y()) + Space.XS
        self.move(x, y)
        self.show()
        self.raise_()
        self.activateWindow()
        self._timer.start()

    def hideEvent(self, e) -> None:
        self._timer.stop()
        super().hideEvent(e)


__all__ = ["TrayPanel"]
