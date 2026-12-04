"""Fast drive scanning: reading NTFS's file table directly (wick/ntfs.py).

tests/data/ntfs.img.gz is a small real NTFS volume (see make_ntfs_image.sh); on Windows the real C: drive is
read as well (CI runs as administrator).
"""

import gzip
import logging
import os
import shutil
import tempfile
from pathlib import Path

import pytest

from wick import ntfs
from wick.scanner import ScanResult, walk_listing
from wick.settings import Settings

IMAGE = Path(__file__).with_name("data") / "ntfs.img.gz"
EXPECTED = {   # path below the volume root -> size (as made by make_ntfs_image.sh)
    "Pictures/Holiday 2024/small.jpg": 3, "Pictures/b.png": 123456, "Pictures/Ünïcode – 日本/clip.mp4": 300000,
    "Program/App/x.dll": 0, "Program/App/y.jpg": 0, "$Recycle.Bin/S-1-5-21/$Rabc.jpg": 0,
    "node_modules/x/logo.png": 0, ".dotfile.jpg": 0, "Deep/a/b/c/deep.heic": 70000, "Deep/notes.txt": 2,
    "Deep/old.jxl": 9000,
}


@pytest.fixture(scope="module")
def image(tmp_path_factory):
    out = tmp_path_factory.mktemp("ntfs") / "ntfs.img"
    with gzip.open(IMAGE, "rb") as src, open(out, "wb") as dst:
        shutil.copyfileobj(src, dst)
    return out


def _path(tree, i):
    parts = []
    while i != ntfs.ROOT:
        n = tree.nodes[i]
        parts.append(n.name)
        i = n.parent
    return "/".join(reversed(parts))


def test_run_lists():
    # 0x21: 1 length byte, 2 offset bytes; then a run that goes backwards; then a sparse run; end.
    data = bytes([0x21, 0x10, 0x00, 0x01, 0x21, 0x08, 0x00, 0xFF, 0x01, 0x05, 0x00])
    assert ntfs.runs(data, 0) == [(256, 16), (0, 8), (None, 5)]


def test_reads_every_file_with_its_size_and_date(image):
    with open(image, "rb") as f:
        tree = ntfs.read_tree(f)
    every = {_path(tree, i): n for i, n in tree.nodes.items() if not n.is_dir and i != ntfs.ROOT}
    files = {k: v for k, v in every.items() if not k.startswith(("$MFT", "$Log", "$Vol", "$Att", "$Bit", "$Boot",
                                                                 "$Bad", "$Sec", "$UpC", "$Extend"))}   # NTFS's own
    assert {k: v.size for k, v in files.items()} == EXPECTED
    assert files["Pictures/b.png"].mtime == pytest.approx(
        __import__("datetime").datetime(2020, 5, 1, 12, 34, 56).timestamp(), abs=1)
    assert tree.find(["pictures", "ÜNÏCODE – 日本"]) is not None          # case-insensitive, like Windows


def test_a_drive_scan_from_the_table_follows_the_usual_rules(image, tmp_path):
    keep = lambda n: Path(n).suffix.lower() in {".jpg", ".png", ".mp4", ".heic", ".jxl"}   # noqa: E731
    out = tmp_path / "dump.tsv.gz"
    with open(image, "rb") as f:
        ntfs.dump(f, [[]], keep, out)
    listing = ntfs.load(out)
    result = ScanResult(roots=[Path("X:/")])
    walk_listing(result, Path("X:/"), listing, 0, Settings(min_image_kb=0), set())
    got = sorted(e.path.relative_to("X:/").as_posix() for e in result.entries)
    # Not: the program folder (it holds a .dll), the Recycle Bin, node_modules, hidden (dot) files; .jxl counted.
    assert got == ["Deep/a/b/c/deep.heic", "Pictures/Holiday 2024/small.jpg", "Pictures/b.png",
                   "Pictures/Ünïcode – 日本/clip.mp4"]
    assert [p.as_posix() for p in result.skipped_program_dirs] == ["X:/Program/App"]
    assert (result.jxl_files, result.jxl_bytes) == (1, 9000)
    sizes = {e.path.name: e.size for e in result.entries}
    assert sizes["clip.mp4"] == 300000


def test_not_ntfs_is_refused(tmp_path):
    f = tmp_path / "zeros"
    f.write_bytes(b"\0" * 4096)
    with open(f, "rb") as fh, pytest.raises(ntfs.NotNTFS):
        ntfs.Volume(fh)


def _read_real_drive(folder: str, at_least: int, record_property) -> None:
    """Read the file table of the drive ``folder`` is on, through Windows, and find a file made just now. How many
    records and how long go into the test results (CI keeps them: the reading speed on a real drive)."""
    import time

    with tempfile.NamedTemporaryFile(dir=folder, suffix=".jpg", delete=False) as t:
        t.write(b"x" * 12345)
    try:
        started = time.perf_counter()
        with ntfs.open_volume(ntfs.drive_of(Path(t.name))) as f:
            tree = ntfs.read_tree(f)
        seconds = time.perf_counter() - started
        record_property("ntfs_records", len(tree.nodes))
        record_property("ntfs_seconds", round(seconds, 2))
        logging.getLogger(__name__).warning("NTFS: %d records in %.1f s (%.1f µs each)", len(tree.nodes), seconds,
                                            seconds / max(1, len(tree.nodes)) * 1e6)
        parts = list(Path(os.path.realpath(t.name)).parts[1:])
        found = tree.find(parts)
        assert found is not None and tree.nodes[found].size == 12345
        assert len(tree.nodes) > at_least
    finally:
        os.unlink(t.name)


@pytest.mark.skipif(os.name != "nt" or not ntfs.is_admin(), reason="needs Windows, as administrator")
def test_a_real_ntfs_drive(record_property):
    """CI makes a small NTFS drive and sets WICK_NTFS_DIR: the same reading as below, in seconds."""
    folder = os.environ.get("WICK_NTFS_DIR")
    if not folder or not os.path.isdir(folder):
        pytest.skip("needs a small NTFS drive (WICK_NTFS_DIR)")
    _read_real_drive(folder, at_least=10, record_property=record_property)


@pytest.mark.runs_long       # (about 90 s on CI's runner: started first, so the other workers finish around it)
@pytest.mark.skipif(os.name != "nt" or not ntfs.is_admin(), reason="needs Windows, as administrator")
def test_the_real_system_drive(record_property):
    """C:'s whole file table (millions of records on CI's runner). Main and version tags only (WICK_THOROUGH):
    pull requests read the small drive above."""
    if not os.environ.get("WICK_THOROUGH"):
        pytest.skip("the whole system drive is read on main and version tags (WICK_THOROUGH)")
    _read_real_drive(os.environ.get("TEMP") or tempfile.gettempdir(), at_least=10000, record_property=record_property)
