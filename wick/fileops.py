"""Filesystem helpers: Recycle Bin/Trash, timestamps, temp names."""

from __future__ import annotations

import errno
import os
import secrets
import shutil
import sys
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path
from typing import Any, TypeVar, cast

from . import IS_WINDOWS, walk
from .formats import TEMP_PREFIX

BIN_NAME = "Recycle Bin" if sys.platform == "win32" else "Trash"     # what the person's system calls it



def temp_name(directory: Path, suffix: str, tag: str = "") -> Path:
    """An ASCII-only hidden temp file name in ``directory``.

    Encoders get bare ASCII file names and run with ``cwd=directory`` so that
    non-ASCII folder or user names (å, ä, ö...) can never trip them up.
    """
    return directory / f"{TEMP_PREFIX}{secrets.token_hex(6)}{tag}{suffix}"


# ---------------------------------------------------------------- the work folder

# Encoders run in a restricted worker (sandbox.py), which on Windows has low integrity and so can't write beside
# your files. Each file's job gets a hidden folder beside the original that the worker may write to: the encoders'
# temp files go there, and Wick moves the verified result out (a rename: the same drive, so nothing is copied).
WORK_PREFIX = f"{TEMP_PREFIX}work-"
T = TypeVar("T")
_work = threading.local()


@contextmanager
def working_beside(original: Path):
    """The job on ``original``: temp files for its folder (``work_name``, ``work_dir``) go to a work folder, made
    when first needed and removed, with whatever is left in it, when the job ends."""
    previous = getattr(_work, "job", None)
    job: list[Path | None] = [original.parent, None]
    _work.job = job
    try:
        yield
    finally:
        _work.job = previous
        if job[1] is not None:
            shutil.rmtree(job[1], ignore_errors=True)


def in_same_job(fn: Callable[..., T]) -> Callable[..., T]:
    """``fn`` to run on another thread (a video's parts, several at a time) as part of this thread's job: the same
    work folder, and its programs in a worker too."""
    job = getattr(_work, "job", None)

    def run(*args: Any, **kwargs: Any) -> T:
        previous = getattr(_work, "job", None)
        _work.job = job
        try:
            return fn(*args, **kwargs)
        finally:
            _work.job = previous
    return run


def work_dir(directory: Path) -> Path:
    """Where temp files for ``directory`` go: the job's work folder when ``directory`` is the folder of the file
    being worked on (working_beside), else ``directory`` itself."""
    job = getattr(_work, "job", None)
    if job is None or not _same_path(directory, job[0]):
        return directory
    with _work_lock:                    # (one folder, whichever of the job's threads asks first)
        return _made_work_dir(job)


_work_lock = threading.Lock()


def _made_work_dir(job: list[Path | None]) -> Path:
    directory = cast(Path, job[0])
    if job[1] is None:
        folder = directory / f"{WORK_PREFIX}{secrets.token_hex(6)}"
        folder.mkdir()
        try:
            open_to_workers(folder)
        except BaseException:
            shutil.rmtree(folder, ignore_errors=True)
            raise
        job[1] = folder
    return cast(Path, job[1])


def work_name(directory: Path, suffix: str, tag: str = "") -> Path:
    """temp_name, in the job's work folder when ``directory`` is the folder of the file being worked on."""
    return temp_name(work_dir(directory), suffix, tag)


def scratch_dir() -> Path | None:
    """The job's work folder for a temporary folder of its own (tempfile's ``dir``), or None outside a job (the
    system's temp folder)."""
    job = getattr(_work, "job", None)
    return None if job is None else work_dir(cast(Path, job[0]))


def in_job() -> bool:
    """Is a file being worked on, on this thread (working_beside)? Its tools then run in a worker."""
    return getattr(_work, "job", None) is not None


def job_folders() -> tuple[Path, Path] | None:
    """(the folder of the file being worked on, the job's work folder), or None outside a job."""
    job = getattr(_work, "job", None)
    return None if job is None else (cast(Path, job[0]), work_dir(cast(Path, job[0])))


@contextmanager
def working_in(folders: list[str] | None, links: list[list[str]]):
    """In a decoder worker: part of the job Wick is doing (job_folders), whose work folder Wick makes and removes.
    ``links``: the originals Wick linked into it beforehand, as [original, link] (see ``staged``)."""
    _work.job = [Path(p) for p in folders] if folders else None
    _work.links = {Path(a): Path(b) for a, b in links}
    try:
        yield
    finally:
        _work.job, _work.links = None, {}


