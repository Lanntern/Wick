"""Windows jump list: the tasks shown when you right-click Wick on the taskbar or in Start, and as its
actions in Windows Search ("Compress files…", "Clean Up", …), plus the AppUserModelID that ties the running
window, the installer's shortcuts and that list together.

Plain ctypes calls to the shell's COM interfaces (ICustomDestinationList, IShellLinkW, IPropertyStore): Qt 6
has no jump list API and this avoids another dependency. Above the tasks: the folders compressed last (kept in
Wick's settings; Settings › Integration turns them off). Everything here does nothing off Windows, and failing
is harmless: the app works the same without a jump list.
"""

from __future__ import annotations

import ctypes
import os
import subprocess
import sys

from .. import IS_WINDOWS
from ..log import log
from .com import GUID, Com, create_instance

APP_ID = "Lanntern.Wick"   # also the installer's shortcuts (packaging/installer.iss, AppUserModelID)

# (title, --open target, description shown as its tooltip). Targets: gui/app.py open_target.
TASKS = (
    ("Compress files…", "compress-files", "Choose photos, videos or music to shrink"),
    ("Convert files…", "convert-files", "Choose files to change to another format"),
    ("Clean Up", "cleanup", "Find space Windows doesn't free for you"),
    ("Watch Folders", "watch", "Compress new files automatically"),
    ("History", "history", "See and undo past runs"),
)



RECENT, SHOW = "recent/folders", "taskbar/recent"
MOST_RECENT = 6


def recent(qs) -> list[str]:
    """The folders compressed last, newest first."""
    kept = qs.value(RECENT) or []
    return [str(p) for p in ([kept] if isinstance(kept, str) else kept)][:MOST_RECENT]   # (one comes back as a string)


def _keep(qs, folders: list[str]) -> None:
    if folders != recent(qs):
        qs.setValue(RECENT, folders)
        refresh(qs)


def remember(qs, folders: list[str]) -> None:
    """These folders were just opened in Compress."""
    unique: dict[str, str] = {}
    for f in [*folders, *recent(qs)]:
        unique.setdefault(os.path.normcase(f), f)
    _keep(qs, list(unique.values())[:MOST_RECENT])


def forget(qs, folders: list[str]) -> None:
    """These are gone (moved, deleted, a drive that isn't plugged in)."""
    gone = {os.path.normcase(f) for f in folders}
    _keep(qs, [f for f in recent(qs) if os.path.normcase(f) not in gone])


def refresh(qs) -> bool:
    return update(folders=recent(qs) if qs.value(SHOW, True, bool) else [])


def set_process_app_id() -> None:
    """Group this process's windows under APP_ID (call before the first window is shown)."""
    if not IS_WINDOWS:
        return
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_ID)
    except (AttributeError, OSError) as e:
        log.info("AppUserModelID not set: %s", e)


class _PROPERTYKEY(ctypes.Structure):
    _fields_ = [("fmtid", GUID), ("pid", ctypes.c_ulong)]


class _PROPVARIANT(ctypes.Structure):
    # vt, three reserved WORDs, then the value (a wide-string pointer here); padded to PROPVARIANT's size.
    _fields_ = [("vt", ctypes.c_ushort), ("r1", ctypes.c_ushort), ("r2", ctypes.c_ushort), ("r3", ctypes.c_ushort),
                ("pwszVal", ctypes.c_wchar_p), ("pad", ctypes.c_void_p)]


CLSID_DestinationList = "77f10cf0-3db5-4966-b520-b7c54fd35ed6"
IID_ICustomDestinationList = "6332debf-87b5-4670-90c0-5e57b408a49e"
CLSID_EnumerableObjectCollection = "2d3468c1-36a7-43b6-ac24-d3f02fd9607a"
IID_IObjectCollection = "5632b1a4-e38a-400a-928a-d4cd63230295"
IID_IObjectArray = "92ca9dcd-5622-4bba-a805-5e9f541bd8c9"
CLSID_ShellLink = "00021401-0000-0000-c000-000000000046"
IID_IShellLinkW = "000214f9-0000-0000-c000-000000000046"
IID_IPropertyStore = "886d8eeb-8cf2-4446-8d02-cdba1dbdcf99"
PKEY_Title = ("f29f85e0-4ff9-1068-ab91-08002b27b3d9", 2)
VT_LPWSTR = 31




def _task_link(exe: str, args: str, title: str, description: str, icon: tuple[str, int] | None = None) -> Com:
    """An IShellLinkW for one task: runs ``exe args``, shown as ``title``. ``icon``: (file, index), else the app's."""
    link = create_instance(CLSID_ShellLink, IID_IShellLinkW)
    w = ctypes.c_wchar_p
    link.call(20, (w,), exe)                      # SetPath
    link.call(11, (w,), args)                     # SetArguments
    link.call(7, (w,), description)               # SetDescription (the tooltip)
    link.call(17, (w, ctypes.c_int), *(icon or (exe, 0)))                              # SetIconLocation
    store = link.query(IID_IPropertyStore)
    try:
        key = _PROPERTYKEY(GUID.of(PKEY_Title[0]), PKEY_Title[1])
        value = _PROPVARIANT(vt=VT_LPWSTR, pwszVal=title)
        store.call(6, (ctypes.POINTER(_PROPERTYKEY), ctypes.POINTER(_PROPVARIANT)),
                   ctypes.byref(key), ctypes.byref(value))                             # SetValue (copies)
        store.call(7, ())                                                              # Commit
    finally:
        store.release()
    return link


