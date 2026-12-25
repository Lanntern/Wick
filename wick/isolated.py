"""Whole steps of Wick's own work done in a restricted worker (sandbox.py): opening a picture, PDF, Office file,
font or archive with Pillow, pikepdf, fontTools... and writing the result.

``@isolated`` on a function makes a call to it run in a worker while a file is being worked on
(fileops.working_beside): the worker writes only to the job's work folder, and Wick gets back where the result is.
``@isolated(reads_only=True)`` is for one that only reads a file and answers something about it: that runs in a
worker at any time. Inside a worker, and where workers can't be used, the function simply runs where it's called.

What crosses is plain data (JSON), never pickled objects. The worker's answer is checked before it's used, since a
crafted file may have taken the worker over: it must have the type the function says it returns, and every path in it
must be a real file or folder inside the work folder (never a link). While it works, the worker passes on what the
file is going through (steps.report), progress and log lines, and Wick can cancel it; a worker that doesn't stop when
asked is ended.
"""

from __future__ import annotations

import base64
import dataclasses
import functools
import importlib
import json
import logging
import os
import sys
import threading
import time
import traceback
import types
import typing
from collections.abc import Callable
from pathlib import Path
from typing import Any, ParamSpec, TypeVar

from . import fileops, sandbox, steps, tools, walk
from .log import log

P = ParamSpec("P")
R = TypeVar("R")

STOP_GRACE = 3.0                  # seconds a cancelled step has to stop by itself (its program is ended at once)
READ_TIMEOUT = 600.0              # a step that only reads must answer within this
MESSAGE_MAX = 64 * 1024 * 1024
TEXT_MAX = 4000                   # of an error or log line a worker sends


class Stopped(RuntimeError):
    """The worker crashed or answered with something it shouldn't while working on the file."""

    def __init__(self, why: str) -> None:
        super().__init__(f"Opening it made the decoder stop (damaged data, or made to exploit decoders): {why}")


class _NoWorker(Exception):
    """No worker can be started here: the step runs in Wick."""


# ------------------------------------------------------------------------------------------ the decorator

@typing.overload
def isolated(fn: Callable[P, R], /) -> Callable[P, R]: ...
@typing.overload
def isolated(*, reads_only: bool = False,
             raises: tuple[type[Exception], ...] = ()) -> Callable[[Callable[P, R]], Callable[P, R]]: ...
def isolated(fn: Callable[..., Any] | None = None, /, *, reads_only: bool = False,
             raises: tuple[type[Exception], ...] = ()) -> Any:
    """Run the function in a restricted worker (see the top of this file). ``raises``: its own exceptions that
    callers tell apart; others arrive as the nearest type in _errors, with the same message."""
    def wrap(f: Callable[P, R]) -> Callable[P, R]:
        @functools.wraps(f)
        def call(*args: P.args, **kwargs: P.kwargs) -> R:
            if os.environ.get("WICK_IN_SANDBOX") or not (reads_only or fileops.in_job()) or not sandbox.available():
                return f(*args, **kwargs)
            try:
                return typing.cast(R, _in_worker(call, args, kwargs, reads_only, raises))
            except _NoWorker:
                return f(*args, **kwargs)
        call.isolated_raises = raises  # type: ignore[attr-defined]
        return call
    return wrap if fn is None else wrap(fn)


# ------------------------------------------------------------------------------------------ plain data

def _classes() -> dict[str, type]:
    """The records that may cross, by name."""
    from .convert import ConvertOptions
    from .formats import ImageInfo
    from .plan import Plan
    from .probe import AudioInfo, StreamInfo, VideoInfo
    from .quality import Score
    from .settings import Settings
    from .subfonts import FontPlan

    return {c.__name__: c for c in (ConvertOptions, ImageInfo, Plan, AudioInfo, StreamInfo, VideoInfo, Score, Settings,
                                    FontPlan)}


