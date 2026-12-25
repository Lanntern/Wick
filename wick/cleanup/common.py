"""Shared types and helpers for the clean-up tools."""

from __future__ import annotations

import os
import sys
import threading
import time
import uuid
from collections import defaultdict
from collections.abc import Callable, Collection, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypeVar

from .. import index, walk
from ..protected import cloud_only, inside_library, is_hidden, is_library
from ..scanner import EXCLUDED_DIR_NAMES, PROGRAM_MARKER_EXTS

ProgressFn = Callable[[str, int, int], None]  # message, done, total
T = TypeVar("T")
_scan_context = threading.local()


@contextmanager
def stream_results(callback):
    previous = getattr(_scan_context, "publish", None)
    _scan_context.publish = callback
    try:
        yield
    finally:
        _scan_context.publish = previous


def publish(tool: str, items: list[Any]) -> None:
    callback = getattr(_scan_context, "publish", None)
    if callback is not None and items:
        callback(tool, list(items))


def publisher():
    """Capture the current sink for a detector's worker pool (thread locals do not cross threads)."""
    return getattr(_scan_context, "publish", None) or (lambda _tool, _items: None)


class _LiveItems(list[Any]):
    def __init__(self, values=(), *, tool=""):
        super().__init__(values)
        self.tool = tool

    def append(self, item) -> None:
        super().append(item)
        publish(self.tool, [item])

    def extend(self, items) -> None:
        batch = list(items)
        super().extend(batch)
        publish(self.tool, batch)


@contextmanager
def shared_inventory():
    """Reuse folder listings for compatible scans in one batch. Never retain snapshots across scans."""
    previous = getattr(_scan_context, "inventory", None)
    _scan_context.inventory = {}
    try:
        yield
    finally:
        _scan_context.inventory = previous


@dataclass
class Candidate:
    """One thing a tool suggests acting on."""
    path: Path
    size: int                      # bytes freed if acted on
    title: str = ""                # what to show (defaults to the file name)
    detail: str = ""               # why it's listed / what happens
    selected: bool = True          # pre-selected? (only when verified safe)
    is_dir: bool = False
    keeper: Path | None = None     # duplicates: the copy that stays
    warning: str = ""              # shown prominently; such items are never pre-selected
    group: str = ""                # items with the same group are shown together
    extra: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.title:
            self.title = self.path.name or str(self.path)
        if self.warning:
            self.selected = False


@dataclass
class ScanResult:
    tool: str
    items: list[Candidate] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    cancelled: bool = False
    rebuild: Callable[[], list[Candidate]] | None = None   # folder sizes: the rows again, after removing some

    def __post_init__(self) -> None:
        self.items = _LiveItems(self.items, tool=self.tool)
        publish(self.tool, self.items)

    @property
    def total(self) -> int:
        return sum(c.size for c in self.items)


def cancelled(cancel: threading.Event | None) -> bool:
    return cancel is not None and cancel.is_set()


def walk_files(roots: list[Path], *, skip_program_folders: bool = True, include_hidden: bool = False,
               cancel: threading.Event | None = None, dirs_out: list[Path] | None = None,
               into_packages: bool = False, exts: Collection[str] | None = None) -> Iterator[tuple[Path, os.stat_result]]:
    """``into_packages``: also inside app bundles and libraries (protected.py); only for tools that must, such as
    compressing an app. ``exts``: only files with these extensions (much quicker than looking at each path: most
    files aren't what a tool is after)."""
    cache = getattr(_scan_context, "inventory", None)
    if cache is None:
        yield from _walk_files(roots, skip_program_folders=skip_program_folders, include_hidden=include_hidden,
                               cancel=cancel, dirs_out=dirs_out, into_packages=into_packages, exts=exts)
        return
    for item in _shared_files(cache, roots, skip_program_folders, include_hidden, cancel, dirs_out, into_packages):
        if exts is None or extension(item[0].name) in exts:
            yield item


def extension(name: str) -> str:
    return os.path.splitext(name)[1].lower()


