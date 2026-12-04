"""COM interfaces from plain ctypes (Windows only): a GUID, an interface pointer whose methods are called by
vtable slot, and creating an object. Used for the jump list, taskbar progress, thumbnails and (through
winrt.py) Windows Runtime classes. Slot numbers come from the interfaces' published definitions. Also the one
bitmap header the icon and thumbnail code share."""

from __future__ import annotations

import ctypes
import sys
import uuid
from ctypes import wintypes
from typing import Any, cast

CLSCTX_INPROC_SERVER = 1


class GUID(ctypes.Structure):
    _fields_ = [("data", ctypes.c_ubyte * 16)]

    @classmethod
    def of(cls, text: str) -> GUID:
        g = cls()
        ctypes.memmove(g.data, uuid.UUID(text).bytes_le, 16)
        return g


class Com:
    """A COM interface pointer: call vtable slot ``i`` with ctypes argument types."""

    def __init__(self, ptr: ctypes.c_void_p):
        self.ptr = ptr

    def call(self, index: int, argtypes: tuple[Any, ...], *args) -> int:
        if sys.platform != "win32":
            raise OSError("Windows only")
        vtable = ctypes.cast(self.ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0]
        fn = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, *argtypes)(vtable[index])
        hr = fn(self.ptr, *args)
        if hr < 0:
            raise OSError(f"COM call {index} failed (HRESULT 0x{hr & 0xFFFFFFFF:08X})")
        return cast(int, hr)

    def query(self, iid: str) -> Com:
        out = ctypes.c_void_p()
        self.call(0, (ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)), ctypes.byref(GUID.of(iid)),
                  ctypes.byref(out))
        return Com(out)

    def release(self) -> None:
        if sys.platform != "win32":
            return
        if self.ptr:
            vtable = ctypes.cast(self.ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0]
            ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(vtable[2])(self.ptr)
            self.ptr = ctypes.c_void_p()


CO_E_NOTINITIALIZED = -0x7FFBFE10        # 0x800401F0: COM hasn't been started on this thread


def create_instance(clsid: str, iid: str) -> Com:
    if sys.platform != "win32":
        raise OSError("Windows only")
    ole32 = ctypes.windll.ole32
    out = ctypes.c_void_p()

    def attempt() -> int:
        hr = ole32.CoCreateInstance(ctypes.byref(GUID.of(clsid)), None, CLSCTX_INPROC_SERVER,
                                    ctypes.byref(GUID.of(iid)), ctypes.byref(out))
        return cast(int, hr)

    hr = attempt()
    if hr == CO_E_NOTINITIALIZED:
        # (Qt starts COM on the window's thread only once something needs it, e.g. drag and drop: start it here,
        # in the same single-threaded mode Qt uses, and leave it running for the app's lifetime.)
        ole32.CoInitializeEx(None, 2)
        hr = attempt()
    if hr < 0:
        raise OSError(f"CoCreateInstance {clsid} failed (HRESULT 0x{hr & 0xFFFFFFFF:08X})")
    return Com(out)


__all__ = ["GUID", "Com", "create_instance", "CLSCTX_INPROC_SERVER"]


class BitmapInfoHeader(ctypes.Structure):
    _fields_ = [("biSize", wintypes.DWORD), ("biWidth", ctypes.c_long), ("biHeight", ctypes.c_long),
                ("biPlanes", wintypes.WORD), ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", ctypes.c_long),
                ("biYPelsPerMeter", ctypes.c_long), ("biClrUsed", wintypes.DWORD),
                ("biClrImportant", wintypes.DWORD)]


def bitmap_header(width: int, height: int) -> BitmapInfoHeader:
    """A 32-bit top-down bitmap of this size (BGRA rows from the top), as CreateDIBSection and GetDIBits take it."""
    return BitmapInfoHeader(ctypes.sizeof(BitmapInfoHeader), width, -height, 1, 32, 0, 0, 0, 0, 0, 0)