def encode(value: Any) -> Any:
    """``value`` as JSON can hold it: what JSON has no form for goes in a one-key object naming its kind."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Path):
        return {"path": str(value)}
    if isinstance(value, bytes):
        return {"bytes": base64.b64encode(value).decode("ascii")}
    if isinstance(value, list):
        return [encode(v) for v in value]
    if isinstance(value, tuple):
        return {"tuple": [encode(v) for v in value]}
    if isinstance(value, (set, frozenset)):
        return {"set": [encode(v) for v in value]}
    if isinstance(value, dict):
        return {"dict": [[encode(k), encode(v)] for k, v in value.items()]}
    if isinstance(value, threading.Event):
        return {"cancel": True}
    if dataclasses.is_dataclass(value) and type(value).__name__ in _classes():
        return {"record": [type(value).__name__, {f.name: encode(getattr(value, f.name))
                                                  for f in dataclasses.fields(value) if f.init}]}
    if type(value).__module__.startswith("PIL."):
        return {"picture": [*value.size, base64.b64encode(value.convert("RGBA").tobytes()).decode("ascii")]}
    if callable(value):
        return {"progress": True}
    raise TypeError(f"{type(value).__name__} can't be sent to a worker")


def decode(data: Any, path: Callable[[str], Path] = Path, cancel: threading.Event | None = None,
           progress: Callable[..., None] | None = None) -> Any:
    """What ``encode`` made, back again. ``path`` turns a path's text into a Path (and may refuse it)."""
    if isinstance(data, list):
        return [decode(v, path, cancel, progress) for v in data]
    if not isinstance(data, dict):
        return data
    (kind, body), = data.items()
    if kind == "path":
        return path(body)
    if kind == "bytes":
        return base64.b64decode(body)
    if kind == "cancel":
        return cancel
    if kind == "progress":
        return progress
    if kind == "picture":
        from PIL import Image

        w, h, pixels = body
        return Image.frombytes("RGBA", (w, h), base64.b64decode(pixels))
    if kind == "record":
        name, fields = body
        return _classes()[name](**{k: decode(v, path, cancel, progress) for k, v in fields.items()})
    items = [decode(v, path, cancel, progress) for v in body]
    if kind == "dict":
        return dict(items)
    return {"tuple": tuple, "set": set}[kind](items)


def fits(value: Any, hint: Any) -> bool:
    """Is ``value`` what the type hint says, all the way down?"""
    if hint is Any:
        return True
    origin, args = typing.get_origin(hint), typing.get_args(hint)
    if origin in (typing.Union, types.UnionType):
        return any(fits(value, a) for a in args)
    if hint is None or hint is type(None):
        return value is None
    if origin is tuple:
        if not isinstance(value, tuple):
            return False
        if len(args) == 2 and args[1] is Ellipsis:
            return all(fits(v, args[0]) for v in value)
        return len(value) == len(args) and all(fits(v, a) for v, a in zip(value, args, strict=True))
    if origin in (list, set):
        return isinstance(value, origin) and all(fits(v, args[0]) for v in value)
    if origin is dict:
        return isinstance(value, dict) and all(fits(k, args[0]) and fits(v, args[1]) for k, v in value.items())
    if hint is float:
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if hint is int:
        return isinstance(value, int) and not isinstance(value, bool)
    if dataclasses.is_dataclass(hint):
        hints = typing.get_type_hints(hint)
        return isinstance(value, typing.cast(type, hint)) and all(
            fits(getattr(value, f.name), hints[f.name]) for f in dataclasses.fields(hint))
    return isinstance(value, hint)


def returns(fn: Callable[..., Any]) -> Any:
    """The type ``fn`` says it returns."""
    return typing.get_type_hints(fn, localns=_classes())["return"]


def _made_in(folder: Path | None) -> Callable[[str], Path]:
    """A path a worker sent, once it's sure to be something real inside the work folder: never a link (or a folder
    with one in it), which could make Wick move or relabel a file of yours."""
    def check(text: str) -> Path:
        p = Path(text)
        if folder is None or ".." in p.parts or folder not in p.parents:
            raise ValueError("a path outside the work folder")
        for part in (p, *p.parents):
            if part == folder:
                break
            if part.is_symlink() or getattr(os.path, "isjunction", lambda _p: False)(part):    # (3.12 on)
                raise ValueError("a link instead of a file")
        if p.is_dir() and any(walk.is_link(e) for f in walk.folders([p]) for e in f.entries):
            raise ValueError("a link in the folder")
        return p
    return check


# ------------------------------------------------------------------------------------------ errors

def _errors(raises: tuple[type[Exception], ...]) -> dict[str, type[Exception]]:
    from .images import NotWorthIt, VerificationFailed

    return {c.__name__: c for c in (*raises, VerificationFailed, NotWorthIt, tools.Cancelled, tools.ToolError,
                                    tools.ToolMissing, MemoryError, InterruptedError, OSError, ValueError, RuntimeError)}


