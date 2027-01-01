"""Main application window: sidebar navigation, pages, shortcuts, tray."""

from __future__ import annotations

import importlib
import json
import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar, cast

from PySide6.QtCore import QEvent, QPointF, QRectF, QSettings, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QColor, QIcon, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QHBoxLayout,
    QMainWindow,
    QMenu,
    QStackedWidget,
    QSystemTrayIcon,
    QWidget,
)

from .. import APP_NAME, FORMER_NAMES, __version__, tools, tradeoff
from ..settings import Settings, open_qsettings
from . import style
from .background import BackgroundMixin
from .compress_tab import CompressTab
from .dialogs import ask
from .home_tab import HomeTab
from .prefs import stored
from .shortcuts import ShortcutsMixin, native
from .sidebar import Sidebar
from .watch_tab import WatchTab
from .widgets import TakesFiles, refresh_icons
from .workers import EncoderProbeThread

if TYPE_CHECKING:
    pass

MIN_W, MIN_H = 760, 540
SIDEBAR_COMPACT_BELOW = 1040   # window width at which the sidebar shows icons only

LAZY_PAGES = {"history": (".history_tab", "HistoryTab"),
              "converter": (".convert_tab", "ConvertTab"), "metadata": (".metadata_tab", "MetadataTab"),
              "cleanup": (".cleanup_tab", "CleanupTab"), "app_settings": (".app_settings_tab", "AppSettingsTab")}


def carry_over_settings() -> int:
    """The app was renamed: copy the settings saved under its former name, once (only while there are none
    under the new name). Returns how many were copied."""

    if os.environ.get("WICK_SETTINGS_FILE"):
        return 0
    new = QSettings(APP_NAME, APP_NAME)
    if new.allKeys():
        return 0
    for name in FORMER_NAMES:
        old = QSettings(name, name)
        keys = old.allKeys()
        if keys:
            for key in keys:
                new.setValue(key, old.value(key))
            new.sync()
            return len(keys)
    return 0


