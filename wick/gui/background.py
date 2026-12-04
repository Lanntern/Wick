"""The main window's background chores: start-up housekeeping, the monthly scan, the low free space check, power
state, update checks and the game watcher (the main window's BackgroundMixin)."""

from __future__ import annotations

import json
import os
import shutil
import sys
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import QThread, QTimer, Signal

from .. import APP_NAME, __version__, scanner
from ..formats import human
from ..log import log
from .window_base import Mixin

if TYPE_CHECKING:
    from ..cleanup.gamewatch import GameWatcher



class BackgroundMixin(Mixin):
    def _housekeeping(self) -> None:
        """Startup chores: file index on/off, history retention, stale index entries."""
        from .. import index, journal

        index.set_enabled(bool(self.qsettings.value("index_enabled", True, bool)))
        try:
            removed = journal.prune(float(str(self.qsettings.value("history_days", 0, int))))
            if removed:
                log.info("Removed %d run(s) older than the history limit", removed)
        except OSError:
            pass
        QTimer.singleShot(5000, index.prune)

        def prune_parts() -> None:  # videos stopped part-way and not carried on for two weeks
            from .. import chunked

            try:
                chunked.prune()
            except OSError:
                pass

        QTimer.singleShot(7000, prune_parts)
        self._recompress: QThread | None = None
        if self.qsettings.value("appcompress/recompress", True, bool):
            QTimer.singleShot(3 * 60 * 1000, self.recompress_updated_games)  # after start-up settles
        self._recompress_timer = QTimer(self, interval=15 * 60 * 1000)
        self._recompress_timer.timeout.connect(self.recompress_updated_games)
        self._recompress_timer.start()
        self._game_watcher: GameWatcher | None = None
        self._refresh_game_watcher()
        self._game_event_timer = QTimer(self, interval=30 * 1000)
        self._game_event_timer.timeout.connect(self._game_update_event)
        self._game_event_timer.start()

    MONTHLY_DAYS = 30
    MONTHLY_MIN = 1024**3  # only worth a notification from 1 GB

    def _setup_monthly(self) -> None:
        """Settings › Check for savings once a month (off by default): a quiet look through Home's folders,
        and one notification if there's a good amount to free. Nothing is ever changed by it."""
        self._monthly_running = False
        self._monthly_timer = QTimer(self, interval=60 * 60 * 1000)  # hourly: is a check due?
        self._monthly_timer.timeout.connect(self._monthly_due)
        self._monthly_timer.start()
        QTimer.singleShot(10 * 60 * 1000, self._monthly_due)  # ten minutes after start-up
        self.home.analyzed.connect(self._monthly_result)
        if self.tray is not None:
            self.tray.messageClicked.connect(self._message_clicked)

    def _monthly_due(self) -> bool:
        if not self.qsettings.value("monthly_check", False, bool) or self._monthly_running:
            return False
        if time.time() - float(str(self.qsettings.value("monthly/last", 0.0, float))) < self.MONTHLY_DAYS * 86400:
            return False
        if self.home.busy() or self.compress.busy():
            return False  # busy now: the next hourly look will try again
        self._monthly_running = True
        self.home.analyze(background=True)
        return True

    def _monthly_result(self, ov) -> None:
        if not self._monthly_running:
            return
        self._monthly_running = False
        if ov.cancelled:
            return
        self.qsettings.setValue("monthly/last", time.time())
        extra = 0
        if ov.space is not None:
            from .. import space

            extra = ov.space.sizes.get(space.CACHES, 0) + ov.space.sizes.get(space.BIN, 0)
        total = ov.likely + extra
        if total < self.MONTHLY_MIN:
            return
        self._last_notice = "monthly"
        self.tray_message(
            f"About {human(total)} could be freed. Open Wick to see where. Nothing has been changed yet.", force=True
        )

    def _message_clicked(self) -> None:
        if getattr(self, "_last_notice", "") in ("monthly", "low_space"):
            self.show_window()
            self.go_to(self.home)

    # When a drive is almost full (Settings › When a drive is almost full): "off", "notify", or "clean", which
    # also clears the app caches Clean Up marks as safe. Those are deleted for good: on a full drive, moving them
    # to the Recycle Bin (on the same drive) wouldn't free anything. Apps rebuild them.
    LOW_SPACE_CHOICES = {"off": "Do nothing", "notify": "Let me know", "clean": "Let me know and clear app caches"}
    LOW_SPACE_FRACTION = 0.10  # almost full: less than 10% free…
    LOW_SPACE_CAP = 20 * 1024**3  # …or less than 20 GB on big drives

    @classmethod
    def almost_full(cls, total: int, free: int) -> bool:
        return free < min(total * cls.LOW_SPACE_FRACTION, cls.LOW_SPACE_CAP)

    def _setup_low_space(self) -> None:
        self._low_space_busy = False
        self._low_space_done.connect(self._low_space_cleared)
        self._low_space_timer = QTimer(self, interval=30 * 60 * 1000)
        self._low_space_timer.timeout.connect(self.check_low_space)
        self._low_space_timer.start()
        QTimer.singleShot(2 * 60 * 1000, self.check_low_space)  # once start-up has settled

    def _watched_drives(self) -> list[Path]:
        system = Path((os.environ.get("SystemDrive") or "C:") + "\\") if sys.platform == "win32" else Path("/")
        drives = [system]
        for root in getattr(self.home, "roots", [])[:1]:
            anchor = Path(Path(root).anchor or "/")
            if anchor not in drives:
                drives.append(anchor)
        return drives

    def check_low_space(self) -> list[Path]:
        """Drives that are almost full and haven't been mentioned today; mentions them (and clears caches in
        "clean" mode). Returns them."""

        mode = str(self.qsettings.value("low_space", "notify", str))
        if mode == "off" or self._low_space_busy:
            return []
        low = []
        for drive in self._watched_drives():
            try:
                usage = shutil.disk_usage(drive)
            except OSError:
                continue
            key = "low_space/last/" + (drive.drive or str(drive)).replace("\\", "").replace("/", "root")
            if (
                not self.almost_full(usage.total, usage.free)
                or time.time() - float(str(self.qsettings.value(key, 0.0, float))) < 86400
            ):
                continue
            self.qsettings.setValue(key, time.time())
            low.append((drive, usage.free))
        if not low:
            return []
        drive, free = low[0]
        name = drive.drive or "Your main drive"
        self._last_notice = "low_space"
        if mode != "clean":
            self.tray_message(
                f"{name} is almost full ({human(free)} free). Open Wick to see what can be freed.", force=True
            )
            return [d for d, _ in low]
        self._low_space_busy = True

        def clear() -> None:
            freed = 0
            try:
                from ..cleanup import actions, caches

                safe = [c for c in caches.find_caches().items if c.selected]
                outcomes, _run = actions.apply(safe, actions.TRASH, "caches", Path.home())
                freed = actions.empty_from_trash(outcomes)[1]
            except Exception:  # noqa: BLE001 - the notice still goes out
                from ..log import ignored

                ignored("gui.main_window.check_low_space")
            self._low_space_done.emit(name, int(free), int(freed))

        threading.Thread(target=clear, name="low-space-clean", daemon=True).start()
        return [d for d, _ in low]

    def _low_space_cleared(self, name: str, free, freed) -> None:
        self._low_space_busy = False
        self._last_notice = "low_space"
        self.tray_message(
            f"{name} is almost full. Wick cleared {human(freed)} of app caches; open it to see what else can be freed."
            if freed
            else f"{name} is almost full ({human(free)} free). Open Wick to see what can be freed.",
            force=True,
        )

    def _setup_power(self) -> None:
        from .. import power

        power.ENABLED = bool(self.qsettings.value("keep_awake", True, bool))

        scanner.FAST_DRIVES = bool(self.qsettings.value("fast_drive_scan", True, bool))
        from .. import everything

        everything.ENABLED = bool(self.qsettings.value("use_everything", True, bool))
        self.on_battery = power.on_battery()
        self._power_timer = QTimer(self, interval=15_000)
        self._power_timer.timeout.connect(self._poll_power)
        self._power_timer.start()

    def _poll_power(self) -> None:
        from .. import power

        now = power.on_battery()
        if now != self.on_battery:
            self.on_battery = now
            self.power_changed.emit(bool(now))

    def battery_pause(self) -> bool:
        """Should jobs pause now? (On battery, and Settings › Pause on battery power is on.)"""
        return bool(self.on_battery) and bool(self.qsettings.value("pause_on_battery", False, bool))

    def _setup_updates(self) -> None:
        """Show an update found earlier, and check again when Settings' frequency says so (in the background)."""
        self._update_check: QThread | None = None
        self._release = None
        self.sidebar.update_btn.clicked.connect(self._show_update)
        from .. import updates

        cached = str(self.qsettings.value("updates/available", "", str))
        if cached and updates.newer(cached):  # remembered from an earlier check: no network needed
            self.sidebar.set_update(cached, bool(self.qsettings.value("updates/security", False, bool)))
        last = float(str(self.qsettings.value("updates/last_check", 0.0, float)))
        if (
            updates.due(updates.frequency(self.qsettings), last, time.time())
            and os.environ.get("WICK_NO_NETWORK") != "1"
        ):  # tests and offline builds
            QTimer.singleShot(30 * 1000, self.check_for_updates)  # once start-up has settled

    def check_for_updates(self, manual: bool = False) -> None:
        """Ask GitHub whether a newer version exists (in the background). ``manual``: from Check Now, so say
        what happened even when there's nothing new."""
        from PySide6.QtCore import QThread

        from .. import updates

        if self._update_check is not None and self._update_check.isRunning():
            return

        class Check(QThread):
            done = Signal(object, str)

            def run(self) -> None:
                try:
                    self.done.emit(updates.check(), "")
                except updates.CheckFailed as e:
                    self.done.emit(None, str(e))
                except Exception as e:  # noqa: BLE001 - say it couldn't check, never leave "Checking…" up
                    log.exception("Update check failed")
                    self.done.emit(None, f"{type(e).__name__}: {e}")

        def finished(release, error: str) -> None:
            settings_page = self.built("app_settings")
            if error:
                log.info("Update check: %s", error)
                if settings_page is not None:
                    settings_page.show_update_status(f"Couldn't check: {error}.")
                return
            self.qsettings.setValue("updates/last_check", time.time())
            self.qsettings.setValue("updates/available", release.version if release else "")
            self.qsettings.setValue("updates/security", bool(release and release.security))
            self._release = release
            self.sidebar.set_update(release.version if release else None, bool(release and release.security))
            if settings_page is not None:
                settings_page.show_update_status()
            if release and not manual:
                self.tray_message(
                    f"{APP_NAME} {release.version} is available"
                    + (" with security fixes." if release.security else "."),
                    actions=[("Details", "update")],
                    launch="update",
                )
            if manual and release:
                self._show_update()

        self._update_check = Check(self)
        self._update_check.done.connect(finished)
        if manual and self.built("app_settings") is not None:
            self.app_settings.show_update_status("Checking…")
        self._update_check.start()

    def _show_update(self) -> None:
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices

        from .. import updates
        from .dialogs import choose

        version = self._release.version if self._release else self.qsettings.value("updates/available", "", str)
        if not version:
            return
        security = self._release.security if self._release else self.qsettings.value("updates/security", False, bool)
        url = self._release.url if self._release else updates.PAGE
        notes = (self._release.notes.strip() if self._release else "")[:600]
        info = (
            "It includes security fixes for components that open your files, so it's worth installing soon. "
            if security
            else ""
        ) + (f"\n\n{notes}" if notes else "")
        title = f"{APP_NAME} {version} is available (you have {__version__})."
        source = updates.install_source()
        if source in updates.PACKAGE_MANAGERS:
            # Installed with Scoop or winget: updating through it keeps it tracking this copy.
            manager, command = updates.PACKAGE_MANAGERS[source]
            how = f"You installed {APP_NAME} with {manager}, so update it there:\n\n{command}"
            if choose(self, title, (how + ("\n\n" + info.strip() if info.strip() else "")), "Later", "Copy Command"):
                from PySide6.QtGui import QGuiApplication

                QGuiApplication.clipboard().setText(command)
            return
        if choose(self, title, info.strip(), "Later", "Open Download Page"):
            QDesktopServices.openUrl(QUrl(url))

    def recompress_updated_games(self) -> None:
        """Games this app compressed get uncompressed files when they update: compress those again, in the
        background (games that are running, use DirectStorage or need administrator rights are skipped)."""
        if not self.qsettings.value("appcompress/recompress", True, bool) or self.battery_pause():
            return

        from PySide6.QtCore import QThread

        from ..cleanup import appcompress

        self._refresh_game_watcher()
        if self.qsettings.value("appcompress/idle_only", True, bool) and appcompress.idle_seconds() < 300:
            return

        try:
            folder_preferences = json.loads(str(self.qsettings.value("appcompress/folder_options", "{}", str)))
            if not isinstance(folder_preferences, dict):
                folder_preferences = {}
            folder_preferences = {key: value for key, value in folder_preferences.items() if isinstance(value, dict)}
        except ValueError:
            folder_preferences = {}

        if not appcompress.supported() or (self._recompress is not None and self._recompress.isRunning()):
            return
        if self.compress.busy() or any(
            p.busy() for p in (self.built("converter"), self.built("metadata"), self.built("cleanup")) if p is not None
        ):
            return
        if self._game_watcher is not None:
            self._game_watcher.changed.clear()

        class Recompress(QThread):
            done = Signal(object, object)
            progress = Signal(str)

            def __init__(self, parent=None):
                super().__init__(parent)
                self.cancel = threading.Event()

            def run(self) -> None:
                from .. import power

                try:
                    with power.background():
                        self.done.emit(
                            *appcompress.recompress_updated(
                                progress=self.progress.emit, cancel=self.cancel, preferences=folder_preferences
                            )
                        )
                except Exception as e:  # noqa: BLE001 - a background nicety
                    log.warning("Re-compressing updated games failed: %s", e)

        def finished(done, notes) -> None:

            if done:
                saved = sum(b for _, b in done)
                names = ", ".join(f.name for f, _ in done[:3]) + (" and more" if len(done) > 3 else "")
                log.info("Re-compressed %d updated game(s), saved %d bytes", len(done), saved)
                self.tray_message(f"Compressed {names} again after an update, saving {human(saved)}.")
                self.history.refresh()
            for note in notes:
                log.info(note)

        self._recompress = Recompress(self)
        self._recompress.progress.connect(lambda message: setattr(self._recompress, "stage", message))
        self._recompress.done.connect(finished)
        self._recompress.start()

    def _refresh_game_watcher(self):
        from ..cleanup import appcompress
        from ..cleanup.gamewatch import GameWatcher

        folders = (
            [p for p, _ in appcompress.compressed_folders()]
            if self.qsettings.value("appcompress/recompress", True, bool)
            else []
        )
        wanted = tuple(sorted({str(p.resolve()) for p in folders}))
        previous = getattr(self, "_game_watcher", None)
        if previous is not None and previous.folders == wanted:
            return
        if previous is not None:
            previous.stop()
        self._game_watcher = GameWatcher(folders)

    def _game_update_event(self):
        self._refresh_game_watcher()
        watcher = self._game_watcher
        if watcher is not None and watcher.changed.is_set():
            import time

            if time.monotonic() - watcher.last_change >= 60:
                self.recompress_updated_games()
