"""What the main window's parts (shortcuts.py, background.py) may use of it: the window itself, its pages and a few
of its methods. MainWindow fills these in; this class only names them, so each part is type-checked on its own.

Only the type checker sees WindowBase as the parts' base class: at run time they're plain classes (Mixin), because
Qt connects signals and slots wrongly when two QObject subclasses share a base in one window class."""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal, overload

from PySide6.QtWidgets import QMainWindow

if TYPE_CHECKING:
    from PySide6.QtCore import QSettings, SignalInstance
    from PySide6.QtWidgets import QStackedWidget, QSystemTrayIcon, QWidget

    from .app_settings_tab import AppSettingsTab
    from .cleanup_tab import CleanupTab
    from .compress_tab import CompressTab
    from .convert_tab import ConvertTab
    from .history_tab import HistoryTab
    from .home_tab import HomeTab
    from .metadata_tab import MetadataTab
    from .sidebar import Sidebar
    from .watch_tab import WatchTab


class WindowBase(QMainWindow):
    power_changed: SignalInstance
    _low_space_done: SignalInstance
    qsettings: QSettings
    sidebar: Sidebar
    pages: QStackedWidget
    home: HomeTab
    compress: CompressTab
    watch: WatchTab
    tray: QSystemTrayIcon | None
    # Built the first time they're opened (MainWindow.__getattr__); built() looks without building.
    history: HistoryTab
    converter: ConvertTab
    metadata: MetadataTab
    cleanup: CleanupTab
    app_settings: AppSettingsTab

    if TYPE_CHECKING:
        @overload
        def built(self, name: Literal["history"]) -> HistoryTab | None: ...
        @overload
        def built(self, name: Literal["converter"]) -> ConvertTab | None: ...
        @overload
        def built(self, name: Literal["metadata"]) -> MetadataTab | None: ...
        @overload
        def built(self, name: Literal["cleanup"]) -> CleanupTab | None: ...
        @overload
        def built(self, name: Literal["app_settings"]) -> AppSettingsTab | None: ...
        def built(self, name: str) -> QWidget | None: ...
        def check_for_updates(self, manual: bool = False) -> None: ...
        def go_to(self, page: QWidget) -> None: ...
        def _go(self, index: int) -> None: ...
        def focus_page(self) -> None: ...
        def open_cleanup_tool(self, key: str) -> None: ...
        def show_window(self) -> None: ...
        def show_about(self) -> None: ...
        def tray_message(self, message: str, force: bool = False, actions=(), launch: str = "", pictures=()) -> None: ...
        def quit(self) -> None: ...


if TYPE_CHECKING:
    Mixin = WindowBase
else:
    Mixin = object