def _error_out(e: Exception, raises: tuple[type[Exception], ...]) -> dict[str, Any]:
    known = _errors(raises)
    name = next((c.__name__ for c in type(e).__mro__ if known.get(c.__name__) is c), "RuntimeError")
    out: dict[str, Any] = {"raised": name, "message": (str(e) or type(e).__name__)[:TEXT_MAX]}
    if isinstance(e, tools.ToolMissing):
        out["tool"] = e.name
    elif isinstance(e, tools.ToolError):
        out["code"] = e.returncode
    elif isinstance(e, OSError) and e.errno is not None:
        out["os"] = [e.errno, e.strerror, None if e.filename is None else str(e.filename), getattr(e, "winerror", None)]
    if not isinstance(e, tuple(c for c in known.values() if c not in (OSError, ValueError, RuntimeError))):
        out["trace"] = traceback.format_exc()[-TEXT_MAX:]
    return out


def _error_in(reply: dict[str, Any], raises: tuple[type[Exception], ...]) -> Exception:
    cls = _errors(raises).get(str(reply["raised"]), RuntimeError)
    message = str(reply.get("message", ""))[:TEXT_MAX]
    if reply.get("trace"):
        log.info("In the worker:\n%s", str(reply["trace"])[:TEXT_MAX])
    if cls is tools.ToolMissing:
        return tools.ToolMissing(str(reply.get("tool", ""))[:60])
    if cls is tools.ToolError:
        failed = RuntimeError.__new__(tools.ToolError, message)      # (its message is made already)
        failed.returncode, failed.stderr = int(reply.get("code", 1)), message
        return failed
    if issubclass(cls, OSError) and isinstance(reply.get("os"), list) and len(reply["os"]) == 4:
        number, said, name, winerror = reply["os"]
        return OSError(number, said, name, winerror) if sys.platform == "win32" and winerror else \
            OSError(number, said, name)
    return cls(message)


# ------------------------------------------------------------------------------------------ Wick's side

def _in_worker(fn: Callable[..., Any], args: tuple[Any, ...], kwargs: dict[str, Any], reads_only: bool,
               raises: tuple[type[Exception], ...]) -> Any:
    """The call done in a worker: its result (checked), or the exception it raised there."""
    given = [*args, *kwargs.values()]
    stops = [e for e in (tools.cancel_switch(), *given) if isinstance(e, threading.Event)]
    on_progress = next((a for a in given if callable(a) and not isinstance(a, type)), None)
    if any(e.is_set() for e in stops):
        raise tools.Cancelled()
    job = fileops.job_folders()
    links = _linked(given, job)
    request = json.dumps({"fn": "isolated", "step": f"{fn.__module__}:{fn.__qualname__}", "args": encode(list(args)),
                          "kwargs": encode(kwargs), "job": [str(p) for p in job] if job else None,
                          "links": [[str(a), str(b)] for a, b in links]}).encode()
    try:
        return _ask(fn, given, request, stops, on_progress, reads_only, raises, job[1] if job else None)
    finally:
        fileops.remove_quietly(*(link for _original, link in links))


def _linked(given: list[Any], job: tuple[Path, Path] | None) -> list[tuple[Path, Path]]:
    """The files being worked on, linked into the work folder for the step (fileops.staged). None where links can't
    be made (exFAT, some network drives): the worker copies them."""
    links = []
    for original in (a for a in given if job is not None and isinstance(a, Path) and a.parent == job[0]):
        link = fileops.work_name(original.parent, original.suffix.lower(), "-in")
        try:
            os.link(original, link)
        except OSError:
            continue
        links.append((original, link))
    return links


def _ask(fn: Callable[..., Any], given: list[Any], request: bytes, stops: list[threading.Event],
         on_progress: Callable[..., None] | None, reads_only: bool, raises: tuple[type[Exception], ...],
         folder: Path | None) -> Any:
    w = sandbox.borrow()
    if w is None:
        raise _NoWorker
    try:
        w.conn.send_bytes(request)
        reply = _wait(w, stops, on_progress, READ_TIMEOUT if reads_only else None)
        if "raised" not in reply:
            result = decode(reply["result"], _made_in(folder))
            if not fits(result, returns(fn)):
                raise ValueError("the wrong kind of answer")
            _take_plan(given, reply.get("plan"))
    except tools.Cancelled:                      # (it didn't stop when asked: ended)
        sandbox.discard(w)
        raise
    except (sandbox.DecoderFailed, EOFError, OSError, ValueError, TypeError, KeyError, AttributeError) as e:
        sandbox.discard(w)
        path = next((str(a) for a in given if isinstance(a, Path)), "?")
        log.warning("Decoder worker stopped or misbehaved in %s on %s (exit code %s): %s: %s", fn.__qualname__, path,
                    w.proc.exitcode, type(e).__name__, e)
        raise Stopped(str(e) or type(e).__name__) from None
    except BaseException:                        # (interrupted, or progress raised: the worker's state is unknown)
        sandbox.discard(w)
        raise
    sandbox.give_back(w)
    if "raised" in reply:
        raise _error_in(reply, raises)
    return result


