"""Running a compression job and undoing it."""

from __future__ import annotations

import dataclasses
import functools
import hashlib
import json
import os
import re
import shutil
import threading
import time
import time as _time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, cast

from . import APP_NAME, cfa, journal, steps, tools, trash_restore
from .fileops import (
    BIN_NAME,
    copy_times,
    final_path,
    link_or_copy,
    move_to_trash,
    notify_shell,
    read_zone_mark,
    remove_quietly,
    temp_name,
    trash_available,
    trusted_again,
    working_beside,
    write_zone_mark,
)
from .formats import ARCHIVE, AUDIO, COMIC, DOC, DOCUMENT, FONT, JPEG, KIND_LABEL, PDF, VIDEO, human, plural
from .images import NotWorthIt, VerificationFailed, convert_image
from .log import ignored, log
from .plan import Plan
from .scanner import FileEntry, preload_codecs
from .settings import Settings
from .video import convert_video, measures_quality

DONE, SKIPPED, FAILED, CANCELLED = "done", "skipped", "failed", "cancelled"


@dataclass
class FileResult:
    entry: FileEntry
    status: str
    message: str
    output: Path | None = None
    new_size: int = 0
    step: str = ""            # what it was doing when it failed ("Encoding JPEG XL"...)
    not_smaller: bool = False  # tried, and it wouldn't get (enough) smaller: remembered for next time

    @property
    def saved(self) -> int:
        return self.entry.size - self.new_size if self.status == DONE else 0


class JobEvents:
    """Override what you need. Methods may be called from worker threads."""

    def file_started(self, entry: FileEntry) -> None: ...
    def file_progress(self, entry: FileEntry, fraction: float) -> None: ...
    def file_finished(self, result: FileResult) -> None: ...
    def file_step(self, entry: FileEntry, message: str) -> None: ...


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _method(entry: FileEntry, plan: Plan, encoder: str = "") -> str:
    if entry.kind == VIDEO:
        return f"{plan.reason} ({encoder})" if encoder else plan.reason
    if entry.kind in (AUDIO, DOCUMENT):
        return plan.reason
    src = KIND_LABEL.get(entry.kind, entry.kind)
    dst = {".jxl": "JPEG XL", ".webp": "WebP", ".avif": "AVIF", ".heic": "HEIC", ".png": "PNG",
           ".gif": "GIF", ".tif": "TIFF", ".tiff": "TIFF"}.get(plan.target_ext, "JPEG")
    return f"{src} → {dst} ({plan.reason[0].lower() + plan.reason[1:]})"


def unique_path(path: Path) -> Path:
    candidate, n = path, 1
    while candidate.exists():
        candidate = path.with_name(f"{path.stem} ({n}){path.suffix}")
        n += 1
    return candidate


def output_name(src: Path, template: str, now: float | None = None) -> str:
    """The new file's name (without extension). Plain text is a suffix ("_compressed" → photo_compressed);
    with placeholders it's a pattern ("%name% %date%" → photo 2026-11-06). Never contains characters a file
    name can't have."""

    if "%" not in template:
        return _safe_name(src.stem + template, src.stem)
    t = _time.time() if now is None else now
    try:
        mtime = src.stat().st_mtime
    except OSError:
        mtime = t
    values = {"%name%": src.stem, "%ext%": src.suffix.lstrip("."),
              "%date%": _time.strftime("%Y-%m-%d", _time.localtime(t)),
              "%time%": _time.strftime("%H-%M-%S", _time.localtime(t)),
              "%datetime%": _time.strftime("%Y-%m-%d %H-%M-%S", _time.localtime(t)),
              "%unix%": str(int(t)), "%modified%": _time.strftime("%Y-%m-%d", _time.localtime(mtime))}
    return _safe_name(re.sub(r"%[a-z]+%", lambda m: values.get(m.group(0), m.group(0)), template), src.stem)


_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}


def _safe_name(name: str, fallback: str) -> str:
    """``name`` as a file name every system takes: no characters Windows refuses (":" would even make an
    alternate data stream), no ending space or dot, and not a device name (CON, NUL...)."""
    for n in (name, fallback, "_"):
        n = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", n).strip(" .")
        if n:
            return "_" + n if n.split(".")[0].upper() in _RESERVED else n
    return "_"


