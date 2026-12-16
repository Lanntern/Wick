"""Smooth scrolling: lists move by pixels rather than a whole row at a time, and a mouse wheel's notches glide
instead of jumping (as in Windows 11's own apps and browsers).

Only a mouse wheel's notches are animated. A trackpad or a free-spinning wheel already sends small steps that Qt
shows smoothly, and with a key held (Ctrl to zoom, Shift for a page) the wheel does what Qt does. How far a notch
goes is still Qt's own (the system's "lines per notch", partial notches added up, the end of the list): the
event is handed to the scroll area, which moves its scroll bar, and the move is then replayed as a glide. With
animations turned off in the system (Windows: "Animation effects"; macOS: "Reduce motion") a notch jumps as before.
"""

from __future__ import annotations

from PySide6.QtCore import QEasingCurve, QEvent, QObject, QPropertyAnimation, Qt
from PySide6.QtGui import QWheelEvent
from PySide6.QtWidgets import QAbstractScrollArea, QApplication, QScrollBar

from . import style

GLIDE_MS = 160


def _is_notch(ev: QWheelEvent) -> bool:
    """A mouse wheel's click, with no key held (not a trackpad's or free-spinning wheel's own smooth steps)."""
    return (ev.pixelDelta().isNull() and ev.phase() == Qt.ScrollPhase.NoScrollPhase
            and ev.modifiers() == Qt.KeyboardModifier.NoModifier)


class _Glide(QObject):
    """Turns a scroll area's wheel notches into short glides (installed on its viewport by smooth())."""

    def __init__(self, area: QAbstractScrollArea):
        super().__init__(area)
        self.area = area
        self._passing = False
        self._anims: dict[Qt.Orientation, QPropertyAnimation] = {}

    def _anim(self, bar: QScrollBar) -> QPropertyAnimation:
        anim = self._anims.get(bar.orientation())
        if anim is None or anim.targetObject() is not bar:
            anim = QPropertyAnimation(bar, b"value", self)
            anim.setDuration(GLIDE_MS)
            anim.setEasingCurve(QEasingCurve.Type.OutCubic)

            def moved(value: int, anim=anim) -> None:   # dragged, a key or a click: that wins over the glide
                if (not self._passing and anim.state() == QPropertyAnimation.State.Running
                        and value != anim.currentValue()):
                    anim.stop()

            bar.valueChanged.connect(moved)
            bar.sliderPressed.connect(anim.stop)
            self._anims[bar.orientation()] = anim
        return anim

    def eventFilter(self, obj, ev):
        if self._passing or ev.type() != QEvent.Type.Wheel:
            return False
        try:
            if not _is_notch(ev) or not style.animations_on():
                return False
            bars = (self.area.verticalScrollBar(), self.area.horizontalScrollBar())
            before = [b.value() for b in bars]
            self._passing = True
            try:
                QApplication.sendEvent(obj, ev)          # Qt works out how far the notch goes, and moves the bar
            finally:
                self._passing = False
            moved = [(b, old) for b, old in zip(bars, before, strict=True) if b.value() != old]
            if not moved:
                return False   # (at the end of the list: Qt handles it again and passes it on, to an outer page)
            for bar, old in moved:
                anim = self._anim(bar)
                start = old
                end = bar.value()
                if anim.state() == QPropertyAnimation.State.Running:
                    end += int(anim.endValue()) - old        # another notch while gliding: carry on past the last one
                    anim.stop()
                end = max(bar.minimum(), min(bar.maximum(), end))
                bar.setValue(start)                          # (back where it was, unseen: nothing painted yet)
                anim.setStartValue(start)
                anim.setEndValue(end)
                anim.start()
            return True
        except RuntimeError:   # (the scroll area is being deleted)
            return False


_live: dict[int, _Glide] = {}
"""Every filter, until its scroll area is destroyed. (A scroll area Qt made itself, such as a dropdown's list, has
only a passing Python object: the filter's own would go with it, and Qt would then call a bare one.)"""


def smooth(area: QAbstractScrollArea) -> None:
    """Glide this scroll area's wheel notches (once per scroll area; the style does it for every one)."""
    from PySide6.QtWidgets import QHeaderView

    if area.property("_glide") is True or isinstance(area, QHeaderView):   # (a header scrolls with its list)
        return
    area.setProperty("_glide", True)
    glide = _Glide(area)
    key = id(glide)
    _live[key] = glide
    area.destroyed.connect(lambda *_: _live.pop(key, None))
    area.viewport().installEventFilter(glide)
