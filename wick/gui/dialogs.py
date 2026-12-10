"""Consistent alert dialogs: app icon, readable width, a clear primary action."""

from __future__ import annotations

from typing import Any

from PySide6.QtWidgets import QDialog, QHBoxLayout, QLabel, QLineEdit, QMessageBox, QPushButton, QVBoxLayout, QWidget

from .. import APP_NAME
from ..log import diagnostics
from .style import Size, Space, Type
from .widgets import button, text

DIALOG_TEXT_WIDTH = Space.XXL * 12   # 384 px: comfortable line length


def _role(button, name: str) -> None:
    """Give a dialog button a style role (re-polish: Qt styled it before the name was set)."""
    button.setObjectName(name)
    button.style().unpolish(button)
    button.style().polish(button)


def _box(parent: QWidget | None, text: str, info: str = "") -> QMessageBox:
    from .main_window import app_icon

    box = QMessageBox(parent)
    box.setWindowTitle(APP_NAME)
    box.setIconPixmap(app_icon().pixmap(Size.ICON_L, Size.ICON_L))
    box.setText(text)
    if info:
        box.setInformativeText(info)
    for lab in box.findChildren(QLabel):
        if lab.objectName() in ("qt_msgbox_label", "qt_msgbox_informativelabel"):
            lab.setMinimumWidth(DIALOG_TEXT_WIDTH)
            lab.setMaximumWidth(int(DIALOG_TEXT_WIDTH * 1.4))
            lab.setWordWrap(True)
    return box


def ask(parent: QWidget | None, text: str, info: str = "", action: str = "OK", destructive: bool = False) -> bool:
    """Confirm an action. The action button is the default (Enter); Esc cancels."""
    box = _box(parent, text, info)
    cancel = box.addButton("Cancel", QMessageBox.ButtonRole.RejectRole)
    go = box.addButton(action, QMessageBox.ButtonRole.DestructiveRole if destructive else QMessageBox.ButtonRole.AcceptRole)
    _role(go, "danger" if destructive else "primary")
    box.setDefaultButton(go)
    box.setEscapeButton(cancel)
    box.exec()
    return box.clickedButton() is go


def choose(parent: QWidget | None, text: str, info: str, default: str, other: str) -> bool:
    """A message with a default button and one other choice. True when ``other`` was chosen."""
    box = _box(parent, text, info)
    alt = box.addButton(other, QMessageBox.ButtonRole.ActionRole)
    _role(alt, "")
    ok = box.addButton(default, QMessageBox.ButtonRole.AcceptRole)
    _role(ok, "primary")
    box.setDefaultButton(ok)
    box.setEscapeButton(ok)
    box.exec()
    return box.clickedButton() is alt


def inform(parent: QWidget | None, text: str, info: str = "") -> None:
    box = _box(parent, text, info)
    ok = box.addButton("OK", QMessageBox.ButtonRole.AcceptRole)
    _role(ok, "primary")
    box.setDefaultButton(ok)
    box.exec()


def report_problem(parent: QWidget | None) -> None:
    """Copy the diagnostics (versions, the last crash record, recent log lines) and open the bug report form."""
    from PySide6.QtCore import QUrl
    from PySide6.QtGui import QDesktopServices, QGuiApplication

    from ..updates import REPO

    QGuiApplication.clipboard().setText(diagnostics())
    QDesktopServices.openUrl(QUrl(f"https://github.com/{REPO}/issues/new?template=bug_report.yml"))
    inform(parent, "The bug report form is opening in your browser",
           "The diagnostics are copied. Paste them into the form's Diagnostics box, but check them first, as they "
           "can include file names.")

# ---------------------------------------------------------------- dialogs


def dialog_layout(dialog: QWidget, heading: str, intro: str = "") -> QVBoxLayout:
    """Every dialog's frame: the standard margins and spacing, a heading, and an optional line saying what the
    dialog is for. Returns the layout to add the dialog's content to. The heading is also the window's title,
    unless the dialog set its own."""
    if not dialog.windowTitle():
        dialog.setWindowTitle(heading)
    lay = QVBoxLayout(dialog)
    lay.setContentsMargins(Space.XL, Space.XL, Space.XL, Space.XL)
    lay.setSpacing(Space.L)
    lay.addWidget(text(heading, Type.TITLE3, bold=True, wrap=True))
    if intro:
        lay.addWidget(text(intro, Type.BODY, secondary=True, wrap=True))
    return lay


def primary_button(dialog: QWidget) -> QPushButton:
    """The main action dialog_buttons put in ``dialog``'s button row."""
    for b in dialog.findChildren(QPushButton):
        if b.property("dialogPrimary"):
            return b
    raise LookupError("this dialog has no main action")


def dialog_buttons(
    dialog, primary: tuple[str, object] | None = None, cancel: str | None = "Cancel", left: tuple[Any, ...] = ()
) -> QHBoxLayout:
    """Every dialog's button row: extra actions on the left; then, on the right, the main action (styled as the
    primary button, Enter) and Cancel (Esc), in Windows' order. ``primary``: (label, slot); a label naming the
    action ("Save Folders"), not "OK"."""
    row = QHBoxLayout()
    row.setSpacing(Space.S)
    for w in left:
        row.addWidget(w)
    row.addStretch(1)
    if primary is not None:
        label, slot = primary
        go = button(label, "primary")
        go.setDefault(True)
        go.clicked.connect(slot)
        row.addWidget(go)
        go.setProperty("dialogPrimary", True)        # (found again by primary_button)
    if cancel:
        stop = button(cancel)
        stop.setAutoDefault(False)
        stop.clicked.connect(dialog.reject)
        row.addWidget(stop)
    return row


def ask_text(parent: QWidget | None, heading: str, intro: str, action: str, placeholder: str = "") -> str | None:
    """Ask for one line of text in a dialog like Wick's others (not Qt's plain input box). The action button
    stays off until something is typed. Returns the text without surrounding spaces, or None when cancelled."""
    dialog = QDialog(parent)
    lay = dialog_layout(dialog, heading, intro)
    field = QLineEdit()
    field.setPlaceholderText(placeholder)
    field.setAccessibleName(heading)
    field.setMinimumWidth(DIALOG_TEXT_WIDTH)
    lay.addWidget(field)
    lay.addLayout(dialog_buttons(dialog, primary=(action, dialog.accept)))
    go = primary_button(dialog)
    go.setEnabled(False)
    field.textChanged.connect(lambda value: go.setEnabled(bool(value.strip())))
    if dialog.exec() != QDialog.DialogCode.Accepted:
        return None
    return field.text().strip() or None