def _wait(w: Any, stops: list[threading.Event], on_progress: Callable[..., None] | None,
          timeout: float | None) -> dict[str, Any]:
    """Pass on what the worker says while it works, and a cancel to it, until it answers."""
    started = time.monotonic()
    asked: float | None = None
    while True:
        if w.conn.poll(0.1):
            message = json.loads(w.conn.recv_bytes(MESSAGE_MAX))
            if "result" in message or "raised" in message:
                return typing.cast("dict[str, Any]", message)
            if "stage" in message:
                steps.report(str(message["stage"])[:200])
            elif "log" in message:
                level, text = message["log"]
                log.log(min(int(level), logging.ERROR), "%s", str(text)[:TEXT_MAX])
            elif on_progress is not None and fits(message["progress"], list[float | str]):
                on_progress(*message["progress"])
        elif not w.proc.is_alive():
            raise EOFError("it ended")
        now = time.monotonic()
        if asked is None and any(e.is_set() for e in stops):
            w.conn.send_bytes(b'{"cancel": true}')
            asked = now
        if asked is not None and now - asked > STOP_GRACE:
            raise tools.Cancelled()
        if timeout is not None and now - started > timeout:
            raise TimeoutError(f"took longer than {timeout:.0f} s")


def _take_plan(given: list[Any], changed: Any) -> None:
    """What the step noted on its Plan (the quality chosen, the size it was made)."""
    from .plan import Plan

    plan = next((a for a in given if isinstance(a, Plan)), None)
    if plan is None or changed is None:
        return
    outcome, resize = decode(changed)
    if not (fits(outcome, str) and fits(resize, tuple[int, int] | None)):
        raise ValueError("a malformed plan")
    plan.outcome, plan.resize = outcome[:300], resize


# ------------------------------------------------------------------------------------------ the worker's side

class _Forward(logging.Handler):
    """The worker's log lines, sent to Wick's log (the worker can't write to it)."""

    def __init__(self, send: Callable[[dict[str, Any]], None]) -> None:
        super().__init__(logging.INFO)
        self.send = send

    def emit(self, record: logging.LogRecord) -> None:
        if not str(record.msg).startswith("Stage:"):          # (sent as a stage: Wick logs that itself)
            self.send({"log": [record.levelno, self.format(record)[-TEXT_MAX:]]})


def serve(conn: Any, request: dict[str, Any]) -> None:
    """Do one step in this worker: run the function, passing on what it reports, then answer."""
    from multiprocessing import Pipe
    from multiprocessing.connection import wait

    from .plan import Plan

    sending = threading.Lock()

    def send(message: dict[str, Any]) -> None:
        with sending:
            conn.send_bytes(json.dumps(message).encode())

    cancel = threading.Event()
    woken, wake = Pipe(False)

    def listen() -> None:
        """A cancel is the only message Wick sends meanwhile; Wick gone means nobody wants the result."""
        while woken not in (ready := wait([conn, woken])):
            try:
                if ready:
                    conn.recv_bytes()
            except (EOFError, OSError):
                cancel.set()
                time.sleep(1)                             # (its program is ended: tools.run)
                os._exit(1)
            cancel.set()

    listener = threading.Thread(target=listen, daemon=True, name="step-cancel")
    listener.start()
    forward = _Forward(send)
    log.addHandler(forward)
    log.setLevel(logging.INFO)
    raises: tuple[type[Exception], ...] = ()
    try:
        module, name = request["step"].split(":")
        fn = getattr(importlib.import_module(module), name)
        raises = fn.isolated_raises                       # (only functions marked @isolated)
        args = decode(request["args"], cancel=cancel, progress=lambda *n: send({"progress": list(n)}))
        kwargs = decode(request["kwargs"], cancel=cancel, progress=lambda *n: send({"progress": list(n)}))
        plan = next((a for a in (*args, *kwargs.values()) if isinstance(a, Plan)), None)
        with tools.cancelling(cancel), steps.reporting(lambda text: send({"stage": text})), \
                fileops.working_in(request["job"], request["links"]):
            result = fn(*args, **kwargs)
        reply = {"result": encode(result), "plan": encode((plan.outcome, plan.resize)) if plan else None}
    except Exception as e:  # noqa: BLE001 - untrusted files make libraries raise anything
        reply = _error_out(e, raises)
    finally:
        log.removeHandler(forward)
        wake.send_bytes(b"done")
        listener.join()
        woken.close()
        wake.close()
    send(reply)


__all__ = ["isolated", "Stopped", "serve", "encode", "decode", "fits", "returns"]
