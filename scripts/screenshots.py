"""Retake the README screenshots (docs/screenshots): ``python scripts/screenshots.py [out_dir] [home]``.

Builds a small made-up home folder (photos, screenshots and videos, with a few files saved twice), opens the
real window offscreen with that folder as home and its own settings, and saves the Compress page after a scan
and Clean Up's Duplicates after one. Pass a home such as ``/home/alex``: Clean Up shows the folders' full paths,
and a temporary folder's name looks odd in a screenshot. Needs the encoders (``python scripts/fetch_tools.py``)
and FFmpeg, and the Inter font for the same look as the published ones (on Linux: ``apt install fonts-inter``).
"""

from __future__ import annotations

import os
import random
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SIZE = (1600, 1000)


def _photo(path: Path, seed: int) -> None:
    """A photo-like JPEG: soft colour fields with fine grain, the size of a phone camera's."""
    from PIL import Image, ImageFilter

    rnd = random.Random(seed)  # noqa: S311 - made-up picture content
    w, h = 4032, 3024
    small = Image.new("RGB", (8, 6))
    small.putdata([tuple(rnd.randint(30, 225) for _ in range(3)) for _ in range(48)])
    base = small.resize((w, h), Image.Resampling.BICUBIC).filter(ImageFilter.GaussianBlur(40))
    grain = Image.effect_noise((w, h), 18 + seed % 9).convert("RGB")
    Image.blend(base, grain, 0.10).save(path, quality=rnd.choice((90, 92, 95)), subsampling=0)


def _screenshot(path: Path, seed: int) -> None:
    from PIL import Image, ImageDraw

    rnd = random.Random(seed)  # noqa: S311 - made-up picture content
    im = Image.new("RGB", (2560, 1440), (243, 243, 243))
    d = ImageDraw.Draw(im)
    for _ in range(60):
        x, y = rnd.randrange(0, 2400), rnd.randrange(0, 1380)
        d.rectangle((x, y, x + rnd.randrange(80, 600), y + rnd.randrange(16, 60)),
                    fill=tuple(rnd.randint(40, 230) for _ in range(3)))
    im.save(path)


def _video(path: Path, seconds: int, pattern: str) -> None:
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", f"{pattern}=size=1920x1080:rate=30",
                    "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000", "-t", str(seconds),
                    "-c:v", "libx264", "-preset", "veryfast", "-b:v", "16M", "-c:a", "aac", "-shortest",
                    str(path)], check=True)


def make_home(home: Path) -> None:
    """Pictures (a trip and screenshots), Videos, Downloads and Documents, with a few copies in two places."""
    trip = home / "Pictures" / "Lisbon 2025"
    shots = home / "Pictures" / "Screenshots"
    backup = home / "Pictures" / "Phone backup"
    for d in (trip, shots, backup, home / "Videos", home / "Downloads", home / "Documents"):
        d.mkdir(parents=True, exist_ok=True)
    stamps = ["20250614_101532", "20250614_112047", "20250614_124410", "20250614_133905", "20250614_151218",
              "20250615_093340", "20250615_110702", "20250615_172655", "20250616_084121", "20250616_190544"]
    for i, stamp in enumerate(stamps):
        _photo(trip / f"IMG_{stamp}.jpg", i)
    for i, day in enumerate(("2026-03-02 141203", "2026-04-18 093015", "2026-05-27 201144")):
        _screenshot(shots / f"Screenshot {day}.png", 100 + i)
    _video(home / "Videos" / "Tram 28.mp4", 6, "testsrc2")
    _video(home / "Videos" / "Sunset at Miradouro.mp4", 8, "mandelbrot")
    # Saved twice: a phone backup, downloads from a chat, an exported document.
    for stamp in stamps[:3]:
        shutil.copy2(trip / f"IMG_{stamp}.jpg", backup / f"IMG_{stamp}.jpg")
    shutil.copy2(trip / f"IMG_{stamps[0]}.jpg", home / "Downloads" / f"IMG_{stamps[0]}.jpg")
    shutil.copy2(home / "Videos" / "Tram 28.mp4", home / "Downloads" / "Tram 28.mp4")
    pdf = home / "Documents" / "Tax return 2025.pdf"
    content = random.Random(7).randbytes(2_100_000)  # noqa: S311 - made-up file content
    pdf.write_bytes(b"%PDF-1.4\n" + content)
    shutil.copy2(pdf, home / "Downloads" / "Tax return 2025.pdf")
    old = time.time() - 200 * 86400            # (the copies in Pictures and Documents are the older ones)
    for p in [*trip.iterdir(), pdf, *(home / "Videos").iterdir()]:
        os.utime(p, (old, old))


def _wait(cond, timeout: float = 120) -> None:
    from PySide6.QtWidgets import QApplication

    end = time.monotonic() + timeout
    while time.monotonic() < end:
        QApplication.processEvents()
        if cond():
            for _ in range(20):
                QApplication.processEvents()
                time.sleep(0.02)
            return
        time.sleep(0.05)
    raise SystemExit("Timed out waiting for the window")


def main(out: Path, home: Path | None = None) -> None:
    work = Path(tempfile.mkdtemp(prefix="wick-shots-"))
    if home is None:
        home = work / "home"
    elif home.exists():
        raise SystemExit(f"{home} already exists: choose a folder that doesn't, it is deleted afterwards")
    make_home(home)
    os.environ.update(HOME=str(home), USERPROFILE=str(home), WICK_DATA_DIR=str(work / "data"),
                      WICK_SETTINGS_FILE=str(work / "settings.ini"), WICK_NO_NETWORK="1")
    if sys.platform != "win32":
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    sys.path.insert(0, str(ROOT))

    import wick.fileops

    # The README describes Windows: use its name for the bin when the window is drawn elsewhere (before the
    # other modules copy the name).
    wick.fileops.BIN_NAME = "Recycle Bin"

    from PySide6.QtCore import QSettings
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    qs = QSettings(os.environ["WICK_SETTINGS_FILE"], QSettings.IniFormat)
    for key, value in {"home/auto_analyze": False, "welcome_done": True, "tradeoff/asked": True,
                       "photo_format/asked": True, "support/asked": True}.items():
        qs.setValue(key, value)
    qs.sync()

    from wick.gui.main_window import MainWindow
    from wick.gui.theme import apply_theme

    apply_theme("dark")
    win = MainWindow()
    win.resize(*SIZE)
    win.show()
    _wait(win.isVisible)
    out.mkdir(parents=True, exist_ok=True)

    win.go_to(win.compress)
    win.compress.add_paths([str(home / "Pictures" / "Lisbon 2025"), str(home / "Videos")])
    _wait(lambda: not win.compress.busy() and win.compress.model.rows)
    win.grab().save(str(out / "compress.png"))

    sec = next(s for s in win.cleanup.sections if s.tool.key == "duplicates")
    win.go_to(win.cleanup)
    win.cleanup.picker.setCurrentIndex(next(i for i, s in win.cleanup.built_sections() if s is sec))
    sec.scan()
    _wait(lambda: not sec.busy() and sec.result is not None)
    win.grab().save(str(out / "cleanup.png"))

    win._quitting = True
    win.close()
    app.processEvents()
    shutil.rmtree(work, ignore_errors=True)
    shutil.rmtree(home, ignore_errors=True)
    print(f"Saved {out / 'compress.png'} and {out / 'cleanup.png'}")


if __name__ == "__main__":
    main(Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "docs" / "screenshots",
         Path(sys.argv[2]) if len(sys.argv) > 2 else None)
