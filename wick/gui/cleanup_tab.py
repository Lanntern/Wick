"""Clean Up page: duplicates, similar photos, extracted archives, installers, empty items, caches, developer
clutter, Windows, app compression and Google Takeout, one tab each (see cleanup_tools.py)."""

from __future__ import annotations

from collections.abc import Callable

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QDialog,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QTabBar,
    QWidget,
)

from .cleanup_section import ScanWorker, ToolSection
from .cleanup_tools import tools
from .dialogs import dialog_buttons, dialog_layout, inform
from .prefs import stored
from .style import Space
from .widgets import FlowLayout, Page, button

# ---------------------------------------------------------------- page


class ToolChoice(QWidget):
    """The tools as buttons that wrap onto more lines, for windows too narrow for the row of tabs. (It was a
    drop-down: only the tool on screen showed, and people didn't find the others.)"""

    currentIndexChanged = Signal(int)

    def __init__(self, names: list[str], parent=None):
        super().__init__(parent)
        self.setAccessibleName("Clean-up tool")
        lay = FlowLayout(self, spacing=Space.S, line_spacing=Space.S)
        lay.setContentsMargins(0, 0, 0, 0)
        self.group = QButtonGroup(self)
        self.group.setExclusive(True)
        for i, name in enumerate(names):
            b = QPushButton(name)
            b.setCheckable(True)
            self.group.addButton(b, i)
            lay.add_group(b)
        self.group.idClicked.connect(self.currentIndexChanged.emit)

    def offer(self, index: int, on: bool) -> None:
        self.group.button(index).setVisible(on)

    def offered(self, index: int) -> bool:
        return not self.group.button(index).isHidden()

    def setCurrentIndex(self, index: int) -> None:
        b = self.group.button(index)
        if b is not None and not b.isChecked():
            b.setChecked(True)
            self.currentIndexChanged.emit(index)

    def currentIndex(self) -> int:
        return self.group.checkedId()

    def currentText(self) -> str:
        b = self.group.checkedButton()
        return b.text() if b is not None else ""

