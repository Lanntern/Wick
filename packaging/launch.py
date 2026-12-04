"""PyInstaller entry point."""

import os
import sys

from wick.cli import main


def _run() -> int:
    try:
        return main() or 0
    except SystemExit as e:
        return e.code if isinstance(e.code, int) else 1
    except BaseException:  # noqa: BLE001 - log it; never fall into a hanging teardown
        import traceback

        try:
            from wick.journal import data_dir

            (data_dir() / "last-error.txt").write_text(traceback.format_exc(), encoding="utf-8")
        except Exception:  # noqa: BLE001, S110 - crashing already: the exit code says it failed
            pass
        return 1


def _multiprocessing_helper() -> bool:
    """macOS/Linux: Python's helper pools start a resource tracker by running this program with
    ``-c "from multiprocessing.resource_tracker import main; main(fd)"``. A packaged app has no interpreter to
    take ``-c``, so it would start Wick itself, which never ends (and keeps the caller's output open). Run the
    tracker code instead. (freeze_support only does this on Windows, which doesn't use a tracker.)"""
    args = sys.argv[1:]
    if "-c" in args:
        code = args[args.index("-c") + 1] if args.index("-c") + 1 < len(args) else ""
        if code.startswith("from multiprocessing"):
            exec(compile(code, "<multiprocessing>", "exec"), {"__name__": "__main__"})   # noqa: S102
            return True
    return False


if __name__ == "__main__":
    import multiprocessing

    if getattr(sys, "frozen", False) and os.name != "nt" and _multiprocessing_helper():
        os._exit(0)
    multiprocessing.freeze_support()   # helper processes (see wick/procpool.py) start here and stop
    # No arguments (or file paths) open the window; "scan"/"run"/... use the command line.
    code = _run()
    try:
        from wick import procpool

        procpool.shutdown()   # helper processes: os._exit below skips the atexit hook that would stop them
    except Exception:  # noqa: BLE001, S110 - exiting: the helpers end with the job object anyway
        pass
    # Exit immediately: native libraries' worker threads can deadlock while they are
    # unloaded on Windows. All files and the history journal
    # are already flushed and fsynced at this point.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except Exception:  # noqa: BLE001, S110 - a closed console: nothing left to say there
            pass
    if os.name == "nt":
        # Even os._exit runs DLL detach routines on Windows; one of the native
        # codec libraries deadlocks there. TerminateProcess skips them.
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32")
        # Declare the types: without them the pseudo-handle (-1) is truncated to
        # 32 bits on x64 and TerminateProcess silently fails.
        k32.GetCurrentProcess.restype = wintypes.HANDLE
        k32.TerminateProcess.argtypes = (wintypes.HANDLE, wintypes.UINT)
        k32.TerminateProcess.restype = wintypes.BOOL
        k32.TerminateProcess(k32.GetCurrentProcess(), int(code or 0))
    os._exit(code or 0)
