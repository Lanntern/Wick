"""Check a backup: is every file of some folders in a backup, before the originals are deleted to free space?

A wrong "yes" could cost someone their only copy, so a file only counts as backed up when a copy with the same
contents was found, and whatever couldn't be looked at is said: unlike the other tools, hidden files, app libraries and
program folders are checked too, and files only in the cloud, links and folders that can't be read are reported.

The copy may be anywhere in the backup: the same place first, then the same name, then any file of that size. Without
``contents``, a file with the same name, size and time of change counts as the same (those with another time are read).
Nothing is ever changed.
"""

from __future__ import annotations

import os
import threading
import unicodedata
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from .. import drives, walk
from ..formats import plural
from ..hashing import hasher
from ..protected import cloud_only
from .common import Candidate, ProgressFn, ScanResult, Ticker, cancelled

TOOL = "backupcheck"
CHUNK = 1 << 20
READERS = 4
SAME_TIME = 2.0                  # seconds: FAT and exFAT drives keep times to two seconds
JUNK = {"thumbs.db", "desktop.ini", ".ds_store"}      # (made again by the system: nobody misses them)
JUNK_FOLDERS = {"$recycle.bin", "system volume information", ".trashes", ".spotlight-v100", ".fseventsd"}

SAFE, MISSING, DIFFERENT, DAMAGED = "safe", "missing", "different", "damaged"
UNREAD, CLOUD, LINKED = "unread", "cloud", "linked"
WORDS = {
    MISSING: "Not in the backup",
    DAMAGED: "Its copy in the backup can't be read",
    UNREAD: "Can't be read, so it wasn't compared",
    LINKED: "The backup has the same file under another name, not a copy of it",
    CLOUD: "Only in the cloud, so it wasn't compared",
}


class NoBackup(Exception):
    """Why these folders can't be compared (shown to the person as it is)."""


@dataclass
class _File:
    path: Path
    size: int
    mtime: float
    place: str                   # where it is under its folder, the same however the file system writes names
    cloud: bool = False


@dataclass
class _Tree:
    files: list[_File] = field(default_factory=list)
    links: int = 0
    unreadable: list[Path] = field(default_factory=list)


def _place(path: Path | str) -> str:
    """Macs store é as two characters, most others as one; Windows and Macs ignore upper and lower case."""
    return unicodedata.normalize("NFC", str(path)).replace(os.sep, "/").casefold()


def _tree(root: Path, cancel: threading.Event | None, progress: ProgressFn | None, leave_out: Path | None = None) -> _Tree:
    tree = _Tree()
    out = os.path.normcase(str(leave_out)) if leave_out else ""
    for folder in walk.folders([root], cancel=cancel, unreadable=tree.unreadable.append,
                               enter=lambda e: e.name.lower() not in JUNK_FOLDERS and os.path.normcase(e.path) != out):
        if progress:
            progress(f"Looking in {folder.path}", len(tree.files), 0)
        for e in folder.entries:
            try:
                if walk.is_link(e):
                    st = e.stat(follow_symlinks=False)
                    if not (e.is_file(follow_symlinks=False) and cloud_only(st)):
                        tree.links += 1
                        continue
                elif not e.is_file(follow_symlinks=False) or e.name.lower() in JUNK:
                    continue
                else:
                    st = e.stat(follow_symlinks=False)
            except OSError:
                tree.unreadable.append(Path(e.path))
                continue
            path = Path(e.path)
            tree.files.append(_File(path, st.st_size, st.st_mtime, _place(path.relative_to(root)), cloud_only(st)))
    return tree


