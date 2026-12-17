"""Convert with one file listed: the file itself, large, and what it becomes, the way online converters show it
(a preview, its name and details, "Convert to" and the Convert button), instead of a one-row table.

The format chosen here is this file's own (as the list's context menu would set it): the page's choices stay
what files get by default.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QComboBox, QHBoxLayout, QLabel, QVBoxLayout

from ..formats import AUDIO, KIND_LABEL, PICTURE, VIDEO, human
from ..scanner import FileEntry
from .controls import STATUS_ROLE
from .style import Radius, Size, Space, Type, icon_pixmap, tokens
from .thumbs import ThumbnailCache
from .widgets import Card, ElidedLabel, button, text

if TYPE_CHECKING:
    from .convert_tab import ConvertTab

PREVIEW = 168                 # the preview's side, in logical pixels


def details(e: FileEntry) -> str:
    """"PNG · 800 × 600 · 4.8 KB", "MP4 video · 1920 × 1080 · 2:14 · 85 MB"."""
    kind = e.path.suffix[1:].upper() if e.kind == PICTURE else KIND_LABEL.get(e.kind, e.kind)
    parts = [kind or e.path.suffix[1:].upper()]
    if e.image is not None and e.image.width:
        parts.append(f"{e.image.width:,} × {e.image.height:,}")
    if e.video is not None and e.video.width:
        parts.append(f"{e.video.width:,} × {e.video.height:,}")
    media = e.video or e.audio
    seconds = media.duration if media is not None else 0
    if seconds:
        seconds = int(round(seconds))
        parts.append(f"{seconds // 3600}:{seconds // 60 % 60:02}:{seconds % 60:02}" if seconds >= 3600
                     else f"{seconds // 60}:{seconds % 60:02}")
    parts.append(human(e.size))
    return " · ".join(parts)


class SingleFile(Card):
    def __init__(self, page: ConvertTab) -> None:
        super().__init__(padding=Space.XL, spacing=Space.L)
        self.page = page
        self.entry: FileEntry | None = None
        self.setAccessibleName("The file to convert")
        row = QHBoxLayout()
        row.setSpacing(Space.XL)
        self.preview = QLabel()
        self.preview.setFixedSize(PREVIEW, PREVIEW)
        self.preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.preview.setObjectName("singlePreview")
        row.addWidget(self.preview, 0, Qt.AlignmentFlag.AlignTop)

        side = QVBoxLayout()
        side.setSpacing(Space.S)
        self.name = ElidedLabel("", Type.TITLE2, bold=True)
        self.details = text("", Type.BODY, secondary=True)
        side.addWidget(self.name)
        side.addWidget(self.details)
        side.addSpacing(Space.M)
        choose = QHBoxLayout()
        choose.setSpacing(Space.S)
        to = text("Convert to", Type.HEADLINE, bold=True)
        self.target = QComboBox()
        self.target.setAccessibleName("Convert to")
        self.target.setPlaceholderText("Choose a format")
        self.target.setMinimumWidth(Space.XXL * 7)
        to.setBuddy(self.target)
        self.target.activated.connect(self._chosen)
        self.go = button("Convert", "primary", "convert", "", "Ctrl+Enter")
        self.go.clicked.connect(self._convert)
        self.more = button("", "", "ellipsis", "More for this file: website icons, trim, rotate, settings…")
        self.more.setAccessibleName("More")
        self.more.clicked.connect(self._menu)
        for w in (to, self.target, self.go, self.more):
            choose.addWidget(w)
        choose.addStretch(1)
        side.addLayout(choose)
        self.status = text("", Type.BODY, secondary=True, wrap=True)
        side.addWidget(self.status)
        self.result = button("Show Result", "", "folder")
        self.result.clicked.connect(self._show_result)
        self.result.hide()
        result_row = QHBoxLayout()
        result_row.addWidget(self.result)
        result_row.addStretch(1)
        side.addLayout(result_row)
        side.addStretch(1)
        row.addLayout(side, 1)
        self.lay.addLayout(row)

        self.thumbs = ThumbnailCache(self)
        self.thumbs.ready.connect(lambda _key: self._show_preview())

    # ----- what it shows
    def show_entry(self, e: FileEntry) -> None:
        new = e is not self.entry
        self.entry = e
        if new:
            self.name.setText(e.path.name)
            self.name.setToolTip(str(e.path))
            self.details.setText(details(e))
            self._show_preview()
        self.refresh()

    def _show_preview(self) -> None:
        e = self.entry
        if e is None:
            return
        dpr = self.devicePixelRatioF()
        pm = None
        if e.kind not in (AUDIO,):
            pm = self.thumbs.get(e.path, e.kind, dpr)
        t = tokens()
        self.preview.setStyleSheet(f"#singlePreview {{ background: {t.canvas}; border-radius: {Radius.CARD}px; }}")
        if pm is not None:
            side = int(PREVIEW * dpr) - int(Space.M * 2 * dpr)
            scaled = pm.scaled(side, side, Qt.AspectRatioMode.KeepAspectRatio,
                               Qt.TransformationMode.SmoothTransformation)
            scaled.setDevicePixelRatio(dpr)
            self.preview.setPixmap(scaled)
        else:
            name = "play" if e.kind in (VIDEO, AUDIO) else "files"
            self.preview.setPixmap(icon_pixmap(name, t.text3, Size.ICON_L * 2))

    def refresh(self) -> None:
        """The format, status and buttons, from the page (after any change there)."""
        e = self.entry
        if e is None:
            return
        page = self.page
        field, targets = page.targets_for([e])
        current = getattr(page.opts_for(e), field, None) if field else None
        self.target.blockSignals(True)
        self.target.clear()
        for key, spec in targets.items():
            self.target.addItem(spec[0], key)
        index = self.target.findData(current)
        self.target.setCurrentIndex(index)            # (-1: "Choose a format")
        self.target.blockSignals(False)
        self.target.setEnabled(bool(targets) and not page.busy())
        item = page.rows.get(id(e))
        state = item.data(page.STATUS_COL, STATUS_ROLE) if item is not None else ""
        message = item.text(page.STATUS_COL) if item is not None else ""
        if state == "ready":
            message = f"Ready to convert to {self.target.currentText()}." if index >= 0 else "Ready to convert."
        elif state == "excluded" and message.startswith("Already ") and targets:
            message = f"It's already {message[len('Already '):]}. Choose a format to convert it to."
        self.status.setText(message)
        self.go.setEnabled(page.run_btn.isEnabled())
        self.more.setEnabled(not page.busy())
        self.result.setVisible(state == "done" and bool(page.result_of(e)))

    # ----- actions
    def _chosen(self, _index: int) -> None:
        e, key = self.entry, self.target.currentData()
        if e is None or key is None:
            return
        field, _targets = self.page.targets_for([e])
        self.page.choose_format(e, field, key)

    def _convert(self) -> None:
        page = self.page
        page.start(confirm=page.settings().output_mode == "replace")

    def _menu(self) -> None:
        e = self.entry
        if e is not None:
            self.page.single_menu(e, self.more)

    def _show_result(self) -> None:
        from .file_model import open_in_file_manager_many

        out = self.page.result_of(self.entry) if self.entry is not None else ""
        if out:
            open_in_file_manager_many([Path(out)])


__all__ = ["SingleFile", "details", "PREVIEW"]