def output_path(entry: FileEntry, plan: Plan, s: Settings) -> Path:
    src = entry.path
    if entry.kind == ARCHIVE:          # ("photos.tar.gz" → "photos.7z", not "photos.tar.7z")
        from .archives import archive_ext

        ext = archive_ext(src)
        if ext:
            src = src.with_name(src.name[: -len(ext)] + ".archive")
    if plan.dest is not None:
        return plan.dest
    if s.output_mode == "replace":
        target = src.with_suffix(plan.target_ext)
        return entry.path if str(target).lower() == str(entry.path).lower() else final_path(src, plan.target_ext)
    if s.output_mode == "beside":  # same name, new extension, original kept
        target = src.with_suffix(plan.target_ext)
        if str(target).lower() in (str(src).lower(), str(entry.path).lower()):
            target = src.with_name(f"{output_name(src, s.output_suffix)}{plan.target_ext}")
        return unique_path(target)
    if s.output_mode == "suffix":
        return unique_path(src.with_name(f"{output_name(src, s.output_suffix)}{plan.target_ext}"))
    folder = Path(s.output_dir)
    rel = Path()
    if s.keep_structure and entry.root is not None:  # root is None for individually added files
        try:
            rel = Path(entry.root.name or "drive") / src.parent.relative_to(entry.root)
        except ValueError:
            rel = Path()
    target = folder / rel / (src.stem + plan.target_ext)
    return unique_path(target)


_PLACE_LOCK = threading.Lock()


def _place(entry: FileEntry, st: os.stat_result, tmp: Path, choose: Callable[[], Path], *args) -> Path:
    """Choose the output's name and put it there as one step: files finishing at the same moment (photo.png and
    photo.gif both becoming photo.webp) would otherwise both pick the same free name."""
    with _PLACE_LOCK:
        return place_output(entry, st, tmp, choose(), *args)


class OriginalNotKept(OSError):
    """A change failed half-way and the original couldn't be put back at its place: the message says where it
    is. ``keep_record``: the journal still describes it (undo can bring it back)."""

    def __init__(self, message: str, keep_record: bool):
        super().__init__(message)
        self.keep_record = keep_record


class ChangedWhileWorking(Exception):
    """The original changed (or went) while it was being compressed: its new contents are left as they are."""


def _unchanged(src: Path, st: os.stat_result) -> None:
    try:
        now = os.stat(src)
    except OSError as e:
        raise ChangedWhileWorking("The original was moved or deleted while it was being worked on") from e
    if (now.st_size, now.st_mtime_ns) != (st.st_size, st.st_mtime_ns):
        raise ChangedWhileWorking("The original changed while it was being worked on; left as it is")


def place_output(entry: FileEntry, st: os.stat_result, tmp: Path, dest: Path, s: Settings,
                 writer: journal.RunWriter | None, method: str, reversible: bool = False, sha: str = "") -> Path:
    """Move a finished temp file into place according to the output mode, and journal it.

    Replace mode: the original goes to the Recycle Bin (or is deleted, if allowed and the drive has no bin).
    Other modes: the original is untouched; a file the result is saved over (Save As) goes to the bin.

    What holds, whatever step fails (tests/test_invariants.py tries every one): on success the result is at
    ``dest`` and the journal describes the change; on an error the original is at its place as it was, nothing
    new is left and the journal has no record of it, except for OriginalNotKept, which says where it is. The
    journal record is written before anything changes (and voided if the change fails), so even a crash
    half-way never leaves an original in the bin that undo doesn't know about.
    """
    src = entry.path
    _unchanged(src, st)                     # (it isn't a copy of what's there now any more)
    trusted_again(tmp)                      # (made by the restricted worker: from now on an ordinary file of yours)
    new_size = _size(tmp)
    zone_mark = read_zone_mark(src)         # (before the original goes to the bin)
    steps.report(f"Moving the original to the {BIN_NAME}" if s.output_mode == "replace" else "Saving the result")
    if s.preserve_dates:
        copy_times(st, tmp)
    trashed_at = time.time()
    permanent = False
    mode: journal.RecordMode = "copy"
    if s.output_mode == "replace":
        permanent = not trash_available(src)
        if permanent and not s.allow_permanent_delete:
            raise RuntimeError(f"No {BIN_NAME} on this drive")
        mode = "deleted" if permanent else "replace"
    rec = journal.FileRecord(
        original=str(src), output=str(dest), original_size=st.st_size, output_size=new_size, kind=entry.kind,
        method=method, reversible=reversible, trashed_at=trashed_at, original_mtime_ns=st.st_mtime_ns,
        original_sha256=sha, mode=mode)
    over = _overwritten(dest, s, entry, trashed_at)
    records = [rec] if over is None else [rec, over]      # (in undo order: the result goes, then the old file returns)
    written: list[journal.FileRecord] = []
    try:
        if writer is not None:
            for r in records:
                writer.add(r)
                written.append(r)
        if s.output_mode == "replace":
            _swap(src, tmp, dest, permanent, trashed_at)
        else:
            _save(tmp, dest, st, s, over is not None, trashed_at)
    except Exception as e:
        keep = rec if isinstance(e, OriginalNotKept) and e.keep_record else None
        if writer is not None:
            _void(writer, [r for r in written if r is not keep])
        raise
    try:
        trusted_again(dest)                 # (again where it is now: nothing low-integrity is inherited there)
    except OSError as e:
        log.warning("%s: its integrity label couldn't be checked again (%s)", dest, e)
    if not dest.is_dir():
        write_zone_mark(dest, zone_mark)
    notify_shell(created=[] if dest == src else [dest], updated=[dest] if dest == src else [],
                 deleted=[src] if s.output_mode == "replace" and dest != src else [])
    if s.originals_to and s.output_mode != "replace":
        _move_original(src, s, rec, writer)
    return dest


