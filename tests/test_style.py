"""Accessibility: every text color meets WCAG AA (4.5:1) on the surfaces it's used on."""

import pytest

pytest.importorskip("PySide6")

from wick.gui.style import DARK, LIGHT, contrast_ratio

AA = 4.5


@pytest.mark.parametrize("t", [LIGHT, DARK], ids=["light", "dark"])
def test_text_contrast(t):
    pairs = {
        "text on window": (t.text, t.window), "text on card": (t.text, t.card),
        "secondary on window": (t.text2, t.window), "secondary on card": (t.text2, t.card),
        "secondary on sidebar": (t.text2, t.sidebar), "text on sidebar": (t.text, t.sidebar),
        "accent text on card": (t.accent_text, t.card), "accent text on soft": (t.accent_text, t.accent_soft),
        "button text": (t.on_accent, t.accent), "success pill": (t.success, t.success_soft),
        "danger pill": (t.danger, t.danger_soft), "neutral pill": (t.text2, t.neutral_soft),
        "text on selection": (t.text, t.accent_soft), "text on control": (t.text, t.control),
    }
    failing = {k: round(contrast_ratio(*v), 2) for k, v in pairs.items() if contrast_ratio(*v) < AA}
    assert not failing, failing


@pytest.mark.parametrize("mode", ["light", "dark"])
def test_controls_share_one_height(mode):
    """Buttons (with/without icons, primary, focused), dropdowns, number and text fields: one height."""
    import os

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication, QComboBox, QGridLayout, QLineEdit, QSpinBox, QWidget

    app = QApplication.instance() or QApplication([])
    from wick.gui import style
    from wick.gui.widgets import button

    style.apply_style(mode)
    w = QWidget()
    g = QGridLayout(w)
    combo = QComboBox()
    combo.addItems(["Keep all", "Remove location"])
    controls = [button("Plain"), button("With icon", "", "files"), button("Primary", "primary", "compress"),
                combo, QSpinBox(), QLineEdit("text")]
    for i, c in enumerate(controls):
        g.addWidget(c, 0, i)
    w.show()
    controls[0].setFocus()
    app.processEvents()
    heights = {type(c).__name__ + (c.text() if hasattr(c, "text") and callable(c.text) else ""): c.height()
               for c in controls}
    assert set(heights.values()) == {style.Size.CONTROL}, heights
    w.close()


@pytest.mark.parametrize("accent", ["#0078D4", "#FFB900", "#E3008C", "#00CC6A", "#744DA9", "#FFFFFF", "#101010"])
@pytest.mark.parametrize("theme", ["light", "dark"])
def test_windows_accent_colors_stay_readable(accent, theme):
    """Any Windows accent (even pale yellow or near-black) gives buttons and accent text AA contrast."""
    from wick.gui.style import DARK, LIGHT, with_accent

    base = LIGHT if theme == "light" else DARK
    t = with_accent(base, accent)
    assert contrast_ratio(t.on_accent, t.accent) >= 4.5
    assert contrast_ratio(t.accent_text, t.card) >= 4.5 and contrast_ratio(t.accent_text, t.window) >= 4.5
    assert t.accent_soft != t.card and t.window == base.window          # only accent colors change


def test_high_contrast_uses_the_users_colors():
    """In a Windows contrast theme, everything the app draws itself takes the theme's colors."""
    from PySide6.QtGui import QColor, QPalette
    from PySide6.QtWidgets import QApplication

    from wick.gui.style import contrast_ratio, high_contrast_tokens

    QApplication.instance() or QApplication([])
    pal = QPalette()
    for role, color in ((QPalette.Window, "#000000"), (QPalette.Base, "#000000"), (QPalette.WindowText, "#FFFF00"),
                         (QPalette.Highlight, "#1AEBFF"), (QPalette.HighlightedText, "#000000"),
                         (QPalette.Button, "#000000"), (QPalette.ButtonText, "#FFFFFF"),
                         (QPalette.Link, "#75E9FC")):
        pal.setColor(QPalette.Active, role, QColor(color))
    t = high_contrast_tokens(pal)
    assert t.dark and t.window == "#000000" and t.text == t.text2 == "#FFFF00"
    assert t.accent == "#1AEBFF" and t.on_accent == "#000000" and t.accent_text == "#75E9FC"
    assert t.danger == t.success == t.text                       # no colors of the app's own
    assert contrast_ratio(t.text, t.window) >= 7 and contrast_ratio(t.on_accent, t.accent) >= 7


