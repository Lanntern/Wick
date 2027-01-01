"""One Clean Up tool on screen: its options, a scan, the results list and its actions (and the workers that
run them in the background). The tools themselves are defined in cleanup_tools.py."""

from __future__ import annotations

import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import QSettings, Qt, QThread, Signal
from PySide6.QtGui import QColor, QFont
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QHBoxLayout,
    QPushButton,
    QSpinBox,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .. import APP_NAME, cfa
from ..cleanup import actions, appcompress, duplicates
from ..cleanup.common import Candidate, ScanResult, known_folder
from ..formats import classify, human, plural
from ..log import log, log_file
from .controls import ProgressBar
from .dialogs import ask, choose, dialog_buttons, dialog_layout, inform
from .filelist import (
    ListPlaceholder,
    SortItem,
    add_header_checkbox,
    child_items,
    click_to_check,
    file_menu,
    file_tree,
    filling,
    keyboard_list,
    make_sortable,
    selected_or_clicked,
    set_sort_keys,
    top_items,
)
from .prefs import stored
from .settings_panel import BIN_NAME
from .style import Space, Type, tokens, ui_font
from .thumbs import HoverPreviewer
from .widgets import Card, ElidedLabel, FlowLayout, available_width, button, hbox, text

if TYPE_CHECKING:
    from .app_controls import FileTypePicker
    from .cleanup_tab import CleanupTab
    from .controls import SizeInput
    from .game_results import GameResultsDialog

C_NAME, C_WHERE, C_SIZE, C_DETAIL = range(4)
OPEN_ROWS = 30_000     # groups open by themselves up to this many rows (opening 1,000 groups takes ~0.3 s)
ROLE_ITEM = Qt.ItemDataRole.UserRole + 20


def _uninstall_question(items: list[Candidate]) -> tuple[str, str, str]:
    n = len(items)
    names = ", ".join(c.title for c in items[:3]) + (f" and {n - 3} more" if n > 3 else "")
    if sys.platform == "darwin":
        return (f"Uninstall {names}?",
                "Each app goes to the Trash with the files it keeps in your Library (settings, caches, its "
                "container). You can put them back from History. Quit the apps first: running ones are skipped.",
                "Uninstall")
    return (f"Uninstall {names}?",
            f"Each app's own uninstaller opens, one at a time, and Windows may ask for permission. Once an app is "
            f"gone, the folders it left behind go to the {BIN_NAME}, so you can restore them. The app itself can "
            "only be installed again from its download.", "Uninstall")


@dataclass
class Tool:
    key: str
    tab: str
    description: str
    default_folders: Callable[[], list[Path]] | None      # None: this tool doesn't take folders
    scan: Callable[[ToolSection, Callable[..., Any], threading.Event], ScanResult]
    actions: list[tuple[str, str, str]]                    # (action id, button label, kind)
    folder_label: str = "Look in"
    report: bool = False         # only says what it found: nothing to select or do, and its notes are the summary
    options: Callable[[ToolSection], list[tuple[str, QWidget]]] = lambda _s: []
    note: str = ""
    available: Callable[[], str] = lambda: ""              # returns a reason when unavailable
    group_title: Callable[[str, list[Candidate]], str] = lambda g, _items: g
    menu: Callable[[ToolSection, list[Candidate]], list[Any]] = lambda _s, _items: []   # extra right-click entries
    extra: dict[str, Any] = field(default_factory=dict)


def existing_folders(*names: str) -> list[Path]:
    return [p for p in (known_folder(n) for n in names) if p is not None]


# ---------------------------------------------------------------- workers