def _void(writer: journal.RunWriter, records: list[journal.FileRecord]) -> None:
    """Take back records of a change that didn't happen. If even that can't be written, the record stays: undoing
    it is refused safely (its original is still at its place), and the error that matters is the one reported."""
    for r in records:
        try:
            writer.void(r)
        except OSError as e:
            log.warning("%s: history couldn't note that this change didn't happen (%s)", r.original, e)


def _overwritten(dest: Path, s: Settings, entry: FileEntry, at: float) -> journal.FileRecord | None:
    """A file the result is saved over (Save As onto an existing file): it goes to the bin, recorded."""
    if s.output_mode == "replace" or not dest.exists() or dest.is_dir():
        return None
    if not trash_available(dest):
        raise RuntimeError(f"{dest.name} already exists, and its drive has no {BIN_NAME} to keep it in")
    return journal.FileRecord(original=str(dest), output="", original_size=dest.stat().st_size, output_size=0,
                              kind=entry.kind, method="Saved over", reversible=False, trashed_at=at, mode="removed")


def _swap(src: Path, tmp: Path, dest: Path, permanent: bool, trashed_at: float) -> None:
    """Replace mode: the result takes its place, the original goes (to the bin, or deleted)."""
    if dest != src:
        if dest.exists():
            raise FileExistsError(f"{dest.name} appeared while converting")
        os.replace(tmp, dest)
        try:
            (os.remove if permanent else move_to_trash)(src)
        except Exception:
            remove_quietly(dest)            # leave things exactly as they were
            raise
        return
    # Same name (.mp4 -> .mp4, PNG -> PNG): the original leaves first, so it's set aside where it can come back.
    if permanent:
        aside = temp_name(src.parent, src.suffix, "-old")
        os.rename(src, aside)
        try:
            os.replace(tmp, dest)
        except Exception as e:
            try:
                os.rename(aside, src)
            except OSError:
                raise OriginalNotKept(f"Couldn't save the result ({e}), and the original couldn't be renamed back: "
                                      f"it's {aside}", keep_record=False) from e
            raise
        remove_quietly(aside)
        return
    move_to_trash(src)
    try:
        os.replace(tmp, dest)
    except Exception as e:
        try:
            item = trash_restore.find_trashed(src, trashed_at)
            if item is None:
                raise FileNotFoundError(src)
            trash_restore.restore(item)
        except Exception:  # noqa: BLE001 - said in the error below; undo can still bring it back
            raise OriginalNotKept(f"Couldn't save the result ({e}), and the original couldn't be brought back: "
                                  f"it's in the {BIN_NAME} (undo this run to restore it)", keep_record=True) from e
        raise


def _save(tmp: Path, dest: Path, st: os.stat_result, s: Settings, over: bool, trashed_at: float) -> None:
    """Other modes: the result is saved at ``dest`` (a file there already, from Save As, goes to the bin)."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    if over:
        move_to_trash(dest)
    try:
        try:
            os.replace(tmp, dest)
        except OSError:
            shutil.move(str(tmp), str(dest))
            if s.preserve_dates:
                copy_times(st, dest)
    except Exception as e:
        if not over:
            raise
        remove_quietly(dest)                # (a part copied before shutil.move failed)
        try:
            item = trash_restore.find_trashed(dest, trashed_at)
            if item is None:
                raise FileNotFoundError(dest) from e
            trash_restore.restore(item)
        except Exception:  # noqa: BLE001 - said in the error below
            raise OriginalNotKept(f"Couldn't save the result ({e}); {dest.name}, which it was to replace, is in the "
                                  f"{BIN_NAME}", keep_record=False) from e
        raise


def _move_original(src: Path, s: Settings, rec: journal.FileRecord, writer: journal.RunWriter | None) -> None:
    """"Move originals to": after the result is saved. If it can't be moved it stays where it is."""
    steps.report("Moving the original")
    target = unique_path(Path(s.originals_to) / src.name)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(target))
    except OSError as e:
        log.warning("%s: the original stays where it is (%s)", src, e)
        return
    if writer is not None:
        try:
            writer.amend(rec, mode="moved", moved_to=str(target))
        except OSError as e:
            log.warning("%s: moved to %s, but history couldn't note it (%s)", src, target, e)