class CleanupTab(Page):
    def __init__(self, window):
        super().__init__("Clean Up")
        self.win = window
        self.tabs = QTabBar()
        self.tabs.setObjectName("segmented")
        self.tabs.setExpanding(False)
        self.tabs.setDrawBase(False)
        self.tabs.setAccessibleName("Clean-up tools")
        self.tabs.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)   # its tabs' full height, never squeezed
        self.stack = QStackedWidget()
        # Each tool is built the first time it's shown (building all ten up front made opening the page hitch).
        self._tools = tools()
        self._built: dict[int, ToolSection] = {}
        self._hover: bool | None = None
        for tool in self._tools:
            self.tabs.addTab(tool.tab)
            self.stack.addWidget(QWidget())               # (a placeholder until the tool is first shown)
        self.tabs.currentChanged.connect(self._show_tool)
        self._show_tool(0)
        last = stored(self.win.qsettings, "cleanup/last_tool", "")        # open where it was left
        index = next((i for i, tool in enumerate(self._tools) if tool.key == last and not tool.available()), 0)
        if index:
            self.tabs.setCurrentIndex(index)
        self.tabs.currentChanged.connect(
            lambda i: self.win.qsettings.setValue("cleanup/last_tool", self._tools[i].key) if 0 <= i < len(self._tools) else None)
        # Too narrow for every tab: the same choice as buttons on more lines (no scroll arrows, nothing cut off,
        # every tool still in sight).
        self.picker = ToolChoice([tool.tab for tool in self._tools])
        # Tools for another system (Windows' on a Mac, and so on) aren't offered: they could never run here.
        # They stay, hidden, so a link to one still opens it with its explanation.
        for i, tool in enumerate(self._tools):
            if tool.available():
                self.tabs.setTabVisible(i, False)
                self.picker.offer(i, False)
        self.picker.setCurrentIndex(self.tabs.currentIndex())    # (the tool it was left on, restored above)
        self.picker.currentIndexChanged.connect(self.tabs.setCurrentIndex)
        self.tabs.currentChanged.connect(self.picker.setCurrentIndex)
        self.picker.hide()
        self.body.addWidget(self.tabs)
        self.body.addWidget(self.picker)
        common = button("Scan Several Tools…", "", "broom",
                        "Run several tools on the same folders in one pass, then review the results in each tool")
        common.clicked.connect(self.scan_common)
        self.action_bar.addWidget(common)          # (a page-wide action: in the header, like other pages')
        self.body.addWidget(self.stack, 1)

    def current(self) -> ToolSection:
        """The tool on screen (always built: a tool is built when it's first shown)."""
        return self.section(self.stack.currentIndex())

    def shortcuts(self) -> list[tuple[str, Callable[[], object]]]:
        return [
            ("Ctrl+R", lambda: self.current().scan()),
            ("F5", lambda: self.current().scan()),
            ("Ctrl+A", lambda: self.current().set_all(True)),
            ("Ctrl+Shift+A", lambda: self.current().set_all(False)),
            ("Ctrl+Return", lambda: self.current().run_primary()),
            ("Ctrl+Enter", lambda: self.current().run_primary()),
            ("Esc", lambda: self.current().stop() if self.current().busy() else None),
            ("Ctrl+Tab", lambda: self.step(1)),
            ("Ctrl+Shift+Tab", lambda: self.step(-1)),
        ]

    def section(self, index: int) -> ToolSection:
        """Tool ``index``'s section, built now if it hasn't been yet."""
        sec = self._built.get(index)
        if sec is None:
            from .widgets import BodyScroll

            sec = ToolSection(self._tools[index], self)
            if self._hover is not None:
                sec.hover.enabled = self._hover
            current = self.stack.currentIndex()
            holder = self.stack.widget(index)
            self.stack.insertWidget(index, sec)
            if holder is not None:
                self.stack.removeWidget(holder)
                holder.deleteLater()
            self.stack.setCurrentIndex(current)
            for scroll in sec.findChildren(BodyScroll):
                scroll.verticalScrollBar().rangeChanged.connect(lambda *_: self._refit_soon())
            self._built[index] = sec
        return sec

    def built_sections(self) -> list[tuple[int, ToolSection]]:
        """The tools built so far (index, section), without building the others."""
        return sorted(self._built.items())

    @property
    def sections(self) -> list[ToolSection]:
        """Every tool's section (building any that haven't been shown yet)."""
        return [self.section(i) for i in range(len(self._tools))]

    def step(self, delta: int) -> None:
        """The next (or previous) tool offered here, skipping hidden ones (Ctrl+Tab)."""
        count = self.tabs.count()
        i = self.tabs.currentIndex()
        for _ in range(count):
            i = (i + delta) % count
            if self.tabs.isTabVisible(i):
                self.tabs.setCurrentIndex(i)
                return

    def _show_tool(self, index: int) -> None:
        """Only the tool on screen counts for the page's minimum size (a stack otherwise takes the widest of
        all ten, and every tool would be squeezed or cut off by the widest one's buttons)."""
        self.section(index)
        self.stack.setCurrentIndex(index)
        for i in range(self.stack.count()):
            w = self.stack.widget(i)
            policy = QSizePolicy.Policy.Preferred if i == index else QSizePolicy.Policy.Ignored
            if w is not None:
                w.setSizePolicy(policy, policy)
        self.stack.updateGeometry()
        self._refit_soon()

    def _refit_soon(self) -> None:
        """The room can change without this tool being resized (another tool was shown, the page's scroll bar
        came or went): check its buttons again once the layout has settled."""
        from PySide6.QtCore import QTimer

        section = self.stack.currentWidget()
        if section is not None and hasattr(section, "_fit_bar"):
            QTimer.singleShot(0, section._fit_bar)

    def event(self, e) -> bool:
        from PySide6.QtCore import QEvent

        if e.type() in (QEvent.Type.Show, QEvent.Type.StyleChange, QEvent.Type.FontChange, QEvent.Type.PolishRequest):
            # The tab bar learns its tabs' styled height only once polished, and doesn't tell the layout:
            # without this it keeps the height it had before (and its tabs are cut off at the bottom).
            self.tabs.updateGeometry()
        return super().event(e)

    def resizeEvent(self, e) -> None:
        super().resizeEvent(e)
        fits = self.tabs.sizeHint().width() <= self.width() - 2 * Space.XXL   # the page's side margins
        self.tabs.setVisible(fits)
        self.picker.setVisible(not fits)

    def busy(self) -> bool:
        return any(s.busy() for s in self._built.values())

    def set_hover(self, on: bool) -> None:
        self._hover = on
        for s in self._built.values():
            s.hover.enabled = on
            if not on:
                s.hover.hide()

    def stop_all(self) -> None:
        for s in self._built.values():
            s.stop()                           # (quitting waits for them all together: resilience.stop_all)

    def scan_common(self) -> None:
        from ..cleanup.common import ScanResult, shared_inventory

        if self.busy():
            inform(self, "Wait for the current cleanup operation to finish, or stop it first.")
            return
        current = self.section(self.tabs.currentIndex())
        if not current.folders:
            inform(self, "Add folders or drives in a file tool first.")
            return
        dialog = QDialog(self)
        layout = dialog_layout(dialog, "Scan Several Tools", "Runs the chosen tools on these folders in one go. "
                                                             "Each tool's results show in its own tab, and nothing "
                                                             "is changed until you choose.")
        choices = []
        keys = {"extensions", "large", "empty", "installers", "broken", "duplicates", "archives"}
        for i, tool in enumerate(self._tools):
            if tool.key in keys:
                box = QCheckBox(tool.tab)
                box.setChecked(tool.key in ("extensions", "large", "empty"))
                layout.addWidget(box)
                choices.append((i, box))
        layout.addLayout(dialog_buttons(dialog, ("Scan", dialog.accept)))
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        sections = [self.section(i) for i, box in choices if box.isChecked()]
        if not sections:
            return
        roots = list(current.folders)

        def scan(progress, cancel):
            results = {}
            with shared_inventory():
                for sec in sections:
                    if cancel.is_set():
                        break
                    worker.active_key = sec.tool.key
                    progress(f"{sec.tool.tab}: starting", 0, 0)
                    results[sec.tool.key] = sec.tool.scan(
                        sec, lambda msg, done, total, sec=sec: progress(f"{sec.tool.tab}: {msg}", done, total), cancel)
            return results

        worker = ScanWorker(scan, self)
        worker.active_key = ""
        worker.combined = True
        self._batch_worker = worker
        for sec in sections:
            sec.folders = list(roots)
            sec.qs.setValue(f"cleanup/{sec.tool.key}/folders", [str(p) for p in roots])
            sec._show_folders()
            sec.result = None
            sec._scan_complete = False
            sec.tree.clear()
            sec.worker = worker
            sec._set_busy(True, "Waiting for shared scan…")
            worker.partial.connect(sec._partial)
            worker.finished.connect(sec._finished)

        def progressed(message, done, total):
            for sec in sections:
                if message.startswith(sec.tool.tab + ":"):
                    sec._progress(message, done, total)

        def finished(results):
            for sec in sections:
                sec._scanned(results.get(sec.tool.key, ScanResult(sec.tool.key, cancelled=True,
                                                               notes=["Stopped before this check finished."])))

        worker.progress.connect(progressed)
        worker.done.connect(finished)
        worker.failed.connect(lambda message: inform(self, "Shared scan stopped", message))
        worker.start()