_LOW_WRITABLE = "S:(ML;OICI;NW;;;LW)"     # low integrity, inherited by what's made inside: the worker may write
_MEDIUM = "S:(ML;;NW;;;ME)"              # medium: as any file of yours (no low-integrity process may change it)


def open_to_workers(folder: Path) -> None:
    """Let the restricted worker write in ``folder`` (made by Wick): on Windows, label it low integrity (what's
    made inside inherits that); hidden. Elsewhere the worker's limits don't cover writing, so only hidden."""
    if not IS_WINDOWS:
        return
    import ctypes

    ctypes.windll.kernel32.SetFileAttributesW(str(folder), 0x2)  # HIDDEN
    _set_label(folder, _LOW_WRITABLE)


def trusted_again(path: Path) -> None:
    """A result the worker made (labelled low integrity, from its work folder) becomes an ordinary file of yours:
    labelled medium, so no low-integrity process can change it. A folder's contents too. Done before it's moved
    out and again once it's in place (no label is inherited there). Nothing to do elsewhere."""
    if not IS_WINDOWS:
        return
    if path.is_dir():
        for folder in walk.folders([path]):        # (links aren't followed: only what's in it is relabelled)
            for e in folder.entries:
                _set_label(Path(e.path), _MEDIUM)
    _set_label(path, _MEDIUM)


def _set_label(path: Path, sddl: str) -> None:  # pragma: no cover - Windows
    """Set the mandatory integrity label of a file or folder (Wick may set any level up to its own)."""
    if sys.platform != "win32":
        return
    import ctypes
    from ctypes import wintypes

    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    adv.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p]
    adv.GetSecurityDescriptorSacl.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.BOOL),
                                              ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.BOOL)]
    adv.SetNamedSecurityInfoW.argtypes = [wintypes.LPWSTR, ctypes.c_int, wintypes.DWORD, ctypes.c_void_p,
                                          ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
    adv.SetNamedSecurityInfoW.restype = wintypes.DWORD
    k32.LocalFree.argtypes = [ctypes.c_void_p]
    sd = ctypes.c_void_p()
    if not adv.ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl, 1, ctypes.byref(sd), None):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        present, defaulted, sacl = wintypes.BOOL(), wintypes.BOOL(), ctypes.c_void_p()
        if not adv.GetSecurityDescriptorSacl(sd, ctypes.byref(present), ctypes.byref(sacl), ctypes.byref(defaulted)):
            raise ctypes.WinError(ctypes.get_last_error())
        # SE_FILE_OBJECT, LABEL_SECURITY_INFORMATION (labels inherited from where it is now are worked out again)
        err = adv.SetNamedSecurityInfoW(str(path), 1, 0x10, None, None, None, sacl)
        if err:
            raise ctypes.WinError(err)
    finally:
        k32.LocalFree(sd)


def link_or_copy(src: Path, dst: Path) -> None:
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst)


def staged(src: Path, dst: Path) -> Path:
    """``src`` under a plain name in the work folder, to work on without touching it: a hard link at ``dst`` (or a
    copy, where links can't be made). In a decoder worker it's the link Wick made before the step, if there is one:
    on Windows a low-integrity process can't link your files, and a copy would write the whole file again."""
    ready: Path | None = getattr(_work, "links", {}).get(src)
    if ready is not None and ready.exists():
        return ready
    link_or_copy(src, dst)
    return dst


def remove_quietly(*paths: Path | None) -> None:
    for p in paths:
        if p is None:
            continue
        try:
            os.remove(p)
        except FileNotFoundError:
            pass
        except OSError:
            pass


def final_path(original: Path, new_ext: str) -> Path:
    """Where the converted file goes: same name, new extension.

    If that name is taken by a different file, append " (1)", " (2)", ...
    Returns ``original`` itself when the extension doesn't change.
    """
    candidate = original.with_suffix(new_ext)
    if candidate == original or _same_path(candidate, original):
        return original
    n = 1
    while candidate.exists():
        candidate = original.with_name(f"{original.stem} ({n}){new_ext}")
        n += 1
    return candidate


def _same_path(a: Path, b: Path) -> bool:
    if IS_WINDOWS:
        return str(a).lower() == str(b).lower()
    return a == b


def copy_times(st: os.stat_result, dst: Path) -> None:
    """Give ``dst`` the original's modified/accessed (and on Windows, created) time."""
    try:
        os.utime(dst, ns=(st.st_atime_ns, st.st_mtime_ns))
    except OSError:
        pass
    if IS_WINDOWS:
        created = getattr(st, "st_birthtime_ns", None) or st.st_ctime_ns
        set_windows_creation_time(dst, created)


