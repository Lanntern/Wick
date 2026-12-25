"""Reusable UI components. Sizes, spacing and colors come only from style.py scales."""

from __future__ import annotations

import re
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol, cast, runtime_checkable

from PySide6.QtCore import QEvent, QRect, QSize, Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QAbstractButton,
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLayout,
    QLayoutItem,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
    QWidgetItem,
)

from .style import Size, Space, Type, animations_on, icon, tokens, ui_font

QWIDGETSIZE_MAX = (1 << 24) - 1      # (Qt's "no maximum")

# ---------------------------------------------------------------- text

def _might_be_rich(value: str) -> bool:
    from PySide6 import QtGui

    return bool(QtGui.Qt.mightBeRichText(value))


class WrapLabel(QLabel):
    """Wrapped text that keeps the height its lines need: a layout short of room shrinks something else
    (a list) instead of cutting sentences off mid-line."""

    def __init__(self, content: str = "", parent=None):
        super().__init__(content, parent)
        self.setWordWrap(True)
        self.setAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop
        )  # extra height (if any) goes below, never above
        policy = self.sizePolicy()
        policy.setVerticalPolicy(QSizePolicy.Policy.Fixed)  # exactly its lines' height: spare room goes elsewhere
        policy.setHeightForWidth(True)
        self.setSizePolicy(policy)

    def _lines_height(self, width: int) -> int:
        """The height the text needs at ``width``. (QLabel's own heightForWidth never goes below the minimum
        height, which _keep_lines sets: measured with it, a label laid out narrow once would stay tall.)
        Remembered per width, text and font: a layout asks the same question many times while it settles."""
        m = self.contentsMargins()
        key = (width, self.text(), self.font().key(), m.left(), m.right(), m.top(), m.bottom(), self.margin())
        cache = self.__dict__.setdefault("_hfw", {})
        hit = cache.get(key)
        if hit is not None:
            return cast(int, hit)
        rect = self.fontMetrics().boundingRect(
            0,
            0,
            max(1, width - m.left() - m.right()),
            100_000,
            int(self.alignment()) | Qt.TextFlag.TextWordWrap,
            self._plain(),
        )
        height = rect.height() + m.top() + m.bottom() + 2 * self.margin()
        if len(cache) > 64:
            cache.clear()
        cache[key] = height
        return height

    def _plain(self) -> str:
        if self.textFormat() == Qt.TextFormat.PlainText or not _might_be_rich(self.text()):
            return self.text()
        from PySide6.QtGui import QTextDocument

        doc = QTextDocument()
        doc.setHtml(self.text())
        return doc.toPlainText()

    def heightForWidth(self, width: int) -> int:
        if self.textFormat() == Qt.TextFormat.RichText or _might_be_rich(self.text()):
            return super().heightForWidth(width)  # (styled text: Qt measures it; it isn't ratcheted
        return self._lines_height(width)  #  here as the minimum is reset before measuring)

    def sizeHint(self) -> QSize:
        hint = super().sizeHint()
        if self.width() > 0:  # its height at the width it really has, not a guessed one
            return QSize(hint.width(), self.heightForWidth(self.width()))
        return hint

    def _keep_lines(self) -> None:
        if self.width() > 0:
            old = self.minimumHeight()
            self.setMinimumHeight(0)  # measure the text itself, not the last minimum
            need = self.heightForWidth(self.width())
            if need > 0 and need != old:
                self.setMinimumHeight(need)
                self.updateGeometry()
            else:
                self.setMinimumHeight(old)

    def resizeEvent(self, e) -> None:
        super().resizeEvent(e)
        self._keep_lines()

    def setText(self, value: str) -> None:
        super().setText(value)
        self._keep_lines()