class _Backup:
    """The backup's files, found by place, by name and by size."""

    def __init__(self, files: list[_File], cancel: threading.Event | None):
        self.cancel = cancel
        self.by_place: dict[str, list[_File]] = defaultdict(list)
        self.by_size: dict[int, list[_File]] = defaultdict(list)
        for f in files:
            self.by_place[f.place].append(f)
            self.by_size[f.size].append(f)
        self._sums: dict[Path, bytes | None] = {}
        self._lock = threading.Lock()

    def checksum(self, f: _File) -> bytes | None:
        """Of a file in the backup, read once; None when it can't be read."""
        with self._lock:
            if f.path in self._sums:
                return self._sums[f.path]
        try:
            value = _checksum(f.path, self.cancel)
        except OSError:
            value = None
        with self._lock:
            self._sums[f.path] = value
        return value

    def find(self, f: _File, root_name: str, contents: bool) -> tuple[str, _File | None]:
        """What became of original ``f``: (SAFE, MISSING..., the copy it's about)."""
        places = [*self.by_place.get(f.place, ()), *self.by_place.get(f"{root_name}/{f.place}", ())]
        name = f.place.rsplit("/", 1)[-1]
        same_size = [c for c in self.by_size.get(f.size, ()) if not c.cloud]
        here = [c for c in places if c.size == f.size and not c.cloud]
        named = [c for c in same_size if c.place.rsplit("/", 1)[-1] == name and c not in here]
        if not contents:
            for c in (*here, *named):
                if abs(c.mtime - f.mtime) <= SAME_TIME and not _same_file(c.path, f.path):
                    return SAFE, c
        if same_size:
            try:
                mine = _checksum(f.path, self.cancel)
            except OSError:
                return UNREAD, None
            damaged = linked = None
            first = {id(c) for c in (*here, *named)}
            for c in (*here, *named, *(c for c in same_size if id(c) not in first)):
                if cancelled(self.cancel):
                    return UNREAD, None
                theirs = self.checksum(c)
                if theirs is None and id(c) in first:
                    damaged = c
                elif theirs == mine:
                    if not _same_file(c.path, f.path):
                        return SAFE, c
                    linked = c
            if damaged is not None:
                return DAMAGED, damaged
            if linked is not None:
                return LINKED, linked
        else:
            try:                                   # (not in the backup either way; say if it can't be copied there)
                with open(f.path, "rb"):
                    pass
            except OSError:
                return UNREAD, None
        return (DIFFERENT, places[0]) if places else (MISSING, None)


def _checksum(path: Path, cancel: threading.Event | None) -> bytes:
    h = hasher()
    with open(path, "rb") as fh:
        while chunk := fh.read(CHUNK):
            if cancelled(cancel):
                break
            h.update(chunk)
    return bytes(h.digest())


def _same_file(a: Path, b: Path) -> bool:
    """One file under two names (a hard link, the same drive mounted twice) is no backup of itself."""
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def check(originals: list[Path], backup: Path, contents: bool = True, progress: ProgressFn | None = None,
          cancel: threading.Event | None = None) -> ScanResult:
    """The files of ``originals`` that aren't safely in ``backup``."""
    result = ScanResult(TOOL)
    backup = Path(os.path.abspath(backup))
    roots = _roots(originals, backup)
    theirs = _tree(backup, cancel, progress)
    store = _Backup(theirs.files, cancel)
    trees = [(root, _tree(root, cancel, progress, leave_out=backup)) for root in roots]
    work = [(root, f) for root, tree in trees for f in tree.files]
    ticker = Ticker(progress)

    def one(item: tuple[Path, _File]) -> tuple[str, _File | None]:
        root, f = item
        if cancelled(cancel):
            return UNREAD, None
        found = (CLOUD, None) if f.cloud else store.find(f, _place(root.name), contents)
        ticker.step("Comparing", len(work))
        return found

    readers = drives.readers([f.path for _, f in work[:50]] + [f.path for f in theirs.files[:50]], READERS)
    with ThreadPoolExecutor(max_workers=readers) as pool:
        answers = list(pool.map(one, work))
    if cancelled(cancel):
        result.cancelled = True
        result.notes.append("Stopped before the end, so this doesn't say what is in the backup.")
        return result
    used = {c.path for state, c in answers if state == SAFE and c is not None}
    result.items += _rows(work, answers)
    for tree in (*(t for _, t in trees), theirs):
        result.items += [Candidate(p, 0, detail="Can't be opened, so what's in it wasn't compared", selected=False,
                                   extra={"locked": True}) for p in tree.unreadable]
    safe = sum(state == SAFE for state, _ in answers)
    result.notes = _notes(len(work), safe, contents, sum(t.links for _, t in trees), len(result.items))
    extra = len(theirs.files) - len(used)
    if extra:
        result.notes.append(f"{plural(extra, 'file')} only in the backup.")
    if any(_same_drive(root, backup) for root in roots):
        result.notes.append("The backup is on the same drive as the originals: if that drive fails, both are lost.")
    return result