def _clean_svg(src: Path) -> Path:
    """An SVG without editor data, metadata, comments and excess digits (icons.optimize_svg), next to ``src``,
    checked in the decoder worker to draw the same."""
    from . import icons, sandbox
    from .images import NotWorthIt, VerificationFailed

    original = src.read_bytes()
    try:
        smaller = icons.optimize_svg(original)
    except ValueError as e:
        raise NotWorthIt("Can't be read as an SVG; left as it is") from e
    if len(smaller) >= len(original) * 0.97:
        raise NotWorthIt("Nothing worth removing; original kept")
    out = temp_name(src.parent, src.suffix)
    try:
        out.write_bytes(smaller)
        steps.report("Checking the result")
        if not sandbox.svg_same(src, out):
            raise VerificationFailed("The cleaned drawing doesn't look the same")
        return out
    except BaseException:
        remove_quietly(out)
        raise


def _compress(entry: FileEntry, plan: Plan, s: Settings, on_progress, cancel) -> tuple[Path, str]:
    """The compressed file, made beside the original, and the video encoder used ("" for other kinds)."""
    src = entry.path
    if entry.kind == VIDEO:
        assert entry.video is not None
        return convert_video(src, entry.video, plan, s, on_progress, cancel)
    if entry.kind == AUDIO:
        from .audio import convert_audio

        assert entry.audio is not None
        return convert_audio(src, entry.audio, plan, s, on_progress, cancel), ""
    if entry.kind == DOCUMENT:
        from .documents import optimize

        steps.report("Shrinking the pictures inside" if src.suffix.lower() != ".pdf" else "Optimizing the PDF")
        return optimize(src, reduce=s.documents == "reduce", fonts=s.document_fonts,
                        editing=s.document_drop_editing, crop=s.document_crop, pivots=s.document_pivots,
                        zopfli=s.document_zopfli, threads=s.threads_per_job()), ""
    if plan.route == "svg":
        steps.report("Removing editor data")
        return _clean_svg(src), ""
    return convert_image(src, entry.kind, entry.image, plan, s), ""


def _not_worth_keeping(entry: FileEntry, plan: Plan, s: Settings, old_size: int, new_size: int) -> str:
    """Why the result isn't kept (it's larger, or saves less than the settings ask), or "" to keep it."""
    saved = old_size - new_size
    saved_pct = 100.0 * saved / old_size if old_size else 0
    too_small = saved_pct < s.min_savings_pct or saved < s.min_savings_kb * 1024
    if s.fit_under_kb and old_size > s.fit_under_kb * 1024 >= new_size:
        too_small = False             # made to fit a size limit: that's the point, however small the saving
    # Video Save As also honors the savings rule; opting out permits an explicit larger export.
    if plan.dest is not None and not (entry.kind == VIDEO and s.require_savings):
        return ""
    if new_size >= old_size:
        return "Result would be larger; original kept"
    if s.require_savings and too_small:
        need = f"{s.min_savings_pct:g}%" + (f" and {human(s.min_savings_kb * 1024)}" if s.min_savings_kb else "")
        return f"Would only save {max(saved_pct, 0):.1f}% ({human(max(0, saved))}); needs {need}; original kept"
    return ""


def process_file(
    entry: FileEntry,
    plan: Plan,
    s: Settings,
    writer: journal.RunWriter | None,
    cancel: threading.Event | None = None,
    on_progress: Callable[[float], None] | None = None,
) -> FileResult:
    """Compress one file: made in a work folder beside it by encoders in a restricted worker (working_beside),
    checked, then put in place (place_output)."""
    with working_beside(entry.path):
        return _process_file(entry, plan, s, writer, cancel, on_progress)


def _process_file(entry: FileEntry, plan: Plan, s: Settings, writer: journal.RunWriter | None,
                  cancel: threading.Event | None, on_progress: Callable[[float], None] | None) -> FileResult:
    src = entry.path
    try:
        st = os.stat(src)
    except OSError:
        return FileResult(entry, SKIPPED, "File no longer exists")
    if st.st_size != entry.size:
        return FileResult(entry, SKIPPED, "File changed since the scan; scan again")

    tmp: Path | None = None
    try:
        tmp, encoder = _compress(entry, plan, s, on_progress, cancel)
        if cancel is not None and cancel.is_set():
            raise tools.Cancelled()

        new_size = tmp.stat().st_size
        from . import calibration

        calibration.record(entry, plan, new_size, plan.raw_est or plan.est_size)
        saved_pct = 100.0 * (st.st_size - new_size) / st.st_size if st.st_size else 0
        not_kept = _not_worth_keeping(entry, plan, s, st.st_size, new_size)
        if not_kept:
            remove_quietly(tmp)
            return FileResult(entry, SKIPPED, not_kept, not_smaller=True)

        sha = _sha256(src) if plan.reversible else ""
        dest = _place(entry, st, tmp, lambda: output_path(entry, plan, s), s, writer,
                      _method(entry, plan, encoder), plan.reversible, sha)
        tmp = None
        return FileResult(entry, DONE, f"Saved {saved_pct:.0f}%" + (f" · {plan.outcome}" if plan.outcome else ""),
                          dest, new_size)

    except tools.Cancelled:
        return FileResult(entry, CANCELLED, "Cancelled; original kept")
    except ChangedWhileWorking as e:
        return FileResult(entry, SKIPPED, str(e))
    except OriginalNotKept as e:
        log.error("%s: %s", entry.path, e)
        return FileResult(entry, FAILED, str(e))
    except NotWorthIt as e:
        return FileResult(entry, SKIPPED, str(e), not_smaller=True)
    except VerificationFailed as e:
        return FileResult(entry, FAILED, f"Verification failed ({e}); original kept")
    except tools.ToolMissing as e:
        return FileResult(entry, FAILED, str(e))
    except Exception as e:  # noqa: BLE001 - report anything, keep going
        log.exception("Failed: %s", entry.path)
        return FileResult(entry, FAILED, f"{_why(e, entry.path)}; original kept")
    finally:
        remove_quietly(tmp)