def text(
    content: str = "",
    role: float = Type.BODY,
    bold: bool = False,
    secondary: bool = False,
    wrap: bool = False,
    name: str | None = None,
) -> QLabel:
    lab = WrapLabel(content) if wrap else QLabel(content)
    lab.setFont(ui_font(role, QFont.Weight.DemiBold if bold else QFont.Weight.Normal))
    if secondary:
        lab.setObjectName("secondary")
    if name:
        lab.setObjectName(name)
    lab.setWordWrap(wrap)
    lab.setTextInteractionFlags(
        Qt.TextInteractionFlag.TextSelectableByMouse if wrap else Qt.TextInteractionFlag.NoTextInteraction
    )
    return lab


class ElidedLabel(QLabel):
    """One line of text that may be long (a file name, a path): shortened to fit, never widening its window;
    the full text is in the tooltip when it doesn't fit."""

    def __init__(
        self,
        content: str = "",
        role: float = Type.BODY,
        bold: bool = False,
        secondary: bool = False,
        mode=Qt.TextElideMode.ElideMiddle,
        parent=None,
    ):
        super().__init__(parent)
        self.setFont(ui_font(role, QFont.Weight.DemiBold if bold else QFont.Weight.Normal))
        if secondary:
            self.setObjectName("secondary")
        self._full, self._mode, self._tip = "", mode, ""
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.setText(content)

    def setText(self, value: str) -> None:
        self._full = value or ""
        self.setAccessibleName(self._full)
        self._fit()

    def text(self) -> str:
        return self._full

    def minimumSizeHint(self) -> QSize:
        return QSize(self.fontMetrics().horizontalAdvance("…") * 4, super().minimumSizeHint().height())

    def sizeHint(self) -> QSize:
        return QSize(self.fontMetrics().horizontalAdvance(self._full) + 2, super().sizeHint().height())

    def resizeEvent(self, e) -> None:
        super().resizeEvent(e)
        self._fit()

    def setToolTip(self, tip: str) -> None:
        """A tooltip of its own (e.g. every folder, one per line); else the full text when it's shortened."""
        self._tip = tip or ""
        self._fit()

    def _fit(self) -> None:
        shown = self.fontMetrics().elidedText(self._full, self._mode, max(0, self.width()))
        super().setText(shown)
        super().setToolTip(self._tip or (self._full if shown != self._full else ""))


_KEY_COMBO = re.compile(
    r"\b(?:(?:Ctrl|Shift|Alt|Meta)\+)+(?:Return|Enter|Tab|Space|Esc|Delete|Insert|Backspace|"
    r"F\d{1,2}|[A-Za-z0-9,/=.\-])(?![A-Za-z])"
)


_MAC_MODIFIERS = (("Meta", "⌃"), ("Alt", "⌥"), ("Shift", "⇧"), ("Ctrl", "⌘"))  # (Apple's order)
_MAC_KEYS = {
    "Return": "↩",
    "Enter": "⌤",
    "Tab": "⇥",
    "Space": "Space",
    "Esc": "⎋",
    "Delete": "⌦",
    "Backspace": "⌫",
    "Insert": "Insert",
}


def mac_keys(combo: str) -> str:
    """ "Ctrl+Shift+O" as a Mac writes it: "⇧⌘O" (Qt's Ctrl is the Command key there)."""
    parts = combo.split("+")
    key = parts[-1] or "+"
    mods = set(parts[:-1])
    return "".join(sym for name, sym in _MAC_MODIFIERS if name in mods) + _MAC_KEYS.get(key, key.upper())


def keys(text: str) -> str:
    """Shortcuts in ``text`` as this system writes them: "Ctrl+Shift+O" stays on Windows and Linux and becomes
    "⇧⌘O" on a Mac, where the shortcuts themselves already work with the Command key."""
    if sys.platform != "darwin" or "+" not in text:
        return text
    return _KEY_COMBO.sub(lambda m: mac_keys(m.group(0)), text)