def test_focus_rings_only_for_keyboard_focus():
    """Like Windows: a button focused by a click or a window opening shows no ring; Tab (or a shortcut) does.
    (The filter is called directly: earlier tests may leave a QGuiApplication, which doesn't route widget events.)"""
    from PySide6.QtCore import QEvent, Qt
    from PySide6.QtGui import QFocusEvent, QGuiApplication
    from PySide6.QtWidgets import QApplication, QPushButton

    from wick.gui import style

    if QGuiApplication.instance() is None:
        QApplication([])
    if not isinstance(QGuiApplication.instance(), QApplication):
        import pytest

        pytest.skip("an earlier test made a QGuiApplication (no widgets possible)")
    focus = style._FocusVisible()
    b = QPushButton("OK")
    for reason, ring in ((Qt.MouseFocusReason, False), (Qt.ActiveWindowFocusReason, False),
                         (Qt.OtherFocusReason, False), (Qt.TabFocusReason, True), (Qt.ShortcutFocusReason, True)):
        focus.eventFilter(b, QFocusEvent(QEvent.FocusIn, reason))
        assert (b.property("kbfocus") is True) == ring, reason
        focus.eventFilter(b, QFocusEvent(QEvent.FocusOut, Qt.OtherFocusReason))
        assert b.property("kbfocus") is not True


def test_tooltips_are_cards_under_the_control():
    """A tooltip is the app's own card, centered under the control it describes (not at the pointer), wrapped
    when long, and gone when asked."""
    from PySide6.QtCore import QEvent, QPoint
    from PySide6.QtGui import QGuiApplication, QHelpEvent
    from PySide6.QtWidgets import QApplication, QPushButton

    from wick.gui import style

    if QGuiApplication.instance() is None:
        QApplication([])
    if not isinstance(QGuiApplication.instance(), QApplication):
        import pytest

        pytest.skip("an earlier test made a QGuiApplication (no widgets possible)")
    b = QPushButton("1 task running")
    b.setToolTip("Home analysis: Working...")
    b.resize(300, 40)
    b.move(400, 300)
    b.show()
    tips = style._Tooltips()
    pointer = b.mapToGlobal(QPoint(290, 5))                    # near the button's right edge
    assert tips.eventFilter(b, QHelpEvent(QEvent.ToolTip, QPoint(290, 5), pointer)) is True
    card = style._state.tip_card
    assert card.isVisible() and card.label.text() == "Home analysis: Working..."
    below = b.mapToGlobal(QPoint(0, b.height()))
    assert card.y() >= below.y()                               # under the button, not over it
    assert abs(card.geometry().center().x() - b.mapToGlobal(b.rect().center()).x()) <= 2   # centered on it
    style.show_tip("word " * 80, b)
    assert card.label.wordWrap() and card.width() < 700        # long text wraps at a reading width
    style.hide_tip()
    assert not card.isVisible()
    b.setToolTip("")
    assert tips.eventFilter(b, QHelpEvent(QEvent.ToolTip, QPoint(5, 5), pointer)) is False


def _widgets_app():
    from PySide6.QtGui import QGuiApplication
    from PySide6.QtWidgets import QApplication

    if QGuiApplication.instance() is None:
        QApplication([])
    if not isinstance(QGuiApplication.instance(), QApplication):
        pytest.skip("an earlier test made a QGuiApplication (no widgets possible)")
    return QGuiApplication.instance()


def _long_list(glide: bool):
    from PySide6.QtWidgets import QAbstractItemView, QTreeWidget, QTreeWidgetItem

    from wick.gui.smooth_scroll import smooth

    tree = QTreeWidget()
    tree.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
    if not glide:
        tree.setProperty("_glide", True)     # (Qt's own wheel, to compare with: once the app's style is set, as an
                                             # earlier test may have, it would glide too)
    for i in range(300):
        QTreeWidgetItem(tree, [f"row {i}"])
    tree.resize(300, 300)
    tree.show()
    _settle(0.05)                                               # (laid out: its scroll range is known)
    if glide:
        smooth(tree)
    return tree


def _wheel(view, angle: int = -120, pixels: int = 0, modifiers=None) -> None:
    from PySide6.QtCore import QPoint, QPointF, Qt
    from PySide6.QtGui import QWheelEvent
    from PySide6.QtWidgets import QApplication

    at = QPointF(50, 50)
    ev = QWheelEvent(at, QPointF(view.viewport().mapToGlobal(QPoint(50, 50))), QPoint(0, pixels), QPoint(0, angle),
                     Qt.MouseButton.NoButton, modifiers or Qt.KeyboardModifier.NoModifier,
                     Qt.ScrollPhase.ScrollUpdate if pixels else Qt.ScrollPhase.NoScrollPhase, False)
    QApplication.sendEvent(view.viewport(), ev)


def _settle(seconds: float = 0.5) -> None:
    import time

    from PySide6.QtWidgets import QApplication

    end = time.monotonic() + seconds
    while time.monotonic() < end:
        QApplication.processEvents()
        time.sleep(0.01)