def _guarded(entry: FileEntry, fn) -> FileResult:
    """Shared error handling for the convert/metadata processors (each file's work in a work folder beside it, as
    process_file)."""
    try:
        with working_beside(entry.path):
            return cast("FileResult", fn())
    except tools.Cancelled:
        return FileResult(entry, CANCELLED, "Cancelled; original kept")
    except ChangedWhileWorking as e:
        return FileResult(entry, SKIPPED, str(e))
    except OriginalNotKept as e:
        log.error("%s: %s", entry.path, e)
        return FileResult(entry, FAILED, str(e))
    except NotWorthIt as e:
        return FileResult(entry, SKIPPED, str(e))
    except VerificationFailed as e:
        return FileResult(entry, FAILED, f"Verification failed ({e}); original kept")
    except tools.ToolMissing as e:
        return FileResult(entry, FAILED, str(e))
    except Exception as e:  # noqa: BLE001 - one file's unexpected error fails that file (logged), never the whole job
        log.exception("Failed: %s", entry.path)
        return FileResult(entry, FAILED, f"{_why(e, entry.path)}; original kept")


def _why(e: BaseException, path: Path) -> str:
    """An error as people should read it: Controlled folder access named, not "access denied"."""

    return f"{cfa.SHORT} (allow {APP_NAME} in Windows Security to change files here)" if cfa.blocked(e, path) \
        else str(e)


def process_convert(entry: FileEntry, plan: Plan, s: Settings, writer, cancel=None, on_progress=None, *,
                    opts) -> FileResult:
    """Convert one file to the format in ``plan.route`` (see convert.py)."""
    from . import convert

    def work() -> FileResult:
        st = os.stat(entry.path)
        tmp = None
        try:
            note = ""
            if entry.kind == VIDEO and plan.route in convert.SOUND_TARGETS:
                tmp, note = convert.extract_audio(entry.path, plan.route, opts, s, on_progress, cancel)
            elif entry.kind == VIDEO and plan.route in convert.ANIMATION_TARGETS:
                assert entry.video is not None
                tmp = convert.video_to_animation(entry.path, entry.video, plan.route, opts, s, on_progress, cancel)
            elif entry.kind == VIDEO and plan.route == "keep":
                tmp = convert.turn_video(entry.path, opts, cancel)
            elif entry.kind == VIDEO:
                assert entry.video is not None
                vs = dataclasses.replace(s, video_max_height=opts.video_height, video_max_fps=opts.video_fps,
                                         require_savings=opts.only_if_smaller)
                tmp = convert.convert_video(entry.path, entry.video, plan.route, vs, on_progress, cancel)
                if opts.turn or opts.flip:
                    encoded = tmp
                    try:
                        tmp = convert.turn_video(encoded, opts, cancel)
                    finally:
                        remove_quietly(encoded)
            elif entry.kind == ARCHIVE:
                tmp = convert.convert_archive(entry.path, plan.route, on_progress, cancel)
            elif entry.kind == COMIC:
                tmp = convert.convert_comic(entry.path, opts, on_progress, cancel)
            elif entry.kind == FONT:
                tmp = convert.convert_font(entry.path, plan.route, opts)
            elif entry.kind == PDF:
                tmp = convert.convert_pdf(entry.path, plan.route, opts, on_progress, cancel)
            elif entry.kind in (DOCUMENT, DOC):
                tmp = convert.convert_document(entry.path, plan.route, cancel)
            elif plan.route == "mp4":
                tmp = convert.animation_to_video(entry.path, opts, on_progress, cancel)
            elif entry.kind == AUDIO:
                tmp = convert.convert_audio(entry.path, entry.audio, plan.route, s, on_progress, cancel, opts)
            else:
                tmp = convert.convert_image(entry.path, entry.kind, entry.image, plan.route, opts, s)
            new_size = _size(tmp)
            if (opts.only_if_smaller or entry.kind == ARCHIVE) and new_size >= st.st_size and not tmp.is_dir():
                return FileResult(entry, SKIPPED, f"Result would be {human(new_size)} (not smaller); original kept")
            made = tmp
            dest = _place(entry, st, tmp, lambda: folder_output_path(entry, s) if made.is_dir() else
                          output_path(entry, plan, s), s, writer, f"{KIND_LABEL.get(entry.kind, entry.kind)} → {plan.reason}")
            tmp = None
            delta = new_size - st.st_size
            change = f"{'+' if delta > 0 else '−'}{human(abs(delta))}"
            if dest.is_dir():
                n = sum(1 for _ in dest.iterdir())
                return FileResult(entry, DONE, f"Converted: {plural(n, 'file')} in “{dest.name}”",
                                  dest, new_size)
            return FileResult(entry, DONE, f"Converted ({change}{'; ' + note if note else ''})", dest, new_size)
        finally:
            if tmp is not None and tmp.is_dir():
                shutil.rmtree(tmp, ignore_errors=True)
            else:
                remove_quietly(tmp)
    return _guarded(entry, work)


