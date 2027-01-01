"""Putting back what a run changed: originals from the Recycle Bin (or rebuilt exactly from a reversible JPEG XL), moved
files, and what Clean Up did."""

from __future__ import annotations

import os
import re
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import journal, tools, trash_restore
from .fileops import BIN_NAME, link_or_copy, remove_quietly, temp_name
from .formats import plural
from .hashing import file_sha256
from .images import VerificationFailed
from .log import log


class CantUndo(Exception):
    """Why a change can't be undone (said to the person as it is)."""


# Changes there is nothing to put back for.
_NOT_UNDOABLE = {
    "decompact": "Use Compress Apps to choose an algorithm and compress this folder again",
    "vdisk": "Nothing to undo: compacting only gave unused space back to Windows",
    "system": "Removed by Windows: it can't be put back",
    "docker": "Removed by Docker: it comes back when a project pulls or builds it again",
    "uninstall": "Removed by the app's own uninstaller: install the app again to get it back",
}


def undo_record(run_id: str, rec: journal.FileRecord) -> tuple[bool, str]:
    """Put one change back. (done, what happened or why it couldn't be)."""
    if rec.undone:
        return True, "Already undone"
    if rec.mode in _NOT_UNDOABLE:
        return False, _NOT_UNDOABLE[rec.mode]
    undo = _UNDO_BY_MODE.get(rec.mode, _undo_replaced)
    try:
        how = undo(rec)
    except CantUndo as e:
        return False, str(e)
    rec.undone, rec.undo_note = True, how
    try:
        journal.mark_undone(run_id, rec.original, how)
    except OSError:                  # the files are back: say so (a raise here would report a failure, and every
        log.exception("Couldn't note the undo in the history: %s", rec.original)   # retry would fail too)
        return True, how + " (the history couldn't be updated)"
    return True, how


def _undo_by_cleanup_action(rec: journal.FileRecord) -> str:
    """Hard links, NTFS compression, renamed files and CompactOS: undone by the clean-up action that made them."""
    from .cleanup import actions, winclean

    undo = {"hardlink": actions.undo_hardlink, "compact": actions.undo_compact, "renamed": actions.undo_rename,
            "compactos": lambda _rec: winclean.undo_compact_os()}[rec.mode]
    try:
        return undo(rec)
    except Exception as e:
        raise CantUndo(str(e)) from e


def _undo_removed(rec: journal.FileRecord) -> str:
    """Clean Up sent it to the bin: bring it back."""
    orig = Path(rec.original)
    if orig.exists():
        raise CantUndo("Something already exists at the original location")
    item = trash_restore.find_trashed(orig, rec.trashed_at)
    if item is None:
        raise CantUndo(f"It isn't in the {BIN_NAME} any more (emptied?)")
    try:
        trash_restore.restore(item)
    except OSError as e:
        raise CantUndo(str(e)) from e
    return f"Restored from {BIN_NAME}"


def _undo_moved(rec: journal.FileRecord) -> str:
    """The original was moved to a folder: bring it back, remove the result."""
    orig, out, moved = Path(rec.original), Path(rec.output), Path(rec.moved_to)
    if orig.exists():
        raise CantUndo("Something else is at the original's place now")
    if not moved.exists():
        raise CantUndo(f"The original isn't in {moved.parent} any more")
    shutil.move(str(moved), str(orig))
    if out.is_dir():
        _remove_made_folder(out)
    else:
        remove_quietly(out)
    return "Moved the original back and removed the converted file"


def _undo_copy(rec: journal.FileRecord) -> str:
    """A copy was made next to the original: remove it."""
    out = Path(rec.output)
    if out.is_dir():
        return _remove_made_folder(out)
    remove_quietly(out)
    return "Removed the copy (the original was never changed)"


def _undo_replaced(rec: journal.FileRecord) -> str:
    """The original was replaced (sent to the bin, or deleted where there's none): bring it back — from the bin,
    or rebuilt bit-exact from a reversible JPEG XL — and remove the result."""
    orig, out = Path(rec.original), Path(rec.output)
    same_path = orig == out
    aside: Path | None = None
    if not same_path and orig.exists():
        raise CantUndo("A file already exists at the original location")
    if same_path and out.exists():        # (gone: its place is free for the original)
        aside = temp_name(out.parent, out.suffix, "-undo")
        os.rename(out, aside)
    try:
        how = _bring_back_original(rec, orig, aside or out)
    except Exception as e:
        if aside is not None:
            try:
                os.rename(aside, out)
            except OSError:
                raise CantUndo(f"{e}; the compressed file couldn't be put back and is at {aside}") from e
        raise CantUndo(str(e)) from e
    if aside is not None:
        remove_quietly(aside)
    elif out.is_dir():            # a folder of pages (PDF → images) made in Replace mode
        _remove_made_folder(out)
    else:
        remove_quietly(out)
    return how