def set_windows_creation_time(path: Path, ns: int) -> None:
    if sys.platform != "win32":
        return
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateFileW.restype = wintypes.HANDLE
        handle = kernel32.CreateFileW(
            str(path), 0x100, 0x7, None, 3, 0x02000000, None  # FILE_WRITE_ATTRIBUTES, share all, OPEN_EXISTING, BACKUP_SEMANTICS
        )
        if handle in (None, wintypes.HANDLE(-1).value):
            return
        try:
            ft = ns // 100 + 116444736000000000
            ctime = wintypes.FILETIME(ft & 0xFFFFFFFF, ft >> 32)
            kernel32.SetFileTime(handle, ctypes.byref(ctime), None, None)
        finally:
            kernel32.CloseHandle(handle)
    except Exception:  # noqa: BLE001 - logged; the copy keeps its own creation time
        from wick.log import ignored
        ignored("fileops.set_windows_creation_time")


@lru_cache(maxsize=64)
def _drive_type(root: str) -> int:
    if sys.platform != "win32":
        return 0                       # (DRIVE_UNKNOWN)
    import ctypes

    return cast(int, ctypes.windll.kernel32.GetDriveTypeW(root))


def trash_available(path: Path) -> bool:
    """Whether deleting ``path`` would land in a Recycle Bin/Trash.

    On Windows, removable and network drives have no Recycle Bin: deleting
    there is permanent, so we refuse to replace originals on them.
    """
    if not IS_WINDOWS:
        return True
    drive = os.path.splitdrive(str(path.resolve()))[0]
    if not drive or drive.startswith("\\\\"):
        return False
    if _drive_type(drive + "\\") != 3:  # DRIVE_FIXED
        return False
    return recycle_bin_capacity(path) != 0   # 0: "Don't move files to the Recycle Bin" is set for the drive


class TooBigForTrash(OSError):
    """Windows would delete this permanently (it's larger than the drive's Recycle Bin), so we don't."""


_capacity_cache: dict[str, tuple[float, int | None]] = {}


def recycle_bin_capacity(path: Path) -> int | None:
    """Windows: the largest item the Recycle Bin on ``path``'s drive keeps, in bytes (0 when the bin is
    turned off for that drive). None elsewhere, or when it can't be read.

    Windows quietly deletes anything bigger *permanently* when asked to recycle it without a prompt (which
    is how send2trash asks), so callers must check this first."""
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        import winreg

        k32 = ctypes.windll.kernel32
        buf = ctypes.create_unicode_buffer(300)
        if not k32.GetVolumePathNameW(str(path), buf, 300):
            return None
        root = buf.value
        hit = _capacity_cache.get(root)
        if hit is not None and time.monotonic() - hit[0] < 30:
            return hit[1]
        name = ctypes.create_unicode_buffer(64)
        cap: int | None = None
        if k32.GetVolumeNameForVolumeMountPointW(root, name, 64):
            guid = name.value[name.value.find("{"):name.value.find("}") + 1]
            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Software\\Microsoft\\Windows\\CurrentVersion\\Explorer"
                                    "\\BitBucket\\Volume\\" + guid) as key:
                    try:
                        if winreg.QueryValueEx(key, "NukeOnDelete")[0]:
                            cap = 0
                    except OSError:
                        pass
                    if cap is None:
                        cap = int(winreg.QueryValueEx(key, "MaxCapacity")[0]) * 1024 * 1024
            except OSError:
                cap = None
        if cap is None:   # not configured yet: Windows' default is about 5% of the drive
            cap = int(shutil.disk_usage(root).total * 0.05)
        _capacity_cache[root] = (time.monotonic(), cap)
        return cap
    except Exception:  # noqa: BLE001 - the registry and the drive query can fail in many ways; Windows' default is used
        from wick.log import ignored
        ignored("fileops.recycle_bin_capacity")
        return None


def _size_of(path: Path) -> int:
    if not path.is_dir() or path.is_symlink():
        return path.lstat().st_size
    from .walk import folders

    total = 0
    for folder in folders([path]):
        for e in folder.files():
            try:
                total += e.stat(follow_symlinks=False).st_size
            except OSError:
                pass
    return total


_TRASH_LOCK = __import__("threading").Lock()


