"""Run history: what was converted, so it can be reported and undone.

Each run is a JSON-lines file in the app data folder; records are appended
as files finish, so a crash never loses what was already done.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from dataclasses import MISSING, asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal

from . import APP_NAME, FORMER_NAMES


def data_dir() -> Path:
    env = os.environ.get("WICK_DATA_DIR")
    if env:
        d = Path(env)
    else:
        if sys.platform == "win32":
            base, names = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local"), [APP_NAME, *FORMER_NAMES]
        elif sys.platform == "darwin":
            base, names = Path.home() / "Library" / "Application Support", [APP_NAME, *FORMER_NAMES]
        else:
            base = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
            names = [n.lower() for n in (APP_NAME, *FORMER_NAMES)]
        d = base / names[0]
        if not d.exists():
            _carry_over(d, [base / n for n in names[1:]])
    d.mkdir(parents=True, exist_ok=True)
    return d


def _carry_over(new: Path, former: list[Path]) -> None:
    """The app was renamed: its History, log and presets move to the new folder once (never over anything)."""
    for old in former:
        if old.is_dir():
            try:
                os.replace(old, new)
            except OSError:
                pass
            return


ENABLED = True     # Settings › "Keep a history and log": off, nothing about the files changed is written


def runs_dir() -> Path:
    d = data_dir() / "runs"
    d.mkdir(parents=True, exist_ok=True)
    return d


RecordMode = Literal[
    "replace",      # the original went to the bin, the result took its place
    "deleted",      # the same where there was no bin (only when allowed): rebuilt if reversible
    "copy",         # the result was saved elsewhere; the original was left alone
    "moved",        # the original was moved to ``moved_to``, the result is at ``output``
    "removed",      # Clean Up sent it to the bin
    "hardlink", "compact", "compactos", "renamed",      # Clean Up changes undone by Clean Up itself
    "decompact", "vdisk", "system", "docker", "uninstall",   # done, and not undoable from History
]


@dataclass
class FileRecord:
    original: str
    output: str
    original_size: int
    output_size: int
    kind: str
    method: str                   # e.g. "JPEG → JXL (lossless, reversible)"
    reversible: bool
    trashed_at: float
    original_mtime_ns: int = 0
    original_sha256: str = ""     # for reversible JPEG->JXL reconstruction checks
    undone: bool = False
    undo_note: str = ""
    mode: RecordMode = "replace"  # (a newer version's mode is kept as read: History still lists it)
    moved_to: str = ""
    compression: dict[str, Any] = field(default_factory=dict)   # app/game algorithm and exclusions, for later updates


@dataclass
class Run:
    run_id: str
    started: float
    root: str
    settings: dict[str, Any]
    files: list[FileRecord] = field(default_factory=list)

    @property
    def saved_bytes(self) -> int:
        return sum(f.original_size - f.output_size for f in self.files if not f.undone and f.mode != "decompact")

    @property
    def active_files(self) -> int:
        return sum(1 for f in self.files if not f.undone)


_id_lock = threading.Lock()
_file_locks: dict[str, threading.RLock] = {}
_file_locks_lock = threading.Lock()


def _file_lock(path: Path) -> threading.RLock:
    """One lock per History file, taken by everything in this process that writes it (the job's worker threads,
    Undo, Remove from History, Delete): a rewrite can't lose a line appended meanwhile. docs/specs/JournalFile.tla
    checks that this is enough, and finds the lost line without it."""
    key = os.path.normcase(os.path.abspath(path))
    with _file_locks_lock:
        return _file_locks.setdefault(key, threading.RLock())


def _new_run_id(claim: bool = True) -> str:
    """Time, process and a counter: two runs started in the same second (Watch Folders and a page, say) are
    never written into one file."""
    stamp = time.strftime("%Y%m%d-%H%M%S") + f"-{os.getpid() % 1000:03d}"
    if not claim:
        return stamp
    with _id_lock:
        n = 0
        while True:
            run_id = stamp if n == 0 else f"{stamp}-{n}"
            try:
                (runs_dir() / f"{run_id}.jsonl").open("x").close()     # claimed: nobody else gets this name
                return run_id
            except FileExistsError:
                n += 1


class RunWriter:
    """Appends records of an in-progress run (thread-safe)."""

    def __init__(self, root: Path, settings: dict[str, Any]):
        self.recording = ENABLED          # (decided once, so a run is never half written)
        self.run = Run(_new_run_id(self.recording), time.time(), str(root), settings)
        self.path = runs_dir() / f"{self.run.run_id}.jsonl"
        self._lock = _file_lock(self.path)
        self._order = threading.Lock()          # (numbering and writing a record are one step)
        self._numbers: dict[int, int] = {}      # id(record) -> its number; the keys are exactly run.files' ids
        self._added = 0
        self._header = {"type": "run", "run_id": self.run.run_id, "started": self.run.started,
                        "root": self.run.root, "settings": settings}
        self._append(self._header, sync=True)

    SYNC_EVERY = 0.5   # seconds between forced disk syncs (each record is still written immediately)

    def _append(self, obj: dict[str, Any], sync: bool = False) -> None:
        if not self.recording:
            return
        with self._lock:
            # Deleted from History mid-run: start the file again, so what follows is still a run (its records
            # name originals in the bin, which must stay undoable).
            header = "" if obj is self._header or self.path.exists() else json.dumps(self._header) + "\n"
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(header + json.dumps(obj, ensure_ascii=False) + "\n")
                f.flush()   # in the OS right away: survives the app crashing
                # A disk sync per file costs ~5-20 ms; at most twice a second it's nearly free, and the run's
                # end syncs everything (close()).
                now = time.monotonic()
                if sync or now - getattr(self, "_synced", 0.0) >= self.SYNC_EVERY:
                    os.fsync(f.fileno())
                    self._synced = now
                else:
                    self._pending = True

    def close(self) -> None:
        """Make sure every record is on disk (end of the run)."""
        with self._lock:
            if getattr(self, "_pending", False) and self.path.exists():
                with open(self.path, "a", encoding="utf-8") as f:
                    os.fsync(f.fileno())
                self._pending = False

    def add(self, rec: FileRecord) -> None:
        """Record a change. Written before the change is made (engine.place_output), so a crash or a failed
        write never leaves an original in the bin that history doesn't know about."""
        with self._order:
            self._numbers[id(rec)] = self._added       # (the nth "file" line: how void and amend name it)
            self._added += 1
            self._append({"type": "file", **asdict(rec)})
            self.run.files.append(rec)

    def void(self, rec: FileRecord) -> None:
        """The change recorded by ``add`` didn't happen after all (it failed and was put back)."""
        with self._order:
            self.run.files = [f for f in self.run.files if f is not rec]
            self._append({"type": "void", "original": rec.original, "n": self._numbers.pop(id(rec), None)})

    def amend(self, rec: FileRecord, **fields: Any) -> None:
        """Change a recorded change's details (the original was moved after the result was saved)."""
        with self._order:
            for k, v in fields.items():
                setattr(rec, k, v)
            self._append({"type": "amend", "original": rec.original, "n": self._numbers.get(id(rec)), **fields})


