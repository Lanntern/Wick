"""Jobs that didn't finish (the app was closed, crashed, or the computer restarted): what's left to do.

When a job starts, its files and options are saved; each file is ticked off as it finishes (an append-only
list, so this costs nothing per file); a job that ends normally (finished or stopped by the user) is
forgotten. Whatever is left when Wick starts again can be resumed.

Each tick names its job (a random id saved with the job) and is one JSON line, so
* a tick from an earlier job never counts for a later one, whatever moment the app stopped at (the job file and
  the done list are two writes; docs/specs/PendingStart.tla checks every order of them and of a crash), and
* a file name with a line break in it ticks off that file and no other.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .journal import data_dir


@dataclass(frozen=True)
class Pending:
    """An unfinished job. ``remaining`` is the files of ``paths`` (in their order) that weren't finished and are
    still there: never a file from outside the job, never one twice."""

    tool: str
    started: float
    root: str
    settings: dict[str, Any]
    paths: tuple[str, ...]          # every file of the job
    remaining: tuple[str, ...]      # not done yet, and still there

    def __post_init__(self) -> None:
        position = {p: i for i, p in enumerate(self.paths)}
        order = [position.get(p, -1) for p in self.remaining]
        if -1 in order or order != sorted(set(order)):
            raise ValueError("remaining must be some of the job's files, in the job's order")


_current: dict[str, str] = {}       # tool -> id of the job this process started (what done() ticks off)


def _dir() -> Path:
    d = data_dir() / "pending"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _files(tool: str) -> tuple[Path, Path]:
    return _dir() / f"{tool}.json", _dir() / f"{tool}.done"


def start(tool: str, settings: dict[str, Any], root: str, paths: list[str]) -> None:
    from . import journal

    _current.pop(tool, None)
    if not journal.ENABLED:          # no history: no list of file names on disk either (no resuming)
        return
    job, done = _files(tool)
    job_id = uuid.uuid4().hex
    tmp = job.with_suffix(".tmp")
    tmp.write_text(json.dumps({"tool": tool, "id": job_id, "started": time.time(), "root": root,
                               "settings": settings, "paths": paths}), "utf-8")
    os.replace(tmp, job)
    done.write_text("", "utf-8")     # (only to keep it short: earlier jobs' ticks wouldn't count anyway)
    _current[tool] = job_id


def done(tool: str, path: str) -> None:
    job_id = _current.get(tool)
    if job_id is None:
        return
    _, done_file = _files(tool)
    try:
        with open(done_file, "a", encoding="utf-8") as f:
            f.write(json.dumps([job_id, path], ensure_ascii=False) + "\n")
    except OSError:
        pass


def finish(tool: str) -> None:
    _current.pop(tool, None)
    for p in _files(tool):
        try:
            p.unlink()
        except OSError:
            pass


def _ticked(lines: list[str], job_id: str | None) -> set[str]:
    """The files the done list ticks off for this job. A job saved by an earlier version has no id: its list is
    one plain path per line."""
    out = set()
    for line in lines:
        if job_id is None:
            out.add(line.rstrip("\r"))      # (text mode on Windows wrote \r\n)
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue                 # torn last line
        if isinstance(entry, list) and len(entry) == 2 and entry[0] == job_id and isinstance(entry[1], str):
            out.add(entry[1])
    return {os.path.normcase(p) for p in out if p}


def load(tool: str) -> Pending | None:
    job, done_file = _files(tool)
    try:
        data = json.loads(job.read_text("utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("paths", []), list):
        return None
    job_id = data.get("id")
    try:
        finished = _ticked(done_file.read_text("utf-8").split("\n"), job_id if isinstance(job_id, str) else None)
    except OSError:
        finished = set()
    paths = tuple(dict.fromkeys(str(p) for p in data.get("paths", [])))
    remaining = tuple(p for p in paths if os.path.normcase(p) not in finished and os.path.isfile(p))
    settings = data.get("settings", {})
    try:
        started = float(data.get("started", 0))
    except (TypeError, ValueError):
        started = 0.0
    return Pending(str(data.get("tool", tool)), started, str(data.get("root", "")),
                   dict(settings) if isinstance(settings, dict) else {}, paths, remaining)


__all__ = ["Pending", "start", "done", "finish", "load"]