def button(
    label: str, kind: str = "", icon_name: str | None = None, tip: str = "", shortcut_hint: str = ""
) -> QPushButton:
    b = QPushButton(label)
    if kind:
        b.setObjectName(kind)
    if icon_name:
        color = tokens().on_accent if kind == "primary" else None
        b.setIcon(icon(icon_name, color, Size.ICON_S))
        b.setIconSize(QSize(Size.ICON_S, Size.ICON_S))
        b.setProperty("iconName", icon_name)
    full_tip = keys(tip + (f"  ({shortcut_hint})" if shortcut_hint else ""))
    if full_tip:
        b.setToolTip(full_tip.strip())
    b.setAccessibleName(label.replace("…", "").replace("&", "") or tip)
    if tip:
        b.setAccessibleDescription(tip)
    b.setCursor(Qt.CursorShape.PointingHandCursor)
    return b


def set_compact(b: QPushButton, compact: bool) -> None:
    """Icon-only button in tight layouts (the label stays available as tooltip/accessible name)."""
    full = b.property("fullText")
    if full is None:
        b.setProperty("fullText", b.text())
        full = b.text()
    b.setText("" if compact and b.property("iconName") else full)


def label_width(b: QPushButton, compact: bool) -> int:
    """The width ``b`` would take with its full label, or icon-only (``set_compact``), without changing it: code
    that fits a row runs while Qt lays the page out, and trying the labels on the real buttons made the page wider
    than the window for a moment, a width it then kept."""
    full = b.property("fullText")
    text = "" if compact and b.property("iconName") else (b.text() if full is None else full)
    if text == b.text():
        return b.sizeHint().width()
    parent = b.parentWidget()
    probe = getattr(parent, "_label_probe", None)
    if probe is None:
        probe = QPushButton(parent)
        probe.hide()                                 # (never shown, never in a layout)
        if parent is not None:
            parent._label_probe = probe  # type: ignore[attr-defined]
    probe.setObjectName(b.objectName())
    for name in b.dynamicPropertyNames():
        key = bytes(name.data()).decode()
        try:
            probe.setProperty(key, b.property(key))
        except RuntimeError:                         # (some of Qt's own can't be read from Python; not styled)
            continue
    probe.setStyleSheet(b.styleSheet())
    probe.setFont(b.font())
    probe.setIcon(b.icon())
    probe.setIconSize(b.iconSize())
    probe.setText(text)
    probe.ensurePolished()
    return probe.sizeHint().width()


def refresh_icons(root: QWidget) -> None:
    """Re-render icons after a theme change."""
    for b in root.findChildren(QAbstractButton):
        name = b.property("iconName")
        if name:
            color = tokens().on_accent if b.objectName() == "primary" else None
            b.setIcon(icon(name, color, Size.ICON_S))


@dataclass
class _Measured:
    """Sizes measured during one call from Qt (FlowLayout._measuring)."""

    groups: list[list[QLayoutItem]] | None = None   # the groups with something visible in them
    hints: dict[int, QSize] = field(default_factory=dict)   # id(item) -> its size hint


