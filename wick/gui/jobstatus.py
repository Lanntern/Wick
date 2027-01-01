"""The progress panel above a job's file list: what is happening now, then what happened.

While running: the file (or "3 of 12 files"), the step it is on ("Encoding JPEG XL", "Checking the result"),
the time so far, and a bar (bytes done; moving when the encoder can't say how far it is).
Afterwards it stays until dismissed: where the result was saved (Show in Folder), or what failed and at
which step (Copy Details, Open Log), so a problem can be narrowed down.
"""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path
from typing import Any

from PySide6.QtCore import QObject, QRunnable, Qt, QThreadPool, QTimer, Signal
from PySide6.QtGui import QActionGroup, QPixmap
from PySide6.QtWidgets import QApplication, QHBoxLayout, QLabel, QMenu, QVBoxLayout, QWidget

from .. import IS_MAC, IS_WINDOWS, fixes, report, when
from ..engine import CANCELLED, DONE, FAILED
from ..eta import TimeLeft, say
from ..formats import human, plural
from ..log import ignored, log_file
from .controls import ProgressBar
from .filelist import open_file
from .prefs import stored
from .style import Space, Type, tokens
from .widgets import Card, ElidedLabel, FlowLayout, button, clear_layout, text


def _elapsed(seconds: float) -> str:
    s = int(seconds)
    return "under a second" if s < 1 else f"{s} s" if s < 60 else f"{s // 60} min {s % 60:02d} s"


def when_choices() -> list[tuple[str, str]]:
    """(key, label) of when a job may work. Linux has no one way to tell that nobody is at the computer."""
    away = [(when.AWAY, "While I'm away")] if IS_WINDOWS or IS_MAC else []
    return [(when.NOW, "Right away"), *away, (when.NIGHT, "At night")]


def chosen_when(qsettings) -> str:
    choice = stored(qsettings, "work/when", when.NOW)
    return choice if choice in dict(when_choices()) else when.NOW


def _folder(path: Path) -> str:
    home = str(Path.home())
    p = str(path)
    return "~" + p[len(home):] if p.startswith(home + os.sep) else p


COMPARE_PX = 112                 # the before/after pictures' longer side
COMPARE_EVERY = 4.0              # seconds between new before/after pairs (a big batch doesn't decode every photo)


class _ThumbSignals(QObject):
    done = Signal(str, int, bytes)   # which ("before"/"after"), job token, PNG


class _Thumb(QRunnable):
    def __init__(self, which: str, token: int, path: Path, kind: str, signals: _ThumbSignals):
        super().__init__()
        self.which, self.token, self.path, self.kind, self.signals = which, token, path, kind, signals

    def run(self) -> None:
        from .thumbs import make_thumbnail

        try:
            data = make_thumbnail(self.path, self.kind, COMPARE_PX) or b""
        except Exception:  # noqa: BLE001 - a picture that can't be shown just isn't compared
            ignored("gui.jobstatus: before/after picture")
            data = b""
        self.signals.done.emit(self.which, self.token, data)


