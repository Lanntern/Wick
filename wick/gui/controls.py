"""Interactive controls: the drop zone, help tips and popovers, switches, the progress bar and status column, and
the size input. Sizes, spacing and colors come only from style.py scales."""

from __future__ import annotations

from PySide6.QtCore import QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QDoubleValidator, QFont, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (
    QAbstractButton,
    QApplication,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QVBoxLayout,
    QWidget,
)

from .style import Radius, Size, Space, Type, hide_tip, icon_pixmap, keyboard_focus, text_scale, tokens, ui_font
from .widgets import (
    button,
    hbox,
    text,
)

# ---------------------------------------------------------------- drop zone


class DropZone(QFrame):
    """The empty state: a large dashed target with the two ways to add files."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMinimumHeight(260)
        self.hover = False
        lay = QVBoxLayout(self)
        lay.setContentsMargins(Space.XXL, Space.XXL, Space.XXL, Space.XXL)
        lay.setSpacing(Space.M)
        lay.addStretch(1)
        self.icon = QLabel()
        self.icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(self.icon)
        self.title = text("Drop photos, videos, music, documents or folders here", Type.TITLE2, bold=True, wrap=True)
        self.title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.sub = text(
            "JPEG, PNG, HEIC, AVIF and other pictures, common video and audio formats, PDFs and Office files.",
            Type.BODY,
            secondary=True,
            wrap=True,
        )
        self.sub.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(self.title)
        lay.addWidget(self.sub)
        self.add_folder = button("Choose Folder…", "primary", "folder", "", "Ctrl+Shift+O")
        self.add_files = button("Choose Files…", "", "files", "", "Ctrl+O")
        lay.addLayout(hbox(None, self.add_files, self.add_folder, None, spacing=Space.M))
        lay.addStretch(1)
        self.setAccessibleName("Drop area")
        self.setAccessibleDescription("Drop files or folders here, or use the Choose buttons")
        self.refresh()

    def refresh(self) -> None:
        self.icon.setPixmap(icon_pixmap("drop", tokens().accent_text, Size.ICON_L, stroke=1.4))

    def set_hover(self, on: bool) -> None:
        self.hover = on
        self.update()

    def paintEvent(self, _e) -> None:
        t = tokens()
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        r = QRectF(self.rect()).adjusted(1.5, 1.5, -1.5, -1.5)
        p.setBrush(QColor(t.accent_soft if self.hover else t.card))
        pen = QPen(QColor(t.accent if self.hover else t.control_border), 1.5, Qt.PenStyle.DashLine)
        pen.setDashPattern([4, 4])
        p.setPen(pen)
        p.drawRoundedRect(r, Radius.LARGE, Radius.LARGE)


# ---------------------------------------------------------------- info button


class InfoPopover(QWidget):
    """A small card that points at what it explains (Fluent's info popover). Opened by a click or the keyboard
    it stays until you click elsewhere or press Esc; opened by hovering (``sticky=False``) it takes no focus and
    its owner closes it when the pointer leaves. Text wraps at a comfortable reading width."""

    BEAK = 7  # the arrow's height
    SHADOW = 10  # room around the card for its shadow

    def __init__(self, body: str, title: str = "", parent=None, sticky: bool = True):
        kind = Qt.WindowType.Popup if sticky else Qt.WindowType.ToolTip
        super().__init__(parent, kind | Qt.WindowType.FramelessWindowHint | Qt.WindowType.NoDropShadowWindowHint)
        self.sticky = sticky
        if not sticky:
            self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)  # hovering mustn't take the keyboard focus
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(
            Qt.WidgetAttribute.WA_NoMouseReplay
        )  # clicking the "?" again closes it, rather than reopening it
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setAccessibleName(title or "More information")
        self.below = True  # the card is below its anchor (arrow at the top)
        self._beak_x = 0.0
        lay = self._lay = QVBoxLayout(self)
        lay.setSpacing(Space.XS)
        if title:
            lay.addWidget(text(title, Type.BODY, bold=True))
        self.body = text(body, Type.FOOTNOTE, wrap=True)
        self.body.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        lay.addWidget(self.body)
        self._width = int(Space.XXL * 10 * text_scale())  # ~ 50-60 characters a line

    def _margins(self) -> None:
        pad, sh = Space.M, self.SHADOW
        top = sh + pad + (self.BEAK if self.below else 0)
        bottom = sh + pad + (0 if self.below else self.BEAK)
        self._lay.setContentsMargins(sh + pad, top, sh + pad, bottom)

    def _fade_in(self) -> None:
        """Appear with the same short fade as tooltips."""
        from PySide6.QtCore import QPropertyAnimation

        self.setWindowOpacity(0.0)
        self.show()
        self._fade = QPropertyAnimation(self, b"windowOpacity", self)
        self._fade.setDuration(110)
        self._fade.setStartValue(0.0)
        self._fade.setEndValue(1.0)
        self._fade.start()

    def show_at(self, anchor: QWidget) -> None:
        """Open next to ``anchor``: below it if there's room on screen, else above; kept on screen sideways."""
        from PySide6.QtCore import QPoint

        screen = (anchor.screen() or QApplication.primaryScreen()).availableGeometry()
        a_top = anchor.mapToGlobal(QPoint(0, 0))
        centre_x = a_top.x() + anchor.width() / 2
        for below in (True, False):
            self.below = below
            self._margins()
            self.setFixedWidth(self._width)
            self._lay.activate()
            h = self._lay.totalHeightForWidth(self._width)
            y = (
                a_top.y() + anchor.height() + Space.XXS - self.SHADOW
                if below
                else a_top.y() - h - Space.XXS + self.SHADOW
            )
            if (below and y + h <= screen.bottom()) or (not below and y >= screen.top()):
                break
        self.setFixedHeight(h)
        x = int(centre_x - self._width / 2)
        x = max(screen.left() - self.SHADOW, min(x, screen.right() - self._width + self.SHADOW))
        self._beak_x = centre_x - x
        self.move(x, int(y))
        self._fade_in()
        if self.sticky:
            self.setFocus(Qt.FocusReason.PopupFocusReason)

    def _shape(self) -> QPainterPath:
        sh, b = self.SHADOW, self.BEAK
        card = QRectF(sh, sh + (b if self.below else 0), self.width() - 2 * sh, self.height() - 2 * sh - b)
        path = QPainterPath()
        path.addRoundedRect(card, Radius.CONTROL, Radius.CONTROL)
        bx = max(card.left() + Radius.CONTROL + b, min(self._beak_x, card.right() - Radius.CONTROL - b))
        beak = QPainterPath()
        if self.below:
            beak.moveTo(bx - b, card.top() + 1)
            beak.lineTo(bx, card.top() - b)
            beak.lineTo(bx + b, card.top() + 1)
        else:
            beak.moveTo(bx - b, card.bottom() - 1)
            beak.lineTo(bx, card.bottom() + b)
            beak.lineTo(bx + b, card.bottom() - 1)
        beak.closeSubpath()
        return path.united(beak)

    def paintEvent(self, _e) -> None:  # noqa: N802
        t = tokens()
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        shape = self._shape()
        for i in range(self.SHADOW, 0, -2):  # a soft shadow: widening, fading outlines
            c = QColor(0, 0, 0, int((0.18 if t.dark else 0.06) * 255 * (1 - i / (self.SHADOW + 1)) / 2))
            p.setPen(QPen(c, i * 2))
            p.drawPath(shape.translated(0, 2))
        p.setPen(QPen(QColor(t.border), 1))
        p.setBrush(QColor(t.card))
        p.drawPath(shape)


class HelpTip(QAbstractButton):
    """A small "?" beside a setting. Hover over it for the explanation in a popover; click it (or press Enter or
    Space) to keep the popover open."""

    HOVER_DELAY_MS = 250  # long enough that passing over the "?" doesn't flash a card

    SIZE = 18

    def __init__(self, help_text: str, title: str = "", parent=None):
        super().__init__(parent)
        self.help_text, self.title = help_text, title
        self.setFixedSize(self.SIZE, self.SIZE)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAccessibleName(f"More information: {title}" if title else "More information")
        self.setAccessibleDescription(help_text)
        self.clicked.connect(lambda: self.open(sticky=True))  # (clicked passes a bool)
        self._popover: InfoPopover | None = None
        from PySide6.QtCore import QTimer

        self._hover_timer = QTimer(self, singleShot=True, interval=self.HOVER_DELAY_MS)
        self._hover_timer.timeout.connect(lambda: self.open(sticky=False))

    def open(self, sticky: bool = True) -> None:

        self._hover_timer.stop()
        if self._popover is not None and self.is_open():
            if not sticky or self._popover.sticky:
                return
            self._popover.close()  # a click on a hovered "?" keeps the card: reopen it as sticky
        hide_tip()
        pop = InfoPopover(self.help_text, self.title, self.window(), sticky=sticky)
        pop.destroyed.connect(lambda *_: self.update())
        self._popover = pop
        pop.show_at(self)
        self.update()

    def enterEvent(self, e) -> None:  # noqa: N802
        super().enterEvent(e)
        if not self.is_open():
            self._hover_timer.start()

    def leaveEvent(self, e) -> None:  # noqa: N802
        super().leaveEvent(e)
        self._hover_timer.stop()
        if self._popover is not None and self.is_open() and not self._popover.sticky:
            self._popover.close()

    def is_open(self) -> bool:
        try:
            return self._popover is not None and self._popover.isVisible()
        except RuntimeError:  # (deleted on close)
            return False

    def keyPressEvent(self, e) -> None:  # noqa: N802
        if e.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self.click()
            return
        super().keyPressEvent(e)

    def sizeHint(self) -> QSize:  # noqa: N802
        return QSize(self.SIZE, self.SIZE)

    def paintEvent(self, _e) -> None:  # noqa: N802
        t = tokens()
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        active = self.underMouse() or keyboard_focus(self) or self.is_open()
        color = QColor(t.accent if active else t.text2)
        r = QRectF(self.rect()).adjusted(1, 1, -1, -1)
        if self.is_open():
            fill = QColor(t.accent)
            fill.setAlphaF(0.12)
            p.setBrush(fill)
        else:
            p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(QColor(t.accent) if active else QColor(t.separator), 2 if keyboard_focus(self) else 1))
        p.drawEllipse(r)
        p.setPen(color)
        p.setFont(ui_font(Type.FOOTNOTE, QFont.Weight.DemiBold))
        p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "?")