def _size(path: Path) -> int:
    """A file's size, or everything in a folder (a PDF's pages)."""
    if path.is_dir():
        return sum(p.stat().st_size for p in path.iterdir() if p.is_file())
    return path.stat().st_size


def folder_output_path(entry: FileEntry, s: Settings) -> Path:
    """Where a result that is several files goes: a new folder named after the original ("report pages"),
    next to it or in the chosen output folder."""
    src = entry.path
    base = Path(s.output_dir) if s.output_mode == "folder" and s.output_dir else src.parent
    return unique_path(base / f"{src.stem} pages")


def process_metadata(entry: FileEntry, plan: Plan, s: Settings, writer, _cancel=None, _on_progress=None,
                     *, policy: str) -> FileResult:
    from . import metaclean

    def work() -> FileResult:
        st = os.stat(entry.path)
        tmp = None
        try:
            tmp = metaclean.clean(entry.path, policy, entry.video)
            dest = _place(entry, st, tmp, lambda: output_path(entry, plan, s), s, writer,
                          f"Metadata removed: {metaclean.POLICY_LABELS.get(policy, policy).lower()}")
            tmp = None
            return FileResult(entry, DONE, "Metadata removed", dest, dest.stat().st_size)
        finally:
            remove_quietly(tmp)
    return _guarded(entry, work)


TRIED = "tried"
# Settings that don't change what a file compresses to: a change to these keeps what was learned.
_NOT_OUTPUT = {"workers", "encoder_threads", "video_jobs", "low_priority", "output_mode", "output_dir",
               "output_suffix", "keep_structure", "originals_to", "allow_permanent_delete", "min_image_kb",
               "min_video_mb", "min_audio_kb", "skip_program_folders", "include_hidden", "scan_jxl", "preserve_dates"}


def tried_key(s: Settings, plan: Plan) -> str:
    """Names the settings and conversion a file was tried with; any change to them means trying again."""

    d = {k: v for k, v in s.to_dict().items() if k not in _NOT_OUTPUT}
    if plan.route == "video" and measures_quality(s):
        d["video_scores"] = 2        # (1 compared frames with their neighbours: most were wrongly found not worth it)
    blob = json.dumps([d, plan.route, plan.target_ext, plan.resize], sort_keys=True, default=str)
    return hashlib.sha1(blob.encode(), usedforsecurity=False).hexdigest()[:16]


def already_tried(entry: FileEntry, plan: Plan, s: Settings) -> bool:
    """Tried before with the same settings and it wouldn't get smaller (the file is unchanged since)."""
    from . import index

    if entry.picked or not entry.mtime:          # (a file chosen by itself is always tried)
        return False
    return cast(bool, index.lookup_value(TRIED, entry.path, entry.size, entry.mtime) == tried_key(s, plan))


def remember_tried(results: list[FileResult], plans: dict[Path, Plan], s: Settings) -> None:
    from . import index

    index.store_values(TRIED, [(r.entry.path, r.entry.size, r.entry.mtime, tried_key(s, plans[r.entry.path]))
                               for r in results if r.not_smaller and r.entry.mtime and r.entry.path in plans])


def default_workers(s: Settings) -> int:
    return s.image_workers()


@dataclass
class Schedule:
    image_workers: int
    video_workers: int
    overlap: bool                  # videos encode on the graphics card while photos run
    notes: list[str] = field(default_factory=list)