class CompareStrip(QWidget):
    """A photo just compressed, before and after, side by side and small: it shows the quality was kept
    (and how much smaller it got). One every few seconds; pictures only."""

    PICTURE_KINDS = frozenset({"jpeg", "png", "webp", "heic", "avif", "tiff", "bmp"})

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAccessibleName("Before and after")
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, Space.XS, 0, 0)
        lay.setSpacing(Space.M)
        self.pics, self.captions = {}, {}
        for which in ("before", "after"):
            col = QVBoxLayout()
            col.setSpacing(2)
            pic = QLabel()
            pic.setFixedSize(COMPARE_PX, COMPARE_PX)
            pic.setAlignment(Qt.AlignmentFlag.AlignCenter)
            cap = text("", Type.FOOTNOTE, secondary=True)
            col.addWidget(pic)
            col.addWidget(cap)
            lay.addLayout(col)
            self.pics[which], self.captions[which] = pic, cap
        self.note = text("", Type.FOOTNOTE, secondary=True, wrap=True)
        lay.addWidget(self.note, 1, Qt.AlignmentFlag.AlignBottom)
        self.signals = _ThumbSignals()
        self.signals.done.connect(self._got)
        self.token = 0
        self._entry = None
        self._last = 0.0
        self._before: bytes = b""
        self._after: bytes = b""
        self._result = None
        self.hide()

    def reset(self) -> None:
        self.token += 1
        self._entry, self._result, self._before, self._after, self._last = None, None, b"", b"", 0.0
        self.hide()

    def file_started(self, entry) -> None:
        now = time.monotonic()
        if self._entry is not None or now - self._last < COMPARE_EVERY or getattr(entry, "kind", None) not in self.PICTURE_KINDS:
            return
        self._entry, self._last, self._before, self._after, self._result = entry, now, b"", b"", None
        self.token += 1
        QThreadPool.globalInstance().start(_Thumb("before", self.token, entry.path, entry.kind, self.signals))

    def file_finished(self, result) -> None:
        if self._entry is None or getattr(result, "entry", None) is not self._entry:
            return
        if result.status != DONE or result.output is None:
            self._entry = None
            return
        self._result = result
        kind = {".heic": "heic", ".heif": "heic", ".avif": "avif"}.get(result.output.suffix.lower(), result.entry.kind)
        QThreadPool.globalInstance().start(_Thumb("after", self.token, result.output, kind, self.signals))

    def _got(self, which: str, token: int, data: bytes) -> None:
        # The two pictures can arrive in either order (a small file finishes before its "before" is made).
        if token != self.token:
            return
        if not data:
            self._entry = None                   # (one couldn't be made: no pair this time)
            self._before = self._after = b""
            return
        if which == "before":
            self._before = data
        else:
            self._after = data
        r, before, after = self._result, self._before, self._after
        if not (before and after and r is not None):
            return
        self._entry = None
        self._before = self._after = b""
        data = after
        for key, png in (("before", before), ("after", data)):
            pm = QPixmap()
            pm.loadFromData(png)
            pm.setDevicePixelRatio(max(1.0, pm.width() / COMPARE_PX, pm.height() / COMPARE_PX))   # (fits the box)
            self.pics[key].setPixmap(pm)
        old, new = r.entry.size, r.new_size
        self.captions["before"].setText(f"Before · {human(old)}")
        self.captions["after"].setText(f"After · {human(new)}")
        # (a file name is one long word that a wrapped line can't break: shortened in the middle, it never holds
        # the page wider than the window; the whole name is in the tooltip)
        fm = self.note.fontMetrics()
        name = fm.elidedText(r.entry.path.name, Qt.TextElideMode.ElideMiddle, fm.horizontalAdvance("x") * 24)
        self.note.setText(f"{name}: {100 * (old - new) / max(1, old):.0f}% smaller")
        self.note.setToolTip(r.entry.path.name)
        self.setAccessibleDescription(f"{r.entry.path.name}, {human(old)} before, {human(new)} after")
        self.show()