# ---------------------------------------------------------------- toggle switch


class ToggleSwitch(QAbstractButton):
    """An on/off switch. A real checkable button: Space toggles, screen readers see its state."""

    def __init__(self, accessible_name: str, parent=None):
        super().__init__(parent)
        self.setCheckable(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAccessibleName(accessible_name)
        self.setToolTip(accessible_name)

    def sizeHint(self) -> QSize:
        return QSize(Space.XL * 2 - Space.S, Space.XL + 2)

    def paintEvent(self, _e) -> None:
        t = tokens()
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        w, h = self.width(), self.height()
        th = Space.XL - 2
        track = QRectF(2, (h - th) / 2, min(w - 4, th * 1.75), th)
        on = self.isChecked()
        color = QColor(t.accent if on else t.control_border)
        if not self.isEnabled():
            color = QColor(t.neutral_soft)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(color)
        p.drawRoundedRect(track, th / 2, th / 2)
        knob = th - 4
        x = track.right() - knob - 2 if on else track.left() + 2
        p.setBrush(QColor("#FFFFFF"))
        p.drawEllipse(QRectF(x, track.top() + 2, knob, knob))
        if keyboard_focus(self):
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(QColor(t.accent), 2))
            p.drawRoundedRect(track.adjusted(-2, -2, 2, 2), th / 2 + 2, th / 2 + 2)