def _bring_back_original(rec: journal.FileRecord, orig: Path, result: Path) -> str:
    item = None if rec.mode == "deleted" else trash_restore.find_trashed(orig, rec.trashed_at)
    if item is not None:
        trash_restore.restore(item)
        return f"Restored from {BIN_NAME}"
    if rec.reversible and result.exists():
        _reconstruct_jpeg(result, orig, rec)
        return "Rebuilt the original JPEG from the JPEG XL file (bit-exact)"
    if rec.mode == "deleted":
        raise FileNotFoundError(f"Original was deleted permanently (drive had no {BIN_NAME})")
    raise FileNotFoundError(f"Original isn't in the {BIN_NAME} any more (emptied?)")


_UNDO_BY_MODE = {
    "hardlink": _undo_by_cleanup_action, "compact": _undo_by_cleanup_action,
    "renamed": _undo_by_cleanup_action, "compactos": _undo_by_cleanup_action,
    "removed": _undo_removed, "moved": _undo_moved, "copy": _undo_copy,
}


_MADE = re.compile(r"^page \d+\.(png|jpg|pdf)$")


def _remove_made_folder(folder: Path) -> str:
    """Undo a folder of pages: the files we made go; anything added since stays (and so does the folder)."""
    left = 0
    for p in folder.iterdir():
        if p.is_file() and _MADE.match(p.name):
            remove_quietly(p)
        else:
            left += 1
    if left:
        return f"Removed the pages; {plural(left, 'other item')} in “{folder.name}” were kept"
    try:
        folder.rmdir()
    except OSError:
        pass
    return "Removed the pages (the original was never changed)"


def cannot_undo(rec: journal.FileRecord, bin_index: dict[str, Any]) -> str:
    """Why ``rec`` can no longer be undone ("" if it can), given ``trash_restore.index(...)`` of its bin."""
    if rec.mode == "decompact":
        return "Use Compress Apps to compress this folder again"
    if rec.undone or rec.mode not in ("replace", "removed", "deleted"):
        return ""
    if rec.mode != "deleted" and trash_restore.in_index(bin_index, rec.original, rec.trashed_at):
        return ""
    if rec.mode != "removed" and rec.reversible and Path(rec.output).exists():
        return ""          # the exact JPEG can be rebuilt from its JPEG XL file
    if rec.mode == "deleted":
        return f"The original was deleted for good (its drive has no {BIN_NAME})"
    return f"The original is no longer in the {BIN_NAME} (it was emptied, or the file was removed from it)"


def _reconstruct_jpeg(jxl: Path, orig: Path, rec: journal.FileRecord) -> None:
    tmp = temp_name(jxl.parent, ".jpg", "-rebuild")
    staged = temp_name(jxl.parent, ".jxl", "-in")
    moved = False
    try:
        link_or_copy(jxl, staged)
        tools.run([tools.require("djxl"), staged.name, tmp.name], cwd=jxl.parent, timeout=600)
        if rec.original_sha256 and file_sha256(tmp) != rec.original_sha256:
            raise VerificationFailed("Rebuilt JPEG doesn't match the original's checksum")
        if rec.original_mtime_ns:
            os.utime(tmp, ns=(rec.original_mtime_ns, rec.original_mtime_ns))
        os.rename(tmp, orig)
        moved = True
    finally:
        remove_quietly(None if moved else tmp, staged)


def undo_run(run_id: str, progress: Callable[[journal.FileRecord, bool, str], None] | None = None
             ) -> tuple[int, int]:
    run = journal.get_run(run_id)
    if run is None:
        raise FileNotFoundError(f"No run {run_id}")
    ok = failed = 0
    for rec in run.files:
        if rec.undone:
            continue
        try:
            success, msg = undo_record(run_id, rec)
        except Exception as e:  # noqa: BLE001 - one file's problem mustn't stop the rest (as UndoThread)
            log.exception("Undo failed: %s", rec.original)
            success, msg = False, str(e)
        ok += success
        failed += not success
        if progress:
            progress(rec, success, msg)
    return ok, failed