class JobStatus(Card):
    stop_requested = Signal()
    pause_toggled = Signal(bool)     # the user paused (True) or resumed (False)
    when_chosen = Signal(str)        # when this job may work (a when.py choice)
    fix_requested = Signal(str)      # a failure's fix button (see fixes.py): its key

    def __init__(self, verb: str = "Compressing", done_word: str = "compressed", parent=None):
        super().__init__(parent, padding=Space.M, spacing=Space.XS)
        self.verb, self.done_word = verb, done_word
        self.setAccessibleName("Progress")
        self.title = ElidedLabel("", Type.BODY, bold=True)      # file names can be long
        self.detail = text("", Type.FOOTNOTE, secondary=True, wrap=True)
        self.detail.setTextFormat(Qt.TextFormat.PlainText)
        self.detail.setAccessibleName("Details")
        self.stop_btn = button("Stop", "", "stop", "Stop after the current file, keeping its original", "Esc")
        self.stop_btn.clicked.connect(self.stop_requested)
        self.pause_btn = button("Pause", "", None, "Pause once the current file is done (a long video: the current part)")
        self.pause_btn.setCheckable(True)
        self.pause_btn.toggled.connect(self._pause_clicked)
        self.when_btn = button("When", "", None, "When this job may work. New jobs start as set in Settings › Power.")
        menu = QMenu(self.when_btn)
        self.when_actions = QActionGroup(menu)
        for key, label in when_choices():
            action = menu.addAction(label)
            action.setCheckable(True)
            action.setData(key)
            self.when_actions.addAction(action)
        self.when_actions.triggered.connect(lambda a: self.when_chosen.emit(a.data()))
        self.when_btn.setMenu(menu)
        self._paused_reason = ""
        self.show_btn = button("Show in Folder", "", "folder", "Open the folder with the result selected")
        self.show_btn.clicked.connect(self._show_result)
        self.copy_btn = button("Copy Details", "", None, "Copy what failed, at which step and why")
        self.copy_btn.clicked.connect(self._copy_details)
        self.log_btn = button("Open Log", "", None, "The log records every failure with its full error")
        self.log_btn.clicked.connect(self._open_log)
        self.report_btn = button("Save Report…", "", None, "Save every file's result, sizes and where it was saved "
                                                         "as a spreadsheet (CSV)")
        self.report_btn.clicked.connect(self._save_report)
        self._results: list[Any] = []
        self.undo_btn = button("Undo", "", "undo", "Put the originals back and remove the results. You'll be asked "
                                                   "first.")
        self.undo_btn.clicked.connect(self._undo)
        self._on_undo = None
        self.close_btn = button("Dismiss", "", None, "")
        self.close_btn.clicked.connect(self.hide)
        # The title has the whole width (file names can be long); details and buttons share the line below.
        self.lay.addWidget(self.title)
        self.lay.addWidget(self.detail)              # the whole width: results can take a few lines
        self.bar = ProgressBar()
        self.bar.setTextVisible(False)
        self.bar.setAccessibleName("Progress")
        self.lay.addSpacing(Space.XS)
        self.lay.addWidget(self.bar)
        self.compare = CompareStrip()
        self.lay.addWidget(self.compare)
        # What to do about failures (fixes.py): a line of advice with the button that usually fixes it.
        self.fix_text = text("", Type.FOOTNOTE, wrap=True)
        self.fix_text.setTextFormat(Qt.TextFormat.PlainText)
        self.fix_text.setAccessibleName("How to fix it")
        self.fix_row = FlowLayout(spacing=Space.S)
        self.lay.addWidget(self.fix_text)
        self.lay.addLayout(self.fix_row)
        self.fix_text.hide()
        row = QHBoxLayout()
        row.setSpacing(Space.L)
        row.addStretch(1)
        buttons = FlowLayout(spacing=Space.S)      # wraps on narrow windows instead of squeezing
        for b in (self.show_btn, self.undo_btn, self.report_btn, self.copy_btn, self.log_btn, self.when_btn,
                  self.pause_btn, self.stop_btn, self.close_btn):
            buttons.add_group(b)
        row.addLayout(buttons)
        self.lay.addSpacing(Space.XS)
        self.lay.addLayout(row)
        self._tick = QTimer(self, interval=1000)
        self._tick.timeout.connect(self._render)
        self._outputs: list[Path] = []
        self._details = ""
        self._running: dict[int, list[Any]] = {}      # id(entry) -> [name, size, step, fraction]
        self._stage_times: dict[int, float] = {}
        self._activity: dict[int, float] = {}
        self._stall_logged: set[int] = set()
        self.setVisible(False)

    # ---------------------------------------------------------------- simple busy message (scanning)
    def busy(self, message: str, done: int = 0, total: int = 0) -> None:
        self.bar.set_paused(False)
        self._set_buttons(stop=True)
        self._tick.stop()
        self.title.setText(message if len(message) < 90 else message[:87] + "…")
        self.detail.setVisible(False)
        self.bar.setVisible(True)
        self.bar.setRange(0, total)
        self.bar.setValue(done)
        self._color(None)
        self.setVisible(True)
        self._taskbar("normal" if total else "indeterminate", done / total if total else 0.0)

    def stopping(self) -> None:
        self.detail.setText("Stopping after the current file. Its original is kept.")
        self.detail.setVisible(True)
        self.stop_btn.setEnabled(False)

    # ---------------------------------------------------------------- a job
    def start(self, n_files: int, total_bytes: int) -> None:
        self._n, self._bytes, self._bytes_done, self._finished = n_files, max(1, total_bytes), 0, 0
        self._saved = 0
        self._eta = TimeLeft()
        self.compare.reset()
        self._show_fixes([])
        self._running.clear()
        self._stage_times.clear()
        self._activity.clear()
        self._stall_logged.clear()
        self.bar.set_paused(False)
        self._last_name = ""
        self._t0 = time.monotonic()
        self._set_buttons(stop=True, pause=True, log=True)
        self.pause_btn.blockSignals(True)
        self.pause_btn.setChecked(False)
        self.pause_btn.setText("Pause")
        self.pause_btn.blockSignals(False)
        self._paused_reason = ""
        self._color(None)
        self.bar.setVisible(True)
        self.bar.setRange(0, 0)
        self.detail.setVisible(True)
        self.title.setText(f"{self.verb} {plural(n_files, 'file')}…")
        self.detail.setText("Starting…")
        self.setVisible(True)
        self._tick.start()
        self._taskbar("indeterminate")

    def file_started(self, entry) -> None:
        self._stage_times[id(entry)] = self._activity[id(entry)] = time.monotonic()
        self._running[id(entry)] = [entry.path.name, entry.size, "Starting", None]
        self._last_name = entry.path.name
        self.compare.file_started(entry)
        self._render()

    def file_step(self, entry, message: str) -> None:
        r = self._running.get(id(entry))
        if r is not None:
            if r[2] != message:
                r[3] = None
                self._stage_times[id(entry)] = time.monotonic()
            self._activity[id(entry)] = time.monotonic()
            self._stall_logged.discard(id(entry))
            r[2] = message
            self._render()

    def file_progress(self, entry, fraction: float) -> None:
        r = self._running.get(id(entry))
        if r is not None:
            if r[3] is None or fraction > r[3]:
                self._activity[id(entry)] = time.monotonic()
                self._stall_logged.discard(id(entry))
            r[3] = max(0.0, min(1.0, fraction))
            self._render()

    def file_finished(self, result) -> None:
        r = self._running.pop(id(result.entry), None)
        self._stage_times.pop(id(result.entry), None)
        self._activity.pop(id(result.entry), None)
        self._stall_logged.discard(id(result.entry))
        self._bytes_done += r[1] if r else result.entry.size
        self._finished += 1
        self._saved += getattr(result, "saved", 0)
        self.compare.file_finished(result)
        self._render()

    def saved_so_far(self) -> int:
        return getattr(self, "_saved", 0)

    def _render(self) -> None:
        if not self._tick.isActive():
            return
        spent = time.monotonic() - self._t0
        took = _elapsed(spent)
        running = list(self._running.values())
        paused = ("Pausing · " if running else "Paused · ") if self._paused_reason else ""
        if self._n == 1:
            name = running[0][0] if running else self._last_name
            self.title.setText(f"{paused}{self.verb} {name}")
        else:
            saved = f" · {human(self._saved)} saved" if self._saved > 0 and self.done_word == "compressed" else ""
            self.title.setText(f"{paused}{self.verb} {self._n} files · {self._finished} done{saved}")
        partial = sum(size * f for _n, size, _s, f in running if f is not None)
        known = self._bytes_done + partial

        whole = "" if self._paused_reason else say(self._eta.update(known, self._bytes, spent))
        left = ""
        if self._paused_reason and not running:
            self.detail.setText(self._paused_reason)
        elif running:
            name, _size, step, _f = running[-1]
            key = next(k for k, value in self._running.items() if value is running[-1])
            now = time.monotonic()
            stage_spent = now - self._stage_times.get(key, now)
            quiet = now - self._activity.get(key, now)
            if _f is not None:
                step += f" ({_f * 100:.0f}%)"
                if stage_spent >= 3 and 0.03 < _f < 0.98 and not self._paused_reason and \
                        (self._n == 1 or not whole):
                    left = f" · about {_elapsed(stage_spent * (1 - _f) / _f)} left in this stage"
            if whole and self._n > 1:
                left = f" · {whole}" + left
            if quiet >= 15:
                left += f" · no progress update for {_elapsed(quiet)}; the tool may still be working"
            if quiet >= 60 and key not in self._stall_logged:
                from ..log import log

                log.warning("No progress update for %.0fs: %s, stage %s", quiet, name, step)
                self._stall_logged.add(key)
            who = "" if self._n == 1 else (f"{name}: " if len(running) == 1 else
                                            f"{name} and {len(running) - 1} more: ")
            then = f" · then paused: {self._paused_reason}" if self._paused_reason else ""
            self.detail.setText(f"{who}{step}… · {took}{left}{then}")
        else:
            self.detail.setText(f"Finishing… · {took}")
        if self._n == 1 and running and running[0][3] is None:
            self.bar.setRange(0, 0)          # the encoder doesn't say how far it is: keep it moving
        else:
            self.bar.setRange(0, 1000)
            self.bar.setValue(int(1000 * known / self._bytes))
        self.bar.setAccessibleDescription(self.detail.text())
        moving = self.bar.maximum() == 0
        self._taskbar("paused" if self._paused_reason else "indeterminate" if moving else "normal",
                      known / self._bytes)

    def finish(self, results, original_note: str = "", replaced: bool = False, on_undo=None) -> None:
        """Show the outcome; stays until dismissed. ``original_note``: e.g. "The original is in the Trash".
        ``on_undo``: called by the Undo button (shown when something was done and it can be undone)."""
        self._on_undo = on_undo
        self._tick.stop()
        took = _elapsed(time.monotonic() - self._t0) if hasattr(self, "_t0") else ""
        done = [r for r in results if r.status == DONE]
        failed = [r for r in results if r.status == FAILED]
        cancelled = [r for r in results if r.status == CANCELLED]
        skipped = [r for r in results if r.status not in (DONE, FAILED, CANCELLED)]
        self._outputs = [r.output for r in done if r.output]
        self._results = list(results)
        self._details = self._describe_failures(failed + skipped)
        self._taskbar("error" if failed else "none")      # (red until the window is looked at)
        self.bar.setVisible(False)
        self.detail.setVisible(True)
        lines: list[str] = []
        if len(results) == 1:
            r = results[0]
            name = r.entry.path.name
            if r.status == DONE and r.output:
                old, new = r.entry.size, r.new_size
                change = (f"{100 * (old - new) / old:.0f}% smaller" if old and new <= old
                          else f"{100 * (new - old) / max(1, old):.0f}% larger")
                self.title.setText(f"Done: {r.output.name}")
                lines.append(f"{human(old)} → {human(new)} ({change}) in {took}.")
                lines.append(f"Saved in {_folder(r.output.parent)}")
                if original_note:
                    lines.append(original_note)
                self._color("success")
            elif r.status == FAILED:
                self.title.setText(f"Couldn't finish {name}")
                lines.append((f"While {r.step[0].lower() + r.step[1:]}: " if r.step else "") + r.message)
                lines.append("The original wasn't changed.")
                self._color("danger")
            elif r.status == CANCELLED:
                self.title.setText(f"Stopped: {name} wasn't changed")
                self._color(None)
            else:
                self.title.setText(f"{name} wasn't changed")
                lines.append(r.message)
                self._color("warning")
        else:
            saved = sum(r.saved for r in done)
            head = f"Done: {len(done)} of {len(results)} files {self.done_word}"
            if self.done_word == "compressed" and done:
                head += f", {human(saved)} saved"
            if cancelled:
                head = f"Stopped: {len(done)} of {len(results)} files {self.done_word}"
            self.title.setText(head)
            folders = {o.parent for o in self._outputs}
            if len(folders) == 1:
                lines.append(f"Saved in {_folder(next(iter(folders)))} · {took}")
            elif folders:
                where = "Each one replaced its original" if replaced else "Saved next to each original"
                lines.append(f"{where} · {took}")
            if original_note and done:
                lines.append(original_note)
            if failed:
                first = failed[0]
                lines.append(f"{len(failed)} failed and {'was' if len(failed) == 1 else 'were'} left unchanged. "
                             f"{first.entry.path.name}" + (f" (while {first.step.lower()})" if first.step else "")
                             + f": {first.message}")
            if skipped:
                from ..summary import group_skips

                groups = group_skips([r.message for r in skipped])
                if len(groups) == 1:
                    why = groups[0][0]
                else:
                    why = ", ".join(f"{n:,} {reason}" for reason, n in groups[:3])
                    if len(groups) > 3:
                        why += f"; {len(groups) - 3} other reason{'s' if len(groups) > 4 else ''} are in the list"
                lines.append(f"{len(skipped):,} left as they were: {why}.")
            self._color("danger" if failed and not done else "warning" if failed else "success" if done else None)
        self.detail.setText("\n".join(lines))

        self._show_fixes(fixes.suggest([r.message for r in failed + skipped]))
        self._set_buttons(show=bool(self._outputs), copy=bool(failed or skipped), log=bool(failed), close=True,
                          report=len(results) > 1, undo=bool(done) and on_undo is not None)
        self.setVisible(True)

    def _show_fixes(self, found) -> None:
        """Advice and buttons for the reasons files failed (fixes.suggest); nothing when there's none."""
        clear_layout(self.fix_row)
        self.fix_text.setVisible(bool(found))
        if not found:
            return
        lines, labels = [], []
        for key, label, why, n in found[:3]:
            lines.append(f"{plural(n, 'file')}: {why}")
            if label in labels:
                continue
            labels.append(label)
            b = button(label, "", None, why)
            b.clicked.connect(lambda _=False, k=key: self.fix_requested.emit(k))
            self.fix_row.add_group(b)
        self.fix_text.setText("\n".join(lines))

    def failed(self, message: str) -> None:
        """The whole job stopped (not one file)."""
        self._tick.stop()
        self.bar.setVisible(False)
        self.title.setText("Stopped by an error")
        self._taskbar("error")
        self.detail.setText(message)
        self.detail.setVisible(True)
        self._details = message
        self._color("danger")
        self._set_buttons(copy=True, log=True, close=True)
        self.setVisible(True)

    # ---------------------------------------------------------------- helpers
    def _taskbar(self, state: str, fraction: float = 0.0) -> None:
        """Mirror this job on the window's taskbar button (gui/taskbar.py)."""
        tb = getattr(self.window(), "taskbar", None)
        if tb is not None:
            tb.report(self, state, fraction)

    def hideEvent(self, e) -> None:
        super().hideEvent(e)
        self._taskbar("none")

    def _describe_failures(self, results) -> str:
        from .. import APP_NAME, __version__

        out = [f"{APP_NAME} {__version__}"]
        for r in results:
            out += [f"{r.entry.path}", f"  result: {r.status}"]
            if r.step:
                out.append(f"  step: {r.step}")
            out.append(f"  message: {r.message}")
        return "\n".join(out)

    def set_paused(self, reason: str) -> None:
        """Show the job as paused ("" = running again). ``reason`` says why, and when it continues."""
        self._paused_reason = reason
        self.bar.set_paused(bool(reason))
        self.pause_btn.blockSignals(True)
        self.pause_btn.setChecked(bool(reason))
        self.pause_btn.setText("Resume" if reason else "Pause")
        self.pause_btn.blockSignals(False)
        self._render()

    def show_when(self, choice: str) -> None:
        for action in self.when_actions.actions():
            action.setChecked(action.data() == choice)

    def _pause_clicked(self, on: bool) -> None:
        self.set_paused("Paused by you. Press Resume to continue." if on else "")
        self.pause_toggled.emit(on)

    def _set_buttons(self, stop=False, show=False, copy=False, log=False, close=False, pause=False,
                     report=False, undo=False) -> None:
        self.undo_btn.setVisible(undo)
        self.pause_btn.setVisible(pause)
        self.when_btn.setVisible(pause)
        self.report_btn.setVisible(report)
        self.stop_btn.setVisible(stop)
        self.stop_btn.setEnabled(True)
        self.show_btn.setVisible(show)
        self.copy_btn.setVisible(copy)
        self.log_btn.setVisible(log)
        self.close_btn.setVisible(close)

    def _color(self, role: str | None) -> None:
        tk = tokens()
        color = {"success": tk.success, "danger": tk.danger, "warning": tk.text}.get(role or "", tk.text)
        self.title.setStyleSheet(f"color: {color};")

    def _undo(self) -> None:
        if self._on_undo is not None and self._on_undo():
            self.hide()                    # (undone: this outcome no longer describes the files)

    def _show_result(self) -> None:
        from .file_model import open_in_file_manager

        if self._outputs:
            open_in_file_manager(str(self._outputs[0]))

    def _save_report(self) -> None:
        save_report(self, lambda: report.results_rows(self._results))

    def _copy_details(self) -> None:
        QApplication.clipboard().setText(self._details)
        self.copy_btn.setText("Copied")
        QTimer.singleShot(1500, lambda: self.copy_btn.setText("Copy Details"))

    def _open_log(self) -> None:
        open_file(log_file())


