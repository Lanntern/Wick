"""Fail when tests stop covering the code that touches people's files.

The overall floor is ``fail_under`` in pyproject.toml. These modules replace, move, delete or restore files (or
let an AI assistant do so), so each keeps its own floor: a change that adds untested paths there fails CI even
when the total still passes. Run after the coverage data is combined (CI's coverage job):

    python scripts/coverage_floors.py

The floors are a few points under what Linux's tests alone reached when they were set (Windows' tests only add
to that). Raise one when its coverage has gone up; lowering one needs a reason in the pull request.
"""

from __future__ import annotations

import io
import sys

import coverage

FLOORS = {
    "wick/engine.py": 87,            # placing each result: verify, replace, record
    "wick/undo.py": 80,              # putting back what a run changed
    "wick/pending.py": 88,           # work interrupted midway, finished or undone on the next start
    "wick/journal.py": 83,           # History: what undo reads
    "wick/cleanup/duplicates.py": 80,
    "wick/walk.py": 79,              # which folders are entered at all
    "wick/protected.py": 75,         # program folders and app libraries that are never touched
    "wick/cleanup/macapps.py": 73,   # what goes with an uninstalled Mac app
    "wick/mcp_server.py": 70,        # what an AI assistant may do
    "wick/trash_restore.py": 60,     # undo: back out of the bin
    "wick/cleanup/actions.py": 56,   # Clean Up's changes
    "wick/fileops.py": 31,           # (the Recycle Bin itself is Windows code: Windows' tests add the rest)
}


def main() -> int:
    cov = coverage.Coverage()
    cov.load()
    low = []
    print("| Module | Covered | Floor |\n|---|---:|---:|")
    for module, floor in FLOORS.items():
        percent = cov.report(include=[module, f"*/{module}"], file=io.StringIO())
        print(f"| `{module}` | {percent:.0f} % | {floor} % |")
        if percent < floor:
            low.append(f"{module}: {percent:.1f} % < {floor} %")
    for line in low:
        print(f"::error::Coverage fell below its floor: {line}", file=sys.stderr)
    return 1 if low else 0


if __name__ == "__main__":
    sys.exit(main())