def _shared_files(cache: dict[Any, Any], roots: list[Path], skip_program_folders: bool, include_hidden: bool,
                  cancel: threading.Event | None, dirs_out: list[Path] | None,
                  into_packages: bool) -> Iterator[tuple[Path, os.stat_result]]:
    """Every file, from the listing several tools share (made by the first of them)."""
    key = (tuple(os.path.normcase(os.path.abspath(p)) for p in roots), skip_program_folders, include_hidden,
           into_packages)
    if key in cache:
        cached_files, cached_directories = cache[key]
        if dirs_out is not None:
            dirs_out.extend(cached_directories)
        for item in cached_files:
            if cancelled(cancel):
                return
            yield item
        return
    files: list[tuple[Path, os.stat_result]] = []
    directories: list[Path] = []
    for item in _walk_files(roots, skip_program_folders=skip_program_folders, include_hidden=include_hidden,
                            cancel=cancel, dirs_out=directories, into_packages=into_packages):
        # A bounded cache avoids consuming arbitrary memory on a whole drive. Oversized scans fall back
        # to separate walks; normal streaming remains active and no incomplete inventory is reused.
        if len(files) <= 250_000:
            files.append(item)
        yield item
    if dirs_out is not None:
        dirs_out.extend(directories)
    if len(files) <= 250_000 and not cancelled(cancel):
        cache[key] = (files, directories)


def _walk_files(roots: list[Path], *, skip_program_folders: bool = True, include_hidden: bool = False,
               cancel: threading.Event | None = None, dirs_out: list[Path] | None = None,
               into_packages: bool = False,
                exts: Collection[str] | None = None) -> Iterator[tuple[Path, os.stat_result]]:
    """All regular files under ``roots`` (no symlinks, no system/program folders, no cloud-only files)."""

    def enter(c: os.DirEntry[str]) -> bool:
        if c.name.lower() in EXCLUDED_DIR_NAMES or (not include_hidden and is_hidden(c)):
            return False
        return into_packages or not is_library(c.name)   # (deleting inside an app's library breaks it)

    seen: set[str] = set()
    for root in roots:
        root = Path(os.path.abspath(root))
        if not into_packages and inside_library(root) is not None:
            continue
        if root.is_file():
            try:
                yield root, root.stat()
            except OSError:
                pass
            continue
        for folder in walk.folders([root], cancel=cancel, enter=enter, seen=seen):
            if skip_program_folders and folder.path != root and any(
                    os.path.splitext(c.name)[1].lower() in PROGRAM_MARKER_EXTS for c in folder.entries):
                folder.skip()
                continue
            if dirs_out is not None:
                dirs_out.append(folder.path)
            for c in folder.files():
                if cancelled(cancel):
                    return
                if exts is not None and extension(c.name) not in exts:
                    continue
                try:
                    if not include_hidden and is_hidden(c):
                        continue
                    st = c.stat(follow_symlinks=False)
                    if cloud_only(st):
                        continue
                    yield Path(c.path), st
                except OSError:
                    continue


def folder_size(path: Path, cancel: threading.Event | None = None) -> tuple[int, int]:
    """(bytes, file count) of everything under ``path`` (links not followed)."""

    total = count = 0
    for folder in walk.folders([path], cancel=cancel):
        for e in folder.files():
            try:
                total += e.stat(follow_symlinks=False).st_size
                count += 1
            except OSError:
                continue
    return total, count


def newest_mtime(path: Path, skip_names: set[str] | frozenset[str] = frozenset(), limit: int = 20000,
                 skip_hidden: bool = True) -> float:
    """Most recent modification time inside ``path``, looking at up to about ``limit`` entries (enough to tell a
    folder in use). Leaves out folders named in ``skip_names`` (heavy dependency folders) and, with
    ``skip_hidden``, dot folders."""

    newest = 0.0
    seen = 0
    for folder in walk.folders([path], enter=lambda e: e.name not in skip_names
                               and not (skip_hidden and e.name.startswith("."))):
        for e in folder.entries:
            seen += 1
            try:
                newest = max(newest, e.stat(follow_symlinks=False).st_mtime)
            except OSError:
                continue
        if seen >= limit:
            break
    return newest


def home() -> Path:
    return Path.home()


def available_drives() -> list[Path]:
    """Connected fixed/removable Windows volumes. Network shares can be added explicitly as folders."""
    if sys.platform != "win32":
        return []
    import ctypes

    mask = ctypes.windll.kernel32.GetLogicalDrives()
    return [Path(f"{chr(65 + i)}:/") for i in range(26) if mask & (1 << i) and
            ctypes.windll.kernel32.GetDriveTypeW(f"{chr(65 + i)}:\\") in (2, 3)]


