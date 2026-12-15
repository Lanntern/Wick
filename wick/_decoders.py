"""The decoder worker: opens files Wick didn't make (thumbnails, previews, Broken Files, Similar Photos, metadata,
and the programs that read them: ffprobe, comparison frames, quality measures) in a separate process that gives
up rights before it reads any of them (see sandbox.py, which starts it).

What it gives up, on Windows:

- **Integrity level: low.** It can still read your files, but it can't change them, your settings or most of
  the registry, and can't send messages to other programs' windows. Windows applies this to every program it
  starts too (ffmpeg, ffprobe, djxl).
- **A job object** that it can't leave: no clipboard, no changes to system settings, no other desktops or
  logging off; at most a few programs at once (no runaway process trees); a memory limit; and everything in it
  ends when the worker does.

Elsewhere: no new privileges (Linux), a memory limit and no core dumps.

Replies are JSON plus raw pixels, never pickled objects: a worker that a crafted file took over can only send
back data, which sandbox.py checks before using.
"""

from __future__ import annotations

import dataclasses
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import tools, winapi
from .cleanup.similar import fingerprint, inspect
from .formats import AUDIO, HEIC, VIDEO, register_heif
from .icons import looks_same

LOW_INTEGRITY_RID = 0x1000        # SECURITY_MANDATORY_LOW_RID


# ------------------------------------------------------------------------------------------ giving up rights


def enter_sandbox(tmp_dir: str, memory_limit: int) -> dict[str, Any]:
    """Restrict this process (before any untrusted file is read). Returns what took effect, for the log."""
    applied: dict[str, Any] = {}
    if tmp_dir:
        os.makedirs(tmp_dir, exist_ok=True)
        for var in ("TEMP", "TMP", "TMPDIR"):
            os.environ[var] = tmp_dir
    
        tempfile.tempdir = tmp_dir
    try:
        if sys.platform == "win32":
            applied["job"] = _windows_job(memory_limit)
            applied["integrity"] = _windows_low_integrity()
        else:
            applied.update(_posix_limits(memory_limit))
    except Exception as e:  # noqa: BLE001 - reported to the app, which decides whether to use this worker
        applied["error"] = f"{type(e).__name__}: {e}"
    return applied


def _windows_job(memory_limit: int) -> bool:
    if sys.platform != "win32":
        return False
    import ctypes
    from ctypes import wintypes


    k32 = winapi.job_kernel32()
    # Its own process and the decoders it runs, never a process tree; ended with the app, and on a crash (no
    # breakaway: its programs stay in it).
    job = winapi.job_object(winapi.KILL_ON_JOB_CLOSE | winapi.DIE_ON_UNHANDLED_EXCEPTION, memory_limit,
                            active_processes=8)
    # Basic UI restrictions, all of them: desktop, display settings, log off, global atoms, other processes'
    # windows (handles), clipboard (read and write), system parameters.
    ui = wintypes.DWORD(0xFF)
    if not k32.SetInformationJobObject(wintypes.HANDLE(job), 4, ctypes.byref(ui), ctypes.sizeof(ui)):
        raise OSError(ctypes.get_last_error(), "SetInformationJobObject (UI) failed")
    if not k32.AssignProcessToJobObject(wintypes.HANDLE(job), k32.GetCurrentProcess()):
        raise OSError(ctypes.get_last_error(), "AssignProcessToJobObject failed")
    _windows_job.handle = job  # type: ignore[attr-defined, unused-ignore]   # (kept open: closing it ends the worker)
    return True