class FlowLayout(QLayout):
    """Lays groups of widgets left to right and wraps to a new line when the width runs out.

    A group (e.g. a label and its control) always stays on one line; hidden widgets take no space.
    """

    def __init__(self, parent=None, spacing: int = Space.L, line_spacing: int = Space.S, inner: int = Space.S):
        super().__init__(parent)
        self._items: list[QLayoutItem] = []
        self._groups: list[list[QLayoutItem]] = []
        self._spacing, self._line_spacing, self._inner = spacing, line_spacing, inner
        # Sizes measured during one call from Qt (sizeHint, heightForWidth...), so each widget is asked once
        # rather than once per group and line. Not kept between calls: overriding invalidate() to clear it
        # would make Qt call into Python while tearing the window down, which crashes at exit.
        self._cache: _Measured | None = None
        self.setContentsMargins(0, 0, 0, 0)

    def _measuring(self, fn, *args):
        if self._cache is not None:  # (already inside a call: share its measurements)
            return fn(*args)
        self._cache = _Measured()
        try:
            return fn(*args)
        finally:
            self._cache = None

    # QLayout interface
    def addItem(self, item: QLayoutItem) -> None:
        self._items.append(item)
        self._groups.append([item])

    def add_group(self, *widgets) -> None:
        group: list[QLayoutItem] = []
        for w in widgets:
            self.addChildWidget(w)
            item = QWidgetItem(w)
            self._items.append(item)
            group.append(item)
        self._groups.append(group)
        self.invalidate()

    def count(self) -> int:
        return len(self._items)

    def itemAt(self, index: int):
        return self._items[index] if 0 <= index < len(self._items) else None

    def takeAt(self, index: int):
        if not 0 <= index < len(self._items):
            return None
        item = self._items.pop(index)
        for g in self._groups:
            if item in g:
                g.remove(item)
        self._groups = [g for g in self._groups if g]
        return item

    def expandingDirections(self):
        return Qt.Orientation(0)

    def hasHeightForWidth(self) -> bool:
        return True

    def heightForWidth(self, width: int) -> int:
        return cast(int, self._measuring(self._layout, QRect(0, 0, width, 0), False))

    def setGeometry(self, rect) -> None:
        super().setGeometry(rect)
        self._measuring(self._layout, rect, True)

    def sizeHint(self) -> QSize:
        return cast("QSize", self._measuring(self._size, False))

    def minimumSize(self) -> QSize:
        return cast("QSize", self._measuring(self._size, True))

    def _size(self, minimum: bool) -> QSize:
        widths = [self._group_width(g) for g in self._visible_groups()]
        w = max(widths, default=0) if minimum else sum(widths) + self._spacing * max(0, len(widths) - 1)
        return QSize(w, self._layout(QRect(0, 0, w, 0), apply=False) if w else 0)

    # internals
    def _visible_groups(self) -> list[list[QLayoutItem]]:
        if self._cache is not None and self._cache.groups is not None:
            return self._cache.groups
        groups = [vis for g in self._groups if (vis := [i for i in g if not i.isEmpty()])]
        if self._cache is not None:
            self._cache.groups = groups
        return groups

    def _hint(self, item: QLayoutItem) -> QSize:
        if self._cache is None:
            return item.sizeHint()
        hints = self._cache.hints
        if id(item) not in hints:
            hints[id(item)] = item.sizeHint()
        return hints[id(item)]

    def _group_width(self, group: list[QLayoutItem]) -> int:
        return sum(self._hint(i).width() for i in group) + self._inner * (len(group) - 1)

    def _layout(self, rect, apply: bool) -> int:
        lines: list[list[list[QLayoutItem]]] = [[]]
        x = 0
        for g in self._visible_groups():
            gw = self._group_width(g)
            if lines[-1] and x + self._spacing + gw > rect.width():
                lines.append([])
                x = 0
            x += (self._spacing if lines[-1] else 0) + gw
            lines[-1].append(g)
        y = rect.y()
        for line in lines:
            if not line:
                continue
            h = max(self._hint(i).height() for g in line for i in g)
            if apply:
                x = rect.x()
                for g in line:
                    for i in g:
                        sh = self._hint(i)
                        i.setGeometry(QRect(x, y + (h - sh.height()) // 2, sh.width(), sh.height()))
                        x += sh.width() + self._inner
                    x += self._spacing - self._inner
            y += h + self._line_spacing
        return cast(int, max(0, y - rect.y() - self._line_spacing))


def hbox(*items, spacing: int = Space.S, margins: tuple[Any, ...] = (0, 0, 0, 0)) -> QHBoxLayout:
    h = QHBoxLayout()
    h.setSpacing(spacing)
    h.setContentsMargins(*margins)
    for it in items:
        if it is None:
            h.addStretch(1)
        elif isinstance(it, QWidget):
            h.addWidget(it)
        else:
            h.addLayout(it)
    return h


# ---------------------------------------------------------------- page structure

CARD_INSET = Space.XS  # 4 px: clears a 12 px rounded corner (12 * 0.29 = 3.5)


class _StatusLine(QLabel):
    """The line under a page title: only there when it has something to say (e.g. "media · 4 files")."""

    def setText(self, value: str) -> None:
        super().setText(value)
        self.setVisible(bool(value))


def page_top() -> int:
    """Space above a page's title: below the app's own title bar when it has one."""
    from .winframe import custom_frame

    return Size.TITLE_BAR + Space.S if custom_frame() else Space.XL


@runtime_checkable
class TakesFiles(Protocol):
    """A page files can be added to (dropped on the window, or Ctrl+O while it's shown)."""

    def add_paths(self, paths: list[str]) -> None: ...
    def browse_files(self) -> None: ...
    def browse_folder(self) -> None: ...


class Page(QWidget):
    """A page with a large title, an optional status line, a right-aligned action area and a body."""

    def __init__(self, title: str, subtitle: str = "", parent=None, scrolls: bool = False, edge_to_edge: bool = False):
        """``scrolls``: the body is a scroll area that runs to the window's bottom edge (content scrolls out
        of view there instead of being cut off in mid-air above it). ``edge_to_edge`` keeps the header inset
        while the body reaches the page edges; put the content padding inside that body."""
        super().__init__(parent)
        self.setObjectName("page")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        outer = QVBoxLayout(self)
        side = 0 if edge_to_edge else Space.XXL
        outer.setContentsMargins(side, page_top(), side, 0 if scrolls else Space.XL)
        outer.setSpacing(Space.L)
        head = QHBoxLayout()
        head.setSpacing(Space.S)
        if edge_to_edge:
            head.setContentsMargins(Space.XXL, 0, Space.XXL, 0)
        self.title = text(title, Type.TITLE1, bold=True, name="pageTitle")
        self.title.setAccessibleName(title)
        # (as tall as a header button: a page with none, like Settings, has its title in the same place)
        self.title.setMinimumHeight(Size.CONTROL)
        head.addWidget(self.title, 1, Qt.AlignmentFlag.AlignVCenter)
        self.action_bar = QHBoxLayout()
        self.action_bar.setSpacing(Space.S)
        head.addLayout(self.action_bar)
        outer.addLayout(head)
        self.subtitle = _StatusLine()
        self.subtitle.setObjectName("pageSubtitle")
        self.subtitle.setFont(ui_font(Type.BODY))
        self.subtitle.setTextFormat(Qt.TextFormat.RichText)
        self.subtitle.setWordWrap(True)
        if edge_to_edge:
            self.subtitle.setContentsMargins(Space.XXL, 0, Space.XXL, 0)
        self.subtitle.setText(subtitle)
        outer.addWidget(self.subtitle)
        self.body = QVBoxLayout()
        self.body.setSpacing(Space.L)
        if scrolls:  # the page brings its own scroll area
            outer.addLayout(self.body, 1)
        else:
            self.body.setContentsMargins(0, 0, 0, 0)
            outer.addWidget(BodyScroll(self.body), 1)

    def shortcuts(self) -> list[tuple[str, Callable[[], object]]]:
        """Keys that work while this page is shown (installed by the window when the page is built)."""
        return []


def clear_layout(layout: QLayout) -> None:
    """Remove everything from ``layout``, deleting its widgets."""
    while layout.count():
        item = layout.takeAt(0)
        w = item.widget() if item is not None else None
        if w is not None:
            w.deleteLater()


class ShownPageStack(QStackedWidget):
    """A stack of pages sized by the one it shows: a page out of sight (a file list whose toolbar hasn't been fitted
    to the window yet, as that happens only while it's visible) never holds the window wider than it is."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.currentChanged.connect(lambda _i: self.updateGeometry())

    # Measured as a layout measures it (QWidgetItem): a page's size policy and set minimum size count, as they do
    # for QStackedWidget itself.
    def sizeHint(self) -> QSize:
        w = self.currentWidget()
        return QWidgetItem(w).sizeHint() if w is not None else super().sizeHint()

    def minimumSizeHint(self) -> QSize:
        w = self.currentWidget()
        return QWidgetItem(w).minimumSize() if w is not None else super().minimumSizeHint()


def available_width(w: QWidget, within: type[QScrollArea] | None = None) -> int:
    """The width ``w``'s page really has. Inside a page body (which scrolls rather than squeezing) a widget
    is never narrower than its own minimum, so its width can't tell whether its contents still fit: decide
    from the page's visible width instead."""
    kind = within or BodyScroll
    p = w.parentWidget()
    while p is not None and not isinstance(p, kind):
        p = p.parentWidget()
    if not isinstance(p, QScrollArea):
        return w.width()
    inner = p.widget()
    layout = inner.layout() if inner is not None else None
    if layout is None:
        return p.viewport().width()
    m = layout.contentsMargins()
    return p.viewport().width() - m.left() - m.right()


class BodyScroll(QScrollArea):
    """A page's body: fills the page, and scrolls only when its content can't fit (large text, a short
    window) instead of squeezing it until text is cut off or widgets overlap. Lists still stretch."""

    def __init__(self, body: QLayout):
        super().__init__()
        holder = QWidget()
        holder.setObjectName("inspectorBody")  # transparent, like the other scrolling panes
        holder.setLayout(body)
        self.setObjectName("inspectorScroll")
        self.setWidget(holder)
        self.setWidgetResizable(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        # The content adapts to the width it's given (rows wrap, toolbars compact); sideways scrolling is only
        # a last resort, never clipping.
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        # A little room between the content and the scroll bar, only while it shows.
        self.verticalScrollBar().rangeChanged.connect(
            lambda _lo, hi: body.setContentsMargins(0, 0, Space.M if hi > 0 else 0, 0)
        )

    def minimumSizeHint(self) -> QSize:
        # Never forces the page wider or taller than the window: the content adapts to the real width (code
        # deciding what fits must see that width, see available_width), and it scrolls when it's too tall.
        return QSize(Space.XXL * 4, Space.XXL * 3)

    def sizeHint(self) -> QSize:
        content = self.widget()
        return content.sizeHint() if content is not None else super().sizeHint()

    def measure_again(self, changed: QWidget) -> None:
        """Fit the content to what it needs now that ``changed`` (something inside it) needs less or more. Qt gets
        there by itself, but later, when the message has passed through every layout in between: until then the
        page is wider than the window. (Not while Qt lays the page out.)"""
        w: QWidget | None = changed
        while w is not None and w is not self:          # (its layouts, from the inside out)
            layout = w.layout()
            if layout is not None:
                layout.activate()
            w = w.parentWidget()
        QApplication.sendEvent(self, QEvent(QEvent.Type.LayoutRequest))


def body_of(w: QWidget) -> BodyScroll | None:
    """The page body ``w`` is in."""
    p = w.parentWidget()
    while p is not None and not isinstance(p, BodyScroll):
        p = p.parentWidget()
    return p


class Card(QFrame):
    def __init__(self, parent=None, padding: int = Space.L, spacing: int = Space.M, inset: bool = False):
        """``inset``: for edge-to-edge lists. A small inset keeps square rows and headers inside the rounded
        corners (a child's corner must sit at least radius * (1 - 1/sqrt 2) in from both edges)."""
        super().__init__(parent)
        self.setObjectName("card")
        self.lay = QVBoxLayout(self)
        m = max(padding, CARD_INSET) if inset else padding
        self.lay.setContentsMargins(m, m, m, m)
        self.lay.setSpacing(spacing)


class _Clip(QWidget):
    """Shows its one child at the child's full height, cut off at its own: a section's content slides open and
    shut by this widget's height changing, without the rows inside being squeezed while it moves."""

    def __init__(self, child: QWidget, parent=None):
        super().__init__(parent)
        self.child = child
        child.setParent(self)

    def _child_height(self, width: int) -> int:
        lay = self.child.layout()
        if lay is not None and lay.hasHeightForWidth():
            return lay.totalHeightForWidth(width)
        return self.child.sizeHint().height()

    def hasHeightForWidth(self) -> bool:
        return True

    def heightForWidth(self, width: int) -> int:
        return self._child_height(width)

    def sizeHint(self) -> QSize:
        return self.child.sizeHint()

    def minimumSizeHint(self) -> QSize:
        return QSize(self.child.minimumSizeHint().width(), 0)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self.child.setGeometry(0, 0, self.width(), self._child_height(self.width()))


class Section(QWidget):
    """Collapsible inspector section (keyboard accessible: Tab to the header, Space toggles). Opening and closing
    slide (a short height animation), so what's below moves instead of jumping."""

    SLIDE_MS = 170

    def __init__(self, title: str, content: QWidget, expanded: bool = True, parent=None):
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(Space.XS)
        self.toggle = QToolButton()
        self.toggle.setObjectName("sectionToggle")
        self.toggle.setText(title)
        self.toggle.setFont(ui_font(Type.HEADLINE, QFont.Weight.DemiBold))
        self.toggle.setCheckable(True)
        self.toggle.setChecked(expanded)
        self.toggle.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.toggle.setIconSize(QSize(Size.ICON_S - 4, Size.ICON_S - 4))
        self.toggle.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.toggle.setAccessibleName(f"{title} section")
        self.toggle.toggled.connect(self._set)
        self.content = content
        self.clip = _Clip(content)
        self._slide: Any = None
        lay.addWidget(self.toggle)
        lay.addWidget(self.clip)
        self._set(expanded, animate=False)

    def _set(self, on: bool, animate: bool = True) -> None:
        self.toggle.setIcon(icon("chevron_down" if on else "chevron", tokens().text2))
        self.toggle.setIconSize(QSize(Size.ICON_S - 4, Size.ICON_S - 4))
        self.toggle.setAccessibleDescription("expanded" if on else "collapsed")
        if self._slide is not None:
            self._slide.stop()
        self.content.setVisible(on or self.clip.isVisible())
        if not (animate and self.isVisible() and animations_on()):
            self._finish(on)
            return
        from PySide6.QtCore import QEasingCurve, QPropertyAnimation

        start = self.clip.height() if self.clip.isVisible() else 0
        end = self.clip.heightForWidth(self.clip.width() or self.width()) if on else 0
        self.clip.setMaximumHeight(start)
        self.clip.setVisible(True)
        self.content.setVisible(True)
        self._slide = QPropertyAnimation(self.clip, b"maximumHeight", self)
        self._slide.setDuration(self.SLIDE_MS)
        self._slide.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._slide.setStartValue(start)
        self._slide.setEndValue(end)
        self._slide.finished.connect(lambda: self._finish(on))
        self._slide.start()

    def _finish(self, on: bool) -> None:
        self.clip.setMaximumHeight(QWIDGETSIZE_MAX)
        self.clip.setVisible(on)
        self.content.setVisible(on)

    def refresh(self) -> None:
        self._set(self.toggle.isChecked(), animate=False)


class StatTile(QFrame):
    def __init__(self, label: str, value: str = "—", accent: bool = False, parent=None):
        super().__init__(parent)
        self.setObjectName("card")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(Space.L, Space.M, Space.L, Space.M)
        lay.setSpacing(Space.XXS)
        self.label = text(label, Type.FOOTNOTE, bold=True, name="statLabel")
        self.value = text(value, Type.TITLE2, bold=True, name="statValueAccent" if accent else "statValue")
        self.detail = text("", Type.FOOTNOTE, secondary=True)
        for w in (self.label, self.value, self.detail):
            lay.addWidget(w)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setAccessibleName(label)

    def set(self, value: str, detail: str = "") -> None:
        self.value.setText(value)
        self.detail.setText(detail or " ")  # keep the line so all tiles stay the same height
        self.setAccessibleDescription(f"{value}. {detail}".strip())