def known_folder(name: str) -> Path | None:
    """User folders such as Downloads, Pictures, Videos, Documents (Windows or XDG)."""
    if sys.platform == "win32":
        guids = {"Downloads": "{374DE290-123F-4565-9164-39C4925E467B}"}
        if name in guids:
            try:
                import ctypes
                from ctypes import wintypes

                class GUID(ctypes.Structure):
                    _fields_ = [("a", wintypes.DWORD), ("b", wintypes.WORD), ("c", wintypes.WORD),
                                ("d", ctypes.c_ubyte * 8)]

                u = uuid.UUID(guids[name])
                g = GUID(u.fields[0], u.fields[1], u.fields[2], (ctypes.c_ubyte * 8)(*u.bytes[8:]))
                ptr = ctypes.c_wchar_p()
                if ctypes.windll.shell32.SHGetKnownFolderPath(ctypes.byref(g), 0, None, ctypes.byref(ptr)) == 0 \
                        and ptr.value:
                    path = Path(ptr.value)
                    ctypes.windll.ole32.CoTaskMemFree(ptr)
                    if path.is_dir():
                        return path
            except Exception:  # noqa: BLE001 - a system call (ctypes/COM/registry) can fail in ways it doesn't type
                from wick.log import ignored
                ignored("cleanup.common.known_folder")
    p = home() / name
    return p if p.is_dir() else None

class Groups:
    """Items joined into sets of the same thing (union-find): look-alike photos, the same song..."""

    def __init__(self, ids: list[int]):
        self.parent = {i: i for i in ids}

    def root(self, i: int) -> int:
        parent = self.parent
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def join(self, a: int, b: int) -> None:
        self.parent[self.root(a)] = self.root(b)

    def sets(self) -> list[list[int]]:
        linked: dict[int, list[int]] = defaultdict(list)
        for i in self.parent:
            linked[self.root(i)].append(i)
        return list(linked.values())




class Ticker:
    """Thread-safe progress, at most ten updates a second and always the last one."""

    def __init__(self, progress: ProgressFn | None):
        self.progress, self.done, self.last = progress, 0, 0.0
        self.lock = threading.Lock()

    def step(self, what: str, total: int) -> None:
        with self.lock:
            self.done += 1
            now = time.monotonic()
            if self.progress and (now - self.last >= 0.1 or self.done == total):
                self.last = now
                self.progress(f"{what}… {self.done:,} of {total:,}", self.done, total)


try:                                      # (optional: native/mft, not built for the Mac)
    import wick_mft as native
except ImportError:
    native = None


def popcount(x):
    """How many bits are set in each number of the numpy array ``x``."""
    import numpy as np

    if hasattr(np, "bitwise_count"):     # numpy 2
        return np.bitwise_count(x)
    table = np.array([bin(i).count("1") for i in range(256)], dtype=np.uint8)
    return table[x[..., None].view(np.uint8)].sum(axis=-1)


def read_each(files: list[tuple[Path, os.stat_result]], kind: str, read: Callable[[Path], T | None], *,
              what: str, workers: int, progress: ProgressFn | None, cancel: threading.Event | None,
              fresh: Callable[[Any], bool] | None = None,
              store: Callable[[T | None], Any] = lambda value: value,
              load: Callable[[Any], T | None] = lambda stored: stored) -> dict[int, T]:
    """``read(path)`` for each file, by its position in ``files``: from the index (under ``kind``) when the file
    hasn't changed and ``fresh`` accepts what was kept, else read now, ``workers`` at a time, and kept. A file
    that couldn't be read (None) is kept as such too, so it isn't tried again until it changes. ``store`` and
    ``load`` turn a result into what the index keeps (JSON) and back. Only what was read is kept: a stopped scan
    doesn't record the files it never got to."""
    results: dict[int, T] = {}
    todo = []
    for i, (path, st) in enumerate(files):
        kept = index.lookup_value(kind, path, st.st_size, st.st_mtime)
        if kept is not None and (fresh is None or fresh(kept)):
            value = load(kept)
            if value is not None:
                results[i] = value
        else:
            todo.append(i)
    ticker = Ticker(progress)
    finished: list[int] = []

    def one(i: int) -> None:
        if cancelled(cancel):
            return
        value = read(files[i][0])
        if value is not None:
            results[i] = value
        finished.append(i)
        ticker.step(what, len(todo))

    with ThreadPoolExecutor(max_workers=workers) as pool:
        list(pool.map(one, todo))
    index.store_values(kind, [(files[i][0], files[i][1].st_size, files[i][1].st_mtime, store(results.get(i)))
                              for i in finished])
    return results