def mark_undone(run_id: str, original: str, note: str) -> None:
    path = runs_dir() / f"{run_id}.jsonl"
    with _file_lock(path):
        if not path.exists():
            return
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps({"type": "undo", "original": original, "note": note,
                                "at": time.time()}, ensure_ascii=False) + "\n")


# ---- reading a run back: each line is parsed into one of these, or dropped (a torn last line after a crash, or a
# line that isn't a record). Past the parser no record can lack a field or have one of the wrong type.

_JSON_TYPES: dict[str, tuple[type, ...]] = {
    "original": (str,), "output": (str,), "original_size": (int,), "output_size": (int,), "kind": (str,),
    "method": (str,), "reversible": (bool,), "trashed_at": (int, float), "original_mtime_ns": (int,),
    "original_sha256": (str,), "undone": (bool,), "undo_note": (str,), "mode": (str,), "moved_to": (str,),
    "compression": (dict,),
}
_REQUIRED = frozenset(name for name, f in FileRecord.__dataclass_fields__.items()
                      if f.default is MISSING and f.default_factory is MISSING)


@dataclass(frozen=True)
class _RunLine:
    run_id: str
    started: float
    root: str
    settings: dict[str, Any]


@dataclass(frozen=True)
class _FileLine:
    record: FileRecord