def save_report(parent, rows) -> None:
    """Ask where, then write the CSV report (``rows()`` makes its rows) and offer to show it."""
    from PySide6.QtWidgets import QFileDialog

    from .dialogs import inform

    start = Path.home() / "Documents"
    start = start if start.is_dir() else Path.home()
    name, _ = QFileDialog.getSaveFileName(parent, "Save the report", str(start / report.default_name()),
                                          "Spreadsheet (CSV) (*.csv)")
    if not name:
        return
    path = Path(name if name.lower().endswith(".csv") else name + ".csv")
    try:
        report.write(rows(), path)
    except OSError as e:
        inform(parent, "The report couldn't be saved", str(e))
        return
    from .file_model import open_in_file_manager

    open_in_file_manager(str(path))


class ResumeBanner(Card):
    """A job that didn't finish last time (closed, crashed, restarted): resume it, or let it go."""

    resume = Signal()
    discard = Signal()

    def __init__(self, parent=None):
        super().__init__(parent, padding=Space.M, spacing=Space.XS)
        self.setAccessibleName("Unfinished job")
        self.title = ElidedLabel("", Type.BODY, bold=True)
        self.detail = text("", Type.FOOTNOTE, secondary=True, wrap=True)
        self.resume_btn = button("Resume", "primary", None, "Compress the files that weren't done yet")
        self.resume_btn.clicked.connect(self.resume)
        self.discard_btn = button("Discard", "", None, "Forget the unfinished job")
        self.discard_btn.clicked.connect(self.discard)
        self.lay.addWidget(self.title)
        row = QHBoxLayout()
        row.setSpacing(Space.L)
        row.addWidget(self.detail, 1)
        buttons = FlowLayout(spacing=Space.S)
        buttons.add_group(self.discard_btn)
        buttons.add_group(self.resume_btn)
        row.addLayout(buttons)
        self.lay.addLayout(row)
        self.setVisible(False)

    def show_pending(self, p) -> None:
        when = time.strftime("%a %d %b, %H:%M", time.localtime(p.started))
        left, total = len(p.remaining), len(p.paths)
        self.title.setText(f"A job started {when} didn't finish")
        self.detail.setText(f"{left:,} of {plural(total, 'file')} weren't done yet (Wick "
                            "was closed or the computer restarted). Resume continues with them, using the options "
                            "the job was started with. The files that were done are in the history.")
        self.setVisible(True)


