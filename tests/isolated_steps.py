"""Steps for tests/test_isolated.py that a decoder worker runs (it imports them by name, so they live in a module)."""

import errno
import os
import time
from pathlib import Path

from wick import tools
from wick.fileops import scratch_dir, staged, work_name
from wick.images import NotWorthIt
from wick.isolated import isolated


class Own(NotWorthIt):
    pass


@isolated(reads_only=True)
def where() -> int:
    return os.getpid()


@isolated(raises=(Own,))
def fail(how: str) -> None:
    if how == "own":
        raise Own("mine")
    if how == "missing":
        raise tools.ToolMissing("cjxl")
    if how == "tool":
        raise tools.ToolError(["cjxl"], 3, "bad input")
    if how == "disk":
        raise OSError(errno.ENOSPC, "No space left", "x.jxl")
    raise KeyError("something odd")


@isolated
def stuck(started: Path) -> None:
    (scratch_dir() / started).write_text("x")
    while True:
        time.sleep(0.05)


@isolated
def crash() -> None:
    os._exit(3)


@isolated
def answers(what: str) -> Path:
    """What a worker that a crafted file took over might send."""
    folder = scratch_dir()
    if what == "outside":
        return folder.parent / "precious.txt"
    if what == "climbs":
        return folder / ".." / "precious.txt"
    if what == "link":
        (folder / "link").symlink_to(folder.parent / "precious.txt")
        return folder / "link"
    if what == "link inside":
        (folder / "pages").mkdir()
        (folder / "pages" / "1.png").symlink_to(folder.parent / "precious.txt")
        return folder / "pages"
    if what == "wrong kind":
        return "text"
    (folder / "fine").write_text("ok")
    return folder / "fine"


@isolated
def counts(progress) -> list[int]:
    progress(0.5)
    progress(1, 2)
    return [1, 2]


@isolated
def linked(original: Path) -> bool:
    return os.path.samefile(original, staged(original, work_name(original.parent, ".jpg")))
