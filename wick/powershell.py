"""PowerShell, run the same way everywhere (Windows only).

- ``run``: a script, hidden, without the user's profile, passed as plain text on standard input (readable by
  anything inspecting it; nothing written to disk).
- ``run_elevated``: a script with administrator rights (one Windows prompt). The script itself is fixed code that
  travels encoded on the elevated process's command line, so nothing on disk can be swapped for other code
  between Wick writing it and Windows running it as administrator. What varies (the items chosen, file paths)
  goes in a data file the script reads as ``$data``, and the script checks every value in it: a changed data
  file can at most choose among the script's own actions.
- ``quote``: a value as a PowerShell string literal.
"""

from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
from pathlib import Path

from .fileops import remove_quietly, temp_name

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
DECLINED = "The administrator prompt was declined"


def exe() -> str:
    """Windows' own powershell.exe (not whichever one is first on PATH)."""
    root = os.environ.get("SystemRoot") or r"C:\Windows"
    path = Path(root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    return str(path) if path.is_file() else "powershell.exe"


def quote(value: object) -> str:
    """``value`` as a single-quoted PowerShell string (nothing inside is expanded or run)."""
    return "'" + str(value).replace("'", "''") + "'"


def encode(script: str) -> str:
    """``script`` as PowerShell's -EncodedCommand takes it (base64 of UTF-16LE)."""
    return base64.b64encode(script.encode("utf-16-le")).decode("ascii")


def run(script: str, *, timeout: float | None = 120, env: dict[str, str] | None = None,
        module_policy: bool = False) -> subprocess.CompletedProcess[str]:
    """Run ``script`` hidden and wait. ``module_policy``: allow it to load module files (the Appx cmdlets need
    this; Windows' default policy blocks them). Raises OSError or subprocess errors like subprocess.run."""
    if sys.platform != "win32":
        raise OSError("PowerShell is run on Windows only")
    args = [exe(), "-NoProfile", "-NonInteractive"]
    if module_policy:
        args += ["-ExecutionPolicy", "Bypass"]
    return subprocess.run([*args, "-Command", "-"], input="$ErrorActionPreference = 'Stop'\n" + script + "\n",
                          capture_output=True, text=True, timeout=timeout, env=env, creationflags=_NO_WINDOW)


def start(script: str, *, module_policy: bool = False) -> None:
    """Start ``script`` hidden without waiting for it."""
    if sys.platform != "win32":
        raise OSError("PowerShell is run on Windows only")
    args = [exe(), "-NoProfile", "-NonInteractive", *(["-ExecutionPolicy", "Bypass"] if module_policy else []),
            "-Command", "-"]
    p = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         text=True, creationflags=_NO_WINDOW)
    if p.stdin is not None:
        p.stdin.write("$ErrorActionPreference = 'Stop'\n" + script + "\n")
        p.stdin.close()


def elevated_command(script: str, data_file: Path | None) -> str:
    """The (not elevated) PowerShell that starts ``script`` with administrator rights and passes on its exit
    code. ``data_file``: read into ``$data`` before the script runs."""
    prologue = "$ErrorActionPreference = 'Continue'\n"
    if data_file is not None:
        prologue += f"$data = Get-Content -Raw -Encoding UTF8 -LiteralPath {quote(data_file)} | ConvertFrom-Json\n"
    arguments = ", ".join(quote(a) for a in ("-NoProfile", "-NonInteractive", "-EncodedCommand",
                                              encode(prologue + script)))
    return (f"$p = Start-Process -FilePath {quote(exe())} -ArgumentList {arguments} -Verb RunAs "
            "-WindowStyle Hidden -Wait -PassThru; exit $p.ExitCode")


def run_elevated(script: str, data: object = None) -> subprocess.CompletedProcess[str]:
    """Run the fixed ``script`` as administrator (Windows asks) and wait; ``data`` (JSON-able) is ``$data`` in
    it. Check ``declined(result)`` when it fails. It can't be stopped once it runs: Windows doesn't let Wick end
    a program running as administrator."""
    data_file = None
    if data is not None:
        data_file = temp_name(Path(os.environ.get("TEMP") or "."), ".json", "-wick-data")
        data_file.write_text(json.dumps(data), encoding="utf-8")
    try:
        return run(elevated_command(script, data_file), timeout=None)
    finally:
        if data_file is not None:
            remove_quietly(data_file)


def declined(result: subprocess.CompletedProcess[str]) -> bool:
    """The person said no to Windows' administrator prompt."""
    err = (result.stderr or "").lower()
    return result.returncode != 0 and ("canceled by the user" in err or "cancelled by the user" in err)


__all__ = ["exe", "quote", "encode", "run", "start", "run_elevated", "elevated_command", "declined", "DECLINED"]