def move_to_trash(path: Path, size: int | None = None) -> None:
    """Send to the Recycle Bin/Trash. Serialized: parallel workers would otherwise race to
    create the Trash folders (Linux) or overlap shell file operations (Windows).

    Raises TooBigForTrash instead of letting Windows delete something permanently because it's larger
    than the Recycle Bin (``size``: bytes, if already known)."""
    from send2trash import send2trash

    cap = recycle_bin_capacity(path)
    if cap is not None:
        size = _size_of(path) if size is None else size
        if cap == 0 or size > cap * 0.95:
            from .formats import human

            raise TooBigForTrash(
                f"Too big for the Recycle Bin on this drive ({human(size)}; it keeps items up to {human(cap)}), "
                "so Windows would delete it permanently. Left as it is. You can raise the limit in the "
                "Recycle Bin's Properties.")
    with _TRASH_LOCK:
        if sys.platform == "darwin":
            from . import mactrash

            mactrash.move_to_trash(path)       # (remembers where it went: macOS doesn't say, later)
            return
        send2trash(str(path))


def read_zone_mark(path: Path) -> bytes | None:
    """Windows: the "downloaded from the internet" mark on ``path`` (its Zone.Identifier stream), or None."""
    if not IS_WINDOWS:
        return None
    try:
        with open(f"{path}:Zone.Identifier", "rb") as f:
            return f.read(64 * 1024)
    except OSError:
        return None                             # no mark (or not NTFS)


def write_zone_mark(path: Path, mark: bytes | None) -> None:
    """Give ``path`` a mark read by read_zone_mark, so SmartScreen and Office's Protected View treat a converted
    download the same as the original."""
    if not mark or not IS_WINDOWS:
        return
    try:
        with open(f"{path}:Zone.Identifier", "wb") as f:
            f.write(mark)
    except OSError:
        pass


_SHCNE_CREATE, _SHCNE_DELETE, _SHCNE_UPDATEITEM, _SHCNE_UPDATEDIR = 0x2, 0x4, 0x2000, 0x1000
_SHCNF_PATHW, _SHCNF_FLUSHNOWAIT = 0x5, 0x3000


def notify_shell(created=(), updated=(), deleted=()) -> None:
    """Windows: tell Explorer which files changed, so open windows show new thumbnails and icons straight away
    instead of stale ones until F5 (Explorer caches thumbnails by name, and a file replaced under the same name
    often keeps its old one)."""
    if not IS_WINDOWS:
        return
    try:
        import ctypes

        shell32 = ctypes.windll.shell32
        folders = set()
        for event, paths in ((_SHCNE_CREATE, created), (_SHCNE_UPDATEITEM, updated), (_SHCNE_DELETE, deleted)):
            for p in paths:
                shell32.SHChangeNotify(event, _SHCNF_PATHW | _SHCNF_FLUSHNOWAIT, ctypes.c_wchar_p(str(p)), None)
                folders.add(str(Path(p).parent))
        for d in folders:
            shell32.SHChangeNotify(_SHCNE_UPDATEDIR, _SHCNF_PATHW | _SHCNF_FLUSHNOWAIT, ctypes.c_wchar_p(d), None)
    except Exception:  # noqa: BLE001 - cosmetic: never fails a job
        from wick.log import ignored
        ignored("fileops.notify_shell")


_FILE_SUPPORTS_BLOCK_REFCOUNTING = 0x08000000


def supports_block_clone(path: Path) -> bool:
    """Is ``path`` on a volume that can share data between files: ReFS (e.g. a Dev Drive) on Windows, APFS on a Mac?"""
    if sys.platform == "darwin":
        from .drives import mac_mount_fs

        return mac_mount_fs(path) == "apfs"
    if not IS_WINDOWS:
        return False
    try:
        import ctypes

        k32 = ctypes.windll.kernel32
        root = ctypes.create_unicode_buffer(300)
        if not k32.GetVolumePathNameW(str(path), root, 300):
            return False
        flags = ctypes.c_ulong()
        ok = k32.GetVolumeInformationW(root.value, None, 0, None, None, ctypes.byref(flags), None, 0)
        return bool(ok) and bool(flags.value & _FILE_SUPPORTS_BLOCK_REFCOUNTING)
    except Exception:  # noqa: BLE001 - a system call (ctypes/COM/registry) can fail in ways it doesn't type
        from wick.log import ignored
        ignored("fileops.supports_block_clone")
        return False


