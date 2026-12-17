"""Keyboard shortcuts, the Mac menu bar, the Keyboard Shortcuts window and the command bar's list (the main
window's ShortcutsMixin)."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import Qt
from PySide6.QtGui import QAction, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QGridLayout,
    QHBoxLayout,
    QLineEdit,
    QPlainTextEdit,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from .. import APP_NAME
from ..log import diagnostics
from .dialogs import inform
from .style import Space, Type
from .widgets import Card, Page, TakesFiles, button, keys, text
from .window_base import Mixin

if TYPE_CHECKING:
    pass



# (sequence, description, group) - shown in the Keyboard Shortcuts window
SHORTCUTS = [
    ("Ctrl+O", "Add files to the page you're on", "Files"),
    ("Ctrl+Shift+O", "Add a folder", "Files"),
    ("Ctrl+V", "Add copied files, or a copied picture, to the page you're on", "Files"),
    ("Ctrl+A / Ctrl+Shift+A", "Tick all or none in any list", "Lists"),
    ("Space", "Tick or untick the row, or preview it on Compress", "Lists"),
    ("Menu key, Shift+F10", "Actions for the selected files", "Lists"),
    ("Ctrl+Return", "Run the page's main action", "Lists"),
    ("Esc", "Stop the running job", "Lists"),
    ("↑ ↓, Home, End", "Move through the list", "Lists"),
    ("Ctrl+L", "Type a path", "Compress"),
    ("Ctrl+R / F5", "Rescan, or scan the current Clean Up tool", "Compress"),
    ("Space", "Preview the selected file, or play it if it's audio", "Compress"),
    ("Delete / Insert", "Exclude / include the selected files", "Compress"),
    ("Ctrl+Shift+R", "Retry failed files", "Compress"),
    ("Ctrl+I", "Show or hide options", "Compress"),
    ("Ctrl+Z", "Undo the selected runs", "History"),
    ("F5", "Refresh", "History"),
    ("Ctrl+1 … 7", "Home, Compress, Convert, Metadata, Clean Up, Watch, History", "Navigation"),
    ("Ctrl+,", "Settings", "Navigation"),
    ("Ctrl+K", "Go to a page or tool, or run an action, by typing", "Navigation"),
    ("F1", "Keyboard shortcuts", "Navigation"),
    ("Ctrl+Q", "Quit", "Navigation"),
    ("← →", "Move the comparison line", "Preview"),
    ("+ −", "Zoom in / out", "Preview"),
    ("0 / 1", "Fit / actual size", "Preview"),
    ("S", "Side by side", "Preview"),
    (", .  Space", "Previous / next frame, play (videos)", "Preview"),
    ("Ctrl+Tab", "Next Clean Up tool", "Navigation"),
    ("Tab / Shift+Tab", "Move between controls", "Navigation"),
]


# Pages built the first time they're opened: attribute -> (module, class).


def native(seq: str) -> str:
    """A shortcut as this system writes it (⌘O on a Mac); also lists such as "Ctrl+A / Ctrl+Shift+A"."""

    if sys.platform != "darwin" and len(seq) > 1 and "/" not in seq and " " not in seq:
        return QKeySequence(seq).toString(QKeySequence.SequenceFormat.NativeText)
    return keys(seq)


class ShortcutsDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Keyboard Shortcuts")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(Space.XL, Space.XL, Space.XL, Space.XL)
        lay.setSpacing(Space.L)
        lay.addWidget(text("Keyboard Shortcuts", Type.TITLE2, bold=True))
        cols = QHBoxLayout()
        cols.setSpacing(Space.L)
        groups: dict[str, list[Any]] = {}
        for seq, desc, group in SHORTCUTS:
            groups.setdefault(group, []).append((seq, desc))
        left = QVBoxLayout()
        right = QVBoxLayout()
        for i, (group, rows) in enumerate(groups.items()):
            card = Card()
            card.lay.addWidget(text(group, Type.HEADLINE, bold=True))
            grid = QGridLayout()
            grid.setHorizontalSpacing(Space.L)
            grid.setVerticalSpacing(Space.S)
            for r, (seq, desc) in enumerate(rows):
                k = text(native(seq), Type.BODY, bold=True)
                k.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
                grid.addWidget(k, r, 0)
                grid.addWidget(text(desc, Type.BODY, secondary=True), r, 1)
            grid.setColumnStretch(1, 1)
            card.lay.addLayout(grid)
            (left if i == 0 else right).addWidget(card)
        left.addStretch(1)
        right.addStretch(1)
        cols.addLayout(left, 1)
        cols.addLayout(right, 1)
        lay.addLayout(cols)
        close = button("Done", "primary")
        close.clicked.connect(self.accept)
        close.setDefault(True)
        row = QHBoxLayout()
        row.addStretch(1)
        row.addWidget(close)
        lay.addLayout(row)


class ShortcutsMixin(Mixin):
    # On a Mac these live in the menu bar (_setup_mac_menus): a key can't be both a menu item and a window shortcut.
    MAC_MENU_KEYS = frozenset({
        "Ctrl+O",
        "Ctrl+Shift+O",
        "Ctrl+,",
        "Ctrl+K",
        "Ctrl+Q",
        "Ctrl+/",
        "Ctrl+V",
        *(f"Ctrl+{n}" for n in range(1, 8)),
    })

    def _setup_shortcuts(self) -> None:
        c = self.compress
        page_ctx = Qt.ShortcutContext.WidgetWithChildrenShortcut

        def add(seq, slot, parent=None, ctx=Qt.ShortcutContext.WindowShortcut):
            if sys.platform == "darwin" and parent is None and seq in self.MAC_MENU_KEYS:
                return None
            return self._shortcut(seq, slot, parent, ctx)

        if sys.platform == "darwin":
            self._setup_mac_menus()

        add("Ctrl+O", lambda: self._add_files(folder=False))
        add("Ctrl+V", self.paste)
        add("Ctrl+Shift+O", lambda: self._add_files(folder=True))
        add("Ctrl+L", lambda: (self.go_to(c), c.type_path()))
        add("Ctrl+R", c.start_scan, c.page, page_ctx)
        add("F5", c.start_scan, c.page, page_ctx)
        add("Ctrl+Return", lambda: c.start_job(), c, page_ctx)
        add("Ctrl+Enter", lambda: c.start_job(), c, page_ctx)
        add("Esc", lambda: c.cancel() if c.busy() else None, c, page_ctx)
        add("Space", c.preview_selected, c.table, Qt.ShortcutContext.WidgetShortcut)
        add("Delete", c.exclude_selected, c.table, Qt.ShortcutContext.WidgetShortcut)
        add("Ctrl+A", c.select_all.click, c.page, page_ctx)
        add("Ctrl+Shift+A", c.select_none.click, c.page, page_ctx)
        add("Ctrl+Shift+R", c.retry_failed, c, page_ctx)
        add("Ctrl+I", lambda: (self.go_to(c), c.toggle_options()))
        add("Delete", self.watch.remove_folder, self.watch.folders, Qt.ShortcutContext.WidgetShortcut)
        for n in range(1, 8):
            add(f"Ctrl+{n}", lambda i=n - 1: (self._go(i), self.focus_page()))
        add("Ctrl+R", self.home.analyze, self.home, page_ctx)
        add("Insert", c.include_selected, c.table, Qt.ShortcutContext.WidgetShortcut)
        # Home

        self._page_shortcuts(self.home)
        add("Ctrl+,", lambda: (self.go_to(self.app_settings), self.focus_page()))
        add("F1", self.show_shortcuts)
        add("Ctrl+/", self.show_shortcuts)
        add("Ctrl+K", self.show_command_bar)
        add("Ctrl+Q", self.quit)

    def _setup_mac_menus(self) -> None:
        """The menu bar a Mac app has: About, Settings… and Quit in the app menu (macOS moves them there by their
        roles), then File, Edit, Go, Window and Help."""

        bar = self.menuBar()

        def act(menu, label, slot, seq=None, role=None):
            a = menu.addAction(label)
            a.triggered.connect(lambda _=False: slot())
            if seq:
                a.setShortcut(QKeySequence(seq))
            if role is not None:
                a.setMenuRole(role)
            return a

        file = bar.addMenu("File")
        act(file, "Add Files…", lambda: self._add_files(folder=False), "Ctrl+O")
        act(file, "Add Folder…", lambda: self._add_files(folder=True), "Ctrl+Shift+O")
        file.addSeparator()
        act(file, "Close Window", self.close, "Ctrl+W")
        act(file, f"About {APP_NAME}", self.show_about, role=QAction.MenuRole.AboutRole)
        act(
            file,
            "Settings…",
            lambda: (self.go_to(self.app_settings), self.focus_page()),
            "Ctrl+,",
            QAction.MenuRole.PreferencesRole,
        )
        act(file, f"Quit {APP_NAME}", self.quit, "Ctrl+Q", QAction.MenuRole.QuitRole)

        edit = bar.addMenu("Edit")  # (for text fields: forwarded to whatever has the focus)
        for label, method, seq in (("Cut", "cut", "Ctrl+X"), ("Copy", "copy", "Ctrl+C")):
            act(edit, label, lambda m=method: getattr(QApplication.focusWidget(), m, lambda: None)(), seq)
        act(edit, "Paste", self.paste, "Ctrl+V")

        go = bar.addMenu("Go")
        for n, name in enumerate(
            ("Home", "Compress", "Convert", "Metadata", "Clean Up", "Watch Folders", "History"), 1
        ):
            act(go, name, lambda i=n - 1: (self._go(i), self.focus_page()), f"Ctrl+{n}")
        go.addSeparator()
        act(go, "Go to Anything…", self.show_command_bar, "Ctrl+K")

        window = bar.addMenu("Window")
        act(window, "Minimize", self.showMinimized, "Ctrl+M")
        act(window, "Zoom", lambda: self.showNormal() if self.isMaximized() else self.showMaximized())
        window.addSeparator()
        act(window, "Bring All to Front", lambda: (self.show_window(), self.raise_()))

        help_menu = bar.addMenu("Help")
        act(help_menu, "Keyboard Shortcuts", self.show_shortcuts, "Ctrl+/")
        act(
            help_menu,
            f"{APP_NAME} on macOS",
            lambda: __import__("webbrowser").open("https://github.com/Lanntern/Wick/blob/main/docs/macos.md"),
        )
        act(help_menu, "Report a Problem…", lambda: __import__("wick.gui.dialogs", fromlist=["x"]).report_problem(self))
        self._mac_menus = bar

    def _shortcut(self, seq, slot, parent=None, ctx=Qt.ShortcutContext.WindowShortcut):
        sc = QShortcut(QKeySequence(seq), parent or self)
        sc.setContext(ctx)
        sc.activated.connect(slot)
        return sc

    def _page_shortcuts(self, page: QWidget) -> None:
        """The keys a page lists for itself (Page.shortcuts), working while it's shown."""
        if isinstance(page, Page):
            for seq, slot in page.shortcuts():
                self._shortcut(seq, slot, page, Qt.ShortcutContext.WidgetWithChildrenShortcut)

    def _add_files(self, folder: bool) -> None:
        """Ctrl+O / Ctrl+Shift+O add to the page you're on (Convert, Metadata), else to Compress."""
        current = self.pages.currentWidget()
        page = current if isinstance(current, TakesFiles) else self.compress
        if page is not current:
            self.go_to(self.compress)
        (page.browse_folder if folder else page.browse_files)()

    def paste(self) -> None:
        """Ctrl+V: into the text field being typed in; anywhere else, copied files (or a copied picture, saved
        to the Pictures folder as a PNG) join the list of the page you're on (Convert, Metadata), else Compress."""
        focus = QApplication.focusWidget()
        if isinstance(focus, (QLineEdit, QTextEdit, QPlainTextEdit)):
            focus.paste()
            return
        from PySide6.QtCore import QStandardPaths

        from .clipboard_share import clipboard_media

        pictures = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.PicturesLocation)
        folder = Path(pictures) if pictures and Path(pictures).is_dir() else Path.home()
        files = clipboard_media(folder)
        if not files:
            return
        current = self.pages.currentWidget()
        page = current if isinstance(current, TakesFiles) else self.compress
        if page is not current:
            self.go_to(self.compress)
        page.add_paths([str(f) for f in files])

    def show_shortcuts(self) -> None:
        ShortcutsDialog(self).exec()

    def commands(self) -> list[Any]:
        """Everything the command bar (Ctrl+K) offers."""
        from .cleanup_tools import tools
        from .command_bar import Command

        def page(attr: str):
            def go() -> None:
                self.go_to(getattr(self, attr))
                self.focus_page()

            return go

        def scan_home() -> None:
            self.go_to(self.home)
            self.home.analyze()

        def copy_diagnostics() -> None:
            from PySide6.QtGui import QGuiApplication

            QGuiApplication.clipboard().setText(diagnostics())
            inform(self, "Diagnostics copied", "Paste them into an email or bug report.")

        def open_log_folder() -> None:
            from ..log import log_dir
            from .file_model import open_in_file_manager

            open_in_file_manager(str(log_dir()))

        def explain_space() -> None:
            from . import hidden_space

            b = self.home.space_card.breakdown
            drive = b.drive if b is not None else str(Path.home().anchor)
            hidden_space.show(drive, self.open_cleanup_tool, self)

        def report() -> None:
            from .dialogs import report_problem

            report_problem(self)

        out = [
            Command("Home", "Page", page("home"), "start overview savings storage"),
            Command("Compress", "Page", page("compress"), "shrink photos videos music"),
            Command("Convert", "Page", page("converter"), "format change heic jpeg mp4 pdf"),
            Command("Metadata", "Page", page("metadata"), "location gps exif privacy"),
            Command("Clean Up", "Page", page("cleanup"), "free space"),
            Command("Watch Folders", "Page", page("watch"), "automatic new files"),
            Command("History", "Page", page("history"), "undo restore"),
            Command("Settings", "Page", page("app_settings"), "preferences options"),
        ]

        def tool(key: str):
            def go() -> None:
                self.open_cleanup_tool(key)

            return go

        out += [Command(t.tab, "Clean Up", tool(t.key), t.key) for t in tools() if not t.available()]
        out += [
            Command("Add Files…", "Action", lambda: self._add_files(False), "open"),
            Command("Add Folder…", "Action", lambda: self._add_files(True), "open"),
            Command("Scan My Folders", "Action", scan_home, "home analyze"),
            Command(
                "What Else Takes Space",
                "Action",
                explain_space,
                "hidden system hibernation restore points wsl everything else",
            ),
            Command("Check for Updates", "Action", lambda: self.check_for_updates(manual=True), "new version"),
            Command("Report a Problem…", "Action", report, "bug issue crash"),
            Command("Copy Diagnostics", "Action", copy_diagnostics, "bug log versions"),
            Command("Open Log Folder", "Action", open_log_folder, "logs crash"),
            Command("Keyboard Shortcuts", "Action", self.show_shortcuts, "keys help"),
            Command("About Wick", "Action", self.show_about, "version licenses privacy"),
            Command("Quit Wick", "Action", self.quit, "exit close"),
        ]
        return out

    def show_command_bar(self) -> None:
        from .command_bar import CommandBar

        CommandBar(self.commands(), self).exec()