@dataclass(frozen=True)
class _UndoLine:
    original: str
    note: str


@dataclass(frozen=True)
class _ChangeLine:
    """A void (the change didn't happen after all) or an amend (some of its details changed)."""
    void: bool
    original: str
    n: int | None                    # the record's number among the file lines (None: written before numbers)
    fields: dict[str, Any]           # (amend) the record's fields to change, each of its type


_Line = _RunLine | _FileLine | _UndoLine | _ChangeLine


def _json_object(line: str) -> dict[str, Any] | None:
    try:
        obj = json.loads(line)
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


def _typed(name: str, value: Any) -> bool:
    kinds = _JSON_TYPES.get(name)
    if kinds is None:
        return False
    if isinstance(value, bool) and bool not in kinds:      # (JSON true is not a size)
        return False
    return isinstance(value, kinds)


def _parse_line(line: str) -> _Line | None:
    obj = _json_object(line)
    if obj is None:
        return None
    kind, original = obj.get("type"), obj.get("original")
    if kind == "run":
        run_id, started, root, settings = obj.get("run_id"), obj.get("started"), obj.get("root"), obj.get("settings", {})
        if (isinstance(run_id, str) and isinstance(started, (int, float)) and not isinstance(started, bool)
                and isinstance(root, str) and isinstance(settings, dict)):
            return _RunLine(run_id, float(started), root, settings)
        return None
    if not isinstance(original, str):
        return None
    if kind == "file":
        known = {k: v for k, v in obj.items() if k in FileRecord.__dataclass_fields__ and _typed(k, v)}
        return _FileLine(FileRecord(**known)) if _REQUIRED <= known.keys() else None
    if kind == "undo":
        note = obj.get("note", "")
        return _UndoLine(original, note if isinstance(note, str) else "")
    if kind in ("void", "amend"):
        n = obj.get("n")
        fields = {} if kind == "void" else {k: v for k, v in obj.items()
                                            if k not in ("type", "original", "n") and _typed(k, v)}
        return _ChangeLine(kind == "void", original, n if isinstance(n, int) and not isinstance(n, bool) else None,
                           fields)
    return None


def load_run(path: Path) -> Run | None:
    """The run as its writer last left it. Never raises: an unreadable file is None, a line that isn't a record
    is skipped (as is everything before the run's first line)."""
    try:
        lines = path.read_text("utf-8", errors="replace").split("\n")   # (not splitlines: a name may hold U+2028)
    except OSError:
        return None
    run = None
    by_original: dict[str, FileRecord] = {}      # the latest live record of each original (what undo names)
    numbered: list[FileRecord] = []              # every file line, in order (void and amend name one by number)
    for line in lines:
        parsed = _parse_line(line)
        if isinstance(parsed, _RunLine):
            if run is None:
                run = Run(parsed.run_id, parsed.started, parsed.root, parsed.settings)
        elif run is None:
            continue
        elif isinstance(parsed, _FileLine):
            run.files.append(parsed.record)
            numbered.append(parsed.record)
            by_original[parsed.record.original] = parsed.record
        elif isinstance(parsed, _UndoLine):
            if (rec := by_original.get(parsed.original)) is not None:
                rec.undone, rec.undo_note = True, parsed.note
        elif isinstance(parsed, _ChangeLine):
            named = _named(parsed, numbered, by_original)
            if named is None:
                continue
            if not parsed.void:
                for k, v in parsed.fields.items():
                    setattr(named, k, v)
                continue
            run.files = [f for f in run.files if f is not named]
            if by_original.get(named.original) is named:
                del by_original[named.original]
                earlier = [f for f in run.files if f.original == named.original]
                if earlier:
                    by_original[named.original] = earlier[-1]
    return run