# ---------------------------------------------------------------- status pill

STATUS_ROLE = Qt.ItemDataRole.UserRole + 10  # "done" | "failed" | "skipped" | "running" | "ready" | "excluded"
PROGRESS_ROLE = Qt.ItemDataRole.UserRole + 11  # 0..1 while running


class StatusDelegate(QStyledItemDelegate):
    """Draws the Status column as a colored pill with a symbol (color is never the only cue)."""

    _SYMBOL = {
        "done": "check",
        "failed": "xmark",
        "skipped": "minus",
        "running": "bolt",
        "ready": None,
        "excluded": "minus",
        "high": None,
        "medium": None,
        "low": None,
    }

    def paint(self, p: QPainter, option: QStyleOptionViewItem, index) -> None:
        kind = index.data(STATUS_ROLE)
        if not kind:
            return super().paint(p, option, index)
        t = tokens()
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        style = opt.widget.style() if opt.widget else None
        txt = opt.text
        opt.text = ""
        if style:
            style.drawControl(QStyle.ControlElement.CE_ItemViewItem, opt, p, opt.widget)  # selection background
        fg, bg = {
            "done": (t.success, t.success_soft),
            "failed": (t.danger, t.danger_soft),
            "running": (t.accent_text, t.accent_soft),
            "skipped": (t.text2, t.neutral_soft),
            "excluded": (t.text2, t.neutral_soft),
            "ready": (t.text2, t.neutral_soft),
            "high": (t.success, t.success_soft),
            "medium": (t.accent_text, t.accent_soft),
            "low": (t.text2, t.neutral_soft),
        }.get(kind, (t.text2, t.neutral_soft))  # an unknown kind must not break painting the list
        p.save()
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        font = ui_font(
            Type.FOOTNOTE,
            QFont.Weight.DemiBold if kind in ("done", "failed", "running", "high") else QFont.Weight.Normal,
        )
        p.setFont(font)
        fm = p.fontMetrics()
        rect = option.rect.adjusted(Space.S, Space.XS + 2, -Space.S, -(Space.XS + 2))
        symbol = self._SYMBOL[kind]
        icon_w = Size.ICON_S - 4 if symbol else -Space.XS
        max_text = rect.width() - icon_w - Space.S * 2 - Space.XS
        shown = fm.elidedText(txt, Qt.TextElideMode.ElideRight, max(0, max_text))
        pill_w = min(rect.width(), fm.horizontalAdvance(shown) + icon_w + Space.S * 2 + Space.XS)
        pill = QRectF(rect.left(), rect.top(), pill_w, rect.height())
        path = QPainterPath()
        path.addRoundedRect(pill, pill.height() / 2, pill.height() / 2)
        p.fillPath(path, QColor(bg))
        frac = index.data(PROGRESS_ROLE)
        if kind == "running" and frac:
            p.save()
            p.setClipPath(path)
            p.fillRect(
                QRectF(pill.left(), pill.top(), pill.width() * float(frac), pill.height()),
                QColor(t.accent if not t.dark else t.accent_soft).lighter(170 if not t.dark else 130),
            )
            p.restore()
        if symbol:
            pm = icon_pixmap(symbol, fg, icon_w, stroke=2.4)
            p.drawPixmap(int(pill.left() + Space.S), int(pill.center().y() - icon_w / 2), pm)
        p.setPen(QColor(fg))
        p.drawText(
            QRectF(pill.left() + Space.S + icon_w + Space.XS, pill.top(), max_text + 2, pill.height()),
            Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
            shown,
        )
        p.restore()

    def sizeHint(self, option, index) -> QSize:
        s = super().sizeHint(option, index)
        return QSize(s.width() + Space.XXL, Size.ROW)