class PauseControl:
    """Pauses a job's thread when the user presses Pause, on battery power (Settings), or while it waits for the
    night or for the user to be away (when.py): the file being worked on finishes, nothing new starts. All but the
    user's own pauses lift on their own."""

    BATTERY = "Paused on battery power. It carries on when you plug in."

    def __init__(self, status: JobStatus, window):
        self.status, self.win, self.thread, self.by_user = status, window, None, False
        status.pause_toggled.connect(self._user)
        window.power_changed.connect(lambda _on: self.apply())
        self.when = when.NOW
        status.when_chosen.connect(self.set_when)
        self._clock = QTimer(status, interval=15_000)
        self._clock.timeout.connect(self._look)

    def attach(self, thread, right_away: bool = False) -> None:
        """Before the thread starts, so a job that must wait doesn't begin its first file. ``right_away``: whatever
        Settings › Power says (a job asked for without opening the window)."""
        self.thread, self.by_user = thread, False
        self.set_when(when.NOW if right_away else chosen_when(self.win.qsettings))

    def set_when(self, choice: str) -> None:
        self.when = choice
        self.status.show_when(choice)
        if choice == when.NOW:
            self._clock.stop()
        else:
            self._clock.start()
        self.apply()

    def _look(self) -> None:
        if self._running():
            self.apply()
        else:
            self._clock.stop()

    def _reason(self) -> str:
        """Why the job must wait now ("" when it may work)."""
        if self.win.battery_pause():
            return self.BATTERY
        if self.when == when.NOW:
            return ""
        from ..cleanup import appcompress

        qs = self.win.qsettings
        return when.waiting(self.when, appcompress.idle_seconds() if self.when == when.AWAY else 0,
                            time.localtime().tm_hour, stored(qs, "work/night_start", when.NIGHT_START),
                            stored(qs, "work/night_end", when.NIGHT_END))

    def _running(self) -> bool:
        return self.thread is not None and not self.thread.isFinished() and hasattr(self.thread, "pause")

    def _pause_event(self) -> threading.Event | None:
        """The running job's pause switch (None when no job that can pause is running)."""
        return getattr(self.thread, "pause", None) if self._running() else None

    def _user(self, on: bool) -> None:
        pause = self._pause_event()
        if pause is None:
            return
        self.by_user = on
        if on:
            pause.set()
        else:
            pause.clear()
            if self.when == when.NOW or self.win.battery_pause():
                self.apply()
            else:
                self.set_when(when.NOW)          # (Resume while it waits: start now)

    def apply(self) -> None:
        pause = self._pause_event()
        if pause is None or self.by_user:
            return
        reason = self._reason()
        if reason:
            pause.set()
            self.status.set_paused(reason)
        elif pause.is_set():
            pause.clear()
            self.status.set_paused("")


__all__ = ["JobStatus", "PauseControl"]