def clone_file(src: Path, dst: Path) -> None:
    """Make ``dst`` (new) a block clone of ``src``: an independent file whose data is stored only once, until either
    is changed (ReFS or APFS copy-on-write). Raises OSError where that isn't possible; ``dst`` is removed then."""
    import ctypes

    if sys.platform == "darwin":            # clonefile(2): APFS shares the blocks; metadata comes along too
        libc = ctypes.CDLL(None, use_errno=True)
        libc.clonefile.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint32]
        if libc.clonefile(os.fsencode(src), os.fsencode(dst), 0) != 0:
            err = ctypes.get_errno()
            remove_quietly(dst)
            raise OSError(err, os.strerror(err), str(dst))
        return
    if sys.platform != "win32":
        raise OSError(errno.ENOTSUP, "Block cloning isn't available here", str(dst))
    from ctypes import wintypes

    class DuplicateExtents(ctypes.Structure):
        _fields_ = [("FileHandle", wintypes.HANDLE), ("SourceFileOffset", ctypes.c_int64),
                    ("TargetFileOffset", ctypes.c_int64), ("ByteCount", ctypes.c_int64)]

    k32 = ctypes.windll.kernel32
    k32.CreateFileW.restype = wintypes.HANDLE
    invalid = wintypes.HANDLE(-1).value
    GENERIC_READ, GENERIC_WRITE, SHARE_READ, OPEN_EXISTING, CREATE_NEW = 0x80000000, 0x40000000, 0x1, 3, 1
    FSCTL_SET_SPARSE, FSCTL_DUPLICATE_EXTENTS_TO_FILE = 0x000900C4, 0x00098344
    size = os.path.getsize(src)
    root = ctypes.create_unicode_buffer(300)
    k32.GetVolumePathNameW(str(src), root, 300)
    spc, bps, _free, _total = (wintypes.DWORD() for _ in range(4))
    if not k32.GetDiskFreeSpaceW(root.value, ctypes.byref(spc), ctypes.byref(bps), ctypes.byref(_free),
                                 ctypes.byref(_total)):
        raise ctypes.WinError()
    cluster = spc.value * bps.value
    s_handle = k32.CreateFileW(str(src), GENERIC_READ, SHARE_READ, None, OPEN_EXISTING, 0, None)
    if s_handle in (None, invalid):
        raise ctypes.WinError()
    d_handle = k32.CreateFileW(str(dst), GENERIC_READ | GENERIC_WRITE, 0, None, CREATE_NEW, 0, None)
    if d_handle in (None, invalid):
        k32.CloseHandle(wintypes.HANDLE(s_handle))
        raise ctypes.WinError()
    ok = False
    try:
        returned = wintypes.DWORD()
        if os.stat(src).st_file_attributes & 0x200:                     # a sparse source needs a sparse copy
            k32.DeviceIoControl(wintypes.HANDLE(d_handle), FSCTL_SET_SPARSE, None, 0, None, 0,
                                ctypes.byref(returned), None)
        end = ctypes.c_int64(size)
        if not (k32.SetFilePointerEx(wintypes.HANDLE(d_handle), end, None, 0)
                and k32.SetEndOfFile(wintypes.HANDLE(d_handle))):
            raise ctypes.WinError()
        chunk = (1 << 30) // cluster * cluster                          # 1 GiB, whole clusters
        offset = 0
        while offset < size:
            count = min(chunk, -(-(size - offset) // cluster) * cluster)  # the last piece rounded up to a cluster
            data = DuplicateExtents(wintypes.HANDLE(s_handle), offset, offset, count)
            if not k32.DeviceIoControl(wintypes.HANDLE(d_handle), FSCTL_DUPLICATE_EXTENTS_TO_FILE,
                                       ctypes.byref(data), ctypes.sizeof(data), None, 0, ctypes.byref(returned), None):
                raise ctypes.WinError()
            offset += count
        ok = True
    finally:
        k32.CloseHandle(wintypes.HANDLE(s_handle))
        k32.CloseHandle(wintypes.HANDLE(d_handle))
        if not ok:
            remove_quietly(dst)


def atomic_write_text(path: Path, text: str) -> None:
    """Replace ``path`` with ``text`` so that a crash or power cut leaves either the old file or the new one,
    never half of one: written to a temporary file beside it, flushed to disk, then renamed over it."""
    path = Path(path)
    tmp = path.with_name(f"{TEMP_PREFIX}{path.name}.{secrets.token_hex(4)}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        remove_quietly(tmp)


def set_aside(path: Path) -> Path | None:
    """Keep a damaged file (renamed with the time) instead of writing over it; returns the new name."""
    path = Path(path)
    if not path.exists():
        return None
    dest = path.with_name(f"{path.name}.damaged-{time.strftime('%Y%m%d-%H%M%S')}")
    try:
        os.replace(path, dest)
        return dest
    except OSError:
        return None