def _draw_mark(p: QPainter, unit: float, color: QColor, ox: float = 0.0, oy: float = 0.0) -> None:
    """The arrows squeezing a bar, on a 64-unit square whose origin is (ox, oy)."""
    def pt(x: float, y: float) -> QPointF:
        return QPointF(ox + x * unit, oy + y * unit)

    p.setPen(QPen(color, max(1.5, 5 * unit), Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap,
                  Qt.PenJoinStyle.RoundJoin))
    path = QPainterPath()
    for x0, x1 in ((12, 26), (52, 38)):
        path.moveTo(pt(x0, 32))
        path.lineTo(pt(x1, 32))
        d = 6 if x1 > x0 else -6
        path.moveTo(pt(x1 - d, 26))
        path.lineTo(pt(x1, 32))
        path.lineTo(pt(x1 - d, 38))
    p.drawPath(path)
    p.setPen(QPen(color, max(1.0, 3 * unit), Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
    p.drawLine(pt(32, 18), pt(32, 46))


def app_icon(mac_grid: bool = sys.platform == "darwin") -> QIcon:
    """The app icon: arrows squeezing a frame, on the accent color. ``mac_grid``: drawn as macOS draws app icons
    (the rounded square 824/1024 of the canvas, centred, with its soft shadow), so it's the size of the other
    icons in the Dock rather than larger."""
    icon = QIcon()
    for size in (16, 20, 24, 32, 48, 64, 128, 256, 512, 1024):
        pm = QPixmap(size, size)
        pm.fill(Qt.GlobalColor.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        if mac_grid:
            body = size * 824 / 1024
            inset = (size - body) / 2
            radius = body * 0.2237
            p.setPen(Qt.PenStyle.NoPen)
            for i in range(8, 0, -1):       # the shadow: 28/1024 blur, 12/1024 down, as Apple's template
                spread = size * 28 / 1024 * i / 8
                p.setBrush(QColor(0, 0, 0, 10))
                p.drawRoundedRect(QRectF(inset - spread / 2, inset + size * 12 / 1024 - spread / 2 + spread / 4,
                                         body + spread, body + spread), radius + spread / 2, radius + spread / 2)
            p.setBrush(QColor("#0A6CDB"))
            p.drawRoundedRect(QRectF(inset, inset, body, body), radius, radius)
            unit = body / 60
            _draw_mark(p, unit, QColor("white"), inset - 2 * unit, inset - 2 * unit)
        else:
            s = size / 64
            p.setBrush(QColor("#0A6CDB"))
            p.setPen(Qt.PenStyle.NoPen)
            p.drawRoundedRect(QRectF(2 * s, 2 * s, 60 * s, 60 * s), 15 * s, 15 * s)
            _draw_mark(p, s, QColor("white"))
        p.end()
        icon.addPixmap(pm)
    return icon


def tray_icon() -> QIcon:
    """The menu bar / tray icon. On a Mac a template image (the mark alone, in black: macOS colours it for the
    menu bar's light or dark look, as every other menu bar icon); elsewhere the app icon."""
    if sys.platform != "darwin":
        return app_icon()
    icon = QIcon()
    for size in (16, 18, 22, 32, 36, 44):
        pm = QPixmap(size, size)
        pm.fill(Qt.GlobalColor.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        unit = size / 52                    # (the mark spans 12..52 across: it fills the height, centred)
        _draw_mark(p, unit, QColor("black"), -6 * unit, -6 * unit)
        p.end()
        icon.addPixmap(pm)
    icon.setIsMask(True)
    return icon


class MainWindow(ShortcutsMixin, BackgroundMixin, QMainWindow):
    power_changed = Signal(bool)  # plugged in / on battery (see battery_pause)
    _low_space_done = Signal(str, object, object)  # drive name, free bytes, bytes cleared (from a thread)

    def __init__(self):
        style.scale_to_text()  # text-bound sizes follow the text size before anything is built (once)
        super().__init__()
        self.setWindowTitle(APP_NAME)
        self.setWindowIcon(app_icon())
        self.setMinimumSize(int(MIN_W * style.text_scale()), int(MIN_H * style.text_scale()))
        self.resize(1320, 840)
        self.setAcceptDrops(True)
        self.qsettings = open_qsettings()
        from .taskbar import Taskbar

        self.taskbar = Taskbar(self, self.qsettings)  # progress and Pause/Stop on the taskbar button
        self._housekeeping()
        self._quitting = False
        self._tray_hint_shown = False

        central = QWidget()
        root = QHBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        self.sidebar = Sidebar(
            APP_NAME,
            [
                ("Home", "home", native("Ctrl+1")),
                ("Compress", "compress", native("Ctrl+2")),
                ("Convert", "convert", native("Ctrl+3")),
                ("Metadata", "tag", native("Ctrl+4")),
                ("Clean Up", "broom", native("Ctrl+5")),
                ("Watch Folders", "watch", native("Ctrl+6")),
                ("History", "history", native("Ctrl+7")),
                ("Settings", "settings", native("Ctrl+,")),
            ],
        )
        root.addWidget(self.sidebar)
        self.pages = QStackedWidget()
        root.addWidget(self.pages, 1)
        self.setCentralWidget(central)
        from .winframe import WindowFrame, custom_frame

        self.frame = WindowFrame(self) if custom_frame() else None

        self.compress = CompressTab(self)
        self.compress.panel.load(self.load_settings())
        self.watch = WatchTab(self)
        self.home = HomeTab(self)
        # Less-used pages are built the first time they're opened (faster start); see __getattr__.
        self._placeholders: dict[str, QWidget] = {name: QWidget() for name in LAZY_PAGES}
        for name in ("home", "compress", "converter", "metadata", "cleanup", "watch", "history", "app_settings"):
            self.pages.addWidget(self._placeholders.get(name) or getattr(self, name))
        self.sidebar.page_selected.connect(self._go)
        self.sidebar.list.setCurrentRow(0)
        # ...and then built anyway, one at a time once the window has settled, so the first visit doesn't hitch.
        self._prebuild = QTimer(self, interval=400)
        self._prebuild.timeout.connect(self._prebuild_next)
        QTimer.singleShot(2500, self._prebuild.start)
        self.qsettings.remove("last_inputs")  # (older versions reopened the last session's files: no longer)
        from . import support

        support.note_start(self.qsettings)
        hints = QApplication.styleHints()
        if hasattr(hints, "colorSchemeChanged"):  # Windows switched light/dark: follow it at once
            hints.colorSchemeChanged.connect(lambda *_: self._system_theme_changed())
        self.sidebar.support_btn.clicked.connect(lambda: self.show_support())
        self.compress.hover.enabled = stored(self.qsettings, "hover_preview", True)
        self.compress.update_summary()

        missing = [n for n, p in tools.tool_status().items() if not p and n not in tools.OPTIONAL_TOOLS]
        if missing:
            self.compress.page.subtitle.setText(
                "Some encoders are missing (" + ", ".join(missing) + "). See Settings → Encoders."
            )
        geo = self.qsettings.value("geometry")
        if geo is not None:
            self.restoreGeometry(geo)
        if self.frame is not None:
            self.frame.attach()

        self._setup_shortcuts()
        self._setup_tray()
        self._setup_updates()
        self._setup_power()
        self._setup_monthly()
        self._setup_low_space()
        from .activity import ActivityMonitor

        self._activity_monitor = ActivityMonitor(self)
        self.last_overview = None                  # Home's latest analysis (the menu bar panel's suggestion)
        self.home.analyzed.connect(lambda ov: setattr(self, "last_overview", ov))
        self._setup_discord()
        self.watch.state_changed.connect(self._update_tray)
        from .. import power

        # Watching folders in the background: come back after Windows restarts the computer for updates.
        self.watch.state_changed.connect(lambda on: power.set_restart_after_update(on))
        power.set_restart_after_update(self.watch.watching)
        self._update_tray(self.watch.watching)

        self._welcome_pending = not stored(self.qsettings, "welcome_done", False)
        if stored(self.qsettings, "home/auto_analyze", True) and not self._welcome_pending:
            # (low priority: nobody pressed Scan; the first time, the welcome offers it instead)
            QTimer.singleShot(800, lambda: self.home.analyze(background=True))
        # Start with focus on the main action, not the sidebar.
        QTimer.singleShot(0, lambda: self.home.analyze_btn.setFocus())

        self.probe = EncoderProbeThread(self)
        self.probe.result.connect(self.compress.panel.show_encoders)
        self.compress.panel.presets_changed.connect(self._presets_changed)
        from . import integration

        QTimer.singleShot(2000, integration.refresh_context_menu)  # keep the menu's preset list current
        if integration.installed_copy() and not integration.file_types_registered():
            # (an install for everyone: each user gets Default apps / Open with at their first start)
            QTimer.singleShot(2500, lambda: integration.register_file_types())
        QTimer.singleShot(200, self.probe.start)

    # ------------------------------------------------------------------ pages built on demand
    def __getattr__(self, name: str):
        # Only called for attributes that don't exist yet: build a lazy page on first use.
        if name in LAZY_PAGES and "_placeholders" in self.__dict__:
            return self._build_page(name)
        raise AttributeError(name)

    def built(self, name: str):
        """The page if it has been built, else None (for code that only needs to look at it)."""
        return self.__dict__.get(name)

    def _build_page(self, name: str) -> QWidget:
        module, cls = LAZY_PAGES[name]
        page = getattr(importlib.import_module(module, __package__), cls)(self)
        setattr(self, name, page)
        holder = self._placeholders.pop(name)
        index = self.pages.indexOf(holder)
        current = self.pages.currentIndex()
        self.pages.insertWidget(index, page)
        self.pages.removeWidget(holder)
        holder.deleteLater()
        self.pages.setCurrentIndex(current)
        self._page_shortcuts(page)
        return cast("QWidget", page)

    def _prebuild_next(self) -> None:
        """Build one not-yet-opened page while nothing is happening (not mid-click or drag, window shown)."""
        waiting = list(self.__dict__.get("_placeholders", {}))
        if not waiting:
            self._prebuild.stop()
        elif self.isVisible() and QApplication.mouseButtons() == Qt.MouseButton.NoButton:
            self._build_page(waiting[0])

    def _go(self, index: int) -> None:
        if 0 <= index < self.pages.count():
            holder = self.pages.widget(index)
            lazy = next((n for n, w in self.__dict__.get("_placeholders", {}).items() if w is holder), None)
            if lazy is not None:
                self._build_page(lazy)
            self.pages.setCurrentIndex(index)
            if self.pages.widget(index) is self.built("history"):
                self.history.refresh()
            if self.sidebar.list.currentRow() != index:
                self.sidebar.list.setCurrentRow(index)

    def go_to(self, page: QWidget) -> None:
        self._go(self.pages.indexOf(page))

    def open_cleanup_tool(self, key: str) -> None:
        """Clean Up, on the tool with this key ("caches", "apps"…)."""
        cu = self.cleanup
        self.go_to(cu)
        index = next((i for i, tool in enumerate(cu._tools) if tool.key == key), None)
        if index is not None:
            cu.tabs.setCurrentIndex(index)

    def focus_page(self) -> None:
        """After a keyboard page switch, put the focus where work happens: the page's list if it has rows,
        otherwise its first control (so the page's own shortcuts work straight away)."""
        page = self.pages.currentWidget()
        if page is None:
            return
        if page is self.built("cleanup"):
            from .cleanup_tab import CleanupTab  # (built by now: the page on screen)

            assert isinstance(page, CleanupTab)
            page = page.current()
        view = getattr(page, "table", None) or getattr(page, "tree", None)
        model = view.model() if view is not None else None
        if view is not None and view.isVisible() and model is not None and model.rowCount():
            view.setFocus(Qt.FocusReason.ShortcutFocusReason)
            return
        page.setFocus(Qt.FocusReason.ShortcutFocusReason)
        page.focusNextChild()

    def show_support(self, asked: bool = False) -> None:
        """The "star on GitHub / donate" window (the sidebar's Support link, or the one-time prompt)."""
        from . import support

        dlg = support.SupportDialog(stored(self.qsettings, support.SAVED_MOST, 0), self, asked=asked)
        dlg.show()
        self._support_dialog = dlg

    def note_saved_total(self, total: int) -> None:
        """History's total changed (or was read at start-up): maybe it's time for the one-time support prompt."""
        from . import support

        support.note_saved(self.qsettings, total)
        if support.due(self.qsettings):
            QTimer.singleShot(5000, self._maybe_ask_support)

    def _maybe_ask_support(self) -> None:
        """Ask once, and only at a quiet moment: the window on screen and nothing running."""
        from . import support

        lazy = [p for p in (self.built("cleanup"), self.built("converter"), self.built("metadata")) if p is not None]
        from .. import power

        busy = self.compress.busy() or any(p.busy() for p in lazy) or power.user_busy()
        if (
            not support.due(self.qsettings)
            or busy
            or not self.isVisible()
            or self.isMinimized()
            or QApplication.activeModalWidget() is not None
        ):
            return  # (checked again the next time the History total changes)
        self.qsettings.setValue(support.ASKED, True)
        self.show_support(asked=True)

    def show_about(self) -> None:
        from .about_dialog import AboutDialog

        AboutDialog(self).exec()

    # ------------------------------------------------------------------ theme & layout
    def apply_theme(self, mode: str) -> None:
        from PySide6.QtWidgets import QApplication

        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)  # restyling every widget takes about a second
        try:
            style.apply_style(mode)
            self.refresh_colors()
        finally:
            QApplication.restoreOverrideCursor()

    def _system_theme_changed(self) -> None:
        """Windows' light/dark setting changed: restyle now if the theme is "System" (and it really differs:
        restyling itself can echo this signal)."""
        if stored(self.qsettings, "theme", "system") != "system":
            return
        hints = QApplication.styleHints()
        dark = hints.colorScheme() == Qt.ColorScheme.Dark
        if dark != style.tokens().dark:
            self.apply_theme("system")

    def refresh_colors(self) -> None:
        refresh_icons(self)
        self.sidebar.refresh()
        self.compress.drop.refresh()
        for sec in self.compress.panel.sections:
            sec.refresh()
        self.watch.refresh()
        self.compress.model._changed_all()
        self.compress.update_summary()
        if self.built("history") is not None:
            self.history.refresh()
        if self.frame is not None:
            self.frame.set_dark(style.tokens().dark)
        self.update()

    # ------------------------------------------------------------------ own title bar (Windows)
    def nativeEvent(self, event_type, message):
        if sys.platform == "win32" and getattr(self, "taskbar", None) is not None:
            from ctypes import wintypes

            if self.taskbar.native_event(wintypes.MSG.from_address(int(message))):
                return True, 0
        frame = getattr(self, "frame", None)
        if frame is not None:
            handled, result = frame.native_event(message)
            if handled:
                return True, result
        return super().nativeEvent(event_type, message)

    def changeEvent(self, e) -> None:
        super().changeEvent(e)
        frame = getattr(self, "frame", None)
        if frame is not None:
            frame.changed(e)
        if e.type() == QEvent.Type.ActivationChange and self.isActiveWindow() and getattr(self, "taskbar", None):
            self.taskbar.clear_error()  # a failed job's red taskbar bar has been seen

    def resizeEvent(self, e) -> None:
        super().resizeEvent(e)
        frame = getattr(self, "frame", None)
        if frame is not None:
            frame.place()
        self.sidebar.set_compact(self.width() < SIDEBAR_COMPACT_BELOW)
        self.compress.adapt_to_width(self.width())

    # ------------------------------------------------------------------ settings
    def load_settings(self) -> Settings:
        raw = stored(self.qsettings, "settings", "")
        try:
            return Settings.from_dict(json.loads(raw) if raw else None)
        except ValueError:
            return Settings()

    def save_settings(self) -> None:
        self.qsettings.setValue("settings", json.dumps(self.compress.panel.settings().to_dict()))

    # ------------------------------------------------------------------ drag & drop / other instances
    def dragEnterEvent(self, e) -> None:
        if e.mimeData().hasUrls():
            e.acceptProposedAction()
            self.compress.drop.set_hover(True)

    def dragLeaveEvent(self, _e) -> None:
        self.compress.drop.set_hover(False)

    def dropEvent(self, e) -> None:
        self.compress.drop.set_hover(False)
        paths = [u.toLocalFile() for u in e.mimeData().urls() if u.isLocalFile()]
        if paths:
            current = self.pages.currentWidget()
            if isinstance(current, TakesFiles) and current is not self.compress:
                current.add_paths(paths)
                return
            self.go_to(self.compress)
            self.compress.add_paths(paths)

    def _presets_changed(self) -> None:
        from . import integration

        integration.refresh_context_menu()
        self.watch.refresh_presets()

    # --open=TARGET → the page's attribute name (see app.open_target).
    OPEN_PAGES: ClassVar[dict[str, str]] = {
        "home": "home",
        "compress": "compress",
        "convert": "converter",
        "metadata": "metadata",
        "cleanup": "cleanup",
        "watch": "watch",
        "history": "history",
        "settings": "app_settings",
    }

    def apply_fix(self, key: str, retry=None, rescan=None) -> None:
        """A failure's fix button (fixes.py) on a job's progress panel."""
        if key in ("in_use", "denied") and retry is not None:
            retry()
        elif key == "changed" and rescan is not None:
            rescan()
        elif key == "space":
            self.go_to(self.cleanup)
        elif key == "protected":
            from .. import cfa

            cfa.open_settings()
        elif key == "tool":
            self.go_to(self.app_settings)

    def quick_done(self) -> None:
        """A compression started from the context menu without the window ended: if nothing else keeps Wick
        open (the window, watched folders, the tray icon), close once the notification has been shown."""
        if self.isVisible() or self.watch.watching or (self.tray is not None and self.tray.isVisible()):
            return
        QTimer.singleShot(10_000, lambda: None if self.isVisible() or self.compress.busy() else self.quit())

    def remember_finished(self, run_id: str | None, outputs) -> None:
        """The last job that can be undone and what it made: a notification's Undo and Show Files act on it."""
        self._last_run = run_id
        self._last_outputs = [Path(p) for p in outputs if p]

    def open_target(self, target: str) -> None:
        """Show a page (jump list, tray), or pick files on one: compress-files, convert-files."""
        self.show_window()
        if target == "undo-last":  # a notification's "Undo" button (asks first)
            run_id = getattr(self, "_last_run", None)
            if run_id:
                self.go_to(self.compress)
                QTimer.singleShot(0, lambda: self.compress._undo_job(run_id))
            return
        if target == "show-files":  # ...and its "Show Files"
            outputs = [p for p in getattr(self, "_last_outputs", []) if p.exists()]
            if outputs:
                from .file_model import open_in_file_manager_many

                open_in_file_manager_many([str(p) for p in outputs])
            return
        if target == "apps":
            page = self.cleanup
            index = next(i for i, tool in enumerate(page._tools) if tool.key == "appcompress")
            self.go_to(page)
            page.tabs.setCurrentIndex(index)
            return
        if target == "update":  # a notification's "Details" button
            self._show_update()
            return
        page_name, _, action = target.partition("-")
        attr = self.OPEN_PAGES.get(page_name)
        if attr is None:
            return
        page = getattr(self, attr)
        self.go_to(page)
        if action == "files" and hasattr(page, "browse_files"):
            QTimer.singleShot(0, page.browse_files)  # once the window is in front

    def receive_paths(
        self, paths: list[str], show: bool = True, preset: str = "", convert: str = "", open_target: str = ""
    ) -> None:
        if open_target:
            self.open_target(open_target)
        if show:
            self.show_window()
        if open_target == "apps":
            self._queue_app_folders(paths)
            return
        if convert:  # Explorer's "Convert with Wick"
            self.go_to(self.converter)
            self.converter.quick_convert(paths, convert)
            return
        if preset and not self.compress.panel.apply_preset(preset):
            self.tray_message(f"There's no preset called “{preset}”; using the current options.")
        if paths:
            self.go_to(self.compress)
            if not show and not open_target and not self.isVisible():
                # Settings › "Compress right away": scan, compress with the current options, say when it's done.
                self.compress.quick = True
            # Explorer starts one process per selected file: collect them briefly before scanning.
            self.compress.add_paths(paths, scan=False)
            if not hasattr(self, "_scan_debounce"):
                self._scan_debounce = QTimer(self, singleShot=True, interval=600)
                self._scan_debounce.timeout.connect(self.compress.start_scan)
            self._scan_debounce.start()

    def notify_outputs(self, paths) -> None:
        self.watch.ignore(paths)

    def _queue_app_folders(self, paths) -> None:
        pending = getattr(self, "_app_folder_queue", [])
        pending += [Path(p) for p in paths if Path(p).is_dir() and Path(p) not in pending]
        self._app_folder_queue = pending
        if not pending:
            return
        page = self.cleanup
        index = next(i for i, tool in enumerate(page._tools) if tool.key == "appcompress")
        sec = page.section(index)
        if sec.busy():
            if not getattr(self, "_app_folder_retry", False):
                self._app_folder_retry = True

                def retry():
                    self._app_folder_retry = False
                    self._queue_app_folders([])

                QTimer.singleShot(500, retry)
            return
        sec.folders += [p for p in pending if p not in sec.folders]
        self._app_folder_queue = []
        sec.save_folders()
        sec._show_folders()
        sec.summary.setText("Folders added from Explorer. Choose an algorithm, then Scan to review before compressing.")

    def showEvent(self, e) -> None:
        super().showEvent(e)
        from .. import power

        power.set_efficiency_mode(False)  # on screen: full speed
        if getattr(self, "_welcome_pending", False):
            self._welcome_pending = False
            QTimer.singleShot(300, self._welcome)  # once the window is on screen
        elif not getattr(self, "_tradeoff_checked", False) and stored(self.qsettings, "welcome_done", False):
            self._tradeoff_checked = True  # (people who used Wick before the question existed)
            QTimer.singleShot(1500, self.ask_tradeoff)

    def _welcome(self) -> None:
        from .welcome import WelcomeDialog

        dlg = WelcomeDialog(self)
        self._welcome_dialog = dlg

        def closed(result: int) -> None:
            self.qsettings.setValue("welcome_done", True)
            if result == WelcomeDialog.DialogCode.Accepted:
                self.go_to(self.home)
                self.home.analyze()
            QTimer.singleShot(400, self.ask_tradeoff)

        dlg.finished.connect(closed)
        dlg.open()  # (window-modal, doesn't block the event loop)

    TRADEOFF_ASKED = "tradeoff/asked"

    def ask_tradeoff(self) -> None:
        """Once: smaller files, or faster? The answer sets JPEG XL effort and the processor speed for videos
        (both still in the compression options)."""
        if stored(self.qsettings, self.TRADEOFF_ASKED, False):
            return
        from .tradeoff_dialog import TradeoffDialog

        dlg = TradeoffDialog(self)
        self._tradeoff_dialog = dlg

        def closed(_result: int) -> None:
            self.qsettings.setValue(self.TRADEOFF_ASKED, True)
            s = tradeoff.apply(dlg.choice(), self.compress.panel.settings())
            self.compress.panel.load(s)
            self.save_settings()

        dlg.finished.connect(closed)
        dlg.open()

    def show_window(self) -> None:
        from .. import power

        power.set_efficiency_mode(False)
        self.showNormal()
        self.raise_()
        self.activateWindow()

    # ------------------------------------------------------------------ Compress for sharing
    def _setup_discord(self) -> None:
        from .clipboard_share import ClipboardShare
        from .hotkey import GlobalHotkey

        self.clipboard_share = ClipboardShare(self)
        self._hotkey = GlobalHotkey(self)
        self._hotkey.pressed.connect(lambda: self.compress_clipboard())
        self._hotkey_on = False
        self.apply_discord_settings()

    def apply_discord_settings(self) -> bool:
        """Register the shortcut chosen in Settings (or none) and use the chosen limit. False if the system
        refused the shortcut (another app has it)."""
        from . import hotkey

        self.clipboard_share.app_key = str(stored(self.qsettings, "discord/limit", "discord"))
        choice = str(stored(self.qsettings, "discord/shortcut", hotkey.DEFAULT))
        self._hotkey.unregister()
        self._hotkey_on = choice in hotkey.CHOICES and self._hotkey.register(choice)
        self.home.set_discord_shortcut(self.discord_shortcut_label(), self.clipboard_share.app().name)
        return self._hotkey_on or choice not in hotkey.CHOICES

    def discord_shortcut_label(self) -> str:
        from . import hotkey

        return hotkey.label(str(stored(self.qsettings, "discord/shortcut", hotkey.DEFAULT))) if self._hotkey_on else ""

    def compress_clipboard(self, app: str = "") -> None:
        """``app``: where it's going (share.APPS); the one chosen in Settings when empty."""
        self.clipboard_share.run(app)

    # ------------------------------------------------------------------ tray
    def _setup_tray(self) -> None:
        from .clipboard_share import app_menu

        self.tray = None
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return
        self.tray = QSystemTrayIcon(tray_icon(), self)
        menu = QMenu()
        open_app = menu.addAction(f"Open {APP_NAME}", self.show_window)
        menu.setDefaultAction(open_app)  # (bold: what clicking the icon does)
        menu.addSeparator()
        # The same shortcuts as the taskbar's jump list (jumplist.TASKS).
        menu.addAction("Compress Files…", lambda: self.open_target("compress-files"))
        menu.addAction("Convert Files…", lambda: self.open_target("convert-files"))
        self._share_menu = app_menu(menu, self.compress_clipboard)
        self._share_menu.setTitle("Compress Clipboard For")
        menu.addMenu(self._share_menu)
        menu.addAction("Clean Up", lambda: self.open_target("cleanup"))
        menu.addAction("History", lambda: self.open_target("history"))
        menu.addSeparator()
        self.tray_watch = QAction("Watch Folders", menu, checkable=True)
        self.tray_watch.setToolTip("Compress new files in your watched folders automatically")
        self.tray_watch.toggled.connect(lambda on: self.watch.switch.setChecked(on))
        menu.addAction(self.tray_watch)
        menu.addAction("Check for Updates", lambda: (self.open_target("settings"), self.check_for_updates(manual=True)))
        menu.addAction(f"About {APP_NAME}", lambda: (self.show_window(), self.show_about()))
        menu.addSeparator()
        menu.addAction("Quit", self.quit)
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(self._tray_clicked)
        # A notification clicked: open where it happened (Compress for a finished job, and so on).
        self.tray.messageClicked.connect(lambda: self.open_target(getattr(self, "_last_launch", "") or "home"))
        self._tray_menu = menu

    def _tray_clicked(self, reason) -> None:
        """A click on the icon: on a Mac the menu bar panel drops down (what's running, suggestions, quick
        actions), as menu bar icons do; elsewhere the window opens."""
        if reason != QSystemTrayIcon.ActivationReason.Trigger or self.tray is None:
            return
        if sys.platform != "darwin":
            self.show_window()
            return
        from PySide6.QtCore import QPoint
        from PySide6.QtGui import QCursor

        from .tray_panel import TrayPanel

        panel = self.__dict__.get("tray_panel")
        if panel is None:
            panel = self.tray_panel = TrayPanel(self)
        if panel.isVisible():
            panel.hide()
            return
        geo = self.tray.geometry()
        anchor = QPoint(geo.center().x(), geo.bottom()) if geo.isValid() and not geo.isEmpty() else QCursor.pos()
        panel.show_below(anchor)

    def _update_tray(self, watching: bool) -> None:
        if self.tray is None:
            return
        self.tray_watch.blockSignals(True)
        self.tray_watch.setChecked(watching)
        self.tray_watch.blockSignals(False)
        self.tray.setToolTip(f"{APP_NAME}: {'watching folders' if watching else 'idle'}")
        # On a Mac the menu bar icon stays (its panel is the quick way in); elsewhere it shows while there's
        # something going on in the background.
        self.tray.setVisible(sys.platform == "darwin" or watching or not self.isVisible())

    def tray_message(self, message: str, force: bool = False, actions=(), launch: str = "", pictures=()) -> None:
        """A notification: a Windows notification when that's on (Settings › Integration; ``actions``:
        (label, open target) buttons, ``launch``: where clicking it goes), else a tray balloon. ``force``: show
        the tray icon for the balloon if it's hidden (the window is open). ``pictures``: files to show on it."""
        if sys.platform == "win32" and stored(self.qsettings, "notifications/native", True):
            from . import toastpicture

            files = toastpicture.shown(pictures) if stored(self.qsettings, "notifications/pictures", True) else []
            if files:
                toastpicture.then(self, files, lambda made: self._notify(message, force, actions, launch, made))
                return
        self._notify(message, force, actions, launch)

    def _notify(self, message: str, force: bool, actions, launch: str, picture: str = "") -> None:
        if stored(self.qsettings, "notifications/native", True):
            from . import toasts

            if toasts.show(APP_NAME, message, actions, launch, picture):
                return
        if self.tray is None:
            return
        self._last_launch = launch or (actions[0][1] if actions else "")
        if sys.platform == "darwin":
            # Notification Center: shown whether or not the menu bar icon is (it appears for the moment it takes).
            # Clicking opens Wick where it happened; Undo and Show Files are on its result there.
            force = True
        if not self.tray.isVisible() and force:
            self.tray.setVisible(True)
            QTimer.singleShot(15_000, lambda: self._update_tray(self.watch.watching))
        if self.tray.isVisible():
            self.tray.showMessage(APP_NAME, message, app_icon(), 8000 if force else 4000)

    def quit(self) -> None:
        self._quitting = True
        self.close()

    def closeEvent(self, event) -> None:
        watcher = getattr(self, "_game_watcher", None)
        game_watch = (
            watcher is not None
            and bool(watcher.folders)
            and stored(self.qsettings, "appcompress/recompress", True)
            and stored(self.qsettings, "appcompress/tray", False)
        )
        keep_running = (
            not self._quitting
            and self.tray is not None
            and (((self.watch.watching or self._hotkey_on) and stored(self.qsettings, "close_to_tray", True))
                 or game_watch)
        )
        if keep_running:
            self.save_settings()
            self.qsettings.setValue("geometry", self.saveGeometry())
            event.ignore()
            self.hide()
            if self.tray is not None:
                self.tray.setVisible(True)
            from .. import power

            power.set_efficiency_mode(True)  # hidden, only watching: Windows' efficiency mode
            if not self._tray_hint_shown:
                place = "menu bar" if sys.platform == "darwin" else "tray"
                doing = ("watching folders" if self.watch.watching else
                         f"ready for {self.discord_shortcut_label()} (Compress for Sharing)")
                self.tray_message(f"Still {doing} in the background. Quit from the {place} icon.")
                self._tray_hint_shown = True
            return
        lazy = [p for p in (self.built("cleanup"), self.built("converter"), self.built("metadata")) if p is not None]
        if self.compress.busy() or any(p.busy() for p in lazy):
            if not ask(
                self,
                "Stop the running job and quit?",
                "The file being processed keeps its original.",
                "Quit",
                destructive=True,
            ):
                event.ignore()
                self._quitting = False
                return
            self.compress.cancel()
            if self.built("cleanup") is not None:
                self.cleanup.stop_all()
            for page in [p for p in (self.built("converter"), self.built("metadata")) if p is not None]:
                page.stop()
        self.watch.shutdown()
        watcher = getattr(self, "_game_watcher", None)
        if watcher is not None:
            watcher.stop()
        self.home.stop()
        from . import resilience

        self.setEnabled(False)  # (nothing new starts while the rest stops)
        resilience.stop_all(self)  # every task at once, one short deadline (never a frozen window)
        self.save_settings()
        self.qsettings.setValue("geometry", self.saveGeometry())
        if self.tray is not None:
            self.tray.hide()
        ready = getattr(self, "_update_ready", None)
        if ready is not None:               # (Install and Restart: installed once this process has ended)
            try:
                ready.launch()
            except OSError:
                from ..log import log

                log.exception("Couldn't start installing the update")
        super().closeEvent(event)
        from PySide6.QtWidgets import QApplication

        from .preview import quit_after_previews

        quit_after_previews(QApplication.instance())


__all__ = ["MainWindow", "app_icon", "__version__"]
