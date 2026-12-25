"""Table model for scanned files."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, cast

from PySide6.QtCore import QAbstractTableModel, QModelIndex, QSortFilterProxyModel, Qt, QTimer

from ..engine import CANCELLED, DONE, FAILED, SKIPPED, FileResult
from ..formats import KIND_LABEL, human
from ..mediainfo import cadence_note, describe
from ..plan import Plan, plan_entry
from ..scanner import FileEntry
from ..settings import Settings
from .controls import PROGRESS_ROLE, STATUS_ROLE
from .filelist import format_date
from .theme import muted_color

COLUMNS = ("", "Name", "Folder", "Type", "Details", "Size", "After", "Created", "Modified", "Status")
_TARGET_NAME = {".jxl": "JPEG XL", ".webp": "WebP", ".avif": "AVIF", ".heic": "HEIC", ".png": "PNG",
                ".gif": "GIF", ".jpg": "JPEG", ".jpeg": "JPEG", ".tif": "TIFF", ".tiff": "TIFF",
                ".mp4": "MP4", ".mkv": "MKV", ".webm": "WebM"}


def _short_folder(e) -> str:
    """Folder relative to what the user added (full path is in the tooltip)."""
    return _folder_text(os.path.dirname(e.path), e.root)


@lru_cache(maxsize=4096)
def _folder_text(folder: str, root: Path | None) -> str:
    parent = Path(folder)
    if root is not None:
        try:
            rel = parent.relative_to(root)
            return str(Path(root.name) / rel) if str(rel) != "." else root.name
        except ValueError:
            pass
    return parent.name or str(parent)


C_CHECK, C_NAME, C_FOLDER, C_TYPE, C_INFO, C_SIZE, C_EST, C_CREATED, C_MODIFIED, C_STATUS = range(10)



@dataclass
class Row:
    entry: FileEntry
    plan: Plan
    checked: bool
    result: FileResult | None = None
    progress: float | None = None
    running: bool = False
    step: str = ""                # what it's doing while running ("Encoding JPEG XL")
    created: float | None = -1.0  # read when first shown (-1: not yet)
    pending: bool = False         # listed, details still being read (shown, not yet planned)
    place: int = 0                # where the scan put it: the order when nothing is sorted

    def created_at(self) -> float | None:
        if self.created == -1.0:
            from .filelist import created_time

            self.created = created_time(self.entry.path)
        return self.created


def _pct(before: int, after: int) -> str:
    """Change in size as a signed percentage: "−34%"."""
    if not before:
        return "–"
    p = round(100 * (after - before) / before)
    return f"−{-p}%" if p < 0 else f"+{p}%"


READING = Plan(False, "Reading file details…")


class FileTableModel(QAbstractTableModel):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.rows: list[Row] = []
        self._index: dict[int, int] = {}
        self.locked = False  # no edits while a job runs
        # Names that more than one listed file has: while the Folder column is hidden (narrow windows) their
        # folder goes after the name, or two "IMG_0001.jpg" rows can't be told apart.
        self.folder_in_name = False
        self._shared_names: set[str] = set()
        self.modelReset.connect(self._find_shared_names)
        self._sorted: tuple[int, bool] = (-1, False)          # (column, descending)
        self._resort_soon = QTimer(self, singleShot=True, interval=200)
        self._resort_soon.timeout.connect(self._sort)

    def _find_shared_names(self) -> None:
        seen: set[str] = set()
        self._shared_names = set()
        for r in self.rows:
            name = r.entry.path.name.lower()
            (self._shared_names if name in seen else seen).add(name)

    def set_folder_in_name(self, on: bool) -> None:
        if on != self.folder_in_name:
            self.folder_in_name = on
            if self.rows:
                self.dataChanged.emit(self.index(0, C_NAME), self.index(len(self.rows) - 1, C_NAME))
                self._values_changed(C_NAME)

    # ---- order
    def sort_by(self, column: int, descending: bool) -> None:
        """Put the rows themselves in order. (Qt's own sorting asks for two values per comparison: over a million
        calls into Python for 50,000 files, many seconds. This works out each row's value once.)"""
        self._sorted = (column, descending)
        self._sort()

    def _in_order(self, rows: list[Row]) -> list[Row]:
        column, descending = self._sorted
        if column < 0:
            return sorted(rows, key=lambda r: r.place)
        return sorted(rows, key=lambda r: self._sort_key(r, column), reverse=descending)     # (equals stay as they were)

    def _sort(self) -> None:
        self._resort_soon.stop()
        start = time.perf_counter()
        rows = self._in_order(self.rows)
        # (a job changes rows all the time: sorting a very long list again takes at most a tenth of it)
        self._resort_soon.setInterval(max(200, int((time.perf_counter() - start) * 10_000)))
        if all(a is b for a, b in zip(rows, self.rows, strict=True)):
            return
        self.layoutAboutToBeChanged.emit()
        before, was = self.persistentIndexList(), self.rows
        self.rows = rows
        self._index = {id(r.entry): i for i, r in enumerate(rows)}
        self.changePersistentIndexList(before, [self.index(self._index[id(was[i.row()].entry)], i.column())
                                                for i in before])
        self.layoutChanged.emit()

    def _set_rows(self, rows: list[Row]) -> None:
        """(between beginResetModel and endResetModel) ``rows`` in the scan's order."""
        for place, r in enumerate(rows):
            r.place = place
        self.rows = self._in_order(rows)
        self._index = {id(r.entry): i for i, r in enumerate(self.rows)}

    # ---- data loading
    def set_entries(self, entries: list[FileEntry], settings: Settings) -> None:
        self.beginResetModel()
        plans = [(e, plan_entry(e, settings)) for e in entries]
        self._set_rows([Row(e, p, p.convert) for e, p in plans])
        self.endResetModel()

    def show_listed(self, entries: list[FileEntry]) -> None:
        """Everything a scan found, straight away: files whose details still have to be read wait as
        "Reading file details…" and are planned as their details arrive (see ``details_read``)."""
        self.beginResetModel()
        self._set_rows([Row(e, READING, False, pending=True) for e in entries])
        self.endResetModel()

    def details_read(self, entries: list[FileEntry], settings: Settings) -> None:
        """Plan the rows whose details have just been read."""
        lo, hi = len(self.rows), -1
        for e in entries:
            i = self._index.get(id(e))
            if i is None or not self.rows[i].pending:
                continue
            r = self.rows[i]
            r.plan = plan_entry(e, settings)
            r.checked, r.pending = r.plan.convert, False
            lo, hi = min(lo, i), max(hi, i)
        if hi >= 0:
            self.dataChanged.emit(self.index(lo, 0), self.index(hi, len(COLUMNS) - 1))
            self._values_changed()

    def finish_listed(self, entries: list[FileEntry], settings: Settings) -> None:
        """The scan ended: keep the rows shown (and any ticks changed meanwhile), drop ones no longer in the
        result, plan what's still waiting, and add anything new, in the result's order."""
        if not self.rows:
            self.set_entries(entries, settings)
            return
        keep = {id(e) for e in entries}
        by_id = {id(r.entry): r for r in self.rows if id(r.entry) in keep}
        self.beginResetModel()
        rows = []
        for e in entries:
            r = by_id.get(id(e))
            if r is None or r.pending:
                p = plan_entry(e, settings)
                r = Row(e, p, p.convert)
            rows.append(r)
        self._set_rows(rows)
        self.endResetModel()

    def pending_count(self) -> int:
        return sum(r.pending for r in self.rows)

    def remove_rows(self, rows: list[Row]) -> None:
        """Take rows off the list; the others keep their ticks and results."""
        gone = {id(r) for r in rows}
        self.beginResetModel()
        self.rows = [r for r in self.rows if id(r) not in gone]
        self._index = {id(r.entry): i for i, r in enumerate(self.rows)}
        self.endResetModel()

    def replan(self, settings: Settings) -> None:
        for r in self.rows:
            if r.result is not None and r.result.status == DONE:
                continue
            was = r.plan.convert
            r.plan = plan_entry(r.entry, settings)
            if r.plan.convert != was:
                r.checked = r.plan.convert
            elif not r.plan.convert:
                r.checked = False
            r.result = None
        self._changed_all()

    def row_of(self, entry: FileEntry) -> int | None:
        return self._index.get(id(entry))

    def selected_items(self) -> list[tuple[FileEntry, Plan]]:
        """What a job works through: in the scan's order, however the list is sorted."""
        return [(r.entry, r.plan) for r in sorted(self.rows, key=lambda r: r.place)
                if r.checked and r.plan.convert and not (r.result and r.result.status == DONE)]

    def failed_count(self) -> int:
        return sum(1 for r in self.rows if r.result and r.result.status in (FAILED, CANCELLED))

    def select_failed_only(self) -> int:
        """Check only failed/cancelled rows (and clear their result) so they can be re-run."""
        n = 0
        for r in self.rows:
            if r.result and r.result.status in (FAILED, CANCELLED):
                r.result, r.checked = None, r.plan.convert
                n += r.checked
            elif not (r.result and r.result.status == DONE):
                r.checked = False
        self._changed_all()
        return n

    def set_all_checked(self, checked: bool) -> None:
        self.set_checked(self._selectable_rows(), checked)

    def set_checked(self, rows: list[Row], checked: bool) -> None:
        """Tick or untick these rows, all at once."""
        if self.locked:
            return
        for r in rows:
            if r.plan.convert:
                r.checked = checked
        self._changed_all()

    def _selectable_rows(self) -> list[Any]:
        """Rows that can be selected: ones that would be compressed and haven't been yet."""
        return [r for r in self.rows if r.plan.convert and not (r.result and r.result.status == DONE)]

    def selectable(self) -> int:
        return len(self._selectable_rows())

    def check_state(self) -> Qt.CheckState:
        """Select-all state over the rows that can be selected."""
        rows = self._selectable_rows()
        n = sum(r.checked for r in rows)
        if not rows or n == 0:
            return Qt.CheckState.Unchecked
        return Qt.CheckState.Checked if n == len(rows) else Qt.CheckState.PartiallyChecked

    def totals(self) -> tuple[int, int, int]:
        """(selected count, selected bytes, estimated bytes after)."""
        sel = [r for r in self.rows if r.checked and r.plan.convert and not (r.result and r.result.status == DONE)]
        return len(sel), sum(r.entry.size for r in sel), sum(r.plan.est_size for r in sel)

    # ---- job updates
    def mark_running(self, entry: FileEntry, running: bool = True) -> None:
        i = self.row_of(entry)
        if i is None:
            return
        self.rows[i].running = running
        self.rows[i].progress = 0.0 if running else None
        self.rows[i].step = ""
        self._changed_row(i)

    def set_step(self, entry: FileEntry, message: str) -> None:
        i = self.row_of(entry)
        if i is not None:
            self.rows[i].step = message
            self._changed_row(i, C_STATUS)

    def set_progress(self, entry: FileEntry, fraction: float) -> None:
        i = self.row_of(entry)
        if i is not None:
            self.rows[i].progress = fraction
            self._changed_row(i, C_STATUS)

    def set_result(self, result: FileResult) -> None:
        i = self.row_of(result.entry)
        if i is None:
            return
        r = self.rows[i]
        r.result, r.running, r.progress = result, False, None
        if result.status in (DONE, SKIPPED):
            r.checked = False
        self._changed_row(i)

    # ---- Qt model API
    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, _parent=QModelIndex()):
        return len(COLUMNS)

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if orientation != Qt.Orientation.Horizontal:
            return None
        if role == Qt.ItemDataRole.DisplayRole:
            return COLUMNS[section]
        if role == Qt.ItemDataRole.TextAlignmentRole:
            right = section in (C_SIZE, C_EST)
            return int(
                (Qt.AlignmentFlag.AlignRight if right else Qt.AlignmentFlag.AlignLeft) | Qt.AlignmentFlag.AlignVCenter
            )
        if role == Qt.ItemDataRole.AccessibleTextRole and section == C_CHECK:
            return "Include"
        return None

    def flags(self, index):
        f = Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable
        r = self.rows[index.row()]
        if (
            index.column() == C_CHECK
            and r.plan.convert
            and not self.locked
            and not (r.result and r.result.status == DONE)
        ):
            f |= Qt.ItemFlag.ItemIsUserCheckable
        return f

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        r = self.rows[index.row()]
        c = index.column()
        if role == Qt.ItemDataRole.DisplayRole:
            return self._display(r, c)
        if c == C_CHECK and role == Qt.ItemDataRole.CheckStateRole:
            if r.result and r.result.status == DONE:
                return None  # done: nothing left to choose (its status says what happened)
            return Qt.CheckState.Checked if r.checked and r.plan.convert else Qt.CheckState.Unchecked
        if c == C_CHECK and role == Qt.ItemDataRole.AccessibleTextRole:
            return "Will be compressed" if r.checked and r.plan.convert else "Not selected"
        if c == C_STATUS and role == STATUS_ROLE:
            return self._status_key(r)
        if c == C_STATUS and role == PROGRESS_ROLE:
            return r.progress if r.running else None
        if role == Qt.ItemDataRole.ToolTipRole:
            return self._tooltip(r, c)
        if role == Qt.ItemDataRole.ForegroundRole and c != C_STATUS:
            return muted_color() if not r.plan.convert and not r.result else None
        if role == Qt.ItemDataRole.TextAlignmentRole and c in (C_SIZE, C_EST):
            return int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        return None

    def _display(self, r, c: int):
        e = r.entry
        if c == C_NAME:
            if self.folder_in_name and e.path.name.lower() in self._shared_names:
                return f"{e.path.name}  ·  {_short_folder(e)}"
            return e.path.name
        if c == C_FOLDER:
            return _short_folder(e)
        if c == C_TYPE:
            label = KIND_LABEL.get(e.kind, e.kind)
            return label + " (animated)" if e.image is not None and e.image.animated else label
        if c == C_INFO:
            return describe(e)
        if c == C_SIZE:
            return human(e.size)
        if c == C_EST:  # the size after compression (estimated until done), with the change in percent
            if r.result and r.result.status == DONE:
                return f"{human(r.result.new_size)} ({_pct(e.size, r.result.new_size)})"
            return f"~{human(r.plan.est_size)} ({_pct(e.size, r.plan.est_size)})" if r.plan.convert else "–"
        if c == C_CREATED:
            return format_date(r.created_at())
        if c == C_MODIFIED:
            return format_date(e.mtime)
        if c == C_STATUS:
            return self._status_text(r)
        return None

    def _sort_key(self, r, c: int):
        if c == C_CREATED:
            return r.created_at() or 0.0
        if c == C_MODIFIED:
            return r.entry.mtime
        if c == C_SIZE:
            return r.entry.size
        if c == C_EST:
            return r.result.new_size if r.result and r.result.status == DONE else r.plan.est_size
        if c == C_CHECK:
            return int(r.checked)
        return self._display(r, c) or ""

    @staticmethod
    def _status_key(r) -> str:
        """The status column's state, for its icon and color."""
        if r.running:
            return "running"
        if r.result:
            return {DONE: "done", FAILED: "failed"}.get(r.result.status, "skipped")
        if not r.plan.convert:
            return "excluded"
        return "ready" if r.checked else "skipped"

    def _tooltip(self, r, c: int):
        e = r.entry
        if c in (C_NAME, C_FOLDER):
            return str(e.path)
        if c == C_STATUS:
            return self._status_text(r)
        if c == C_INFO:
            note = cadence_note(e.video) if e.video is not None else ""
            return describe(e) + (f"\n{note}" if note else "")
        return None

    def setData(self, index, value, role=Qt.ItemDataRole.EditRole):
        if role == Qt.ItemDataRole.CheckStateRole and index.column() == C_CHECK and not self.locked:
            r = self.rows[index.row()]
            if not r.plan.convert:
                return False
            r.checked = Qt.CheckState(value) == Qt.CheckState.Checked
            self._changed_row(index.row())
            return True
        return False

    @staticmethod
    def _status_text(r: Row) -> str:
        # Plain text: the delegate adds the symbol; screen readers read this as-is.
        if r.running:
            what = r.step or "Compressing"
            return f"{what}… {r.progress * 100:.0f}%" if r.progress else f"{what}…"
        if r.result:
            if r.result.status == FAILED and r.result.step:
                return f"{r.result.message} (while {r.result.step[0].lower() + r.result.step[1:]})"
            return r.result.message
        if r.plan.convert:
            target = _TARGET_NAME.get(r.plan.target_ext, r.plan.target_ext.lstrip(".").upper())
            return f"{target} · {r.plan.reason}" if r.checked else f"Not selected · {target}"
        return r.plan.reason

    def _changed_row(self, i: int, col: int | None = None) -> None:
        a = self.index(i, col if col is not None else 0)
        b = self.index(i, col if col is not None else len(COLUMNS) - 1)
        self.dataChanged.emit(a, b)
        self._values_changed(col)

    def _values_changed(self, col: int | None = None) -> None:
        """Rows move to their new place in a moment, together (a job reports many changes a second)."""
        if self._sorted[0] >= 0 and col in (None, self._sorted[0]) and not self._resort_soon.isActive():
            self._resort_soon.start()

    def _changed_all(self) -> None:
        if self.rows:
            self._values_changed()
            self.dataChanged.emit(self.index(0, 0), self.index(len(self.rows) - 1, len(COLUMNS) - 1))