def test_lists_scroll_by_pixels_not_whole_rows():
    from PySide6.QtWidgets import QAbstractItemView, QTableView, QTreeWidget

    from wick.gui import style

    _widgets_app()
    app_style = style._app_style()
    for view in (QTreeWidget(), QTableView()):
        view.setStyle(app_style)
        assert view.verticalScrollMode() == QAbstractItemView.ScrollMode.ScrollPerPixel, type(view).__name__
        assert view.horizontalScrollMode() == QAbstractItemView.ScrollMode.ScrollPerPixel, type(view).__name__


def test_a_wheel_notch_glides_as_far_as_qt_would_jump(monkeypatch):
    from PySide6.QtCore import Qt

    from wick.gui import smooth_scroll, style

    _widgets_app()
    monkeypatch.setattr(style, "animations_on", lambda: True)
    plain, smooth = _long_list(glide=False), _long_list(glide=True)
    _wheel(plain)
    jump = plain.verticalScrollBar().value()
    assert jump > 0
    _wheel(smooth)
    bar = smooth.verticalScrollBar()
    assert bar.value() < jump                                   # not there at once: it glides
    # (through steps in between: read at set points of the glide's own clock, not by waiting, which on a busy
    # machine can miss every frame but one)
    glide = next(g for g in smooth_scroll._live.values() if g.area is smooth)
    anim = glide._anims[Qt.Orientation.Vertical]
    steps = []
    for t in (smooth_scroll.GLIDE_MS // 4, smooth_scroll.GLIDE_MS // 2, 3 * smooth_scroll.GLIDE_MS // 4):
        anim.setCurrentTime(t)
        steps.append(bar.value())
    assert 0 < steps[0] < steps[1] < steps[2] < jump, steps
    _settle()
    assert bar.value() == jump                                  # and ends where Qt's own jump would

    _wheel(smooth)
    _wheel(smooth)                                              # two more notches while gliding: they add up
    _settle()
    assert smooth.verticalScrollBar().value() == 3 * jump


def test_trackpads_keys_and_reduced_motion_scroll_at_once(monkeypatch):
    from PySide6.QtCore import Qt

    from wick.gui import style

    _widgets_app()
    monkeypatch.setattr(style, "animations_on", lambda: True)
    for kind in ("trackpad", "ctrl", "reduced motion"):
        plain, smooth = _long_list(glide=False), _long_list(glide=True)
        if kind == "reduced motion":
            monkeypatch.setattr(style, "animations_on", lambda: False)
        args = {"trackpad": {"pixels": -40}, "ctrl": {"modifiers": Qt.KeyboardModifier.ControlModifier}}.get(kind, {})
        _wheel(plain, **args)
        _wheel(smooth, **args)
        assert smooth.verticalScrollBar().value() == plain.verticalScrollBar().value(), kind


def test_a_glide_gives_way_and_the_end_of_a_list_passes_the_wheel_on(monkeypatch):
    from wick.gui import smooth_scroll, style

    _widgets_app()
    monkeypatch.setattr(style, "animations_on", lambda: True)
    tree = _long_list(glide=True)
    bar = tree.verticalScrollBar()
    for _ in range(3):
        _wheel(tree)
    bar.setValue(5)                                             # an arrow key or the scroll bar mid-glide: it wins
    _settle()
    assert bar.value() == 5

    bar.setValue(bar.maximum())
    glide = smooth_scroll._live[next(k for k, g in smooth_scroll._live.items() if g.area is tree)]
    from PySide6.QtCore import QPoint, QPointF, Qt
    from PySide6.QtGui import QWheelEvent

    down = QWheelEvent(QPointF(50, 50), QPointF(50, 50), QPoint(), QPoint(0, -120), Qt.MouseButton.NoButton,
                       Qt.KeyboardModifier.NoModifier, Qt.ScrollPhase.NoScrollPhase, False)
    assert glide.eventFilter(tree.viewport(), down) is False   # at the end: left to Qt (and an outer page)
    assert bar.value() == bar.maximum()


def test_long_paths_in_lists_keep_their_file_name():
    from PySide6.QtCore import Qt

    from wick.gui.filelist import file_tree

    _widgets_app()
    assert file_tree("Files", ["Name"]).textElideMode() == Qt.TextElideMode.ElideMiddle


def test_with_animations_off_sections_open_at_once(monkeypatch):
    from PySide6.QtWidgets import QLabel

    from wick.gui import widgets

    _widgets_app()
    section = widgets.Section("Details", QLabel("inside"), expanded=False)
    section.show()
    _settle(0.05)
    monkeypatch.setattr(widgets, "animations_on", lambda: False)
    section.toggle.setChecked(True)
    assert section._slide is None and section.content.isVisible()      # open now, not after a slide
    monkeypatch.setattr(widgets, "animations_on", lambda: True)
    section.toggle.setChecked(False)
    assert section._slide is not None                                  # (as before when they're on)
