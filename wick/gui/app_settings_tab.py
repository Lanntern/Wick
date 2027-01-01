"""Settings page: appearance, integration, data and privacy, encoders, diagnostics, about."""

from __future__ import annotations

import sys
import threading
import time

from PySide6.QtCore import QSettings, Qt, Signal
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QComboBox, QFrame, QHBoxLayout, QLabel, QVBoxLayout, QWidget

from .. import APP_NAME, __version__, index, scanner, tools, when
from .. import log as applog
from ..fileops import BIN_NAME
from ..formats import human
from ..log import diagnostics
from . import devmode, integration, jumplist
from . import style as _style
from .controls import ToggleSwitch
from .dialogs import ask, inform
from .jobstatus import chosen_when, when_choices
from .main_window import MainWindow
from .prefs import stored
from .scroll_effects import EdgeScrollArea
from .style import Space, Type
from .theme import THEMES
from .widgets import Card, Page, button, text

CONTENT_MAX_WIDTH = 760
HISTORY_CHOICES = [("Forever", 0), ("1 year", 365), ("6 months", 182), ("3 months", 91), ("1 month", 30),
                   ("1 week", 7)]


class SettingRow(QWidget):
    """A row made by setting_row; its description can be changed later."""

    description: QLabel
    text_column: QVBoxLayout        # the title and description (more can go under them)


def setting_row(title: str, description: str, control: QWidget, help_text: str = "") -> SettingRow:
    """Apple-style row: title and description on the left, the control on the right. ``help_text``: a
    "?" next to the title explains why the setting exists."""
    row = SettingRow()
    h = QHBoxLayout(row)
    h.setContentsMargins(0, Space.XS, 0, Space.XS)
    h.setSpacing(Space.L)
    left = row.text_column = QVBoxLayout()
    left.setSpacing(Space.XXS)
    if help_text:
        from .controls import HelpTip

        head = QHBoxLayout()
        head.setSpacing(Space.S)
        head.addWidget(text(title, Type.BODY, bold=True))
        head.addWidget(HelpTip(help_text, title))
        head.addStretch(1)
        left.addLayout(head)
    else:
        left.addWidget(text(title, Type.BODY, bold=True))
    row.description = text(description, Type.FOOTNOTE, secondary=True, wrap=True)   # updatable later
    left.addWidget(row.description)
    if not description:
        # (only hide: showing a widget that has no parent yet opens it as a window of its own, briefly)
        row.description.hide()
    h.addLayout(left, 1)
    h.addWidget(control, 0, Qt.AlignmentFlag.AlignVCenter)
    control.setAccessibleName(title)
    if description:
        control.setAccessibleDescription(description)
    return row


def separator() -> QFrame:
    line = QFrame()
    line.setFrameShape(QFrame.Shape.HLine)
    line.setObjectName("separator")
    line.setFixedHeight(1)
    return line