def schedule(s: Settings, paths: list[Path], has_images: bool, has_videos: bool) -> Schedule:
    """How many files at once, and whether videos run alongside the photos.

    Fewer photo jobs at once on a hard drive or a network share (parallel reads there make the drive seek back
    and forth, or fill the network link, and every job waits). Videos overlap the photos only when a graphics card
    encodes them: a processor encoder already uses every core.
    """
    from . import drives
    from .video import codec_for, parallel_videos
    from .video_encoders import choose_encoder, is_gpu

    images = default_workers(s)
    notes = []
    if not s.workers and paths:
        kind = drives.slow(paths)
        if kind and images > drives.SLOW_PARALLEL:
            images = drives.SLOW_PARALLEL
            notes.append(f"Files are on a {'network share' if kind == 'network' else 'hard drive'}: "
                         f"{images} at a time")
    videos = parallel_videos(s) if has_videos else 1
    overlap = False
    if has_images and has_videos:
        try:
            overlap = is_gpu(choose_encoder(codec_for(None, s), s.video_encoder))
        except Exception:  # noqa: BLE001 - no encoder information: one after the other, as before
            from .log import ignored
            ignored("engine.schedule")
        if overlap and images > 1 and not s.workers:
            images -= 1                 # (the thread feeding the graphics card and decoding needs a core)
        if overlap:
            notes.append("Videos encode on the graphics card while photos are compressed")
    return Schedule(images, videos, overlap, notes)


