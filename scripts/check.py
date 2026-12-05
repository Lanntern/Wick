"""The lint job's checks, exactly as CI runs them: ``python scripts/check.py`` (all), or name the ones to run
(``python scripts/check.py ruff rules``). CI's lint job, the pre-commit hooks and contributors all use this, so
the commands live in one place."""

from __future__ import annotations

import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PY = sys.executable

# mypy once per system: each run skips the other systems' branches (sys.platform / IS_WINDOWS / IS_MAC).
_PLATFORMS = {"linux": ("--always-false", "IS_WINDOWS", "--always-false", "IS_MAC"),
              "win32": ("--always-true", "IS_WINDOWS", "--always-false", "IS_MAC"),
              "darwin": ("--always-false", "IS_WINDOWS", "--always-true", "IS_MAC")}

CHECKS: dict[str, list[list[str]]] = {
    "ruff": [[PY, "-m", "ruff", "check", "."]],
    "vulture": [[PY, "-m", "vulture"]],
    "rules": [[PY, "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests/test_code_rules.py",
               "tests/test_repo_rules.py"]],
    "types": [[PY, "-m", "mypy", "wick", "--platform", p, *flags, "--cache-dir", f".mypy_cache/{p}"]
              for p, flags in _PLATFORMS.items()],
}


def _run(cmd: list[str]) -> tuple[list[str], int, str, float]:
    start = time.monotonic()
    p = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True)
    return cmd, p.returncode, (p.stdout + p.stderr).strip(), time.monotonic() - start


def main(argv: list[str]) -> int:
    names = argv or list(CHECKS)
    unknown = [n for n in names if n not in CHECKS]
    if unknown:
        sys.stderr.write(f"Unknown check(s): {', '.join(unknown)}. Choose from: {', '.join(CHECKS)}\n")
        return 2
    commands = [cmd for n in names for cmd in CHECKS[n]]
    failed = 0
    with ThreadPoolExecutor(max_workers=len(commands)) as pool:      # (independent: run side by side)
        for cmd, code, out, took in pool.map(_run, commands):
            shown = " ".join(c if c != PY else "python" for c in cmd)
            status = "ok" if code == 0 else f"FAILED (exit {code})"
            sys.stdout.write(f"{status:>18}  {took:5.1f}s  {shown}\n")
            if code:
                failed += 1
                sys.stdout.write(out + "\n\n")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