def _windows_low_integrity() -> str:
    """Lower this process's own integrity level to low (allowed: a process may lower, never raise, its own)."""
    if sys.platform != "win32":
        return ""
    import ctypes
    from ctypes import wintypes

    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.GetCurrentProcess.restype = wintypes.HANDLE
    k32.GetCurrentProcess.argtypes = []
    adv.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    adv.OpenProcessToken.restype = wintypes.BOOL
    adv.ConvertStringSidToSidW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p)]
    adv.ConvertStringSidToSidW.restype = wintypes.BOOL
    adv.GetLengthSid.argtypes = [ctypes.c_void_p]
    adv.GetLengthSid.restype = wintypes.DWORD
    adv.SetTokenInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    adv.SetTokenInformation.restype = wintypes.BOOL
    adv.GetTokenInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
                                        ctypes.POINTER(wintypes.DWORD)]
    adv.GetTokenInformation.restype = wintypes.BOOL
    adv.GetSidSubAuthority.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    adv.GetSidSubAuthority.restype = ctypes.POINTER(wintypes.DWORD)
    adv.GetSidSubAuthorityCount.argtypes = [ctypes.c_void_p]
    adv.GetSidSubAuthorityCount.restype = ctypes.POINTER(ctypes.c_ubyte)

    class SidAndAttributes(ctypes.Structure):
        _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", wintypes.DWORD)]

    token = wintypes.HANDLE()
    if not adv.OpenProcessToken(k32.GetCurrentProcess(), 0x80 | 0x8, ctypes.byref(token)):  # ADJUST_DEFAULT|QUERY
        raise OSError(ctypes.get_last_error(), "OpenProcessToken failed")
    sid = ctypes.c_void_p()
    if not adv.ConvertStringSidToSidW("S-1-16-4096", ctypes.byref(sid)):        # Mandatory Label\Low
        raise OSError(ctypes.get_last_error(), "ConvertStringSidToSid failed")
    label = SidAndAttributes(sid, 0x20)                                          # SE_GROUP_INTEGRITY
    size = ctypes.sizeof(label) + adv.GetLengthSid(sid)
    if not adv.SetTokenInformation(token, 25, ctypes.byref(label), size):       # TokenIntegrityLevel
        raise OSError(ctypes.get_last_error(), "SetTokenInformation failed")
    # Read it back: only a level Windows reports counts.
    needed = wintypes.DWORD()
    adv.GetTokenInformation(token, 25, None, 0, ctypes.byref(needed))
    buf = ctypes.create_string_buffer(needed.value)
    if not adv.GetTokenInformation(token, 25, buf, needed, ctypes.byref(needed)):
        raise OSError(ctypes.get_last_error(), "GetTokenInformation failed")
    got = ctypes.cast(buf, ctypes.POINTER(SidAndAttributes)).contents.Sid
    rid = adv.GetSidSubAuthority(got, adv.GetSidSubAuthorityCount(got).contents.value - 1).contents.value
    if rid > LOW_INTEGRITY_RID:
        raise OSError(f"integrity level is still {rid:#x}")
    return "low"


def _posix_limits(memory_limit: int) -> dict[str, Any]:
    if sys.platform == "win32":
        return {}
    import resource

    applied: dict[str, int] = {}
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    if memory_limit and sys.platform != "darwin":
        # (macOS doesn't enforce an address-space limit, and its system libraries reserve far more address space
        # than they use, so a limit there only breaks decoding.)
        resource.setrlimit(resource.RLIMIT_AS, (memory_limit, memory_limit))
        applied["memory"] = memory_limit
    if sys.platform.startswith("linux"):
        import ctypes

        libc = ctypes.CDLL(None, use_errno=True)
        if libc.prctl(38, 1, 0, 0, 0) == 0:                  # PR_SET_NO_NEW_PRIVS
            applied["no_new_privs"] = True
    return applied


# ------------------------------------------------------------------------------------------ the work


def _rgba(img, max_pixels: int):
    """(header, raw RGBA bytes) of a Pillow image, shrunk to at most max_pixels."""
    from PIL import Image

    img = img.convert("RGBA")
    if img.width * img.height > max_pixels:
        scale = (max_pixels / (img.width * img.height)) ** 0.5
        img = img.resize((max(1, int(img.width * scale)), max(1, int(img.height * scale))), Image.Resampling.LANCZOS)
    return {"w": img.width, "h": img.height}, img.tobytes()


def broken_check(path: str, size: int, thorough: bool):

    from .cleanup.broken import check_file

    found = check_file(Path(path), int(size), bool(thorough))
    return {"result": list(found) if found else None}, None


def similar_fingerprint(path: str):


    found = fingerprint(Path(path))
    return {"result": list(found) if found else None}, None


def similar_inspect(path: str, px: int):


    sharp, gray = inspect(Path(path), int(px))
    if gray is None:
        return {"sharpness": float(sharp), "w": 0, "h": 0}, None
    return {"sharpness": float(sharp), "w": gray.width, "h": gray.height}, gray.convert("L").tobytes()