class Gate:
    """Lets at most ``limit`` files run at once, fewer while something full-screen is in front (a game, a
    film, a presentation): half, so the computer stays responsive. Files already running carry on."""

    CHECK_EVERY = 5.0

    def __init__(self, limit: int, busy=None, files: int = 0):
        from . import power

        self.limit = max(1, limit)
        self.files = files                  # (still to finish, the running ones included)
        self.busy = busy or power.user_busy
        self.active = 0
        self.cond = threading.Condition()
        self._checked = 0.0
        self._busy = False

    def allowed(self) -> int:
        now = time.monotonic()
        if now - self._checked >= self.CHECK_EVERY:
            self._checked = now
            try:
                self._busy = bool(self.busy())
            except Exception:  # noqa: BLE001 - the busy check reads system state through several libraries; on failure: not busy
                ignored("engine: busy check")
                self._busy = False
        return max(1, self.limit // 2) if self._busy else self.limit

    def __enter__(self):
        with self.cond:
            while self.active >= self.allowed():
                self.cond.wait(self.CHECK_EVERY)
            self.active += 1
        return self

    def threads(self) -> int:
        """Processor threads for one file's encoder: its share when files run side by side, more when fewer are left
        than could run (a single photo gets them all; JPEG XL makes the same file with any number)."""
        with self.cond:
            allowed = self.allowed()
            cores = max(1, (os.cpu_count() or 2) * allowed // self.limit)
            return max(1, cores // max(1, min(self.files, allowed)))

    def __exit__(self, *exc):
        with self.cond:
            self.active -= 1
            self.files -= 1
            self.cond.notify_all()
        return False


@dataclass
class _Job:
    """What every file of one run shares: the settings, where results go, and the cancel and pause switches."""

    s: Settings
    events: JobEvents
    cancel: threading.Event
    pause: threading.Event | None
    processor: Callable[..., FileResult]
    writer: journal.RunWriter
    remember: bool                    # (only the Compress processor's "not smaller" is remembered)
    tool: str
    results: list[FileResult] = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def one(self, entry: FileEntry, plan: Plan, threads: int = 0) -> None:
        """One file, start to end: waits while paused, skips what was tried before, reports as it goes.
        ``threads``: for its encoder (0: as the settings say)."""
        s = replace(self.s, encoder_threads=threads) if threads else self.s
        if self.s.low_priority:
            tools.lower_thread_priority()
        while self.pause is not None and self.pause.is_set() and not self.cancel.is_set():
            time.sleep(0.25)
        if self.cancel.is_set():
            r = FileResult(entry, CANCELLED, "Cancelled")
        elif self.remember and already_tried(entry, plan, self.s):
            r = FileResult(entry, SKIPPED, "Tried before with these settings: it wouldn't get smaller")
        else:
            log.info("Starting %s: %s", self.tool or "compression", entry.path)
            self.events.file_started(entry)
            with steps.reporting(functools.partial(self.events.file_step, entry)), tools.pausing(self.pause):
                try:
                    r = self.processor(entry, plan, s, self.writer, self.cancel,
                                       functools.partial(self.events.file_progress, entry))
                except BaseException:
                    self.cancel.set()      # (here, not only in run_all: this thread is free for the next file now)
                    raise
                if r.status == FAILED and not r.step:
                    r.step = steps.last()
        with self.lock:
            self.results.append(r)
        if r.status == FAILED:
            log.warning("%s: %s", entry.path, r.message)
        else:
            log.info("%s: %s (%s)", entry.path, r.status, r.message)
        self.events.file_finished(r)

    def run_all(self, pool: ThreadPoolExecutor, jobs: list[tuple[FileEntry, Plan]], fn) -> None:
        def stop_after_error(fut) -> None:
            # (on the thread that ran it, before it takes the next file: this one may only get to look later)
            if not fut.cancelled() and fut.exception() is not None:
                self.cancel.set()

        futures = []
        for e, p in jobs:
            futures.append(pool.submit(fn, e, p))
            futures[-1].add_done_callback(stop_after_error)
        try:
            for fut in futures:
                fut.result()
        except BaseException:
            # Ctrl+C (or an event handler failing): stop starting new files before the pool's exit waits for
            # the queued ones, which would otherwise all run to the end first.
            self.cancel.set()
            raise


def _run_files(job: _Job, images: list[tuple[FileEntry, Plan]], videos: list[tuple[FileEntry, Plan]],
               plan: Schedule) -> None:
    """Photos (and other files) on ``plan.image_workers`` threads; videos on their own threads, alongside the
    photos when a graphics card encodes them (``plan.overlap``), else after them."""
    image_gate = Gate(plan.image_workers, files=len(images))
    shared = not (job.s.encoder_threads or job.s.workers)     # (the speed test sets its own)

    def image_one(entry: FileEntry, p: Plan) -> None:
        with image_gate:
            job.one(entry, p, image_gate.threads() if shared else 0)

    def run_videos() -> None:
        # Own threads so priority can be lowered; two at once on NVIDIA GPUs (two hardware encoders).
        with ThreadPoolExecutor(max_workers=plan.video_workers) as pool:
            job.run_all(pool, videos, job.one)

    side = None
    if videos and plan.overlap:
        # A graphics card encodes the videos while the processor does the photos (one photo job fewer).
        side = ThreadPoolExecutor(max_workers=1)
        side_done = side.submit(run_videos)
    try:
        if images:
            with ThreadPoolExecutor(max_workers=plan.image_workers) as pool:
                job.run_all(pool, images, image_one)
    finally:
        if side is not None:
            try:
                side_done.result()
            finally:
                side.shutdown()
    if videos and not plan.overlap:
        run_videos()


def run_job(
    items: list[tuple[FileEntry, Plan]],
    s: Settings,
    root: Path,
    events: JobEvents | None = None,
    cancel: threading.Event | None = None,
    processor=None,
    tool: str = "",
    pause: threading.Event | None = None,
) -> tuple[list[FileResult], str | None]:
    """Process files (biggest first; photos in parallel, videos alongside them when a graphics card encodes).
    While ``pause`` is set, no new file starts (the ones running finish); the computer is kept awake meanwhile (see power.py).

    Returns (results, run_id or None if nothing was converted).
    """
    from . import calibration, power

    tools.LOW_PRIORITY = s.low_priority
    preload_codecs(heif=any(e.kind == "heic" or p.route == "heic" or p.target_ext == ".heic" for e, p in items))
    writer = journal.RunWriter(root, {**s.to_dict(), "tool": tool} if tool else s.to_dict())
    job = _Job(s, events or JobEvents(), cancel or threading.Event(), pause, processor or process_file, writer,
               remember=processor is None, tool=tool)

    # Biggest first: a large file started last would keep one core busy while the others sit idle.
    images = sorted(((e, p) for e, p in items if e.kind != VIDEO and p.convert), key=lambda ep: -ep[0].size)
    videos = sorted(((e, p) for e, p in items if e.kind == VIDEO and p.convert), key=lambda ep: -ep[0].size)
    plan = schedule(s, [e.path for e, _ in images + videos], bool(images), bool(videos))
    for line in plan.notes:
        log.info(line)
    with power.awake():
        _run_files(job, images, videos, plan)

    writer.close()          # every journal record on disk
    calibration.save()
    results = job.results
    if job.remember:
        remember_tried(results, {e.path: p for e, p in items}, s)
    counts = {k: sum(r.status == k for r in results) for k in (DONE, SKIPPED, FAILED, CANCELLED)}
    log.info("Job %s%s finished: %s", writer.run.run_id, f" ({tool})" if tool else "",
             ", ".join(f"{v} {k}" for k, v in counts.items() if v) or "nothing to do")
    if not writer.run.files:
        remove_quietly(writer.path)
        return results, None
    return results, writer.run.run_id


def preview_file(entry: FileEntry, plan: Plan, s: Settings) -> Path:
    """Convert one image into a temp file (original untouched). Caller deletes it (or, in a job, it goes with the
    job's work folder)."""
    if entry.kind == VIDEO:
        raise ValueError("Preview is for images")
    return convert_image(entry.path, entry.kind, entry.image, plan, s)


# ------------------------------------------------------------------ undo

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
        if rec.original_sha256 and _sha256(tmp) != rec.original_sha256:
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


__all__ = ["run_job", "process_file", "undo_run", "undo_record", "preview_file", "output_path",
           "FileResult", "JobEvents", "DONE", "SKIPPED", "FAILED", "CANCELLED", "JPEG"]

