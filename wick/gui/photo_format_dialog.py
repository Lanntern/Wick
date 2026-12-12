"""The question asked the first time pictures are compressed: JPEG XL or WebP? (wick/photo_format.py)"""

from __future__ import annotations

from PySide6.QtWidgets import QButtonGroup, QDialog, QGridLayout, QRadioButton

from .. import photo_format
from ..compat import jxl_viewable_here
from .dialogs import dialog_buttons, dialog_layout
from .style import Space, Type
from .widgets import Card, text


class PhotoFormatDialog(QDialog):
    """``choice()`` after it closes: the answer (the suggestion if it was closed without one)."""

    def __init__(self, parent=None, viewable_here: bool | None = None):
        super().__init__(parent)
        viewable = jxl_viewable_here() if viewable_here is None else viewable_here
        self.suggested = photo_format.suggest(viewable)
        lay = dialog_layout(self, "Which format for your pictures?",
                            "Wick saves compressed pictures in a newer format than JPEG or PNG. You can change this "
                            "later in the compression options.")

        table = Card(padding=Space.M, spacing=Space.S)
        table.setAccessibleName("JPEG XL and WebP compared")
        grid = QGridLayout()
        grid.setHorizontalSpacing(Space.L)
        grid.setVerticalSpacing(Space.XS)
        grid.addWidget(text("JPEG XL", Type.BODY, bold=True), 0, 1)
        grid.addWidget(text("WebP", Type.BODY, bold=True), 0, 2)
        for row, (what, jxl, webp) in enumerate(photo_format.COMPARISON, start=1):
            grid.addWidget(text(what, Type.FOOTNOTE, secondary=True), row, 0)
            grid.addWidget(text(jxl, Type.FOOTNOTE), row, 1)
            grid.addWidget(text(webp, Type.FOOTNOTE), row, 2)
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(2, 1)
        table.lay.addLayout(grid)
        lay.addWidget(table)

        self.group = QButtonGroup(self)
        for c in photo_format.CHOICES:
            radio = QRadioButton(c.title)
            radio.setAccessibleDescription(c.about)
            radio.setProperty("choice", c.key)
            self.group.addButton(radio)
            lay.addWidget(radio)
            about = c.about
            if c.key == "jxl" and viewable is not None:
                about += (" This computer's photo viewer shows them." if viewable else
                          " This computer's photo viewer can't show them.")
            if c.key == self.suggested:
                about += " Suggested for this computer."
            note = text(about, Type.FOOTNOTE, secondary=True, wrap=True)
            note.setContentsMargins(Space.XL, 0, 0, Space.XS)
            lay.addWidget(note)
            radio.setChecked(c.key == self.suggested)
        lay.addLayout(dialog_buttons(self, primary=("Use This", self.accept), cancel=None))
        self.setMinimumWidth(Space.XXL * 14)

    def choice(self) -> str:
        checked = self.group.checkedButton()
        return str(checked.property("choice")) if checked is not None else self.suggested


__all__ = ["PhotoFormatDialog"]