# ---------------------------------------------------------------- sidebar


# ---------------------------------------------------------------- progress


class ProgressBar(QProgressBar):
    """A thin bar drawn here rather than by the style: the fill is clipped to the rounded track, so its ends stay
    round at any value (a styled chunk turns square when it's shorter than its corner radius). With no known
    total it shows a segment gliding along, timed by the clock so it never stutters."""

    def __init__(self, parent=None):
        super().__init__(parent)
        from PySide6.QtCore import QElapsedTimer, QTimer

        self.setTextVisible(False)
        self.setFixedHeight(Space.XS + 2)
        self._clock = QElapsedTimer()
        self._clock.start()
        self._paused_at: int | None = None
        self._paused_ms = 0
        self._tick = QTimer(self, interval=16, timerType=Qt.TimerType.PreciseTimer)
        self._tick.timeout.connect(self.update)

    def _busy(self) -> bool:
        return self.maximum() == self.minimum() == 0

    def showEvent(self, e) -> None:  # noqa: N802
        super().showEvent(e)
        self._sync_timer()

    def hideEvent(self, e) -> None:  # noqa: N802
        super().hideEvent(e)
        self._tick.stop()

    def setRange(self, lo: int, hi: int) -> None:  # noqa: N802
        super().setRange(lo, hi)
        self._sync_timer()

    def setMaximum(self, hi: int) -> None:  # noqa: N802
        super().setMaximum(hi)
        self._sync_timer()

    def _sync_timer(self) -> None:
        if self._busy() and self.isVisible() and self._paused_at is None:
            self._tick.start()
        else:
            self._tick.stop()

    def set_paused(self, paused: bool) -> None:
        if paused and self._paused_at is None:
            self._paused_at = self._clock.elapsed()
        elif not paused and self._paused_at is not None:
            self._paused_ms += self._clock.elapsed() - self._paused_at
            self._paused_at = None
        self._sync_timer()
        self.update()

    def paintEvent(self, _e) -> None:  # noqa: N802
        t = tokens()
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        r = QRectF(self.rect())
        radius = r.height() / 2
        track = QPainterPath()
        track.addRoundedRect(r, radius, radius)
        p.fillPath(track, QColor(t.neutral_soft))
        p.setClipPath(track)
        if self._busy():
            span = r.width() * 0.3
            elapsed = self._clock.elapsed() if self._paused_at is None else self._paused_at
            phase = ((elapsed - self._paused_ms) % 1400) / 1400  # one pass every 1.4 s
            x = -span + (r.width() + span) * phase
            fill = QRectF(x, 0, span, r.height())
        else:
            total = self.maximum() - self.minimum()
            frac = (self.value() - self.minimum()) / total if total > 0 else 0.0
            w = r.width() * max(0.0, min(1.0, frac))
            fill = QRectF(0, 0, max(w, r.height()) if w > 0 else 0, r.height())  # (at least a round dot)
        if fill.width() > 0:
            pill = QPainterPath()
            pill.addRoundedRect(fill, radius, radius)
            p.fillPath(pill, QColor(t.accent))