def thumbnail(path: str, kind: str, max_px: int):
    """A picture's or video's preview, at most max_px on its longer side (album art for music)."""

    from PIL import Image, ImageOps


    p, max_px = Path(path), int(max_px)
    scale = f"scale={max_px}:{max_px}:force_original_aspect_ratio=decrease"
    if kind in (AUDIO, VIDEO) or p.suffix.lower() in (".mp4", ".mkv", ".webm"):
        ffmpeg = tools.find_tool("ffmpeg")
        if not ffmpeg:
            return {"w": 0, "h": 0}, None
        tries = ([["-i", path, "-an"]] if kind == AUDIO else
                 [["-ss", "1", "-i", path], ["-i", path]])        # (a very short clip: its first frame)
        data = b""
        for inp in tries:
            proc = tools.run([ffmpeg, *tools.FFMPEG_QUIET, *inp, "-frames:v", "1", "-vf", scale,
                              "-f", "image2pipe", "-c:v", "png", "-"], timeout=20, check=False, text=False)
            data = proc.stdout or b""
            if proc.returncode == 0 and data:
                break
        if not data:
            return {"w": 0, "h": 0}, None
        with Image.open(io.BytesIO(data)) as im:
            return _rgba(im, max_px * max_px)
    if p.suffix.lower() == ".jxl":
        from .images import open_for_display

        pic = open_for_display(p)
        pic.thumbnail((max_px, max_px), Image.Resampling.LANCZOS)
        return _rgba(pic, max_px * max_px)
    if kind == HEIC:
        register_heif()
    with Image.open(p) as im:
        if im.format == "JPEG":
            im.draft("RGB", (max_px * 2, max_px * 2))          # fast DCT-domain downscale
        im.seek(0)
        pic = (ImageOps.exif_transpose(im) or im).convert("RGBA")
        pic.thumbnail((max_px, max_px), Image.Resampling.LANCZOS)
        return _rgba(pic, max_px * max_px)


def display_image(path: str, max_pixels: int):
    """The first frame of a picture as it's shown (orientation applied), for the preview window."""

    from .images import open_for_display

    return _rgba(open_for_display(Path(path)), int(max_pixels))


_GUI: list[Any] = []


def svg_same(a: str, b: str):
    """Do two SVG drawings look the same (drawn at 256 and 1024 pixels)? Qt draws them here, in an off-screen
    application of the worker's own, so a hostile drawing can't harm the app (and no window is needed)."""

    if not _GUI:
        from PySide6.QtGui import QGuiApplication

        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        _GUI.append(QGuiApplication.instance() or QGuiApplication(["wick-decoder"]))

    x, y = Path(a).read_bytes(), Path(b).read_bytes()
    return {"result": bool(looks_same(x, y, 256) and looks_same(x, y, 1024))}, None


def meta_summary(path: str):
    """metaclean.summarize: the metadata a file carries (read by Pillow or ffprobe here, not in Wick)."""
    from .metaclean import summarize

    return {"result": dataclasses.asdict(summarize(Path(path)))}, None


def image_info(path: str, kind: str):
    """formats.read_image_info: a picture's size, frames and depth, for the scan."""
    from .formats import read_image_info

    if not _GUI and kind == "svg":         # (an SVG's size comes from Qt's SVG renderer)
        from PySide6.QtGui import QGuiApplication

        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        _GUI.append(QGuiApplication.instance() or QGuiApplication(["wick-decoder"]))
    info = read_image_info(Path(path), str(kind))
    return {"result": dataclasses.asdict(info) if info is not None else None}, None


FUNCTIONS: dict[str, Callable[..., Any]] = {f.__name__: f for f in (broken_check, similar_fingerprint, similar_inspect, thumbnail,
                                                          display_image, svg_same, meta_summary, image_info)}


# ------------------------------------------------------------------------------------------ running a tool

TOOL_POLL = 0.05          # seconds between checks on a tool run (finished? cancelled? the app gone?)


def _linux_end_with_worker() -> None:  # pragma: no cover - runs in the child
    """Linux: the tool ends when its worker does (an app that ends the worker mid-run ends the tool too)."""
    import ctypes

    ctypes.CDLL(None).prctl(1, 9)                       # PR_SET_PDEATHSIG, SIGKILL