def _arguments(link: Com) -> str:
    text = ctypes.create_unicode_buffer(32768)
    link.call(10, (ctypes.c_wchar_p, ctypes.c_int), ctypes.cast(text, ctypes.c_wchar_p), len(text))    # GetArguments
    return text.value


def _taken_out(removed: Com) -> set[str]:
    """The arguments of the entries someone removed from the list by hand (Windows refuses a list that brings
    them straight back)."""
    count = ctypes.c_uint()
    removed.call(3, (ctypes.POINTER(ctypes.c_uint),), ctypes.byref(count))                  # GetCount
    out = set()
    for i in range(count.value):
        ptr = ctypes.c_void_p()
        removed.call(4, (ctypes.c_uint, ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)), i,
                     ctypes.byref(GUID.of(IID_IShellLinkW)), ctypes.byref(ptr))             # GetAt
        link = Com(ptr)
        try:
            out.add(_arguments(link))
        finally:
            link.release()
    return out


def folder_args(folder: str) -> str:
    """Opens Compress with the folder (the window too, whatever "Compress right away" says: see app.main)."""
    return subprocess.list2cmdline(["--open=compress", folder])


def _add_folders(dest: Com, removed: Com, exe: str, args_prefix: str, folders: list[str], links: list[Com]) -> bool:
    """The "Recent folders" group. False when Windows doesn't take it ("Show recently opened items" is off in
    its settings): the tasks still go in."""
    group = create_instance(CLSID_EnumerableObjectCollection, IID_IObjectCollection)
    try:
        taken_out = _taken_out(removed)
        shell = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "shell32.dll")
        added = 0
        for folder in folders:
            args = args_prefix + folder_args(folder)
            if args in taken_out:
                continue
            link = _task_link(exe, args, os.path.basename(folder.rstrip("\\/")) or folder, folder, (shell, 3))
            links.append(link)
            group.call(5, (ctypes.c_void_p,), link.ptr)                                 # AddObject
            added += 1
        if not added:
            return True
        array = group.query(IID_IObjectArray)
        try:
            dest.call(5, (ctypes.c_wchar_p, ctypes.c_void_p), "Recent folders", array.ptr)      # AppendCategory
        finally:
            array.release()
        return True
    except OSError as e:
        log.info("Recent folders not in the jump list: %s", e)
        return False
    finally:
        group.release()


def update(exe: str | None = None, args_prefix: str = "", folders: list[str] | None = None) -> bool:
    """Replace the jump list with ``folders`` and TASKS. ``exe``: the program the tasks start (default: this app when
    packaged; nothing is done when running from source, where tasks would start python.exe). True if it worked."""
    if not IS_WINDOWS:
        return False
    if exe is None:
        if not getattr(sys, "frozen", False):
            return False
        exe = sys.executable
    ole32 = ctypes.windll.ole32
    hr_init = ole32.CoInitializeEx(None, 2)    # apartment-threaded; S_FALSE / changed mode: already initialized
    dest = tasks = removed = None
    links: list[Com] = []
    try:
        dest = create_instance(CLSID_DestinationList, IID_ICustomDestinationList)
        dest.call(3, (ctypes.c_wchar_p,), APP_ID)                                       # SetAppID
        slots, gone = ctypes.c_uint(), ctypes.c_void_p()
        dest.call(4, (ctypes.POINTER(ctypes.c_uint), ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)),
                  ctypes.byref(slots), ctypes.byref(GUID.of(IID_IObjectArray)), ctypes.byref(gone))  # BeginList
        removed = Com(gone)
        if folders:
            _add_folders(dest, removed, exe, args_prefix, folders, links)
        tasks = create_instance(CLSID_EnumerableObjectCollection, IID_IObjectCollection)
        for title, target, description in TASKS:
            link = _task_link(exe, f"{args_prefix}--open={target}".strip(), title, description)
            links.append(link)
            tasks.call(5, (ctypes.c_void_p,), link.ptr)                                 # AddObject
        array = tasks.query(IID_IObjectArray)
        try:
            dest.call(7, (ctypes.c_void_p,), array.ptr)                                 # AddUserTasks
        finally:
            array.release()
        dest.call(8, ())                                                                # CommitList
        return True
    except OSError as e:
        log.info("Jump list not updated: %s", e)
        if dest is not None:
            try:
                dest.call(11, ())                                                       # AbortList
            except OSError:
                pass
        return False
    finally:
        for link in links:
            link.release()
        for com in (tasks, removed, dest):
            if com is not None:
                com.release()
        if hr_init in (0, 1):
            ole32.CoUninitialize()


def clear() -> bool:
    """Remove the jump list Windows keeps for this app (the uninstaller's clean-up)."""
    if not IS_WINDOWS:
        return False
    ole32 = ctypes.windll.ole32
    hr_init = ole32.CoInitializeEx(None, 2)
    dest = None
    try:
        dest = create_instance(CLSID_DestinationList, IID_ICustomDestinationList)
        dest.call(10, (ctypes.c_wchar_p,), APP_ID)                                     # DeleteList
        return True
    except OSError:
        return False
    finally:
        if dest is not None:
            dest.release()
        if hr_init in (0, 1):
            ole32.CoUninitialize()


__all__ = ["APP_ID", "TASKS", "set_process_app_id", "update", "clear"]
