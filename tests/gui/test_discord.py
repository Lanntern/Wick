"""Compress for sharing from the clipboard, the system-wide shortcut's rules, the menu bar panel and the Mac icons."""

import dataclasses

import pytest
from PIL import Image

from .conftest import _wait


def test_the_shortcut_never_takes_plain_bold():
    from wick.gui import hotkey

    assert hotkey.DEFAULT in hotkey.CHOICES
    for label, extra, _key in hotkey.CHOICES.values():
        assert extra in ("shift", "alt") and label not in ("⌘B", "Ctrl+B")


def test_copied_files_come_back_fitted_and_ready_to_paste(win, tmp_path, monkeypatch):
    from PySide6.QtCore import QMimeData, QUrl
    from PySide6.QtGui import QGuiApplication

    src = tmp_path / "big.png"
    Image.effect_noise((1200, 900), 70).convert("RGB").save(src)
    data = QMimeData()
    data.setUrls([QUrl.fromLocalFile(str(src))])
    QGuiApplication.clipboard().setMimeData(data)
    share = win.clipboard_share
    share.app_key = "discord"
    import wick.share as core

    limit = src.stat().st_size // 4
    monkeypatch.setitem(core.APPS, "discord", dataclasses.replace(core.APPS["discord"], limit=limit))
    try:
        share.run()
        assert _wait(lambda: not share.busy() and share.panel is not None and share.panel.isVisible(), 60)
        urls = QGuiApplication.clipboard().mimeData().urls()
        assert len(urls) == 1
        out = urls[0].toLocalFile()
        assert out != str(src) and out.endswith(".jpg")
        from pathlib import Path

        assert Path(out).stat().st_size <= limit
        assert share.panel.title.text() == "Ready to paste"
        from PySide6.QtCore import Qt

        assert share.panel.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)    # ⌘V still goes to Discord
    finally:
        share.panel.hide()


def test_a_copied_picture_works_too(win):
    from PySide6.QtGui import QColor, QGuiApplication, QImage

    image = QImage(200, 100, QImage.Format.Format_RGB32)
    image.fill(QColor("teal"))
    QGuiApplication.clipboard().setImage(image)
    share = win.clipboard_share
    share.run()
    assert _wait(lambda: not share.busy() and share.panel is not None and share.panel.isVisible(), 30)
    urls = QGuiApplication.clipboard().mimeData().urls()
    assert urls and urls[0].toLocalFile().endswith(".png")      # (it fits and Discord shows PNGs: as it is)
    share.panel.hide()


def test_an_empty_clipboard_says_what_to_do(win):
    from PySide6.QtGui import QGuiApplication

    QGuiApplication.clipboard().clear()
    win.clipboard_share.run()
    panel = win.clipboard_share.panel
    assert panel is not None and panel.isVisible() and panel.title.text() == "Nothing to compress"
    panel.hide()


def test_the_limit_chosen_in_settings_is_used(win):
    settings = win.app_settings
    index = settings.discord_limit.findData("discord_nitro")
    settings.discord_limit.setCurrentIndex(index)
    assert win.clipboard_share.app_key == "discord_nitro"
    settings.discord_limit.setCurrentIndex(settings.discord_limit.findData("whatsapp"))
    assert win.clipboard_share.app().name == "WhatsApp" == win.clipboard_share.app().label.split(",")[0]
    settings.discord_limit.setCurrentIndex(settings.discord_limit.findData("discord"))
    assert win.clipboard_share.app_key == "discord"


def test_the_menu_bar_panel_shows_whats_running_and_a_suggestion(win, monkeypatch):
    from wick import overview
    from wick.activity import Activity
    from wick.gui.tray_panel import TrayPanel

    panel = TrayPanel(win)
    monkeypatch.setattr(win._activity_monitor, "tasks", [Activity("k", "Compress", "Encoding", 0.4)])
    ov = overview.Overview()
    monkeypatch.setattr(win, "last_overview", ov)
    panel.refresh()
    from PySide6.QtWidgets import QProgressBar, QPushButton

    assert "Compress" in [b.text() for b in panel.findChildren(QPushButton)]
    assert [b.value() for b in panel.findChildren(QProgressBar)] == [400]
    assert "Nothing worth compressing" in panel.suggestion.text()
    called = []
    monkeypatch.setattr(win, "compress_clipboard", lambda: called.append(1))
    panel.discord.click()
    assert called and not panel.isVisible()
    panel.deleteLater()


def test_mac_icons_follow_the_platforms_rules(monkeypatch):
    from wick.gui import main_window

    img = main_window.app_icon(mac_grid=True).pixmap(1024, 1024).toImage()
    assert img.pixelColor(60, 512).alpha() < 40                                 # outside the grid: empty
    assert img.pixelColor(512, 120).name() == "#0a6cdb"                         # the 824/1024 body
    full = main_window.app_icon(mac_grid=False).pixmap(256, 256).toImage()
    assert full.pixelColor(10, 128).name() == "#0a6cdb"                         # elsewhere: as before
    monkeypatch.setattr(main_window.sys, "platform", "darwin")
    tray = main_window.tray_icon()
    assert tray.isMask()                                                        # a template image: macOS colours it
    px = tray.pixmap(36, 36).toImage()
    colours = {px.pixelColor(x, y).name() for x in range(36) for y in range(36) if px.pixelColor(x, y).alpha() > 200}
    assert colours == {"#000000"}


@pytest.mark.parametrize("platform", ["darwin", "win32"])
def test_clicking_the_tray_icon(win, monkeypatch, platform):
    from PySide6.QtWidgets import QSystemTrayIcon

    from wick.gui import main_window

    if win.tray is None:
        pytest.skip("no system tray here")
    monkeypatch.setattr(main_window.sys, "platform", platform)
    shown = []
    monkeypatch.setattr(win, "show_window", lambda: shown.append(1))
    win._tray_clicked(QSystemTrayIcon.ActivationReason.Trigger)
    if platform == "darwin":
        assert not shown and win.tray_panel.isVisible()                       # the panel, not the window
        win.tray_panel.hide()
    else:
        assert shown


def test_home_says_compress_for_discord_exists(win, monkeypatch):
    """It was only in Settings and the tray's menu: Home says how to use it, with the shortcut when there is one."""
    from PySide6.QtWidgets import QPushButton

    home = win.home
    home.set_discord_shortcut("Ctrl+Alt+D")
    assert "press Ctrl+Alt+D anywhere" in home.discord_hint.text()
    home.set_discord_shortcut("")
    assert "choose an app below" in home.discord_hint.text()
    ran = []
    monkeypatch.setattr(win, "compress_clipboard", ran.append)
    menu = next(b for b in home.findChildren(QPushButton) if b.text() == "Compress Clipboard").menu()
    next(a for a in menu.actions() if a.text().startswith("WhatsApp")).trigger()
    assert ran == ["whatsapp"]
    win.apply_discord_settings()           # (as Wick starts: the shortcut it got, if any)
    assert (win.discord_shortcut_label() or "an app below") in home.discord_hint.text()