class SizeInput(QWidget):
    """A file size: a number you type or pick (common values in its list) and a unit (KB, MB, GB). ``changed``
    gives the size in bytes."""

    changed = Signal(int)
    UNITS = (("KB", 1024), ("MB", 1024**2), ("GB", 1024**3))

    def __init__(self, size: int = 0, presets: tuple[float, ...] = (0, 1, 10, 50, 100, 250, 500), parent=None):
        super().__init__(parent)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(Space.S)
        self.number = QComboBox()
        self.number.setEditable(True)
        self.number.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        for v in presets:
            self.number.addItem(f"{v:g}")
        validator = QDoubleValidator(0, 1_000_000, 2, self.number)
        validator.setNotation(QDoubleValidator.Notation.StandardNotation)
        self.number.setValidator(validator)
        self.number.setMinimumContentsLength(5)
        self.unit = QComboBox()
        for name, _factor in self.UNITS:
            self.unit.addItem(name)
        lay.addWidget(self.number)
        lay.addWidget(self.unit)
        self.setFocusProxy(self.number)
        self.setAccessibleName("Size")
        self.set_bytes(size)
        self.number.editTextChanged.connect(lambda _t: self.changed.emit(self.bytes()))
        self.unit.currentIndexChanged.connect(lambda _i: self.changed.emit(self.bytes()))

    def bytes(self) -> int:
        try:
            value = float(self.number.currentText().replace(",", "") or 0)
        except ValueError:
            value = 0.0
        return max(0, int(value * self.UNITS[self.unit.currentIndex()][1]))

    def set_bytes(self, size: int) -> None:
        """Shown in the largest unit it's a whole number of (1.5 MB stays 1536 KB; 0 keeps the unit shown)."""
        index = self.unit.currentIndex()
        if size > 0:
            index = 0
            for i, (_name, factor) in enumerate(self.UNITS):
                if size >= factor and size % factor == 0:
                    index = i
        self.unit.blockSignals(True)
        self.unit.setCurrentIndex(index)
        self.unit.blockSignals(False)
        self.number.setEditText(f"{size / self.UNITS[index][1]:g}")

    def setAccessibleName(self, name: str) -> None:  # noqa: N802 (Qt's name)
        super().setAccessibleName(name)
        self.number.setAccessibleName(name)
        if (edit := self.number.lineEdit()) is not None:
            edit.setAccessibleName(name)
        self.unit.setAccessibleName(f"{name}: unit")

    def setToolTip(self, tip: str) -> None:  # noqa: N802
        super().setToolTip(tip)
        self.number.setToolTip(tip)
        self.unit.setToolTip(tip)