def _named(change: _ChangeLine, numbered: list[FileRecord], by_original: dict[str, FileRecord]) -> FileRecord | None:
    """The record a void or amend line is about: by its number, or (journals written before numbers) the latest
    record of its original."""
    n = change.n
    if n is not None and 0 <= n < len(numbered) and numbered[n].original == change.original:
        return numbered[n]
    return by_original.get(change.original)


_cache: dict[str, tuple[int, int, Run | None]] = {}   # path -> (mtime_ns, size, parsed run)
_cache_lock = threading.Lock()


def _load_cached(p: Path) -> Run | None:
    """load_run, re-reading a file only when it changed (undo appends to it)."""
    try:
        st = p.stat()
    except OSError:
        return None
    key = str(p)
    with _cache_lock:
        hit = _cache.get(key)
    if hit is not None and hit[0] == st.st_mtime_ns and hit[1] == st.st_size:
        return hit[2]
    run = load_run(p)
    with _cache_lock:
        _cache[key] = (st.st_mtime_ns, st.st_size, run)
    return run


def signature() -> tuple[Any, ...]:
    """Changes whenever any run is added, changed or removed (cheap: one directory listing)."""
    out = []
    for p in runs_dir().glob("*.jsonl"):
        try:
            st = p.stat()
            out.append((p.name, st.st_mtime_ns, st.st_size))
        except OSError:
            continue
    return tuple(sorted(out))


def list_runs() -> list[Run]:
    runs = [r for p in runs_dir().glob("*.jsonl") if (r := _load_cached(p)) is not None]
    runs = [r for r in runs if r.files]
    runs.sort(key=lambda r: r.started, reverse=True)
    return runs


def delete_runs(run_ids) -> int:
    """Remove runs from History (their files can't be undone from here afterwards). Returns how many."""
    removed = 0
    for run_id in run_ids:
        p = runs_dir() / f"{run_id}.jsonl"
        with _file_lock(p):
            try:
                p.unlink()
                removed += 1
            except OSError:
                pass
        with _cache_lock:
            _cache.pop(str(p), None)
    return removed


def forget_files(run_id: str, originals) -> int:
    """Remove some files' records (names included) from a run; the run goes when none are left. Every other line
    stays as it was, except that void and amend lines are renumbered to name the same records as before."""
    p = runs_dir() / f"{run_id}.jsonl"
    drop = set(originals)
    with _file_lock(p):
        try:
            lines = p.read_text("utf-8").split("\n")
        except OSError:
            return 0
        kept: list[str] = []
        renumber: dict[int, int] = {}            # a file line's number before -> after
        removed = files_seen = 0
        for line in lines:
            obj = _json_object(line)
            if obj is None:
                continue
            kind = obj.get("type")
            if kind == "file":
                files_seen += 1
                if obj.get("original") in drop:
                    removed += 1
                    continue
                renumber[files_seen - 1] = len(renumber)
            elif kind in ("undo", "void", "amend") and obj.get("original") in drop:
                continue
            elif kind in ("void", "amend") and isinstance(obj.get("n"), int):
                obj["n"] = renumber.get(obj["n"])
                line = json.dumps(obj, ensure_ascii=False)
            kept.append(line)
        if not renumber:
            delete_runs([run_id])
        elif removed:
            tmp = p.with_suffix(".tmp")
            tmp.write_text("\n".join(kept) + "\n", "utf-8")
            os.replace(tmp, p)
            with _cache_lock:
                _cache.pop(str(p), None)
    return removed


def clear() -> int:
    """Delete the whole History."""
    return delete_runs([p.stem for p in runs_dir().glob("*.jsonl")])


def prune(max_age_days: float) -> int:
    """Delete history older than ``max_age_days`` (those runs can no longer be undone). Returns how many."""
    if max_age_days <= 0:
        return 0
    cutoff = time.time() - max_age_days * 86400
    removed = 0
    for p in runs_dir().glob("*.jsonl"):
        try:
            if p.stat().st_mtime < cutoff:  # appended to on every undo, so mtime = last activity
                p.unlink()
                removed += 1
        except OSError:
            pass
    return removed


def get_run(run_id: str) -> Run | None:
    return load_run(runs_dir() / f"{run_id}.jsonl")

