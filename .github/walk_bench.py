"""One-off benchmark (not for merging): a cold folder walk with N folders read at once, on a fresh runner."""
import os
import sys
import time
from pathlib import Path

from wick import scanner, walk
from wick.scanner import ScanResult
from wick.settings import Settings

n = int(sys.argv[1])
walk_root, scan_root = Path(sys.argv[2]), Path(sys.argv[3])


def timed_walk():
    t = time.perf_counter()
    count = sum(len(f.entries) for f in walk.folders([walk_root], read_ahead=n))
    return time.perf_counter() - t, count


cold, count = timed_walk()
warm, _ = timed_walk()
orig = walk.folders
walk.folders = lambda *a, **k: orig(*a, **{**k, "read_ahead": n})
t = time.perf_counter()
r = ScanResult(roots=[scan_root])
scanner._walk(r, scan_root, Settings(min_image_kb=0), None, None, set())
scan = time.perf_counter() - t
line = (f"| {sys.platform} | {n} | {cold:.2f} s | {warm:.2f} s | {count} | {scan:.2f} s | {r.dirs_scanned} folders, "
        f"{len(r.entries)} files |")
print(line)
with open(os.environ.get("GITHUB_STEP_SUMMARY", os.devnull), "a", encoding="utf-8") as f:
    f.write("| system | read ahead | cold walk | warm walk | entries | cold scan | scan |\n|---|---|---|---|---|---|---|\n")
    f.write(line + "\n")