class SectionWorker(QThread):
    """A tool's background work (scanning, removing, emptying): stopped by setting ``cancel``."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.cancel = threading.Event()
        self.active_key = ""        # (a scan of several tools: the one running now)
        self.combined = False       # one scan for several tools (Scan Several Tools…)


class ScanWorker(SectionWorker):
    progress = Signal(str, int, int)
    partial = Signal(str, object)
    done = Signal(object)
    failed = Signal(str)

    def __init__(self, fn, parent=None):
        super().__init__(parent)
        self.fn = fn
        self._pending: dict[str, list[Any]] = {}
        self._seen: set[tuple[Any, ...]] = set()
        self._sent = 0.0
        self._lock = threading.RLock()

    def collect(self, key, items) -> None:
        with self._lock:
            for item in items:
                identity = (key, str(item.path), item.group, item.title)
                if identity not in self._seen:
                    self._seen.add(identity)
                    self._pending.setdefault(key, []).append(item)
            if time.monotonic() - self._sent >= 0.2 or sum(map(len, self._pending.values())) >= 200:
                self.flush()

    def flush(self) -> None:
        with self._lock:
            for key, items in self._pending.items():
                if items:
                    self.partial.emit(key, list(items))
            self._pending.clear()
            self._sent = time.monotonic()

    def run(self) -> None:
        from .. import power
        from ..cleanup.common import stream_results

        try:
            with power.awake(), stream_results(self.collect):
                result = self.fn(self.progress.emit, self.cancel)
                self.flush()
                self.done.emit(result)
        except Exception as e:  # noqa: BLE001 - a worker thread hands every error to its page instead of dying silently
            self.flush()
            log.exception("Cleanup scan failed")
            self.failed.emit(str(e))


class _Apply(SectionWorker):
    step = Signal(object, int, int)
    line = Signal(str)
    done = Signal(object, object)
    failed = Signal(str)

    def __init__(self, items, action, tool, root, parent=None):
        super().__init__(parent)
        self.items, self.action, self.tool, self.root = items, action, tool, root

    def run(self) -> None:
        from .. import power

        try:
            with power.awake():
                outcomes, run_id = actions.apply(self.items, self.action, self.tool, self.root, progress=self.step.emit,
                                                 cancel=self.cancel, on_line=self.line.emit)
        except Exception as e:  # noqa: BLE001 - a worker thread hands every error to its page instead of dying silently
            log.exception("Clean-up stopped")
            self.failed.emit(str(e))
            return
        self.done.emit(outcomes, run_id)


class _Purge(SectionWorker):
    step = Signal(str, int, int)
    done = Signal(int, int, object)
    failed = Signal(str)

    def __init__(self, outcomes, parent=None):
        super().__init__(parent)
        self.outcomes = outcomes

    def run(self) -> None:
        try:
            result = actions.empty_from_trash(self.outcomes, self.step.emit, self.cancel)
        except Exception as e:  # noqa: BLE001 - a worker thread hands every error to its page instead of dying silently
            log.exception("Removing from the Trash stopped")
            self.failed.emit(str(e))
            return
        self.done.emit(*result)


# ---------------------------------------------------------------- one tool



class ToolSection(QWidget):
    # Each tool's own options, attached by the function that builds them (cleanup_tools.py); only the tool
    # that built one reads it.
    extra_keep: QComboBox
    extra_min: SizeInput
    extra_how: QComboBox
    extra_thorough: QCheckBox
    extra_days: QSpinBox
    app_algorithm: QComboBox
    app_skip: FileTypePicker
    app_old: QCheckBox
    app_options: Callable[[Path], dict[str, Any]]
    app_snapshot: Callable[..., dict[str, Any]]
    app_scan_options: dict[str, Any]
    takeout_albums: QComboBox
    takeout_edited: QComboBox
    kinds_btn: QPushButton
    protected_btn: QPushButton
    game_results: GameResultsDialog | None = None

    def __init__(self, tool: Tool, page: CleanupTab):
        super().__init__()
        self.tool, self.page = tool, page
        self.qs: QSettings = page.win.qsettings
        self.worker: SectionWorker | None = None
        self.result: ScanResult | None = None
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(Space.L)

        # ------------------------------------------------ setup card
        setup = Card()
        self.setup = setup
        setup.lay.addWidget(text(tool.description, Type.BODY, wrap=True))
        reason = tool.available()
        if tool.default_folders is not None:
            self.folder_key = f"cleanup/{tool.key}/{'sources' if tool.key == 'appcompress' else 'folders'}"
            saved = self.qs.value(self.folder_key, None)
            if saved is None and tool.key == "appcompress":
                legacy = self.qs.value("cleanup/appcompress/folders", None)
                if legacy:
                    saved = [str(p) for p in appcompress.migrate_sources([Path(p) for p in legacy])]
            self.folders = [Path(p) for p in saved] if saved is not None else tool.default_folders()
            self.folder_label = ElidedLabel("", Type.FOOTNOTE, secondary=True, mode=Qt.TextElideMode.ElideRight)   # one line
            add = button("Manage Folders…", "", "folder", "View, add or remove scan sources")
            add.clicked.connect(self._manage_folders)
            reset = button("Reset", "", None, "Go back to the suggested folders")
            reset.clicked.connect(self._reset_folders)
            drives = button("Add Drives…", "", None, "Choose multiple connected drives to scan")
            drives.clicked.connect(self._add_drives)
            if sys.platform != "win32" or tool.key == "appcompress":
                drives.hide()
            folder_row = hbox(text(tool.folder_label, Type.BODY, bold=True), self.folder_label, add, drives, reset,
                                     spacing=Space.M)
            folder_row.setStretchFactor(self.folder_label, 1)   # the list takes the room
            setup.lay.addLayout(folder_row)
            self.folder_label.setSizePolicy(self.folder_label.sizePolicy().horizontalPolicy(),
                                            self.folder_label.sizePolicy().verticalPolicy())
            self._show_folders()
        else:
            self.folders = []
        opts = tool.options(self)
        self.scan_btn = button("Scan", "primary", "refresh", "")
        self.scan_btn.clicked.connect(self.scan)
        options = FlowLayout()        # wraps instead of squeezing (large text, narrow windows)
        for label, w in opts:
            if label:
                lab = text(label, Type.BODY)
                lab.setBuddy(w)
                options.add_group(lab, w)
                w.setAccessibleName(label)
            else:
                options.add_group(w)
        row = QHBoxLayout()
        row.setSpacing(Space.L)
        row.addLayout(options, 1)
        row.addWidget(self.scan_btn, 0, Qt.AlignmentFlag.AlignBottom)
        setup.lay.addLayout(row)
        if tool.note:
            setup.lay.addWidget(text(tool.note, Type.FOOTNOTE, secondary=True, wrap=True))
        if reason:
            setup.lay.addWidget(text(reason, Type.BODY, bold=True, wrap=True))
            self.scan_btn.setEnabled(False)
        lay.addWidget(setup)

        # ------------------------------------------------ progress
        self.progress_card = Card(padding=Space.M, spacing=Space.S)
        self.status = text("", Type.BODY)
        self.stop_btn = button("Stop", "", "stop", "", "Esc")
        self.stop_btn.clicked.connect(self.stop)
        self.bar = ProgressBar()
        self.bar.setTextVisible(False)
        self.progress_card.lay.addLayout(hbox(self.status, None, self.stop_btn))
        self.progress_card.lay.addWidget(self.bar)
        self.progress_card.setVisible(False)
        lay.addWidget(self.progress_card)

        # ------------------------------------------------ results
        results = Card(padding=0, spacing=0, inset=True)
        self.summary = text("", Type.BODY, secondary=True, wrap=True)
        self.summary.setContentsMargins(Space.L, Space.M, Space.L, Space.S)
        self.summary.hide()              # (until there are results: the empty list says what to do)
        self.hide_unsuggested = QCheckBox("Hide not suggested")
        self.hide_unsuggested.setToolTip("Hide items that aren't suggested. Each item shows why it isn't.")
        self.hide_unsuggested.setChecked(stored(self.qs, "cleanup/hide_not_suggested", True))
        self.hide_unsuggested.toggled.connect(self._hide_toggled)
        self.hide_unsuggested.hide()                   # (only when something isn't suggested)
        summary_row = QHBoxLayout()
        summary_row.setContentsMargins(0, 0, Space.L, 0)
        summary_row.addWidget(self.summary, 1)
        summary_row.addWidget(self.hide_unsuggested, 0, Qt.AlignmentFlag.AlignVCenter)
        results.lay.addLayout(summary_row)
        self.tree = file_tree(f"{tool.tab} results",
                              ["Name", "Location", "Current size", "Before compression", "Est. saving", "Estimate",
                               "Algorithm", "Status", "Notes"] if tool.key == "appcompress" else
                              ["Name", "Location", "Size", "Details"], flat=False)
        self.tree.setColumnWidth(C_NAME, 280)
        self.tree.setColumnWidth(C_WHERE, 240)
        self.tree.setColumnWidth(C_SIZE, 120 if tool.key == "appcompress" else 96)
        if tool.key == "appcompress":
            for column, width in ((0, 220), (3, 160), (4, 160), (5, 110), (6, 130), (7, 180)):
                self.tree.setColumnWidth(column, width)
            self.tree.setColumnHidden(3, True)
        self.tree.itemChanged.connect(self._item_changed)
        self.tree.itemDoubleClicked.connect(self._open_item)
        self.tree.itemExpanded.connect(self._expand)
        header = make_sortable(self.tree)
        self.tree.sortByColumn(-1, Qt.SortOrder.AscendingOrder)
        header.remember(f"cleanup-{tool.key}")
        if not tool.report:
            add_header_checkbox(self.tree, C_NAME, self._update_summary)
        header.set_expander(C_NAME, self._all_open, lambda: self.open_all(not self._all_open()))
        self.tree.itemExpanded.connect(lambda *_: self.tree.header().viewport().update())
        self.tree.itemCollapsed.connect(lambda *_: self.tree.header().viewport().update())
        self.tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self._menu)
        keyboard_list(self.tree, self._menu)
        click_to_check(self.tree, C_NAME)
        self.placeholder = ListPlaceholder(self.tree)
        self.placeholder.show_message(f"{reason} This tool can't run here." if reason else
                                      "Nothing listed yet. Press Scan to look for things to clean up.")
        results.lay.addWidget(self.tree, 1)
        self.hover = HoverPreviewer(self.tree, self._hover_info, self)
        self.hover.enabled = stored(self.qs, "hover_preview", True)

        bar = QHBoxLayout()
        bar.setContentsMargins(Space.M, Space.S, Space.M, Space.M)
        bar.setSpacing(Space.S)
        self.select_all = button("Select Suggested", "", None, "Select everything that's verified safe")
        self.select_all.clicked.connect(lambda: self.set_all(None))
        self.select_none = button("Select None")
        self.select_none.clicked.connect(lambda: self.set_all(False))
        bar.addWidget(self.select_all)
        bar.addWidget(self.select_none)
        bar.addStretch(1)
        self.action_buttons: dict[str, QPushButton] = {}
        self._actions = QWidget()          # beside the selection buttons, or on a line of their own
        al = self._actions_row = QHBoxLayout(self._actions)
        al.setContentsMargins(0, 0, 0, 0)
        al.setSpacing(Space.S)
        for action_id, label, kind in tool.actions:
            b = button(label, kind)
            b.clicked.connect(lambda _=False, a=action_id: self.run_action(a))
            self.action_buttons[action_id] = b
            al.addWidget(b)
        bar.addWidget(self._actions)
        results.lay.addLayout(bar)
        self._below = hbox(None, margins=(Space.M, 0, Space.M, Space.M))
        results.lay.addLayout(self._below)
        self._bar, self._results = bar, results
        self.select_all.setVisible(not tool.report)
        self.select_none.setVisible(not tool.report)
        lay.addWidget(results, 1)
        self._update_buttons()

    def resizeEvent(self, e) -> None:
        super().resizeEvent(e)
        self._fit_bar()

    def _room(self) -> int:
        """The width the page really has (this section itself is kept as wide as its buttons need)."""
        from PySide6.QtWidgets import QScrollArea

        return available_width(self, QScrollArea)

    def _fit_bar(self) -> None:
        """Never squeeze the buttons: Select None goes first (the list's header checkbox does the same), then
        the actions move to a line of their own."""
        room = self._room()
        if room == getattr(self, "_fitted_room", None) or getattr(self, "_fitting", False):
            return          # (moving the buttons resizes this section: don't chase our own change)
        self._fitted_room, self._fitting = room, True

        def need(beside: bool, none: bool) -> int:
            self.select_none.setVisible(none and not self.tool.report)
            target = self._bar if beside else self._below
            if target.indexOf(self._actions) < 0:
                target.addWidget(self._actions)
            for layout in (self._bar, self._below, self._actions_row, self._results.lay):
                layout.invalidate()          # (each level caches its size: refresh them, inside out)
            return self._results.lay.minimumSize().width()   # the results card, as it would be laid out

        try:
            for beside, none in ((True, True), (True, False), (False, True), (False, False)):
                if need(beside, none) <= room:
                    return
        finally:
            self._results.updateGeometry()   # let the page see the card's new size
            self._fitting = False

    # ---- folders
    def _show_folders(self) -> None:
        from .folders import summary

        label = appcompress.source_label if self.tool.key == "appcompress" else str
        self.folder_label.setText(summary(self.folders, label))
        self.folder_label.setToolTip("\n".join(label(p) for p in self.folders))

    def save_folders(self) -> None:
        self.qs.setValue(self.folder_key, [str(p) for p in self.folders])

    def _manage_folders(self) -> None:
        from PySide6.QtWidgets import QDialog

        from .folders import FolderManager

        is_apps = self.tool.key == "appcompress"
        dialog = FolderManager(self, self.folders, self.tool.default_folders, self.qs,
                               label=appcompress.source_label if is_apps else str,
                               note=("Steam, Epic and GOG library sources expand to individual games during a scan. "
                                     "Other selected folders are treated as individual apps/games." if is_apps else ""))
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.folders = dialog.paths()
            self.save_folders()
            self._show_folders()

    def _reset_folders(self) -> None:
        self.folders = self.tool.default_folders() if self.tool.default_folders else []
        self.qs.remove(self.folder_key)
        if self.tool.key == "appcompress":
            self.qs.remove("cleanup/appcompress/folders")
        self._show_folders()

    def _add_drives(self) -> None:
        from PySide6.QtWidgets import QDialog

        from ..cleanup.common import available_drives

        dialog = QDialog(self)
        layout = dialog_layout(dialog, "Drives to Scan", "Choose the drives to add. System folders, links and "
                                                         "cloud-only files are skipped.")
        choices = []
        for drive in available_drives():
            box = QCheckBox(str(drive))
            layout.addWidget(box)
            choices.append((drive, box))
        layout.addLayout(dialog_buttons(dialog, ("Add Drives", dialog.accept)))
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.folders += [p for p, box in choices if box.isChecked() and p not in self.folders]
            self.save_folders()
            self._show_folders()

    # ---- scanning
    def busy(self) -> bool:
        return self.worker is not None and self.worker.isRunning()

    def scan(self) -> None:
        if self.busy():
            return
        if self.tool.key == "appcompress":
            self.app_scan_options = self.app_snapshot()
        if self.tool.default_folders is not None and not self.folders and self.tool.key != "caches":
            inform(self, "Add a folder to look in first.")
            return
        self.tree.clear()
        self.result = None
        self._scan_complete = False
        self.worker = ScanWorker(lambda progress, cancel: self.tool.scan(self, progress, cancel), self)
        self.worker.progress.connect(self._progress)
        self.worker.partial.connect(self._partial)
        self.worker.done.connect(self._scanned)
        self.worker.failed.connect(lambda m: inform(self, "The scan stopped", m))
        self.worker.finished.connect(self._finished)
        self._set_busy(True, "Scanning…")
        self.placeholder.show_loading("Scanning…")
        self.summary.hide()
        self.worker.start()

    def _progress(self, msg: str, done: int, total: int) -> None:
        self.status.setText(msg if len(msg) < 100 else msg[:97] + "…")
        if self.placeholder.loading:
            self.placeholder.show_loading(msg if len(msg) < 70 else msg[:67] + "…")
        if total:
            self.bar.setRange(0, total)
            self.bar.setValue(done)
        else:
            self.bar.setRange(0, 0)

    def _scanned(self, result: ScanResult) -> None:
        self._scan_complete = True
        self.result = result
        self._fill(result)
        if result.items:
            self.placeholder.clear()
        else:
            self.placeholder.show_message(" ".join(([] if self.tool.report else ["Nothing found."]) + result.notes))

    def _partial(self, key: str, items) -> None:
        if key != self.tool.key or not items or getattr(self, "_scan_complete", False):
            return
        if self.result is None:
            self.result = ScanResult(key)
        self.result.items.extend(items)
        if self.tool.key == "appcompress" and any(c.extra.get("before_first") is not None for c in items):
            self.tree.setColumnHidden(3, False)
        with filling(self.tree):
            for candidate in items:
                row = self._row(candidate)
                row.setFlags(row.flags() & ~Qt.ItemFlag.ItemIsUserCheckable)
                self.tree.addTopLevelItem(row)
            self._apply_hidden()
        self.placeholder.clear()
        self.summary.setText(f"{len(self.result.items):,} results so far · still scanning. You can browse now.")
        self.summary.show()
        self._update_buttons()

    def _hide_toggled(self, on: bool) -> None:
        self.qs.setValue("cleanup/hide_not_suggested", on)
        self._apply_hidden()
        self._update_summary()

    def _apply_hidden(self) -> None:
        """Hide (and untick) what isn't suggested while "Hide not suggested" is on; groups left empty go too."""
        hide = self.hide_unsuggested.isChecked()
        any_warned = False
        self.tree.blockSignals(True)
        for top in top_items(self.tree):
            rows = list(child_items(top)) or [top]
            shown = 0
            for it in rows:
                c = it.data(C_NAME, ROLE_ITEM)
                warned = isinstance(c, Candidate) and bool(c.warning) and c.path != getattr(c, "keeper", None)
                any_warned |= warned
                gone = hide and warned
                it.setHidden(gone)
                if gone and it.flags() & Qt.ItemFlag.ItemIsUserCheckable:
                    it.setCheckState(C_NAME, Qt.CheckState.Unchecked)
                shown += not gone and bool(it.flags() & Qt.ItemFlag.ItemIsUserCheckable)
            if top.childCount():
                top.setHidden(hide and shown == 0)
        self.tree.blockSignals(False)
        self.hide_unsuggested.setVisible(any_warned)

    def _fill(self, result: ScanResult) -> None:
        if self.tool.key == "appcompress":
            self.tree.setColumnHidden(3, not any(c.extra.get("before_first") is not None for c in result.items))
        with filling(self.tree):
            self._fill_items(result)
            self._apply_hidden()
        if result.rebuild is not None and self.tree.topLevelItemCount() <= 3:
            for top in top_items(self.tree):
                top.setExpanded(True)          # (folder sizes: the first level shows)
        self.tree.header().viewport().update()
        self._update_summary()

    def _fill_items(self, result: ScanResult) -> None:
        t = tokens()
        self.tree.clear()
        groups: dict[str, list[Candidate]] = {}
        for c in result.items:
            groups.setdefault(c.group or "", []).append(c)
        bold = ui_font(Type.BODY, QFont.Weight.DemiBold)
        parents: list[QTreeWidgetItem] = []
        for g, items in groups.items():
            parent = self.tree.invisibleRootItem()
            if g:
                if self.tool.key == "appcompress":
                    disk = sum(i.extra.get("disk", 0) for i in items)
                    before = (sum(i.extra["before_first"] for i in items)
                              if all(i.extra.get("before_first") is not None for i in items) else None)
                    saving = sum(i.size for i in items)
                    estimated = human(saving) if not any(i.extra.get("estimate_pending") for i in items) else "–"
                    parent = SortItem([self.tool.group_title(g, items), "", human(disk),
                                       human(before) if before is not None else "–", estimated, "", "", "", ""])
                    set_sort_keys(parent, {2: disk, 3: before or 0, 4: saving})
                else:
                    parent = SortItem([self.tool.group_title(g, items), "", human(sum(i.size for i in items)), ""])
                    set_sort_keys(parent, {C_SIZE: sum(i.size for i in items)})
                parent.setFont(C_NAME, bold)
                # The group's box ticks its removable rows (see _sync_groups). Duplicates: the copy that stays
                # has no box and is never ticked along. (Qt's own tri-state shows no box at all when one row
                # inside has none, so it's kept here.)
                parent.setFlags((parent.flags() | Qt.ItemFlag.ItemIsUserCheckable) & ~Qt.ItemFlag.ItemIsAutoTristate)
                parent.setCheckState(C_NAME, Qt.CheckState.Unchecked)
                if items[0].keeper is not None:   # duplicates: show the copy that stays
                    try:
                        keep_size = items[0].keeper.stat().st_size   # similar photos differ in size
                    except OSError:
                        keep_size = items[0].size
                    keep = SortItem(parent, [f"Keep: {items[0].keeper.name}", self._where(items[0].keeper.parent),
                                             human(keep_size), "This copy stays"])
                    keep.setFlags(Qt.ItemFlag.ItemIsEnabled)
                    keep.setToolTip(C_WHERE, str(items[0].keeper))
                    keep.setForeground(C_DETAIL, QColor(t.success))
                    keep.setData(C_NAME, ROLE_ITEM, Candidate(items[0].keeper, items[0].size, selected=False))
                self.tree.addTopLevelItem(parent)
            for c in items:
                it = self._row(c)
                if parent is self.tree.invisibleRootItem():
                    self.tree.addTopLevelItem(it)
                else:
                    parent.addChild(it)
            if g:
                parents.append(parent)
        # Groups open by themselves, unless there are so many rows that the list would be slow to scroll (then
        # the arrow above the rows opens them all).
        if parents and sum(p.childCount() + 1 for p in parents) <= OPEN_ROWS:
            for parent in parents:
                parent.setExpanded(True)

    def _row(self, c: Candidate) -> QTreeWidgetItem:
        where = ("Docker" if c.extra.get("docker") else
                 self._where(c.path if c.extra.get("location") else c.path.parent))
        detail = c.warning and f"Not suggested: {c.warning}. {c.detail}" or c.detail
        detail_column = C_DETAIL
        if self.tool.key == "appcompress":
            disk, before = c.extra.get("disk", 0), c.extra.get("before_first")
            source = c.extra.get("estimate_source", c.detail)
            estimate = ("Rescan" if c.extra.get("estimate_pending") else
                        "Community" if source.startswith("community") else
                        "Sample" if source.startswith("sample") else "Rough")
            notes = [c.warning] if c.warning else []
            if c.extra.get("admin"):
                notes.append("Needs administrator")
            if c.extra.get("outcome"):
                notes.append(c.extra["outcome"])
            detail = "; ".join(notes)
            saving = "–" if c.extra.get("estimate_pending") else f"{human(c.size)} ({c.size / max(1, disk):.0%})"
            it = SortItem([c.title, str(c.path.parent), human(disk), human(before) if before is not None else "–",
                           saving, estimate, c.extra.get("algorithm", "").upper(), c.extra.get("state", ""), detail])
            set_sort_keys(it, {2: disk, 3: before or 0, 4: c.size})
            it.setToolTip(2, f"Storage allocated on disk. File length: {human(c.extra.get('logical', disk))}. "
                            "These match for many uncompressed files; compressed files can use less disk space.")
            it.setToolTip(3, "Measured before Wick first compressed this folder. Older versions of the game may "
                             "differ.")
            it.setToolTip(5, "Scan again after changing settings" if c.extra.get("estimate_pending") else source)
            last = c.extra.get("last_algorithm", "")
            it.setToolTip(6, "Selected for the next compression" + (f"; last used: {last.upper()}" if last else ""))
            for column in (3, 4):
                it.setTextAlignment(column, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            detail_column = 8
        else:
            it = SortItem([c.title, where, human(c.size) if c.size else "–", detail])
            set_sort_keys(it, {C_SIZE: c.size})
        if c.extra.get("locked"):
            it.setFlags(it.flags() & ~Qt.ItemFlag.ItemIsUserCheckable)
        else:
            it.setFlags(it.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            it.setCheckState(C_NAME, Qt.CheckState.Checked if c.extra.get("checked", c.selected) else Qt.CheckState.Unchecked)
        it.setData(C_NAME, ROLE_ITEM, c)
        it.setToolTip(C_WHERE, str(c.path))
        it.setToolTip(detail_column, detail + (" Right-click to keep this copy instead." if c.keeper else ""))
        it.setTextAlignment(C_SIZE, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        if c.warning:
            it.setForeground(detail_column, QColor(tokens().warning))
        if c.extra.get("children"):
            it.setChildIndicatorPolicy(QTreeWidgetItem.ChildIndicatorPolicy.ShowIndicator)    # (its rows are made when it opens)
        return it

    def _groups(self) -> list[QTreeWidgetItem]:
        """Top-level rows that are groups (duplicates, similar photos...): rows with rows inside."""
        if self.result is None or self.result.rebuild is not None:      # (folder sizes: a tree, not groups)
            return []
        items = (self.tree.topLevelItem(i) for i in range(self.tree.topLevelItemCount()))
        return [it for it in items if it is not None and it.childCount() and not it.isHidden()]

    def _all_open(self) -> bool | None:
        """Whether every group is open (None: no groups, so no open-all arrow)."""
        groups = self._groups()
        return all(g.isExpanded() for g in groups) if groups else None

    def open_all(self, on: bool = True) -> None:
        self.tree.setUpdatesEnabled(False)
        try:
            for g in self._groups():
                g.setExpanded(on)
        finally:
            self.tree.setUpdatesEnabled(True)
        self.tree.header().viewport().update()

    def _expand(self, it: QTreeWidgetItem) -> None:
        """Folder sizes: make a folder's rows the first time it's opened."""
        c = it.data(C_NAME, ROLE_ITEM)
        if not isinstance(c, Candidate) or it.childCount() or not c.extra.get("children"):
            return
        with filling(self.tree):
            for k in c.extra["children"]():
                it.addChild(self._row(k))
        if not it.childCount():
            it.setChildIndicatorPolicy(QTreeWidgetItem.ChildIndicatorPolicy.DontShowIndicator)

    def _menu(self, pos) -> None:
        clicked = selected_or_clicked(self.tree, pos)
        items: list[QTreeWidgetItem] = []
        for it in clicked:            # a group row stands for its removable rows
            kids = [it.child(i) for i in range(it.childCount())]
            rows = [it] if isinstance(it.data(C_NAME, ROLE_ITEM), Candidate) else \
                [k for k in kids if k is not None and k.flags() & Qt.ItemFlag.ItemIsUserCheckable]
            items += [r for r in rows if r not in items and isinstance(r.data(C_NAME, ROLE_ITEM), Candidate)]
        if not items:
            return
        paths = [it.data(C_NAME, ROLE_ITEM).path for it in items if not it.data(C_NAME, ROLE_ITEM).extra.get("docker")]
        checkable = [it for it in items if it.flags() & Qt.ItemFlag.ItemIsUserCheckable]
        extra: list[Any] = []
        if checkable and not self.busy():
            def check(state):
                for it in checkable:
                    it.setCheckState(C_NAME, state)
                self._update_summary()
            n = "" if len(checkable) == 1 else f" {len(checkable)}"
            extra = [(f"Select{n}", lambda: check(Qt.CheckState.Checked)), (f"Deselect{n}", lambda: check(Qt.CheckState.Unchecked))]  # noqa: E501
        tool_entries = self.tool.menu(self, [it.data(C_NAME, ROLE_ITEM) for it in items]) if not self.busy() else []
        if tool_entries:
            extra += [None, *tool_entries]
        # The page's actions for just these rows, whatever is ticked (exceptions while going through a list).
        acting = [it.data(C_NAME, ROLE_ITEM) for it in checkable]
        if acting and not self.busy():
            what = "This File" if len(acting) == 1 else f"These {len(acting)}"
            extra.append(None)
            for action_id, label, _kind in self.tool.actions:
                if action_id != actions.TAKEOUT:
                    extra.append((f"{label}: {what}", lambda a=action_id: self.run_action(a, only=acting)))
        groups = self._groups()
        if groups:
            extra += [None, ("Open All Groups", lambda: self.open_all(True)),
                      ("Close All Groups", lambda: self.open_all(False))]
        first = items[0].data(C_NAME, ROLE_ITEM)
        if len(items) == 1 and first.keeper is not None and first.path != first.keeper and not self.busy():
            extra += [None, ("Keep This Copy Instead", lambda: self.keep_instead(first))]
        file_menu(self, paths, extra).exec(self.tree.viewport().mapToGlobal(pos))

    def keep_instead(self, c: Candidate) -> None:
        """Duplicates: make ``c`` the copy that stays; the previous one joins the removable copies."""
        if self.result is None:
            return
        self._remember_checks()
        group = [x for x in self.result.items if x.group == c.group]
        swapped = iter(duplicates.switch_keeper(group, c.path))
        self.result.items = [next(swapped) if x.group == c.group else x for x in self.result.items]
        self._fill(self.result)

    def _where(self, path: Path) -> str:
        """Location relative to the chosen folder ("Pictures › Phone backup"), or a shortened path."""
        for root in self.folders:
            try:
                rel = path.relative_to(root)
            except ValueError:
                continue
            parts = [root.name or str(root), *rel.parts]
            return " › ".join(parts)
        home = Path.home()
        try:
            return "~ › " + " › ".join(path.relative_to(home).parts)
        except ValueError:
            return str(path)

    # ---- selection
    def _items(self, only_checked: bool = False) -> list[tuple[QTreeWidgetItem, Candidate]]:
        out = []
        stack = list(top_items(self.tree))
        while stack:
            it = stack.pop(0)
            c = it.data(C_NAME, ROLE_ITEM)
            checked = bool(it.flags() & Qt.ItemFlag.ItemIsUserCheckable) and it.checkState(C_NAME) == Qt.CheckState.Checked
            if isinstance(c, Candidate) and it.flags() & Qt.ItemFlag.ItemIsUserCheckable and not it.isHidden():
                if not only_checked or checked:
                    out.append((it, c))
            if checked and isinstance(c, Candidate) and c.is_dir:
                continue                  # (what's inside a chosen folder goes with it: don't count it twice)
            stack.extend(child_items(it))
        return out

    def set_all(self, value: bool | None) -> None:
        self.tree.blockSignals(True)
        for it, c in self._items():
            on = c.selected if value is None else value
            it.setCheckState(C_NAME, Qt.CheckState.Checked if on else Qt.CheckState.Unchecked)
        self.tree.blockSignals(False)
        self._update_summary()

    def _item_changed(self, it: QTreeWidgetItem | None = None, column: int = C_NAME):
        if it is not None and column == C_NAME and it.childCount() and it.flags() & Qt.ItemFlag.ItemIsUserCheckable \
                and not isinstance(it.data(C_NAME, ROLE_ITEM), Candidate):
            state = it.checkState(C_NAME)       # a group's box: its removable rows follow
            if state != Qt.CheckState.PartiallyChecked:
                self.tree.blockSignals(True)
                for child in child_items(it):
                    if child.flags() & Qt.ItemFlag.ItemIsUserCheckable and not child.isHidden():
                        child.setCheckState(C_NAME, state)
                self.tree.blockSignals(False)
        self._update_summary()

    def _sync_groups(self) -> None:
        """Each group's box shows its removable rows: all ticked, some, or none."""
        self.tree.blockSignals(True)
        for g in top_items(self.tree):
            if not g.childCount() or isinstance(g.data(C_NAME, ROLE_ITEM), Candidate) \
                    or not g.flags() & Qt.ItemFlag.ItemIsUserCheckable:
                continue
            states = [k.checkState(C_NAME) for k in child_items(g)
                      if k.flags() & Qt.ItemFlag.ItemIsUserCheckable and not k.isHidden()]
            want = (Qt.CheckState.Unchecked if not states or all(x == Qt.CheckState.Unchecked for x in states) else
                    Qt.CheckState.Checked if all(x == Qt.CheckState.Checked for x in states) else Qt.CheckState.PartiallyChecked)
            if g.checkState(C_NAME) != want:
                g.setCheckState(C_NAME, want)
        self.tree.blockSignals(False)

    def _update_summary(self) -> None:
        if self.result is None:
            return
        self._sync_groups()
        all_items = self._items()
        chosen = [c for _, c in self._items(True)]
        size = sum(c.size for c in chosen)
        total = sum(c.size for _, c in all_items)
        if self.result.rebuild is not None:          # folder sizes: rows inside rows, so no "found" count
            total = sum(c.size for c in self.result.items)
            msg = (f"{human(total)} in {self._names()}. Open a folder to see where its space goes. "
                   f"<b>{len(chosen):,} selected · {human(size)}</b>")
        elif self.tool.key == "appcompress" and self.result.items:
            hidden = sum(c.warning != "" for c in self.result.items) if self.hide_unsuggested.isChecked() else 0
            known_estimates = not any(c.extra.get("estimate_pending") for c in chosen)
            msg = (f"{len(self.result.items):,} folders · <b>{len(chosen):,} selected</b>"
                   + (f" · {hidden:,} not suggested, hidden" if hidden else "")
                   + (f" · Est. saving {human(size)}" if size and known_estimates else ""))
        elif self.tool.report:
            msg = " ".join(self.result.notes)
        elif not all_items:
            msg = "Nothing found. " + " ".join(self.result.notes)
        else:
            hidden = sum(1 for c in self.result.items if c.warning) if self.hide_unsuggested.isChecked() else 0
            msg = (f"Found {plural(len(all_items), 'item')} ({human(total)}). "
                   f"<b>{len(chosen):,} selected · {human(size)}</b>"
                   + (f" · {hidden:,} not suggested, hidden" if hidden else "")
                   + (f" · {' · '.join(self.result.notes)}" if self.result.notes else ""))
        self.summary.setTextFormat(Qt.TextFormat.RichText)
        self.summary.setText(msg)
        self.summary.show()
        self._update_buttons()

    def _names(self) -> str:
        names = [p.name or str(p) for p in self.folders]
        return ", ".join(names[:-1]) + " and " + names[-1] if len(names) > 1 else (names[0] if names else "")

    def _update_buttons(self) -> None:
        chosen = [c for _, c in self._items(True)] if self.result else []
        size = sum(c.size for c in chosen)
        for action_id, label, _kind in self.tool.actions:
            b = self.action_buttons[action_id]
            b.setEnabled(bool(chosen) and not self.busy())
            if action_id == actions.TRASH and any(c.extra.get("docker") or c.extra.get("system") or c.extra.get("vdisk")
                                                  for c in chosen):
                label = "Clean Up"   # Docker's and Windows' own items don't go to the Recycle Bin: don't say so
            estimate = "~" if action_id == actions.COMPACT else ""
            show_size = (chosen and size and action_id != actions.DECOMPACT
                         and not any(c.extra.get("estimate_pending") for c in chosen))
            b.setText(f"{label} ({estimate}{human(size)})" if show_size else label)
        rows = bool(self._items()) if self.result is not None else False    # (nothing found: nothing to select)
        self.select_all.setEnabled(rows and not self.busy())
        sizes = self.result is not None and self.result.rebuild is not None     # (folder sizes: none is suggested)
        self.select_all.setVisible(not self.tool.report and not sizes)
        self.select_none.setEnabled(rows and not self.busy())

    # ---- actions
    def run_primary(self) -> None:
        """The tool's main action (Ctrl+Return)."""
        primary = next((a for a in self.tool.actions if a[2] == "primary"), None)
        if primary is not None:
            self.run_action(primary[0])

    def run_action(self, action_id: str, only: list[Candidate] | None = None) -> None:
        """Run an action on the ticked rows, or on ``only`` (rows chosen from the right-click menu)."""
        items = only if only is not None else [c for _, c in self._items(True)]
        if not items or self.busy():
            return
        size = sum(c.size for c in items)
        n = len(items)
        if action_id == actions.TAKEOUT:
            self._run_takeout(items, action_id)
            return
        if action_id == actions.RENAME:
            q = (f"Rename {plural(n, 'file')} to match what {'they are' if n != 1 else 'it is'}?",
                 "Only the extension changes, for example from photo.jpg to photo.png. You can undo this later.", "Rename")
        elif action_id == actions.HARDLINK:
            other_drive = [c for c in items if not c.extra.get("same_volume", True)]
            if other_drive:
                n_other = len(other_drive)
                inform(self, f"{plural(n_other, 'duplicate')} {'is' if n_other == 1 else 'are'} on a different drive "
                       "than the copy that stays",
                       "Hard links only work within one drive. Those will be skipped.")
            q = (f"Replace {plural(n, 'duplicate')} with hard links?",
                 "Every file stays where it is, but identical contents are only stored once. Editing one linked "
                 "file changes all of them. You can undo this later.", "Replace")
        elif action_id == actions.COMPACT:
            for candidate in items:
                candidate.extra.update(self.app_options(candidate.path))
            admin = any(c.extra.get("admin") for c in items)
            q = (f"Compress {plural(n, 'folder')}?",
                 "Programs and games keep working; Windows decompresses files on the fly. This can take a while "
                 "for large games. " + ("Windows will ask for administrator permission. " if admin else "")
                 + "You can undo this later.", "Compress")
        elif action_id == actions.UNINSTALL:
            q = _uninstall_question(items)
        elif action_id == actions.DECOMPACT:
            q = (f"Decompress {plural(n, 'folder')}?",
                 "Files keep the same contents but may take more disk space. Close running games first. "
                 "To compress again afterward, choose an algorithm in Compress Apps.", "Decompress")
        elif any(c.extra.get("vdisk") for c in items) and not any(c.extra.get("vdisk") in ("wsl", "docker")
                                                                   for c in items):
            q = (f"Compact {plural(n, 'virtual machine disk')}?",
                 "Shut the virtual machines down first: a disk in use can't be compacted. Nothing inside the disks "
                 "changes. VirtualBox and VMware only give back space the machine has zeroed. Hyper-V disks ask for "
                 "administrator permission once, and large disks can take a while.", "Compact")
        elif any(c.extra.get("vdisk") for c in items):
            if not self._confirm_wsl_compact():
                return
            q = None
        elif any(c.extra.get("system") for c in items):
            sysi = [c for c in items if c.extra.get("system")]
            files = n - len(sysi)
            q = (f"Clean up {plural(n, 'item')}?",
                 f"Windows removes {len(sysi)} of them with its own cleanup (Disk Cleanup, DISM). They don't go to "
                 f"the {BIN_NAME} and can't be put back. Windows asks for administrator permission once, and this "
                 "can take several minutes."
                 + (f" {plural(files, 'other item')} go{'es' if files == 1 else ''} to the "
                    f"{BIN_NAME}." if files else ""), "Clean Up")
        elif any(c.extra.get("docker") for c in items):
            dk = [c for c in items if c.extra.get("docker")]
            files = n - len(dk)
            q = (f"Clean up {plural(n, 'item')} ({human(size)})?",
                 (f"{plural(files, 'folder')} go{'es' if files == 1 else ''} to the {BIN_NAME} "
                  "and can be put back. " if files else "")
                 + f"{plural(len(dk), 'Docker item')} "
                 f"({human(sum(c.size for c in dk))}) {'is' if len(dk) == 1 else 'are'} removed by Docker and can't "
                 f"be put back: Docker pulls or builds {'it' if len(dk) == 1 else 'them'} again when a project needs "
                 f"{'it' if len(dk) == 1 else 'them'}.", "Clean Up", )
        else:
            q = (f"Move {plural(n, 'item')} ({human(size)}) to the {BIN_NAME}?",
                 f"Empty the {BIN_NAME} to delete them for good.",
                 "Move to " + BIN_NAME)
        if q is not None and not ask(self, *q):
            return
        self._start_apply(items, action_id, self.folders[0] if self.folders else Path.home(), "Working…", n)

    def _run_takeout(self, items: list[Candidate], action_id: str) -> None:
        """Merge Google Takeout exports into a folder the person picks."""
        from PySide6.QtWidgets import QFileDialog

        start = stored(self.qs, "cleanup/takeout/output", str(Path.home() / "Pictures"))
        out = QFileDialog.getExistingDirectory(self, "Merge the photos into", start)
        if not out:
            return
        self.qs.setValue("cleanup/takeout/output", out)
        photos = sum(c.extra.get("photos", 0) for c in items)
        if not ask(self, f"Merge {photos:,} photos and videos into {Path(out).name}?",
                   f"They're copied into {out}, in Google's folders (\"Photos from 2019\", your albums), with "
                   "the date each was taken. Your Takeout files aren't changed, and running it again picks up "
                   "where it stopped. You can remove the merged copy later.", "Merge"):
            return
        for c in items:
            c.extra.update(takeout_out=out, albums=self.takeout_albums.currentData(),
                           edited=self.takeout_edited.currentData())
        self._start_apply(items, action_id, Path(out), "Merging…", 0)    # (0: no count, a moving bar)

    def _confirm_wsl_compact(self) -> bool:
        """Compacting WSL's disks shuts every distro down: only with Docker Desktop closed, and once confirmed."""
        from ..cleanup import vdisk

        if vdisk.docker_desktop_running():
            inform(self, "Quit Docker Desktop first",
                   "Docker Desktop has to be fully closed first. Right-click its icon by the clock, choose Quit "
                   "Docker Desktop, then try again.")
            return False
        live = vdisk.running()
        stops = (f"Running now: {', '.join(live)}. " if live else "")
        q = ("Shut WSL down and compact its virtual disks?",
             "This shuts down WSL completely, so everything must be fully shut down first. " + stops +
             "Every Linux distro will stop, along with anything running in it, like terminals, servers, Docker "
             "containers and editors connected to WSL. Save your work first, since anything unsaved will be "
             "lost.\n\nNo files inside the disks are deleted. Windows only gets back space Linux has already "
             "freed. You'll be asked for administrator permission once, and large disks can take several "
             "minutes.",
             "Shut Down and Compact")
        return ask(self, *q, destructive=True)

    def _start_apply(self, items, action_id: str, root: Path, busy_text: str, steps: int) -> None:
        self.worker = _Apply(items, action_id, self.tool.key, root, self)
        self.worker.step.connect(self._applied_one)
        self.worker.line.connect(lambda line: self.status.setText(line[-100:]) if line.strip() else None)
        self.worker.done.connect(self._applied)
        self.worker.failed.connect(self._stopped)
        self.worker.finished.connect(self._finished)
        self._set_busy(True, busy_text)
        self.bar.setRange(0, steps)
        self.worker.start()

    def _applied_one(self, outcome, done: int, _total: int) -> None:
        self.bar.setValue(done)
        self.status.setText(f"{outcome.message}: {outcome.item.title}")

    def _remember_checks(self) -> None:
        """Keep the user's ticks when the list is rebuilt (after an action, or a change of kept copy)."""
        for it, c in self._items():
            c.extra["checked"] = it.checkState(C_NAME) == Qt.CheckState.Checked

    def _applied(self, outcomes, _run_id) -> None:
        ok = [o for o in outcomes if o.ok]
        failed = [o for o in outcomes if not o.ok]
        if self.tool.key == "takeout":
            self.page.win.history.refresh()
            self._merged(ok, failed)
            return
        self._remember_checks()
        self._show_outcomes(outcomes, ok)
        self.page.win.history.refresh()
        if self.tool.key == "appcompress":
            self.page.win._refresh_game_watcher()
            inform(self, "App/game compression finished", "\n".join(f"{o.item.title}: {o.message}" for o in outcomes))
            return
        self._tell_what_was_done(ok, failed)

    def _merged(self, ok, failed) -> None:
        """Google Takeout: where the merged photos are."""
        if ok:
            out = Path(ok[0].item.extra.get("takeout_out", ""))
            if choose(self, "Your photos are merged.", ok[0].message + f".\n\nThey're in {out}.", "Done",
                      "Show Folder"):
                from .file_model import open_in_file_manager

                open_in_file_manager(str(out))
        elif failed:
            inform(self, "The photos couldn't be merged.", failed[0].message)

    def _show_outcomes(self, outcomes, ok) -> None:
        """The list after the action: app rows show their new state, folder sizes are counted again, and
        removed items leave the list."""
        if self.result is None:
            return
        if self.tool.key == "appcompress":
            decompacted = getattr(self.worker, "action", "") == actions.DECOMPACT
            for outcome in outcomes:
                item = outcome.item
                if "disk_after" in item.extra:
                    if item.extra.get("before_first") is None:
                        item.extra["before_first"] = item.extra["before_this_run"]
                    item.extra.update(disk=item.extra["disk_after"], checked=False, outcome=outcome.message,
                                      state=("Decompressed" if decompacted else "Compressed") if outcome.ok
                                      else "Check result")
                    item.extra["estimate_pending"] = True
                    item.selected, item.size = False, 0
            self._fill(self.result)
        elif self.result.rebuild is not None:
            for o in ok:
                if o.item.extra.get("forget"):
                    o.item.extra["forget"]()                     # (sizes above it shrink)
            self._refill_tree()
        else:
            done_ids = {id(o.item) for o in ok}
            self.result.items = [c for c in self.result.items if id(c) not in done_ids]
            self._fill(self.result)

    def _tell_what_was_done(self, ok, failed) -> None:
        """What was freed (or moved to the bin, with an offer to free it now), and what was skipped and why."""
        info = []
        blocked = [o for o in failed if o.blocked]
        others = [o for o in failed if not o.blocked]
        if blocked:
            info.append(f"{plural(len(blocked), 'item')} {'are' if len(blocked) != 1 else 'is'} in folders that "
                        "Windows protects. " + cfa.HOW)
        if others:
            info.append(f"{plural(len(others), 'item')} {'was' if len(others) == 1 else 'were'} skipped:\n" + "\n".join(
                f"• {o.item.title}: {o.message}" for o in others[:12]))
        if not ok:                           # nothing at all was done: say so, not "Freed 0 B from 0 items"
            title = (f"Nothing was changed: Windows' Controlled folder access blocked {APP_NAME}"
                     if blocked and not others else "Nothing was changed")
            if not blocked:
                inform(self, title, "\n\n".join(info))
            elif choose(self, title, "\n\n".join(info), "OK", "Open Windows Security"):
                cfa.open_settings()
            return
        trashed = [o for o in ok if o.trashed_at]
        now = [o for o in ok if not o.trashed_at]
        if not trashed:
            freed = sum(o.freed for o in ok)
            # (renamed: nothing freed, nothing in the bin)
            inform(self, f"Done: {plural(len(ok), 'file')} renamed." if not freed else
                   f"Freed {human(freed)} from {plural(len(ok), 'item')}.", "\n\n".join(info))
            return
        if now:
            info.insert(0, f"{human(sum(o.freed for o in now))} was freed right away "
                           f"({plural(len(now), 'Docker item')}).")
        freed = sum(o.freed for o in trashed)
        # Moving to the bin frees nothing yet: say so, and offer to free exactly this space now.
        info.insert(0, f"The space comes back when they leave the {BIN_NAME}. Until then you can put them back "
                       "from the history. Freeing it now deletes only these items; everything else in the "
                       f"{BIN_NAME} stays.")
        if choose(self, f"Moved {human(freed)} ({plural(len(trashed), 'item')}) to the {BIN_NAME}.",
                  "\n\n".join(info), "Done", f"Free {human(freed)} Now…"):
            self._purge(trashed)

    def _refill_tree(self) -> None:
        """Folder sizes after a removal: the rows again with the new sizes, opened where they were."""
        assert self.result is not None and self.result.rebuild is not None
        opened = set()
        stack = list(top_items(self.tree))
        while stack:
            it = stack.pop()
            if it.isExpanded():
                opened.add(str(it.data(C_NAME, ROLE_ITEM).path))
                stack.extend(child_items(it))
        bar = self.tree.verticalScrollBar().value()
        self.result.items = self.result.rebuild()
        self._fill(self.result)
        stack = list(top_items(self.tree))
        while stack:
            it = stack.pop()
            c = it.data(C_NAME, ROLE_ITEM)
            if isinstance(c, Candidate) and c.is_dir and str(c.path) in opened:
                it.setExpanded(True)
                stack.extend(child_items(it))
        self.tree.verticalScrollBar().setValue(bar)

    def _purge(self, outcomes) -> None:
        size = sum(o.freed for o in outcomes)
        if not ask(self, f"Delete these {plural(len(outcomes), 'item')} permanently?",
                   f"This frees {human(size)} now. They can't be put back afterwards; the rest of "
                   f"the {BIN_NAME} is left alone.", "Delete Permanently", destructive=True):
            return
        self.worker = _Purge(outcomes, self)
        self.worker.step.connect(lambda msg, d, t: (self.status.setText(msg[:100]), self.bar.setRange(0, t),
                                                    self.bar.setValue(d)))
        self.worker.done.connect(self._purged)
        self.worker.failed.connect(self._stopped)
        self.worker.finished.connect(self._finished)
        self._set_busy(True, "Freeing space…")
        self.worker.start()

    def _purged(self, count: int, freed: int, problems) -> None:
        self.page.win.history.refresh()
        title = f"Freed {human(freed)}." if count else "Nothing was freed."
        inform(self, title, ("Not freed:\n" + "\n".join(f"• {p}" for p in problems[:12])) if problems else "")

    def stop(self) -> None:
        if self.worker is not None and self.busy():
            self.worker.cancel.set()
            self.status.setText("Stopping…")

    def _stopped(self, message: str) -> None:
        inform(self, "The clean-up stopped", f"{message}\n\nDetails are in the log ({log_file()}).")

    def _finished(self) -> None:
        if self.result is not None and not getattr(self, "_scan_complete", True):
            self._scan_complete = True
            self.result.cancelled = True
            self.result.notes.append("Scan stopped. Showing what was found so far.")
            self._fill(self.result)
        self._set_busy(False)
        if self.placeholder.loading:   # stopped or failed before results
            self.placeholder.show_message("Nothing listed yet. Press Scan to look for things to clean up.")

    def _set_busy(self, busy: bool, msg: str = "") -> None:
        self.setup.setEnabled(not busy)
        self.progress_card.setVisible(busy)
        if busy:
            self.status.setText(msg)
            self.bar.setRange(0, 0)
        self.scan_btn.setEnabled(not busy and not self.tool.available())
        self._update_buttons()

    # ---- hover & open
    def _hover_info(self, index):
        it = self.tree.itemFromIndex(index)
        c = it.data(C_NAME, ROLE_ITEM) if it else None
        if not isinstance(c, Candidate) or c.is_dir or not c.path.is_file():
            return None
        kind = classify(c.path)
        if kind is None:
            return None
        return c.path, kind, c.path.name, f"{human(c.path.stat().st_size)} · {c.path.parent}"

    def _open_item(self, it: QTreeWidgetItem, _col: int) -> None:
        c = it.data(C_NAME, ROLE_ITEM)
        if isinstance(c, Candidate):
            from .file_model import open_in_file_manager

            open_in_file_manager(str(c.path))

