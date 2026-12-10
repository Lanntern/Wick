"""The header of every list: tokens-drawn, a select-all checkbox, minimum column widths and dragging that
keeps the last column in view."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, cast

from PySide6.QtCore import QRect, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QFont, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QAbstractItemView, QAbstractScrollArea, QHeaderView, QTableView, QTreeView, QWidget

from .style import Size, Space, Type, assets, tokens, ui_font

if TYPE_CHECKING:
    from .filelist import ColumnFitter


class _HeaderCap(QWidget):
    """Sits above the list's scroll bar, level with the header, so the bar starts under the column headings and
    the header's look (and its bottom line) runs the full width."""

    def __init__(self, header: Header):
        super().__init__()
        self.header = header

    def sizeHint(self) -> QSize:
        return QSize(0, self.header.height())

    def paintEvent(self, _e) -> None:
        t = tokens()
        p = QPainter(self)
        p.fillRect(self.rect(), QColor(t.card))
        p.setPen(QPen(QColor(t.separator), 1))
        p.drawLine(self.rect().bottomLeft(), self.rect().bottomRight())


class Header(QHeaderView):
    """Flat header drawn from tokens: alignment follows the model, the sort arrow sits beside the text."""

    def __init__(self, parent=None):
        super().__init__(Qt.Orientation.Horizontal, parent)
        self.setAccessibleName("Column headings")
        self.setSectionsClickable(True)
        self.setHighlightSections(False)
        self.setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self.setMinimumHeight(Size.ROW)
        self._check: tuple[int, Callable[[], Qt.CheckState], Callable[[], None]] | None = None
        # (column, state() -> all open (None: nothing to open), toggle())
        self._expander: tuple[int, Callable[[], bool | None], Callable[[], None]] | None = None
        self._remember_key: str | None = None
        self._cap: _HeaderCap | None = None
        self.fitter: ColumnFitter | None = None   # sizes the columns to their content (filelist.make_sortable)
        self.column_choice_changed: Callable[[], None] | None = None   # (set by the page: a column shown or hidden)
        self._hover_x: int | None = None   # pointer position while over the header (shows resize handles)
        self._hand = False
        self.setMouseTracking(True)
        self._mins: dict[int, int] = {}
        self._clamping = False
        self.keep_in_view = False     # the last column fills the rest; a drag never pushes it out of sight
        self._dragging = False
        self.sectionResized.connect(self._keep_min)
        self.user_hidden: set[int] = set()     # columns the person turned off (fitters never bring them back)
        self._menu_key: str | None = None
        self._optional: list[int] = []

    def view(self) -> QTreeView | QTableView | None:
        """The list or table this header belongs to."""
        v = self.parentWidget()
        return v if isinstance(v, (QTreeView, QTableView)) else None

    # ---- remembered sorting and widths
    def remember(self, key: str) -> None:
        """Keep this list's sort column and order, and column widths dragged by hand, between sessions (under
        ``key``). Double-clicking the headings goes back to fitted widths."""
        from .main_window import open_qsettings

        self._remember_key = key
        qs = open_qsettings()
        view = self.view()
        column = qs.value(f"lists/{key}/sort_column", None)
        if column is not None and view is not None:
            try:
                c = int(str(column))
                order = (
                    Qt.SortOrder.DescendingOrder
                    if int(str(qs.value(f"lists/{key}/sort_desc", 0)))
                    else Qt.SortOrder.AscendingOrder
                )
                if -1 <= c < self.count():
                    view.sortByColumn(c, order)
            except (TypeError, ValueError):
                pass
        widths = qs.value(f"lists/{key}/widths", None)
        fitter = self.fitter
        if isinstance(widths, (list, tuple)) and len(widths) == self.count() and fitter is not None:
            try:
                for i, w in enumerate(widths[:-1]):
                    if int(str(w)) > 0:
                        self.resizeSection(i, int(str(w)))
                fitter.user_sized = True
            except (TypeError, ValueError):
                pass
        self.sortIndicatorChanged.connect(self._save_sort)

    def _save_sort(self, column: int, order) -> None:
        from .main_window import open_qsettings

        qs = open_qsettings()
        qs.setValue(f"lists/{self._remember_key}/sort_column", int(column))
        qs.setValue(f"lists/{self._remember_key}/sort_desc", 1 if order == Qt.SortOrder.DescendingOrder else 0)

    def save_widths(self) -> None:
        """Called when the person has dragged a column edge."""
        key = self._remember_key
        if key:
            from .main_window import open_qsettings

            open_qsettings().setValue(f"lists/{key}/widths", [self.sectionSize(i) for i in range(self.count())])

    def mouseDoubleClickEvent(self, e) -> None:
        """Back to widths fitted to the content (forgetting dragged ones)."""
        fitter = self.fitter
        if fitter is not None and fitter.user_sized:
            fitter.user_sized = False
            key = self._remember_key
            if key:
                from .main_window import open_qsettings

                open_qsettings().remove(f"lists/{key}/widths")
            fitter.fit_soon()
            e.accept()
            return
        super().mouseDoubleClickEvent(e)

    # ---- choosing columns
    def enable_column_menu(
        self, key: str, optional: list[int], hidden_by_default: set[int] | frozenset[int] = frozenset()
    ) -> None:
        """Right-click on the headings: tick the ``optional`` columns to show. Remembered under ``key``."""
        from .main_window import open_qsettings

        self._menu_key, self._optional = key, list(optional)
        saved = open_qsettings().value(f"columns/{key}/hidden", None)
        hidden = (
            {int(c) for c in saved}
            if isinstance(saved, (list, tuple))
            else (
                {int(saved)}
                if isinstance(saved, (str, int)) and str(saved).lstrip("-").isdigit()
                else set(hidden_by_default)
            )
        )
        self.user_hidden = {c for c in hidden if c in self._optional}
        view = self.view()
        for c in self._optional:
            if view is not None:
                view.setColumnHidden(c, c in self.user_hidden)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(self._column_menu)

    def _column_menu(self, pos) -> None:
        from PySide6.QtWidgets import QMenu

        model = self.model()
        menu = QMenu(self)
        menu.setObjectName("checkMenu")      # (room for the check marks: style.py)
        for c in self._optional:
            name = (
                str(model.headerData(c, Qt.Orientation.Horizontal, Qt.ItemDataRole.DisplayRole) or "")
                if model
                else str(c)
            )
            act = menu.addAction(name)
            act.setCheckable(True)
            act.setChecked(c not in self.user_hidden)
            act.toggled.connect(lambda on, col=c: self.set_column_shown(col, on))
        menu.exec(self.mapToGlobal(pos))


    def set_column_shown(self, column: int, shown: bool) -> None:
        from .main_window import open_qsettings

        if shown:
            self.user_hidden.discard(column)
        else:
            self.user_hidden.add(column)
        view = self.view()
        if view is not None:
            view.setColumnHidden(column, not shown)
        if self._menu_key:
            open_qsettings().setValue(f"columns/{self._menu_key}/hidden", sorted(self.user_hidden) or [-1])
        self.forget_min_widths()
        if callable(self.column_choice_changed):
            self.column_choice_changed()
        if self.fitter is not None:
            self.fitter.fit_soon()

    def sizeHint(self) -> QSize:
        s = super().sizeHint()
        return QSize(s.width(), Size.ROW)

    # ---- per-column minimum widths
    SHORT_VALUE = 160  # values up to this wide (sizes, counts, types, dates) are never cut short
    MIN_TEXT = 96  # long text (names, paths, details) can be narrowed to this, then it's elided

    def min_width(self, index: int) -> int:
        """The narrowest ``index`` may get: its heading always fits; short values always show in full."""
        cached = self._mins.get(index)
        if cached is not None:
            return cached
        head = self.sectionSizeFromContents(index).width()
        if self._check is not None and self._check[0] == index:
            head += Size.INDICATOR + Space.L
        head += self._expander_width(index)
        floor = max(self.minimumSectionSize(), head)
        view = self.view()
        content = view.sizeHintForColumn(index) + Space.S if view is not None else 0
        m = max(floor, content) if 0 < content <= self.SHORT_VALUE else max(floor, self.MIN_TEXT)
        self._mins[index] = m
        return m

    def forget_min_widths(self) -> None:
        self._mins.clear()

    def _shown(self) -> list[int]:
        return [self.logicalIndex(v) for v in range(self.count()) if not self.isSectionHidden(self.logicalIndex(v))]

    def _keep_min(self, index: int, _old: int, new: int) -> None:
        if (
            self._clamping
            or self.sectionResizeMode(index) != QHeaderView.ResizeMode.Interactive
            or self.isSectionHidden(index)
            or new == 0
        ):
            return  # (hiding a column sets its width to 0, before it counts as hidden: not a drag)
        shown = self._shown()
        last = shown[-1] if shown else -1
        if index == last and (self.stretchLastSection() or self.keep_in_view):
            return
        m = self.min_width(index)
        width = max(new, m)
        if self.keep_in_view and self._dragging:
            # Only as far as the last column can still show (at its own minimum).
            others = sum(self.sectionSize(i) for i in shown[:-1] if i != index)
            width = max(m, min(width, self.viewport().width() - others - self.min_width(last)))
        if width != new:
            self._clamping = True
            try:
                self.resizeSection(index, width)
            finally:
                self._clamping = False
        if self.keep_in_view:
            self.fill_last()

    def fill_last(self) -> None:
        """keep_in_view: give the last column exactly the room that's left."""
        shown = self._shown()
        if not shown:
            return
        last = shown[-1]
        want = max(self.min_width(last), self.viewport().width() - sum(self.sectionSize(i) for i in shown[:-1]))
        if self.sectionSize(last) != want:
            self._clamping = True
            try:
                self.resizeSection(last, want)
            finally:
                self._clamping = False

    def resizeEvent(self, e) -> None:
        super().resizeEvent(e)
        if self.keep_in_view:
            self.fill_last()
        cap = self._cap
        if cap is not None and cap.height() != self.height():
            cap.setFixedHeight(self.height())

    def showEvent(self, e) -> None:
        super().showEvent(e)
        view = self.view()
        if (
            self._cap is None
            and isinstance(view, QAbstractScrollArea)
            and self.orientation() == Qt.Orientation.Horizontal
        ):
            self._cap = _HeaderCap(self)
            self._cap.setFixedHeight(max(1, self.height()))
            view.addScrollBarWidget(self._cap, Qt.AlignmentFlag.AlignTop)

    # ---- select-all checkbox
    def set_check(self, column: int, state, toggle) -> None:
        """Draw a tri-state checkbox in ``column``; clicking it calls ``toggle`` instead of sorting."""
        self._check = (column, state, toggle)
        self.setMouseTracking(True)
        self.viewport().update()

    @property
    def check_column(self) -> int | None:
        """The column with the select-all checkbox, if there is one."""
        return self._check[0] if self._check is not None else None

    def check_state(self) -> Qt.CheckState | None:
        """What the select-all checkbox shows (None: there isn't one)."""
        return self._check[1]() if self._check is not None else None

    def check_toggle(self) -> Callable[[], None] | None:
        """What clicking the select-all checkbox does."""
        return self._check[2] if self._check is not None else None

    def decoration_width(self, index: int) -> int:
        """Room the select-all checkbox and the open-all arrow take in column ``index``, beside its heading."""
        extra = self._expander_width(index)
        if self.check_column == index:
            extra += Size.INDICATOR + Space.L
        return extra

    @property
    def dragging(self) -> bool:
        """A column edge is being dragged by the person."""
        return self._dragging

    def resize_freely(self, index: int, width: int) -> None:
        """Resize a column without holding it to its minimum (the page has worked out the room itself)."""
        self._clamping = True
        try:
            self.resizeSection(index, width)
        finally:
            self._clamping = False

    def _check_hit(self, pos) -> bool:
        if self._check is None:
            return False
        col = self._check[0]
        if self.logicalIndexAt(pos) != col:
            return False
        x = pos.x() - self.sectionViewportPosition(col) - self._expander_width(col)
        return cast(bool, 0 <= x <= self._row_check_x() + Size.INDICATOR + Space.S)

    # ---- open/close-all arrow
    def set_expander(self, column: int, state, toggle) -> None:
        """An arrow above the rows' own arrows that opens (or closes) every group at once."""
        self._expander = (column, state, toggle)
        self.viewport().update()

    def _expander_width(self, index: int) -> int:
        """Room the arrow takes in ``index``: the rows' indentation, when there's something to open."""
        if self._expander is None or self._expander[0] != index or self._expander[1]() is None:
            return 0
        view = self.view()
        return view.indentation() if isinstance(view, QTreeView) and view.rootIsDecorated() else 0

    def _expander_hit(self, pos) -> bool:
        if self._expander is None or self.logicalIndexAt(pos) != self._expander[0]:
            return False
        x = pos.x() - self.sectionViewportPosition(self._expander[0])
        return cast(bool, 0 <= x < self._expander_width(self._expander[0]))

    def mousePressEvent(self, e) -> None:
        self._mins.clear()  # measured afresh for each drag (the rows may have changed)
        self._dragging = e.button() == Qt.MouseButton.LeftButton
        if (
            e.button() == Qt.MouseButton.LeftButton
            and self._check is not None
            and self._check_hit(e.position().toPoint())
        ):
            self._check[2]()
            self.viewport().update()
            e.accept()
            return
        if (
            e.button() == Qt.MouseButton.LeftButton
            and self._expander is not None
            and self._expander_hit(e.position().toPoint())
        ):
            self._expander[2]()
            self.viewport().update()
            e.accept()
            return
        super().mousePressEvent(e)

    def mouseReleaseEvent(self, e) -> None:
        self._dragging = False
        if self._check_hit(e.position().toPoint()) or self._expander_hit(e.position().toPoint()):
            e.accept()
            return
        super().mouseReleaseEvent(e)

    def mouseMoveEvent(self, e) -> None:
        pos = e.position().toPoint()
        on_arrow = self._expander_hit(pos)
        hand = self._check_hit(pos) or on_arrow
        tip = ("Close All" if self._expander[1]() else "Open All") if on_arrow and self._expander else ""
        if tip != self.toolTip():
            self.setToolTip(tip)
        if hand != self._hand:  # only touch the cursor on change, so Qt's resize cursor still works
            self._hand = hand
            self.setCursor(Qt.CursorShape.PointingHandCursor) if hand else self.unsetCursor()
        self._hover_x = pos.x()
        self.viewport().update()
        super().mouseMoveEvent(e)

    def leaveEvent(self, e) -> None:
        self._hover_x = None
        if self._hand:
            self._hand = False
            self.unsetCursor()
        self.viewport().update()
        super().leaveEvent(e)

    def _resizable(self, index: int) -> bool:
        shown = [self.logicalIndex(v) for v in range(self.count()) if not self.isSectionHidden(self.logicalIndex(v))]
        last = shown[-1] if shown else -1
        return self.sectionResizeMode(index) == QHeaderView.ResizeMode.Interactive and index != last

    def _divided(self, index: int) -> bool:
        """A separator follows every column but the checkbox column and the last one."""
        shown = [self.logicalIndex(v) for v in range(self.count()) if not self.isSectionHidden(self.logicalIndex(v))]
        return self.sectionResizeMode(index) != QHeaderView.ResizeMode.Fixed and bool(shown) and index != shown[-1]

    def _draw_check(self, p: QPainter, rect) -> int:
        """Paint the checkbox at the row checkboxes' position; returns the width it used."""
        from PySide6.QtCore import QByteArray
        from PySide6.QtSvg import QSvgRenderer

        if self._check is None:
            return 0
        state = self._check[1]()
        key = {Qt.CheckState.Checked: "box_checked", Qt.CheckState.PartiallyChecked: "box_mixed"}.get(state, "box")
        with open(assets(tokens())[key], "rb") as f:
            renderer = QSvgRenderer(QByteArray(f.read()))
        size = Size.INDICATOR
        x = rect.left() + self._expander_width(self._check[0]) + self._row_check_x()
        renderer.render(p, QRectF(x, rect.center().y() - size / 2 + 1, size, size))
        return cast(int, x - rect.left() + size)

    def _draw_expander(self, p: QPainter, rect: QRect) -> None:
        """A chevron like the rows' own: pointing right (some are closed: open all) or down (all open)."""
        if self._expander is None:
            return
        t = tokens()
        p.save()
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setPen(QPen(QColor(t.text2), 1.6, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
        cx, cy, half = rect.center().x() + 0.5, rect.center().y() + 0.5, Space.XS + 0.5
        path = QPainterPath()
        if self._expander[1]():
            path.moveTo(cx - half, cy - half / 2)
            path.lineTo(cx, cy + half / 2)
            path.lineTo(cx + half, cy - half / 2)
        else:
            path.moveTo(cx - half / 2, cy - half)
            path.lineTo(cx + half / 2, cy)
            path.lineTo(cx - half / 2, cy + half)
        p.drawPath(path)
        p.restore()

    def _row_check_x(self) -> int:
        """Where the view draws row checkboxes inside a cell, so the header box lines up with them."""
        view = self.view()
        if view is None:
            return Space.S
        try:
            from PySide6.QtWidgets import QStyle, QStyleOptionViewItem

            opt = QStyleOptionViewItem()
            opt.initFrom(view)
            opt.rect = QRect(0, 0, Size.ROW * 4, Size.ROW)
            opt.features |= QStyleOptionViewItem.ViewItemFeature.HasCheckIndicator
            r = view.style().subElementRect(QStyle.SubElement.SE_ItemViewItemCheckIndicator, opt, view)
            if r.isValid() and 0 <= r.left() < Size.ROW:
                return r.left()
        except Exception:  # noqa: BLE001 - a Qt style can raise anything here; the default offset is used
            from wick.log import ignored

            ignored("gui.header._row_check_x")
        return Space.S

    def paintSection(self, p: QPainter, rect, index: int) -> None:
        if not rect.isValid():
            return
        t = tokens()
        p.save()
        p.fillRect(rect, QColor(t.card))
        p.setPen(QPen(QColor(t.separator), 1))
        p.drawLine(rect.bottomLeft(), rect.bottomRight())
        if self._divided(index):
            # Column separator, always visible; the one under the pointer turns accent (drag to resize).
            on_it = (
                self._resizable(index)
                and self._hover_x is not None
                and abs(self._hover_x - rect.right()) <= Space.XS + 1
            )
            p.setPen(QPen(QColor(t.accent if on_it else t.separator), 2 if on_it else 1))
            x = rect.right() - (1 if on_it else 0)
            p.drawLine(x, rect.top() + Space.S, x, rect.bottom() - Space.S)
        model = self.model()
        label = (
            str(model.headerData(index, Qt.Orientation.Horizontal, Qt.ItemDataRole.DisplayRole) or "") if model else ""
        )
        align = model.headerData(index, Qt.Orientation.Horizontal, Qt.ItemDataRole.TextAlignmentRole) if model else None
        align = (
            Qt.AlignmentFlag(int(align))
            if align is not None
            else (Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        )
        p.setFont(ui_font(Type.FOOTNOTE, QFont.Weight.DemiBold))
        p.setPen(QColor(t.text2))
        fm = p.fontMetrics()
        inner = rect.adjusted(Space.S, 0, -Space.S, 0)
        arrow_room = self._expander_width(index)
        if arrow_room:
            self._draw_expander(p, QRect(rect.left(), rect.top(), arrow_room, rect.height()))
            inner.setLeft(rect.left() + arrow_room + Space.S)
        if self._check is not None and index == self._check[0]:
            inner.setLeft(rect.left() + self._draw_check(p, rect) + Space.S)
        sorted_here = self.isSortIndicatorShown() and self.sortIndicatorSection() == index and label
        arrow_w = Space.M if sorted_here else 0
        text_w = min(fm.horizontalAdvance(label), max(0, inner.width() - arrow_w - Space.XS))
        right = bool(align & Qt.AlignmentFlag.AlignRight)
        if right:
            text_rect = QRectF(inner.right() - text_w, inner.top(), text_w, inner.height())
            arrow_x = text_rect.left() - Space.XS - arrow_w
        else:
            text_rect = QRectF(inner.left(), inner.top(), text_w, inner.height())
            arrow_x = text_rect.right() + Space.XS
        p.drawText(
            text_rect,
            Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
            fm.elidedText(label, Qt.TextElideMode.ElideRight, int(text_w) + 1),
        )
        if sorted_here:
            # Drawn as a vector at the screen's resolution (a scaled bitmap looked blurry).
            p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            p.setPen(
                QPen(QColor(t.text2), 1.6, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
            )
            cx, cy, half = arrow_x + arrow_w / 2, rect.center().y() + 0.5, arrow_w * 0.28
            dy = -half / 2 if self.sortIndicatorOrder() == Qt.SortOrder.AscendingOrder else half / 2
            path = QPainterPath()
            path.moveTo(cx - half, cy - dy)
            path.lineTo(cx, cy + dy)
            path.lineTo(cx + half, cy - dy)
            p.drawPath(path)
        p.restore()


def header_of(view: QAbstractItemView) -> Header:
    """The app's header of a list or table (every list gets one through filelist.make_sortable or
    install_header)."""
    h = view.horizontalHeader() if isinstance(view, QTableView) else view.header() if isinstance(view, QTreeView) \
        else None
    if not isinstance(h, Header):
        raise TypeError(f"{type(view).__name__} has no app header")
    return h