def run_tool(conn, cmd: list[str], cwd: str | None, timeout: float, stream: bool = False) -> None:
    """Run a program (ffprobe, ffmpeg, cjxl...) on files Wick didn't make. It runs as the worker's child, so with
    the worker's restrictions (on Windows: low integrity, in its job object: it can only write to its work folder).
    While it runs the app may send {"cancel": true}; the reply is the exit code, then what it printed (stdout,
    then stderr). ``stream``: an encode whose progress (ffmpeg's ``-progress pipe:1``) is sent as it comes, as
    {"out": [lines]}, and which is ended if it stops making progress (as tools.run_ffmpeg_progress does)."""

    kw = tools._popen_kwargs()
    if sys.platform.startswith("linux"):
        before = kw.pop("preexec_fn", None)
        kw["preexec_fn"] = (lambda: (before(), _linux_end_with_worker())) if before else _linux_end_with_worker
    started = time.monotonic()
    outcome = "done"
    lines: list[str] = []
    last_output = [started]
    lock = threading.Lock()
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        try:
            proc = subprocess.Popen([str(a) for a in cmd], cwd=cwd or None, stdout=subprocess.PIPE if stream else out,
                                    stderr=err, stdin=subprocess.DEVNULL, **kw)
        except OSError as e:                  # (not there, or not allowed: the app runs it itself and says why)
            conn.send_bytes(json.dumps({"ok": False, "error": f"{type(e).__name__}: {e}"[:300]}).encode())
            return
        if stream:
            def read() -> None:
                assert proc.stdout is not None
                for raw in proc.stdout:
                    with lock:
                        lines.append(raw.decode("ascii", "replace").strip())
                        last_output[0] = time.monotonic()

            reader = threading.Thread(target=read, daemon=True, name="tool-output")
            reader.start()
        try:
            while proc.poll() is None:
                if conn.poll(TOOL_POLL):
                    conn.recv_bytes()             # (a cancel: the only message the app sends during a run)
                    outcome = "cancelled"
                    break
                if timeout and time.monotonic() - started > timeout:
                    outcome = "timeout"
                    break
                if stream:
                    with lock:
                        batch, lines[:] = lines[:], []
                        quiet = time.monotonic() - last_output[0]
                    if batch:
                        conn.send_bytes(json.dumps({"out": batch}).encode())
                    if quiet > tools.STALL_AFTER_ERROR and tools._has_output(err) or quiet > tools.STALL_SILENT:
                        outcome = "stalled"
                        break
        except (EOFError, OSError):               # (the app hung up: nobody wants the result)
            proc.kill()
            proc.wait()
            raise
        if proc.poll() is None:
            proc.kill()
        proc.wait()
        if stream:
            reader.join(5)
            if lines:
                conn.send_bytes(json.dumps({"out": lines}).encode())
        out.seek(0)
        err.seek(0)
        said, errors = out.read(), err.read()
    if outcome == "stalled":
        errors += (b"\n(FFmpeg stopped responding" + (b" after this error)" if errors.strip() else b")"))
        outcome = "done"
    conn.send_bytes(json.dumps({"ok": True, "outcome": outcome, "code": proc.returncode, "out": len(said),
                                "bytes": len(said) + len(errors)}).encode())
    if said or errors:
        conn.send_bytes(said + errors)


def _test_sleep(seconds: float):

    time.sleep(float(seconds))
    return {}, None


def _test_write(path: str):
    """Can this worker create a file there? (The tests check a low-integrity worker can't write to your folders.)"""
    try:
        with open(path, "wb") as f:
            f.write(b"x")
        return {"wrote": True}, None
    except OSError:
        return {"wrote": False}, None


if os.environ.get("WICK_DECODER_TESTS") == "1":      # (only the test suite turns these on)
    FUNCTIONS.update(_test_sleep=_test_sleep, _test_write=_test_write)


# ------------------------------------------------------------------------------------------ serving


def serve(conn, tmp_dir: str, memory_limit: int, low_priority: bool) -> None:
    """The worker's main loop: restrict, say what took effect, then answer requests until the app hangs up."""
    from ._workers import set_low_priority

    set_low_priority(low_priority)
    applied = enter_sandbox(tmp_dir, memory_limit)
    os.environ["WICK_IN_SANDBOX"] = "1"
    conn.send_bytes(json.dumps({"ready": True, "applied": applied}).encode())
    while True:
        try:
            request = json.loads(conn.recv_bytes())
        except (EOFError, OSError):
            return
        if not isinstance(request, dict) or "fn" not in request:
            continue              # (a cancel that came just after its tool finished: nothing to answer)
        if request.get("fn") == "run_tool":
            try:
                run_tool(conn, *request["args"])
            except (EOFError, OSError):
                return
            except Exception as e:  # noqa: BLE001 - (couldn't start it: reported to the app)
                conn.send_bytes(json.dumps({"ok": False, "error": f"{type(e).__name__}: {e}"[:300]}).encode())
            continue
        try:
            header, payload = FUNCTIONS[request["fn"]](*request["args"])
            conn.send_bytes(json.dumps({"ok": True, **header, "bytes": len(payload or b"")}).encode())
            if payload:
                conn.send_bytes(payload)
        except Exception as e:  # noqa: BLE001 - reported to the app; the worker carries on
            conn.send_bytes(json.dumps({"ok": False, "error": f"{type(e).__name__}: {e}"[:300]}).encode())
