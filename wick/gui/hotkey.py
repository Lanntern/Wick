"""A system-wide keyboard shortcut: works while another app is in front (macOS and Windows).

macOS: Carbon's RegisterEventHotKey (no Accessibility permission needed; the key press goes to Wick, not to the app
in front). Windows: RegisterHotKey, its WM_HOTKEY read by a native event filter. Elsewhere there is none (Wayland
has no such thing), and ``available()`` says so.
"""

from __future__ import annotations

import ctypes
import sys
from collections.abc import Callable
from typing import ClassVar

from PySide6.QtCore import QAbstractNativeEventFilter, QCoreApplication, QObject, Signal

# Choices offered in Settings: id -> (label on this platform, (modifiers, key) as each platform names them).
# Plain ⌘B / Ctrl+B is left out: it is Bold in Discord and every text editor, and a system-wide shortcut would
# take it from all of them.
CHOICES = {
    "cmd_shift_b": ("⌘⇧B" if sys.platform == "darwin" else "Ctrl+Shift+B", "shift", "B"),
    "cmd_opt_b": ("⌥⌘B" if sys.platform == "darwin" else "Ctrl+Alt+B", "alt", "B"),
    "cmd_shift_v": ("⌘⇧V" if sys.platform == "darwin" else "Ctrl+Shift+V", "shift", "V"),
}
DEFAULT = "cmd_shift_b"

_MAC_KEYS = {"B": 11, "V": 9}                 # kVK_ANSI_B, kVK_ANSI_V
_MAC_MODS = {"cmd": 0x100, "shift": 0x200, "alt": 0x800}
_WIN_MODS = {"cmd": 0x2, "shift": 0x4, "alt": 0x1}         # MOD_CONTROL, MOD_SHIFT, MOD_ALT
_WIN_NOREPEAT = 0x4000
_WM_HOTKEY = 0x0312


def available() -> bool:
    return sys.platform in ("darwin", "win32")


def label(choice: str) -> str:
    return CHOICES.get(choice, CHOICES[DEFAULT])[0]


class GlobalHotkey(QObject):
    """One registered shortcut; ``pressed`` is emitted on the GUI thread. ``register`` returns False when the
    system refused it (another app has it)."""

    pressed = Signal()

    def __init__(self, parent: QObject | None = None):
        super().__init__(parent)
        self._impl: _Mac | _Windows | None = None

    def register(self, choice: str) -> bool:
        self.unregister()
        if choice not in CHOICES or not available():
            return False
        _label, extra, key = CHOICES[choice]
        impl: _Mac | _Windows = _Mac(self.pressed.emit) if sys.platform == "darwin" else _Windows(self.pressed.emit)
        if not impl.register(("cmd", extra), key):
            return False
        self._impl = impl
        return True

    def unregister(self) -> None:
        if self._impl is not None:
            self._impl.unregister()
            self._impl = None


class _Mac:
    _keep: ClassVar[list[object]] = []    # (the C callbacks must outlive their registration)

    def __init__(self, fire: Callable[[], None]):
        self.fire = fire
        self.ref = ctypes.c_void_p()
        self.handler = ctypes.c_void_p()

    def register(self, mods: tuple[str, ...], key: str) -> bool:
        carbon = ctypes.CDLL("/System/Library/Frameworks/Carbon.framework/Carbon")
        callback_type = ctypes.CFUNCTYPE(ctypes.c_int32, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)

        def on_event(_call, _event, _data) -> int:
            self.fire()
            return 0

        callback = callback_type(on_event)
        _Mac._keep.append(callback)

        class EventTypeSpec(ctypes.Structure):
            _fields_ = [("eventClass", ctypes.c_uint32), ("eventKind", ctypes.c_uint32)]

        class EventHotKeyID(ctypes.Structure):
            _fields_ = [("signature", ctypes.c_uint32), ("id", ctypes.c_uint32)]

        carbon.GetApplicationEventTarget.restype = ctypes.c_void_p
        target = carbon.GetApplicationEventTarget()
        spec = EventTypeSpec(int.from_bytes(b"keyb", "big"), 5)         # kEventHotKeyPressed
        carbon.InstallEventHandler.argtypes = [ctypes.c_void_p, callback_type, ctypes.c_uint32,
                                               ctypes.POINTER(EventTypeSpec), ctypes.c_void_p,
                                               ctypes.POINTER(ctypes.c_void_p)]
        if carbon.InstallEventHandler(target, callback, 1, ctypes.byref(spec), None, ctypes.byref(self.handler)):
            return False
        modifiers = sum(_MAC_MODS[m] for m in mods)
        hotkey_id = EventHotKeyID(int.from_bytes(b"Wick", "big"), 1)
        carbon.RegisterEventHotKey.argtypes = [ctypes.c_uint32, ctypes.c_uint32, EventHotKeyID, ctypes.c_void_p,
                                               ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p)]
        status = carbon.RegisterEventHotKey(_MAC_KEYS[key], modifiers, hotkey_id, target, 0, ctypes.byref(self.ref))
        self.carbon = carbon
        if status:
            carbon.RemoveEventHandler(self.handler)
            return False
        return True

    def unregister(self) -> None:
        if self.ref:
            self.carbon.UnregisterEventHotKey(self.ref)
        if self.handler:
            self.carbon.RemoveEventHandler(self.handler)


class _Windows(QAbstractNativeEventFilter):
    _ID = 0x5743                      # ("WC")

    def __init__(self, fire: Callable[[], None]):
        super().__init__()
        self.fire = fire
        self.registered = False

    def register(self, mods: tuple[str, ...], key: str) -> bool:
        user32 = ctypes.WinDLL("user32")       # type: ignore[attr-defined,unused-ignore]
        modifiers = sum(_WIN_MODS[m] for m in mods) | _WIN_NOREPEAT
        if not user32.RegisterHotKey(None, self._ID, modifiers, ord(key)):
            return False
        self.registered = True
        app = QCoreApplication.instance()
        if app is not None:
            app.installNativeEventFilter(self)
        return True

    def unregister(self) -> None:
        if self.registered:
            ctypes.WinDLL("user32").UnregisterHotKey(None, self._ID)    # type: ignore[attr-defined,unused-ignore]
            self.registered = False
        app = QCoreApplication.instance()
        if app is not None:
            app.removeNativeEventFilter(self)

    def nativeEventFilter(self, event_type, message):
        if event_type == b"windows_generic_MSG":
            from ctypes import wintypes

            msg = wintypes.MSG.from_address(int(message))
            if msg.message == _WM_HOTKEY and msg.wParam == self._ID:
                self.fire()
                return True, 0
        return False, 0


__all__ = ["CHOICES", "DEFAULT", "GlobalHotkey", "available", "label"]