class FileFilterProxy(QSortFilterProxyModel):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.show_skipped = False

    def sort(self, column: int, order: Qt.SortOrder = Qt.SortOrder.AscendingOrder) -> None:
        cast(FileTableModel, self.sourceModel()).sort_by(column, order == Qt.SortOrder.DescendingOrder)

    def _refilter(self, change) -> None:
        # Qt 6.10+: beginFilterChange/endFilterChange (invalidateFilter is deprecated there); older: invalidateFilter.
        if hasattr(self, "beginFilterChange"):
            self.beginFilterChange()
            change()
            self.endFilterChange()
        else:
            change()
            self.invalidateFilter()

    def set_show_skipped(self, show: bool) -> None:
        self._refilter(lambda: setattr(self, "show_skipped", show))

    group = ""  # only this kind of file ("video", "image", "audio", "document"; see summary.group_of)

    def set_group(self, group: str) -> None:
        self._refilter(lambda: setattr(self, "group", group))

    def filterAcceptsRow(self, source_row, _source_parent):
        m = cast(FileTableModel, self.sourceModel())
        r = m.rows[source_row]
        if self.group:
            from ..summary import group_of

            if group_of(r.entry.kind) != self.group:
                return False
        if self.show_skipped:
            return True
        return r.plan.convert or r.result is not None or r.pending