class AppSettingsTab(Page):
    index_counted = Signal(int, int)      # (files, bytes), from a background thread

    def __init__(self, window):
        super().__init__("Settings", scrolls=True, edge_to_edge=True)
        self.win = window
        self.qs: QSettings = window.qsettings

        content = QWidget()
        col = QVBoxLayout(content)
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(Space.L)
        content.setMaximumWidth(CONTENT_MAX_WIDTH)

        # appearance
        col.addWidget(text("Appearance", Type.HEADLINE, bold=True, name="sectionTitle"))
        card = Card()
        self.theme = QComboBox()
        for label, value in THEMES:
            self.theme.addItem(label, value)
        self.theme.setCurrentIndex(max(0, self.theme.findData(stored(self.qs, "theme", "system"))))
        self.theme.currentIndexChanged.connect(self._theme_changed)
        card.lay.addWidget(setting_row("Theme", "", self.theme))

        if _style.windows_accent() is not None:
            card.lay.addWidget(separator())
            self.system_accent = ToggleSwitch("Use the Windows accent color")
            self.system_accent.setChecked(stored(self.qs, "accent/system", False))
            self.system_accent.toggled.connect(self._accent_toggled)
            card.lay.addWidget(setting_row("Use the Windows accent color", "", self.system_accent))
        card.lay.addWidget(separator())
        self.hover = ToggleSwitch("Preview on hover")
        self.hover.setChecked(stored(self.qs, "hover_preview", True))
        self.hover.toggled.connect(self._hover_toggled)
        card.lay.addWidget(setting_row("Preview on hover", "Rest the pointer on a file to see it. Space previews "
                                                           "the selected file either way.",
                                       self.hover))
        card.lay.addWidget(separator())
        self.auto = ToggleSwitch("Scan when Wick starts")
        self.auto.setChecked(stored(self.qs, "home/auto_analyze", True))
        self.auto.toggled.connect(lambda on: self.qs.setValue("home/auto_analyze", on))
        card.lay.addWidget(setting_row("Scan when Wick starts", "Home checks your folders for savings in the "
                                                                "background.",
                                       self.auto))
        card.lay.addWidget(separator())
        self.monthly = ToggleSwitch("Check for savings once a month")
        self.monthly.setChecked(stored(self.qs, "monthly_check", False))
        self.monthly.toggled.connect(lambda on: self.qs.setValue("monthly_check", on))
        card.lay.addWidget(setting_row("Check for savings once a month",
                                       "Lets you know when 1 GB or more could be freed.", self.monthly))
        card.lay.addWidget(separator())

        self.low_space = QComboBox()
        self.low_space.setAccessibleName("When a drive is almost full")
        for value, label in MainWindow.LOW_SPACE_CHOICES.items():
            self.low_space.addItem(label, value)
        self.low_space.setCurrentIndex(max(0, self.low_space.findData(stored(self.qs, "low_space", "notify"))))
        self.low_space.activated.connect(lambda _i: self.qs.setValue("low_space", self.low_space.currentData()))
        card.lay.addWidget(setting_row(
            "When a drive is almost full",
            "Almost full means under 10% free, or under 20 GB on large drives. Cleared app caches are deleted for "
            f"good, since the {BIN_NAME} is on the same drive. Apps rebuild them as needed.", self.low_space))
        col.addWidget(card)

        # integration
        col.addWidget(text("Integration", Type.HEADLINE, bold=True, name="sectionTitle"))
        card = Card()
        self.menu = ToggleSwitch("Context menu")
        self.menu.setChecked(integration.context_menu_installed())
        self.menu.toggled.connect(self._menu_toggled)
        menu_desc = ("Adds Compress with Wick and Convert with Wick when you right-click files and folders."
                     if integration.IS_WINDOWS else
                     "Adds Compress with Wick and Convert with Wick to Finder's right-click menu (Quick Actions)."
                     if integration.IS_MAC else "Adds Wick to your file manager's Open With menu.")
        menu_row = setting_row("Context menu", menu_desc, self.menu)
        card.lay.addWidget(menu_row)
        sep = separator()
        card.lay.addWidget(sep)
        if not integration.HAS_MENU:
            menu_row.hide()
            sep.hide()
        self.quick = ToggleSwitch("Compress right away from the context menu")
        self.quick.setChecked(stored(self.qs, "explorer/quick", False))
        self.quick.toggled.connect(lambda on: self.qs.setValue("explorer/quick", on))
        card.lay.addWidget(setting_row("Compress right away from the context menu",
                                       "Files sent to Wick are compressed with your current options without opening "
                                       "the window; a notification says when it's done and can undo it.", self.quick))
        card.lay.addWidget(separator())
        self.autostart = ToggleSwitch("Start at sign-in")
        self.autostart.setChecked(integration.autostart_enabled())
        self.autostart.toggled.connect(self._autostart_toggled)
        card.lay.addWidget(setting_row("Start at sign-in", f"Wick opens in the {integration.TRAY}, so watched folders "
                                                           "keep working.",
                                       self.autostart))
        card.lay.addWidget(separator())
        self.close_to_tray = ToggleSwitch(f"Keep running in the {integration.TRAY}")
        self.close_to_tray.setChecked(stored(self.qs, "close_to_tray", True))
        self.close_to_tray.toggled.connect(lambda on: self.qs.setValue("close_to_tray", on))
        card.lay.addWidget(setting_row(f"Keep running in the {integration.TRAY}",
                                       "Closing the window doesn't stop watched folders or the Compress for Sharing "
                                       "shortcut.", self.close_to_tray))
        self._discord_rows(card)
        if integration.IS_MAC:
            card.lay.addWidget(separator())
            self.taskbar_progress = ToggleSwitch("Progress on the Dock icon")
            self.taskbar_progress.setChecked(stored(self.qs, "taskbar/progress", True))
            self.taskbar_progress.toggled.connect(lambda on: self._taskbar_setting("taskbar/progress", on))
            card.lay.addWidget(setting_row("Progress on the Dock icon", "How far a job is, ‖ when paused and ! if "
                                                                        "something failed. Pause and Stop are in the "
                                                                        "icon's menu.", self.taskbar_progress))
        if integration.IS_WINDOWS:
            card.lay.addWidget(separator())
            self.taskbar_progress = ToggleSwitch("Progress on the taskbar")
            self.taskbar_progress.setChecked(stored(self.qs, "taskbar/progress", True))
            self.taskbar_progress.toggled.connect(lambda on: self._taskbar_setting("taskbar/progress", on))
            card.lay.addWidget(setting_row("Progress on the taskbar", "Turns yellow when paused and red if "
                                                                      "something failed.", self.taskbar_progress))
            card.lay.addWidget(separator())
            self.taskbar_buttons = ToggleSwitch("Pause and Stop in the taskbar preview")
            self.taskbar_buttons.setChecked(stored(self.qs, "taskbar/buttons", True))
            self.taskbar_buttons.toggled.connect(lambda on: self._taskbar_setting("taskbar/buttons", on))
            card.lay.addWidget(setting_row("Pause and Stop in the taskbar preview",
                                           "", self.taskbar_buttons))
            card.lay.addWidget(separator())
            self.native_notes = ToggleSwitch("Windows notifications")
            self.native_notes.setChecked(stored(self.qs, "notifications/native", True))
            self.native_notes.toggled.connect(lambda on: self.qs.setValue("notifications/native", on))
            card.lay.addWidget(setting_row("Windows notifications",
                                           "When it's off, the tray icon shows a short message instead.", self.native_notes))
            card.lay.addWidget(separator())
            self.note_pictures = ToggleSwitch("Pictures in notifications")
            self.note_pictures.setChecked(stored(self.qs, "notifications/pictures", True))
            self.note_pictures.toggled.connect(lambda on: self.qs.setValue("notifications/pictures", on))
            card.lay.addWidget(setting_row("Pictures in notifications",
                                           "Shows the finished photos and videos on the notification.", self.note_pictures))
            card.lay.addWidget(separator())
            self.recent_folders = ToggleSwitch("Recent folders in the taskbar menu")
            self.recent_folders.setChecked(stored(self.qs, jumplist.SHOW, True))
            self.recent_folders.toggled.connect(self._recent_folders_toggled)
            card.lay.addWidget(setting_row("Recent folders in the taskbar menu",
                                           "Right-click Wick on the taskbar to compress one again.", self.recent_folders))
        col.addWidget(card)

        # power
        col.addWidget(text("Power", Type.HEADLINE, bold=True, name="sectionTitle"))
        card = Card()
        self.keep_awake = ToggleSwitch("Keep the computer awake while working")
        self.keep_awake.setChecked(stored(self.qs, "keep_awake", True))
        self.keep_awake.toggled.connect(self._keep_awake_toggled)
        card.lay.addWidget(setting_row("Keep the computer awake while working",
                                       "Sleep won't interrupt long jobs. The screen can still turn off.", self.keep_awake))
        card.lay.addWidget(separator())
        self.battery_pause = ToggleSwitch("Pause on battery power")
        self.battery_pause.setChecked(stored(self.qs, "pause_on_battery", False))
        self.battery_pause.toggled.connect(self._battery_toggled)
        card.lay.addWidget(setting_row("Pause on battery power",
                                       "Jobs pause when you unplug and carry on when you plug back in.", self.battery_pause))
        card.lay.addWidget(separator())
        self._when_rows(card)
        col.addWidget(card)

        # data
        col.addWidget(text("Data", Type.HEADLINE, bold=True, name="sectionTitle"))
        card = Card()
        self.index_on = ToggleSwitch("Remember file details")
        self.index_on.setChecked(stored(self.qs, "index_enabled", True))
        self.index_on.toggled.connect(self._index_toggled)
        card.lay.addWidget(setting_row("Remember file details", "Later scans skip files that haven't changed.",
                                       self.index_on))
        if sys.platform == "win32":
            card.lay.addWidget(separator())
            self.fast_drives = ToggleSwitch("Fast whole-drive scanning")
            self.fast_drives.setChecked(stored(self.qs, "fast_drive_scan", True))
            self.fast_drives.toggled.connect(self._fast_drives_toggled)
            card.lay.addWidget(setting_row(
                "Fast whole-drive scanning", "Reads a drive's file table directly, which takes seconds instead of "
                                             "minutes. Windows asks for permission each time.", self.fast_drives))
            card.lay.addWidget(separator())
            self.use_everything = ToggleSwitch("Use Everything when it's running")
            self.use_everything.setChecked(stored(self.qs, "use_everything", True))
            self.use_everything.toggled.connect(self._everything_toggled)
            card.lay.addWidget(setting_row(
                "Use Everything when it's running", "When the Everything search app is open, scans get the file "
                                                    "list from it instantly.", self.use_everything))
        card.lay.addWidget(separator())
        self.index_clear = button("Clear", "", None, "Forget all remembered file details")
        self.index_clear.clicked.connect(self._index_clear)
        self.index_row = setting_row("Remembered files", "", self.index_clear)
        self.index_desc = text("", Type.FOOTNOTE, secondary=True, wrap=True)
        self.index_row.text_column.addWidget(self.index_desc)
        card.lay.addWidget(self.index_row)
        card.lay.addWidget(separator())
        self.history_on = ToggleSwitch("Keep a history and log")
        self.history_on.setChecked(stored(self.qs, "history_enabled", True))
        self.history_on.toggled.connect(self._history_toggled)
        card.lay.addWidget(setting_row(
            "Keep a history and log",
            "Needed to undo changes and to resume interrupted jobs. When it's off, Wick doesn't record anything "
            "about your files.",
            self.history_on))
        card.lay.addWidget(separator())
        self.history_keep = QComboBox()
        for label, days in HISTORY_CHOICES:
            self.history_keep.addItem(label, days)
        self.history_keep.setCurrentIndex(max(0, self.history_keep.findData(stored(self.qs, "history_days", 0))))
        self.history_keep.activated.connect(self._history_days_chosen)
        self.history_keep.setAccessibleName("Delete history older than")
        self.history_keep_row = setting_row(
            "Delete older history", "Older runs can't be undone from History. Their originals stay in the "
                                    f"{BIN_NAME} until you empty it.",
            self.history_keep)
        self.history_keep_row.setEnabled(self.history_on.isChecked())
        card.lay.addWidget(self.history_keep_row)
        col.addWidget(card)

        # encoders
        col.addWidget(text("Encoders", Type.HEADLINE, bold=True, name="sectionTitle"))
        card = Card()
        status = tools.tool_status()
        for i, (name, path) in enumerate(status.items()):
            if path:
                state = text("Installed", Type.FOOTNOTE, secondary=True)
                state.setToolTip(path)
            else:
                state = text("Optional, not installed" if name in tools.OPTIONAL_TOOLS else "Missing",
                             Type.FOOTNOTE, secondary=True)
            desc = {"ffmpeg": "Video encoding (AV1, HEVC)", "ffprobe": "Reads video details",
                    "cjxl": "JPEG XL encoder", "djxl": "JPEG XL decoder, for checking results and undo",
                    "cjpegli": "Best-in-class lossy JPEG encoder", "gifsicle": "GIF optimizer",
                    "ssimulacra2": "Fast image quality measure for Smart quality. A built-in one is used without it.",
                    "butteraugli_main": "Butteraugli, an optional quality measure for videos"}.get(name, "")
            card.lay.addWidget(setting_row(name, desc, state))
            if i < len(status) - 1:
                card.lay.addWidget(separator())
        self._add_mac_install(card)
        col.addWidget(card)

        # diagnostics
        col.addWidget(text("Diagnostics", Type.HEADLINE, bold=True, name="sectionTitle"))
        card = Card()
        open_logs = button("Open Folder", "", "folder", "Show the log files")
        open_logs.clicked.connect(self._open_logs)
        card.lay.addWidget(setting_row("Log", "Runs, failures and crashes, kept on this computer.", open_logs))
        card.lay.addWidget(separator())
        copy = button("Copy", "", None, "Copy diagnostics to the clipboard")
        copy.clicked.connect(self._copy_diagnostics)
        card.lay.addWidget(setting_row("Copy diagnostics", "For bug reports. Check it before sharing, as it can "
                                                           "include file names.", copy))
        card.lay.addWidget(separator())
        report = button("Report a Problem…", "", None, "Copy the diagnostics, then open the bug report form on GitHub")
        report.clicked.connect(self._report_problem)
        card.lay.addWidget(setting_row("Report a problem", "Opens the bug report form on GitHub and copies the "
                                                           "diagnostics for it.", report))
        col.addWidget(card)

        # about
        col.addWidget(text("About", Type.HEADLINE, bold=True, name="sectionTitle"))
        card = Card()
        about = button("About Wick", "", None, "Version, privacy, credits and licenses")
        about.clicked.connect(self.win.show_about)
        card.lay.addWidget(setting_row(f"{APP_NAME} {__version__}", "Wick has no accounts or tracking, and your "
                                                                    "files never leave your computer.", about))
        card.lay.addWidget(separator())
        from .. import updates

        self.update_frequency = QComboBox()
        for key, (label, _days) in updates.FREQUENCIES.items():
            self.update_frequency.addItem(label, key)
        self.update_frequency.setCurrentIndex(self.update_frequency.findData(updates.frequency(self.qs)))
        self.update_frequency.activated.connect(
            lambda _i: self.qs.setValue("updates/frequency", self.update_frequency.currentData()))
        self.update_frequency.setAccessibleName("Check for updates")
        card.lay.addWidget(setting_row("Check for updates",
                                       "Wick checks GitHub for a newer version but never downloads or installs one "
                                       "by itself.", self.update_frequency, updates.HELP))
        card.lay.addWidget(separator())
        self.check_btn = button("Check Now", "", "refresh", "Ask GitHub whether a newer version exists")
        self.check_btn.clicked.connect(lambda: self.win.check_for_updates(manual=True))
        updates_row = setting_row("Updates", "", self.check_btn)
        self.update_status = updates_row.description
        card.lay.addWidget(updates_row)
        self.show_update_status()
        card.lay.addWidget(separator())
        keys = button("Keyboard Shortcuts", "", "keyboard", "Every shortcut in one place", "F1")
        keys.clicked.connect(self.win.show_shortcuts)
        card.lay.addWidget(setting_row("Keyboard shortcuts", "", keys))
        col.addWidget(card)

        # developer (hidden unless switched on: see devmode)
        self.dev_section = QWidget()
        dl = QVBoxLayout(self.dev_section)
        dl.setContentsMargins(0, 0, 0, 0)
        dl.setSpacing(col.spacing())
        dl.addWidget(text("Developer", Type.HEADLINE, bold=True, name="sectionTitle"))
        card = Card()
        self.fluent_icons = ToggleSwitch("Use Windows' icons")
        self.fluent_icons.setChecked(stored(self.qs, "dev/fluent_icons", devmode.fluent_default()))
        self.fluent_icons.toggled.connect(self._fluent_toggled)
        card.lay.addWidget(setting_row("Use Windows' icons", "Uses the icon fonts built into Windows where they "
                                                             "have a matching icon.", self.fluent_icons))
        dl.addWidget(card)
        col.addWidget(self.dev_section)
        self.update_dev_section()
        col.addSpacing(Space.XL)   # the page's bottom margin, inside the scroll area
        col.addStretch(1)

        holder = QWidget()
        hl = QHBoxLayout(holder)
        hl.setContentsMargins(Space.XXL, 0, Space.XXL, 0)
        hl.addWidget(content, 1)
        hl.addStretch(0)

        holder.setObjectName("inspectorBody")
        self.settings_scroll = EdgeScrollArea(holder)
        self.body.addWidget(self.settings_scroll, 1)

    def _everything_toggled(self, on: bool) -> None:
        from .. import everything

        self.qs.setValue("use_everything", on)
        everything.ENABLED = on

    def _fast_drives_toggled(self, on: bool) -> None:
        self.qs.setValue("fast_drive_scan", on)
        scanner.FAST_DRIVES = on

    def _keep_awake_toggled(self, on: bool) -> None:
        from .. import power

        self.qs.setValue("keep_awake", on)
        power.ENABLED = on

    def _when_rows(self, card: Card) -> None:
        """When new jobs work, and which hours are the night."""
        self.work_when = QComboBox()
        for key, label in when_choices():
            self.work_when.addItem(label, key)
        self.work_when.setCurrentIndex(self.work_when.findData(chosen_when(self.qs)))
        self.work_when.currentIndexChanged.connect(self._when_changed)
        card.lay.addWidget(setting_row("When jobs run", "Jobs you start wait until then, with the computer kept awake. "
                                       "You can change it for one job while it runs.", self.work_when))
        hours = QWidget()
        row = QHBoxLayout(hours)
        row.setContentsMargins(0, 0, 0, 0)
        self.night: list[QComboBox] = []
        for name, key, default in (("Night starts", "work/night_start", when.NIGHT_START),
                                   ("Night ends", "work/night_end", when.NIGHT_END)):
            box = QComboBox()
            box.setAccessibleName(name)
            for hour in range(24):
                box.addItem(when.clock(hour), hour)
            box.setCurrentIndex(stored(self.qs, key, default) % 24)
            box.currentIndexChanged.connect(lambda hour, key=key: self.qs.setValue(key, hour))
            row.addWidget(box)
            self.night.append(box)
        self.night_row = setting_row("Night hours", "A file being worked on when the night ends is finished first.", hours)
        card.lay.addWidget(self.night_row)
        self._when_changed()

    def _when_changed(self, _index: int = 0) -> None:
        self.qs.setValue("work/when", self.work_when.currentData())
        self.night_row.setVisible(self.work_when.currentData() == when.NIGHT)

    def _battery_toggled(self, on: bool) -> None:
        self.qs.setValue("pause_on_battery", on)
        self.win.power_changed.emit(bool(self.win.on_battery))     # apply to a running job now

    def showEvent(self, e) -> None:
        super().showEvent(e)
        self._update_index_stats()
        self.update_dev_section()

    def _update_index_stats(self) -> None:
        """Count what the file index holds, off the window's thread: the count waits for the index's lock, which
        a scan in the background (Home's analysis) can hold for a while, and the page mustn't freeze meanwhile."""
        if getattr(self, "_counting", False):
            return
        self._counting = True
        if not hasattr(self, "_counted_connected"):
            self.index_counted.connect(self._show_index_stats)
            self._counted_connected = True

        def count() -> None:
            n, size = index.stats()          # (0, 0 when the index can't be read)
            self.index_counted.emit(n, size)


        threading.Thread(target=count, daemon=True, name="index-stats").start()

    def _show_index_stats(self, n: int, size: int) -> None:
        self._counting = False
        self.index_desc.setText(f"{n:,} files · {human(size)}" if n else "Nothing remembered yet.")
        self.index_clear.setEnabled(n > 0)

    def _history_days_chosen(self, _i: int = 0) -> None:
        from .. import journal

        days = self.history_keep.currentData()
        self.qs.setValue("history_days", days)
        journal.prune(days)                   # now, not only at the next start
        self.win.history.refresh()

    def _history_toggled(self, on: bool) -> None:
        from .. import journal, pending

        self.qs.setValue("history_enabled", on)
        journal.ENABLED = on
        applog.set_enabled(on)
        self.history_keep_row.setEnabled(on)
        if not on:
            for tool in ("compress", "convert", "metadata"):
                pending.finish(tool)           # (the resume lists name files too)
            if journal.list_runs() or applog.log_file().exists():
                if ask(self, "Delete the existing history and log too?",
                       "Nothing new will be recorded. You can also delete what's already there, but those changes "
                       "then can't be undone.", "Delete", destructive=True):
                    journal.clear()
                    applog.delete_logs()
        self.win.history.refresh()

    def _index_toggled(self, on: bool) -> None:
        self.qs.setValue("index_enabled", on)
        index.set_enabled(on)
        if not on:
            index.clear()
        self._update_index_stats()

    def _index_clear(self) -> None:
        if ask(self, "Forget remembered file details?", "The next scan reads every file again.", "Forget Details"):
            index.clear()
            self._update_index_stats()

    def show_update_status(self, message: str = "") -> None:
        self.update_status.setVisible(True)
        if message:
            self.update_status.setText(message)
            return
        last = stored(self.qs, "updates/last_check", 0.0)
        latest = stored(self.qs, "updates/available", "")
        when = time.strftime("%d %b %Y, %H:%M", time.localtime(last)) if last else "never"
        from .. import updates

        state = (f"Version {latest} is available." if latest and updates.newer(latest) else
                 "You have the newest version." if last else "")
        source = updates.install_source()
        if latest and updates.newer(latest) and source in updates.PACKAGE_MANAGERS:
            state += f" Update with: {updates.PACKAGE_MANAGERS[source][1]}"
        self.update_status.setText(f"Last checked: {when}. {state}".strip())

    def _add_mac_install(self, card) -> None:
        """macOS without the encoders (Wick run from its source): install them with Homebrew, after asking."""
        from .. import macsetup

        if not macsetup.applies():
            return
        missing = macsetup.missing_formulae()
        if not missing:
            return
        card.lay.addWidget(separator())
        if macsetup.brew() is None:
            note = text(macsetup.homebrew_hint(), Type.FOOTNOTE, wrap=True)
            card.lay.addWidget(note)
            return
        self.brew_btn = button("Install Encoders", "primary", None,
                               "Runs Homebrew: brew install " + " ".join(missing))
        self.brew_btn.clicked.connect(lambda: self._install_with_brew(missing))
        self.brew_state = text("", Type.FOOTNOTE, secondary=True, wrap=True)
        self.brew_state.setTextFormat(Qt.TextFormat.PlainText)
        card.lay.addWidget(setting_row("Install the missing encoders",
                                       "With Homebrew (" + ", ".join(missing) + "). Takes a few minutes.",
                                       self.brew_btn))
        card.lay.addWidget(self.brew_state)

    def _install_with_brew(self, formulae: list[str]) -> None:
        from PySide6.QtCore import QThread, Signal

        from .. import macsetup

        class Install(QThread):
            line = Signal(str)
            done = Signal(str)            # "" when it worked, else why not

            def run(self) -> None:
                try:
                    macsetup.install(formulae, self.line.emit)
                    self.done.emit("")
                except Exception as e:  # noqa: BLE001 - a worker thread hands every error to its page instead of dying silently
                    self.done.emit(str(e) or type(e).__name__)

        self.brew_btn.setEnabled(False)
        self.brew_state.setText("Installing with Homebrew…")
        self._brew = Install(self)
        self._brew.line.connect(lambda line: self.brew_state.setText(line[-160:]))

        def finished(error: str) -> None:
            if error:
                self.brew_state.setText("Homebrew couldn't install them:\n" + error)
                self.brew_btn.setEnabled(True)
                return
            self.brew_state.setText("Installed. Wick uses them from now on.")
            self.brew_btn.hide()
            self.win.probe.start() if not self.win.probe.isRunning() else None   # (graphics encoders, again)

        self._brew.done.connect(finished)
        self._brew.start()

    def _open_logs(self) -> None:
        from ..log import log_dir, log_file
        from .file_model import open_in_file_manager

        open_in_file_manager(str(log_file() if log_file().exists() else log_dir()))

    def _report_problem(self) -> None:
        from .dialogs import report_problem

        report_problem(self)

    def _copy_diagnostics(self) -> None:
        QGuiApplication.clipboard().setText(diagnostics())
        inform(self, "Diagnostics copied", "Paste them into an email or bug report.")

    def _taskbar_setting(self, key: str, on: bool) -> None:
        self.qs.setValue(key, on)
        self.win.taskbar._apply()             # show or hide it at once (during a job)

    def _recent_folders_toggled(self, on: bool) -> None:
        self.qs.setValue(jumplist.SHOW, on)
        jumplist.refresh(self.qs)

    def update_dev_section(self) -> None:
        self.dev_section.setVisible(devmode.enabled(self.qs))

    def _fluent_toggled(self, on: bool) -> None:
        self.qs.setValue("dev/fluent_icons", on)
        devmode.apply(self.qs)
        self.win.refresh_colors()

    def _accent_toggled(self, on: bool) -> None:
        self.qs.setValue("accent/system", on)
        _style.set_system_accent(on)
        self.win.apply_theme(stored(self.qs, "theme", "system"))

    def _theme_changed(self) -> None:
        mode = self.theme.currentData()
        self.qs.setValue("theme", mode)
        self.win.apply_theme(mode)

    def _hover_toggled(self, on: bool) -> None:
        self.qs.setValue("hover_preview", on)
        self.win.compress.hover.enabled = on
        if self.win.built("cleanup") is not None:
            self.win.cleanup.set_hover(on)
        for page in (self.win.home, self.win.built("converter"), self.win.built("metadata")):
            if page is not None:
                page.hover.enabled = on
        if not on:
            self.win.compress.hover.hide()

    def _menu_toggled(self, on: bool) -> None:
        try:
            integration.install_context_menu() if on else integration.uninstall_context_menu()
        except OSError as e:
            inform(self, "Couldn't change the context menu", str(e))

    def _discord_rows(self, card: Card) -> None:
        """Compress for sharing: the system-wide shortcut (where there can be one) and the app it's for."""
        from .. import share
        from . import hotkey

        if hotkey.available():
            card.lay.addWidget(separator())
            self.discord_key = QComboBox()
            for key, (label, _mod, _k) in hotkey.CHOICES.items():
                self.discord_key.addItem(label, key)
            self.discord_key.addItem("Off", "off")
            chosen = str(stored(self.qs, "discord/shortcut", hotkey.DEFAULT))
            self.discord_key.setCurrentIndex(max(0, self.discord_key.findData(chosen)))
            self.discord_key.currentIndexChanged.connect(self._discord_key_changed)
            card.lay.addWidget(setting_row(
                "Compress for Sharing shortcut",
                "Copy a picture or video, press this anywhere, then paste: it fits the app's size limit in a "
                "format it shows. Not plain " + ("⌘B" if integration.IS_MAC else "Ctrl+B") + ": that's Bold "
                "in Discord.", self.discord_key))
        card.lay.addWidget(separator())
        self.discord_limit = QComboBox()
        for key, app in share.APPS.items():
            self.discord_limit.addItem(app.label, key)
        self.discord_limit.setCurrentIndex(max(0, self.discord_limit.findData(
            str(stored(self.qs, "discord/limit", "discord")))))
        self.discord_limit.currentIndexChanged.connect(
            lambda _i: (self.qs.setValue("discord/limit", self.discord_limit.currentData()),
                        self.win.apply_discord_settings()))
        card.lay.addWidget(setting_row("Share to", "The app the shortcut is for, and its size limit. Home and the tray menu list "
                                       "them all.",
                                       self.discord_limit))

    def _discord_key_changed(self, _index: int) -> None:
        self.qs.setValue("discord/shortcut", self.discord_key.currentData())
        if not self.win.apply_discord_settings():
            inform(self, "That shortcut is taken",
                   "Another app already uses it. Choose another one.")

    def _autostart_toggled(self, on: bool) -> None:
        try:
            integration.set_autostart(on)
        except OSError as e:
            inform(self, "Couldn't change the start-up setting", str(e))

