"""The app's sidebar: brand, pages, the update notice, what's been saved so far and a Support link."""

from __future__ import annotations

from typing import Any

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from ..formats import plural
from .controls import ProgressBar
from .style import Size, Space, Type, icon, ui_font
from .widgets import text


class Sidebar(QFrame):
    page_selected = Signal(int)
    activity_requested = Signal()

    def __init__(self, app_name: str, items: list[tuple[str, str, str]], parent=None):
        """items: (label, icon name, shortcut text)."""
        super().__init__(parent)
        self.setObjectName("sidebar")
        self.setFixedWidth(Size.SIDEBAR_W)
        self.items = items
        from .winframe import custom_frame

        lay = QVBoxLayout(self)
        # With the app's own title bar the name sits in that bar, level with the window buttons.
        self._in_title_bar = custom_frame()
        lay.setContentsMargins(0, 0 if self._in_title_bar else Space.L, 0, Space.L)
        lay.setSpacing(Space.S)
        brand = QHBoxLayout()
        brand.setContentsMargins(*self._brand_margins(False))
        brand.setSpacing(Space.S)
        self.logo = QLabel()
        brand.addWidget(self.logo)
        self.brand_name = text(app_name, Type.TITLE3, bold=True)
        self.brand_name.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Preferred)   # the name is never cut short
        brand.addWidget(self.brand_name)
        brand.addStretch(1)
        self.brand = brand
        if self._in_title_bar:
            box = QWidget()
            box.setFixedHeight(Size.TITLE_BAR)
            box.setLayout(brand)
            lay.addWidget(box)
        else:
            lay.addLayout(brand)
        self.list = QListWidget()
        self.list.setAccessibleName("Navigation")
        self.list.setIconSize(QSize(Size.ICON_M, Size.ICON_M))
        self.list.setFont(ui_font(Type.BODY))
        self.list.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.list.setFrameShape(QFrame.Shape.NoFrame)
        self.list.setAttribute(Qt.WidgetAttribute.WA_MacShowFocusRect, False)
        self.compact = False
        for label, _icon, shortcut in items:
            it = QListWidgetItem(label)
            it.setData(Qt.ItemDataRole.AccessibleTextRole, label)
            it.setToolTip(f"{label}  ({shortcut})")
            it.setSizeHint(QSize(0, Size.SIDEBAR_ROW))
            self.list.addItem(it)
        self.list.currentRowChanged.connect(self.page_selected.emit)
        lay.addWidget(self.list, 1)
        self.activity_box = QWidget()
        activity = QVBoxLayout(self.activity_box)
        activity.setContentsMargins(Space.S, 0, Space.S, 0)
        self.activity_btn = QPushButton("Running tasks")
        self.activity_btn.setAccessibleName("Show running tasks")
        self.activity_btn.clicked.connect(self.activity_requested)
        self.activity_bar = ProgressBar()
        self.activity_bar.setAccessibleName("Overall task progress")
        self.activity_bar.setToolTip("Average reported task progress, not a time estimate. "
                                    "Moves without a percentage when any task's progress is unknown.")
        activity.addWidget(self.activity_btn)
        activity.addWidget(self.activity_bar)
        lay.addWidget(self.activity_box)
        self.activity_box.hide()
        foot = QVBoxLayout()
        foot.setContentsMargins(Space.L, 0, Space.L, 0)
        foot.setSpacing(Space.XXS)
        self.foot_label = text("Saved so far", Type.FOOTNOTE, secondary=True)
        self.foot_value = text("", Type.TITLE3, bold=True)
        foot.addWidget(self.foot_label)
        foot.addWidget(self.foot_value)
        self.update_btn = QPushButton()
        self.update_btn.setObjectName("updateLink")
        self.update_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.update_btn.setFlat(True)
        self.update_btn.hide()
        foot.addWidget(self.update_btn, 0, Qt.AlignmentFlag.AlignLeft)
        foot.addSpacing(Space.XS)
        self.support_btn = QPushButton("Support Wick")
        self.support_btn.setObjectName("supportLink")
        self.support_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.support_btn.setFlat(True)
        self.support_btn.setToolTip("Star Wick on GitHub or donate on Ko-fi")
        self.support_btn.setAccessibleName("Support Wick")
        foot.addWidget(self.support_btn, 0, Qt.AlignmentFlag.AlignLeft)
        lay.addLayout(foot)
        self._saved: str | None = None
        self._tasks: list[Any] = []
        self._update_foot()
        self.refresh()

    def refresh(self) -> None:
        from .main_window import app_icon

        self.logo.setPixmap(app_icon().pixmap(Size.ICON_M + 4, Size.ICON_M + 4))
        self.support_btn.setIcon(icon("heart", None, Size.ICON_S))
        for i, (_label, name, _s) in enumerate(self.items):
            self.list.item(i).setIcon(icon(name, None, Size.ICON_M))

    def set_compact(self, compact: bool) -> None:
        if compact == self.compact:
            return
        self.compact = compact
        self.setFixedWidth(Size.SIDEBAR_COMPACT_W if compact else Size.SIDEBAR_W)
        self.brand_name.setVisible(not compact)
        self.support_btn.setText("" if compact else "Support Wick")
        self.brand.setContentsMargins(*self._brand_margins(compact))
        self._update_foot()
        self.set_activity(self._tasks)          # ("3 tasks running" or just "3")
        for i, (label, _icon, _s) in enumerate(self.items):
            self.list.item(i).setText("" if compact else label)

    def _brand_margins(self, compact: bool) -> tuple[int, int, int, int]:
        return (Space.L + (Space.XS if compact else 0), 0, Space.L, 0 if self._in_title_bar else Space.S)

    def set_update(self, version: str | None, security: bool = False) -> None:
        """Show (or hide, with None) that a newer version is available."""
        if not version:
            self.update_btn.hide()
            return
        short = "Security update available" if security else "Update available"
        label = f"Version {version} is available" + (" with security fixes" if security else "")
        self.update_btn.setText("Update" if self.compact else short)
        self.update_btn.setToolTip(label + ". Click for details.")
        self.update_btn.setAccessibleName(label)
        self.update_btn.show()

    def set_saved(self, value: str | None) -> None:
        """Total saved; None hides the footer until something has actually been saved."""
        self._saved = value
        self.foot_value.setText(value or "")
        self.foot_value.setAccessibleName(f"Saved so far: {value}" if value else "")
        self._update_foot()

    def set_activity(self, tasks) -> None:
        from ..activity import overall

        self._tasks = list(tasks)
        self.activity_box.setVisible(bool(tasks))
        if not tasks:
            return
        self.activity_btn.setText(str(len(tasks)) if self.compact else
                                 f"{plural(len(tasks), 'task')} running")
        description = "\n".join(f"{t.name}: {t.stage}" for t in tasks)
        self.activity_box.setToolTip(description)
        self.activity_btn.setAccessibleDescription(description)
        fraction, paused = overall(tasks)
        self.activity_bar.setRange(0, 0 if fraction is None else 1000)
        if fraction is not None:
            self.activity_bar.setValue(int(fraction * 1000))
        self.activity_bar.set_paused(paused)

    def _update_foot(self) -> None:
        show = bool(getattr(self, "_saved", None)) and not self.compact
        self.foot_label.setVisible(show)
        self.foot_value.setVisible(show)


# ---------------------------------------------------------------- table header