def open_in_file_manager_many(paths) -> None:
    """Show several files in the file manager with all of them selected: on Windows one Explorer window per
    folder (at most 5), the way Explorer itself does it; elsewhere the first one's folder."""
    paths = [os.path.normpath(str(p)) for p in paths]
    if not paths:
        return
    if sys.platform != "win32" or len(paths) == 1:
        open_in_file_manager(paths[0])
    elif not _explorer_select(paths):
        _open_folder(os.path.dirname(paths[0]))


def _explorer_select(paths: list[str]) -> bool:
    """SHOpenFolderAndSelectItems for each folder of ``paths``. False if Windows refused (the caller falls back)."""
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        from ctypes import wintypes

        shell32, ole32 = ctypes.windll.shell32, ctypes.windll.ole32
        shell32.ILFindLastID.restype = ctypes.c_void_p
        shell32.ILFindLastID.argtypes = [ctypes.c_void_p]
        ole32.CoInitializeEx(None, 2)

        def parse(path: str) -> ctypes.c_void_p | None:
            out = ctypes.c_void_p()
            hr = shell32.SHParseDisplayName(ctypes.c_wchar_p(path), None, ctypes.byref(out), 0, None)
            return out if hr == 0 and out.value else None

        def pidl(path: str) -> ctypes.c_void_p | None:
            found = parse(path)
            if found is None and len(path) >= 248:  # past the shell's limit: its short (8.3) name may fit
                buf = ctypes.create_unicode_buffer(1024)
                n = ctypes.windll.kernel32.GetShortPathNameW("\\\\?\\" + path, buf, 1024)
                if 0 < n < 1024:
                    found = parse(buf.value.removeprefix("\\\\?\\"))
            return found

        groups: dict[str, list[str]] = {}
        for p in paths:
            groups.setdefault(os.path.dirname(p), []).append(p)
        opened = False
        for folder, items in list(groups.items())[:5]:
            fp = pidl(folder)
            if fp is None:
                continue
            children = [c for c in (pidl(p) for p in items) if c is not None]
            try:
                if children:
                    arr = (ctypes.c_void_p * len(children))(*[shell32.ILFindLastID(c) for c in children])
                    opened |= shell32.SHOpenFolderAndSelectItems(fp, wintypes.UINT(len(children)), arr, 0) == 0
                else:  # Windows can't name the file itself (a path past 260 characters): its folder at least
                    _open_folder(folder)
                    opened = True
            finally:
                for c in children:
                    ole32.CoTaskMemFree(c)
                ole32.CoTaskMemFree(fp)
        return opened
    except Exception:  # noqa: BLE001 - a system call (ctypes/COM/registry) can fail in ways it doesn't type
        from wick.log import ignored

        ignored("gui.file_model._explorer_select")
        return False


def _open_folder(folder: str) -> None:
    if sys.platform != "win32":
        return
    try:
        os.startfile(folder)  # noqa: S606 - opens the folder in File Explorer
    except OSError:
        pass


def open_in_file_manager(path: str) -> None:
    if sys.platform == "win32":
        # Through the shell, not "explorer /select,PATH": Explorer splits its arguments at commas, even inside
        # quotes, so a name with commas in it opened some other folder.
        path = os.path.normpath(path)
        if not _explorer_select([path]):
            _open_folder(path if os.path.isdir(path) else os.path.dirname(path))
    elif sys.platform == "darwin":
        subprocess.Popen(["/usr/bin/open", "-R", path])
    else:
        subprocess.Popen(["xdg-open", os.path.dirname(path)])  # noqa: S607 - its place differs by system