def _roots(originals: list[Path], backup: Path) -> list[Path]:
    """The folders to check, each once. Raises NoBackup when the comparison would say nothing."""
    if not backup.is_dir():
        raise NoBackup(f"The backup folder isn't there: {backup}. Is its drive connected?")
    there = Path(os.path.realpath(backup))
    roots: list[Path] = []
    for root in sorted({Path(os.path.abspath(p)) for p in originals}, key=lambda p: len(p.parts)):
        if not root.is_dir():
            raise NoBackup(f"This folder isn't there: {root}")
        real = Path(os.path.realpath(root))
        if real == there or there in real.parents:
            raise NoBackup(f"{root} is inside the backup folder. Choose the originals, and the backup somewhere else.")
        if not any(r in root.parents for r in roots):
            roots.append(root)
    return roots


def _rows(work: list[tuple[Path, _File]], answers: list[tuple[str, _File | None]]) -> list[Candidate]:
    """What isn't safely in the backup, biggest first; a folder with nothing at all in the backup is one row."""
    total: dict[Path, int] = defaultdict(int)
    gone: dict[Path, int] = defaultdict(int)
    size: dict[Path, int] = defaultdict(int)

    def parents(root: Path, path: Path) -> list[Path]:
        """Its folders, outermost first, without the chosen one."""
        return [p for p in reversed(path.parents) if root in p.parents]

    for (root, f), (state, _c) in zip(work, answers, strict=True):
        for p in parents(root, f.path):
            total[p] += 1
            if state == MISSING:
                gone[p] += 1
                size[p] += f.size
    rows: list[Candidate] = []
    whole: set[Path] = set()
    for (root, f), (state, c) in zip(work, answers, strict=True):
        if state == SAFE:
            continue
        if state == MISSING:
            folder = next((p for p in parents(root, f.path) if gone[p] == total[p] > 1), None)
            if folder is not None:
                if folder not in whole:
                    whole.add(folder)
                    rows.append(_row(folder, size[folder], f"None of its {total[folder]:,} files are in the backup", True))
                continue
        rows.append(_row(f.path, f.size, _difference(f, c) if state == DIFFERENT and c else WORDS[state]))
    return sorted(rows, key=lambda r: r.size, reverse=True)


def _row(path: Path, size: int, detail: str, is_dir: bool = False) -> Candidate:
    return Candidate(path, size, detail=detail, selected=False, is_dir=is_dir, extra={"locked": True})


def _difference(mine: _File, theirs: _File) -> str:
    if theirs.cloud:
        return "Its copy in the backup is only in the cloud, so it wasn't compared"
    if theirs.mtime < mine.mtime - SAME_TIME:
        return "The backup has an older version"
    if theirs.mtime > mine.mtime + SAME_TIME:
        return "The backup has a newer version"
    return "Different in the backup, though changed at the same time: one of them may be damaged"


def _notes(files: int, safe: int, contents: bool, links: int, problems: int) -> list[str]:
    how = "read and compared" if contents else "compared by name, size and date"
    if not files:
        return ["There are no files in these folders."]
    notes = [f"All {plural(files, 'file')} are in the backup ({how})." if safe == files and not problems else
             f"{safe:,} of {plural(files, 'file')} are in the backup ({how})."]
    if links:
        notes.append(f"{plural(links, 'link')} to other places weren't followed.")
    return notes


def _same_drive(a: Path, b: Path) -> bool:
    try:
        return os.stat(a).st_dev == os.stat(b).st_dev
    except OSError:
        return False


__all__ = ["check", "NoBackup", "TOOL"]
