"""Walking folders, the same way everywhere: symbolic links, Windows junctions and mount points are never
followed (no loops, no wandering onto another drive), a folder that can't be read is passed over, each folder is
listed once, and a cancel stops the walk between folders."""

from __future__ import annotations

import os
import sys
import threading
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path

REPARSE_POINT = 0x400       # Windows: junctions, mount points, symbolic links, cloud placeholders' folders


def is_link(e: os.DirEntry[str]) -> bool:
    """A symbolic link, or a Windows junction or mount point: never followed, never removed through."""
    try:
        if e.is_symlink():
            return True
        if sys.platform != "win32":            # (junctions and mount-point folders are Windows'; no extra look elsewhere)
            return False
        if hasattr(e, "is_junction") and e.is_junction():
            return True
        return bool(getattr(e.stat(follow_symlinks=False), "st_file_attributes", 0) & REPARSE_POINT)
    except OSError:
        return True


class Folder:
    """One folder of a walk: its path and everything in it."""
    __slots__ = ("path", "entries", "_skip")

    def __init__(self, path: Path, entries: list[os.DirEntry[str]]):
        self.path = path
        self.entries = entries
        self._skip = False

    def skip(self) -> None:
        """Don't go into this folder's subfolders."""
        self._skip = True

    def files(self) -> Iterator[os.DirEntry[str]]:
        """Its regular files (not links, folders or devices)."""
        for e in self.entries:
            try:
                if e.is_file(follow_symlinks=False):
                    yield e
            except OSError:
                continue


def _list(d: Path) -> list[os.DirEntry[str]]:
    with os.scandir(d) as it:
        return list(it)


def _subfolders(entries: list[os.DirEntry[str]], enter: Callable[[os.DirEntry[str]], bool] | None,
                ordered: bool) -> list[Path]:
    """The folders to go into next, in the order they're pushed (popped from the end: name order if ``ordered``)."""
    subdirs = []
    for e in entries:
        try:
            if not e.is_dir(follow_symlinks=False) or is_link(e):
                continue
        except OSError:
            continue
        if enter is None or enter(e):
            subdirs.append(e)
    if ordered:
        subdirs.sort(key=lambda e: e.name, reverse=True)
    return [Path(e.path) for e in subdirs]


READ_AHEAD = 8          # folders listed at once on an SSD (a hard drive: one; see drives.readers)


class _ReadAhead:
    """Lists the folders a walk reaches next (the top of its stack) on worker threads, ``n`` at once."""

    def __init__(self, n: int):
        self.n = n
        self.pool: ThreadPoolExecutor | None = None
        self.pending: dict[Path, Future[list[os.DirEntry[str]]]] = {}

    def start(self, stack: list[Path]) -> None:
        if self.n <= 1 or not stack:
            return
        if self.pool is None:
            self.pool = ThreadPoolExecutor(self.n, thread_name_prefix="wick-walk")
        for d in reversed(stack[-self.n:]):
            if len(self.pending) >= self.n * 2:
                break
            if d not in self.pending:
                self.pending[d] = self.pool.submit(_list, d)

    def take(self, d: Path) -> Future[list[os.DirEntry[str]]] | None:
        return self.pending.pop(d, None)

    def close(self) -> None:
        if self.pool is not None:
            self.pool.shutdown(wait=False, cancel_futures=True)


def folders(roots: Iterable[Path | str], *, cancel: threading.Event | None = None,
            enter: Callable[[os.DirEntry[str]], bool] | None = None, unreadable: Callable[[Path], None] | None = None,
            ordered: bool = False, seen: set[str] | None = None, read_ahead: int | None = None) -> Iterator[Folder]:
    """Each folder under ``roots`` (the roots included), depth first. After a folder is handed out, its
    subfolders are gone into unless it was skipped (Folder.skip) or ``enter`` says no for one.
    ``unreadable`` hears about folders that couldn't be listed. ``ordered``: subfolders in name order (else as
    the system lists them). ``seen``: folder keys already walked (shared between walks to avoid repeats).

    The next folders on the way are listed ahead, ``read_ahead`` at once (default: READ_AHEAD on SSDs, none on
    hard drives), while the caller works through this one: a cold drive answers several requests at once far
    faster than one after another. Folders still come out in the same order, and only ones the walk goes into
    are read."""
    seen = set() if seen is None else seen
    stack = [Path(r) for r in reversed(list(roots))]
    if read_ahead is None:
        from .drives import readers

        read_ahead = readers(stack, READ_AHEAD) if stack else 1
    ahead = _ReadAhead(read_ahead)
    try:
        while stack:
            if cancel is not None and cancel.is_set():
                return
            d = stack.pop()
            key = os.path.normcase(str(d))
            pending = ahead.take(d)
            if key in seen:
                continue
            seen.add(key)
            try:
                entries = pending.result() if pending is not None else _list(d)
            except OSError:
                if unreadable is not None:
                    unreadable(d)
                continue
            ahead.start(stack)                # (the next ones, while the caller looks at this one)
            folder = Folder(d, entries)
            yield folder
            if not folder._skip:
                stack.extend(_subfolders(entries, enter, ordered))
                ahead.start(stack)
    finally:
        ahead.close()


__all__ = ["Folder", "folders", "is_link", "REPARSE_POINT"]
