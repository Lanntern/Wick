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


def test_a_whole_drive_is_not_a_folder_inside_itself(tmp_path):
    """NTFS stores the root folder as its own parent: with hidden items included, the scan went round for ever."""
    tree = ntfs.Tree({ntfs.ROOT: ntfs.Node(".", ntfs.ROOT, True, 0, 0.0, ntfs.HIDDEN | ntfs.SYSTEM),
                      40: ntfs.Node("Photos", ntfs.ROOT, True, 0, 0.0, 0),
                      41: ntfs.Node("a.jpg", 40, False, 50_000, 1.0, 0)})
    out = tmp_path / "list.gz"
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(ntfs, "read_tree", lambda f, progress=None: tree)
        ntfs.dump(None, [[]], lambda name: True, out)
    listing = ntfs.load(out)
    assert listing.subdirs == {ntfs.ROOT: [40]}
    result = ScanResult(roots=[Path("X:/")])
    walk_listing(result, Path("X:/"), listing, 0, Settings(include_hidden=True), set())
    assert [e.path.as_posix() for e in result.entries] == ["X:/Photos/a.jpg"]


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


# ---------------------------------------------------------------- the native parser (native/mft)

def _records(image):
    """Every record slot of the image's file table, as read from the volume."""
    with open(image, "rb") as f:
        vol = ntfs.Volume(f)
        run_list, size = ntfs._mft_runs(vol)
        return vol, [r for i in range(size // vol.record_size) if (r := ntfs._read_record(vol, run_list, i))]


def _python_parse(vol, records, first=0):
    nodes: dict = {}
    pending: dict = {}
    try:
        for k, raw in enumerate(records):
            ntfs._parse(vol, raw, first + k, nodes, pending)
    except Exception:   # noqa: BLE001 - a record that runs past its end: both parsers must refuse it
        return "error"
    for base, size in pending.items():
        if base in nodes and not nodes[base].is_dir and not nodes[base].size:
            nodes[base].size = size
    return [(i, n.name, n.parent, n.is_dir, n.size, n.mtime, n.attrs) for i, n in nodes.items()]


def _native_parse(vol, records, first=0):
    p = ntfs._native.Parser(vol.record_size, vol.sector)
    try:
        p.feed(b"".join(records), first)
    except ValueError:
        return "error"
    return [tuple(t) for t in p.finish()]


native = pytest.mark.skipif(ntfs._native is None and not os.environ.get("WICK_REQUIRE_NATIVE"),
                            reason="the native parser isn't built (native/mft)")


def test_the_native_parser_is_built_where_ci_needs_it():
    if os.environ.get("WICK_REQUIRE_NATIVE"):
        assert ntfs._native is not None, "wick_mft isn't installed (build native/mft)"


@native
def test_the_native_parser_reads_the_volume_the_same(image, monkeypatch):
    with open(image, "rb") as f:
        fast = ntfs.read_tree(f, chunk_records=7)        # (chunks that split the table unevenly)
    monkeypatch.setattr(ntfs, "_native", None)
    with open(image, "rb") as f:
        slow = ntfs.read_tree(f)
    assert fast.nodes == slow.nodes
    assert len(fast.nodes) > 30


@native
def test_the_native_parser_agrees_on_damaged_records(image):
    """Each record with bytes changed at random (offsets, lengths, names, fixups): the same answer, or both
    refuse it."""
    import random

    vol, records = _records(image)
    assert _native_parse(vol, records) == _python_parse(vol, records)
    rng = random.Random(1234)
    used = [r for r in records if r[:4] == b"FILE"]
    for _ in range(4000):
        raw = bytearray(rng.choice(used))
        for _ in range(rng.choice((1, 2, 4, 16))):
            at = rng.choice((rng.randrange(len(raw)), rng.randrange(0x14, 0x30), rng.randrange(0x38, 0x200)))
            raw[at] = rng.randrange(256) if rng.random() < 0.7 else rng.choice((0, 0xFF, 0x80, 0x30, 0x10, 0x01))
        index = rng.choice((ntfs.ROOT, rng.randrange(1000)))
        want = _python_parse(vol, [bytes(raw)], index)
        assert _native_parse(vol, [bytes(raw)], index) == want, (index, bytes(raw).hex())



@native
def test_both_parsers_refuse_an_attribute_cut_off_by_the_records_end(image):
    vol, records = _records(image)
    raw = bytearray(next(r for r in records if r[:4] == b"FILE"))
    end = vol.record_size - 16
    raw[0x14:0x16] = end.to_bytes(2, "little")                    # the first attribute: the record's last 16 bytes
    raw[end:end + 10] = (0x80).to_bytes(4, "little") + (16).to_bytes(4, "little") + bytes([1, 0])   # non-resident
    assert _python_parse(vol, [bytes(raw)]) == "error"
    assert _native_parse(vol, [bytes(raw)]) == "error"


@native
def test_the_native_parser_decodes_names_like_python():
    from wick_mft import _utf16_for_tests as utf16

    for raw in (b"a\x00b\x00", b"\x00\xd8", b"\x00\xd8a", b"\x00\xdca\x00", b"\x00\xd8\x00\xdc", b"\x00\xd8a\x00b",
                b"a", b"", b"\x3d\xd8\x00\xde", b"\x3d\xd8\x3d\xd8\x00\xde", b"\x00\xdc\x00"):
        assert utf16(raw) == raw.decode("utf-16-le", "replace"), raw
