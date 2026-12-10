"""Speed check: fail when compressing got much slower than it used to be.

Times a few small, fixed jobs through the real engine (scan, plan, encode, verify, replace) one file at a time with
one encoder thread, and divides each time by a fixed CPU workload timed on the same machine just before. The ratio
hardly depends on how fast the runner is, so it can be compared with the baseline below; each job runs three times
and the fastest counts, which takes out most of a shared runner's noise. A job more than LIMIT times its baseline
fails the check: that is a real slowdown (an extra decode, a lost fast path, a verify that reads everything twice),
not a slow runner.

    python scripts/speed_check.py            # check (prints a table; exits 1 on a slowdown)
    python scripts/speed_check.py --update   # print new baselines to paste below, after a deliberate change

Needs the encoders from `python scripts/fetch_tools.py --libjxl`. Nothing outside a temporary folder is touched,
and nothing is added to History or to the learned size estimates.
"""

from __future__ import annotations

import argparse
import dataclasses
import io
import shutil
import sys
import tempfile
import time
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from wick import calibration, journal  # noqa: E402
from wick.engine import DONE, run_job  # noqa: E402
from wick.plan import plan_entry  # noqa: E402
from wick.scanner import scan  # noqa: E402
from wick.settings import Settings  # noqa: E402

# Job time ÷ reference time, measured on a GitHub ubuntu-24.04 runner and in a cloud session (the larger of the two).
BASELINE = {
    "JPEG → JPEG XL, reversible": 6.8,
    "JPEG → JPEG XL, lossy": 42.5,
    "PNG → WebP": 3.0,
}
LIMIT = 2.5
RUNS = 3

JOBS = {
    "JPEG → JPEG XL, reversible": ("photos", {"image_format": "jxl", "jpeg_mode": "lossless"}),
    "JPEG → JPEG XL, lossy": ("photos", {"image_format": "jxl", "jpeg_mode": "lossy", "image_quality": 85}),
    "PNG → WebP": ("graphics", {"image_format": "webp", "image_quality": 85}),
}


def _samples(root: Path) -> None:
    from PIL import Image, ImageChops, ImageDraw, ImageFilter

    photos, graphics = root / "photos", root / "graphics"
    photos.mkdir()
    graphics.mkdir()
    base = Image.effect_mandelbrot((1600, 1067), (-2.2, -1.25, 0.8, 1.25), 100).convert("RGB")
    for i in range(6):
        noise = Image.effect_noise((1600, 1067), 18 + i).convert("RGB")
        img = ImageChops.add(base.filter(ImageFilter.GaussianBlur(i % 3)), noise, scale=1.6, offset=-40)
        img.save(photos / f"photo_{i}.jpg", quality=92)
    for i in range(6):
        img = Image.new("RGB", (1400, 900), (240, 240, 245))
        draw = ImageDraw.Draw(img)
        for row in range(0, 900, 24):
            draw.rectangle((20, row + 4, 200 + (row * 37 + i * 101) % 1100, row + 18),
                           fill=((row * 3 + i * 40) % 200, 90, 160))
        img.save(graphics / f"screen_{i}.png")


def _reference() -> float:
    """A fixed single-threaded CPU workload (decode, encode, deflate): how fast this machine is today."""
    from PIL import Image

    img = Image.effect_mandelbrot((1200, 800), (-2.2, -1.25, 0.8, 1.25), 100).convert("RGB")
    best = float("inf")
    for _ in range(RUNS):
        t = time.perf_counter()
        for q in (60, 70, 75, 80, 85, 88, 90, 92, 95, 97):
            buf = io.BytesIO()
            img.save(buf, "JPEG", quality=q)
            Image.open(io.BytesIO(buf.getvalue())).load()
        for level in (6, 9):
            zlib.compress(img.tobytes(), level)
        best = min(best, time.perf_counter() - t)
    return best


def _timed(src: Path, out: Path, changes: dict[str, object]) -> tuple[float, int, int]:
    s = Settings(output_mode="folder", output_dir=str(out), require_savings=False, min_image_kb=0,
                 workers=1, encoder_threads=1, **changes)  # type: ignore[arg-type]
    items = [(e, p) for e in scan([src], s).entries if (p := plan_entry(e, s)).convert]
    t = time.perf_counter()
    results, run_id = run_job(items, s, src)
    elapsed = time.perf_counter() - t
    if run_id:
        (journal.runs_dir() / f"{run_id}.jsonl").unlink(missing_ok=True)   # not a real job: keep History clean
    shutil.rmtree(out, ignore_errors=True)
    return elapsed, sum(r.status == DONE for r in results), len(items)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--update", action="store_true", help="print new baselines instead of checking")
    args = parser.parse_args()

    calibration.set_enabled(False)
    work = Path(tempfile.mkdtemp(prefix="wick-speedcheck-"))
    slow = []
    try:
        _samples(work)
        ref = _reference()
        print(f"Reference workload: {ref:.3f} s\n")
        print("| Job | Time | × reference | Baseline | Limit |")
        print("|---|---|---|---|---|")
        ratios = {}
        for name, (folder, changes) in JOBS.items():
            best, done, planned = float("inf"), 0, 0
            for i in range(RUNS):
                secs, done, planned = _timed(work / folder, work / f"out-{i}", changes)
                best = min(best, secs)
            if planned == 0 or done != planned:
                print(f"::error::{name}: {done} of {planned} files done", file=sys.stderr)
                return 1
            ratio = ratios[name] = best / ref
            limit = BASELINE[name] * LIMIT
            print(f"| {name} | {best:.2f} s | {ratio:.2f} | {BASELINE[name]:.2f} | {limit:.2f} |")
            if not args.update and ratio > limit:
                slow.append(name)
                print(f"::error::{name} took {ratio:.2f}× the reference workload, over its limit of "
                      f"{limit:.2f}× ({LIMIT}× the baseline). See scripts/speed_check.py.", file=sys.stderr)
    finally:
        calibration.set_enabled(True)
        shutil.rmtree(work, ignore_errors=True)
    if args.update:
        print("\nBASELINE = {")
        for name, ratio in ratios.items():
            print(f'    "{name}": {ratio:.2f},')
        print("}")
    return 1 if slow else 0


if __name__ == "__main__":
    raise SystemExit(main())
