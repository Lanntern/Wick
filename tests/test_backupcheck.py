"""Check a Backup: nothing that isn't safely in the backup may be called safe."""

import os
import random
import shutil
import sys
import threading

import pytest

from wick.cleanup import backupcheck


def _write(path, data: bytes | str = b"x", when: float | None = None):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data.encode() if isinstance(data, str) else data)
    if when is not None:
        os.utime(path, (when, when))
    return path


@pytest.fixture
def both(tmp_path):
    a, b = tmp_path / "Photos", tmp_path / "drive" / "Backup"
    for i in range(6):
        _write(a / f"trip/{i}.jpg", f"photo {i}", 1_700_000_000 + i)
    shutil.copytree(a, b)
    return a, b


def _found(result) -> dict[str, str]:
    return {c.path.name: c.detail for c in result.items}


@pytest.mark.parametrize("contents", [True, False])
def test_a_complete_backup(both, contents):
    a, b = both
    got = backupcheck.check([a], b, contents)
    assert not got.items and got.notes[0].startswith("All 6 files are in the backup")
    assert "same drive" in " ".join(got.notes)


def test_what_is_missing_different_or_damaged(both):
    a, b = both
    (b / "trip/0.jpg").unlink()
    _write(b / "trip/1.jpg", "an older photo", 1_600_000_000)
    _write(b / "trip/2.jpg", "phot0 2", (a / "trip/2.jpg").stat().st_mtime)      # one letter off: same size and date
    got = _found(backupcheck.check([a], b))
    assert got == {"0.jpg": "Not in the backup", "1.jpg": "The backup has an older version",
                   "2.jpg": "Different in the backup, though changed at the same time: one of them may be damaged"}
    quick = _found(backupcheck.check([a], b, contents=False))
    assert set(quick) == {"0.jpg", "1.jpg"}              # (why "Read every file" is on unless you turn it off)


def test_a_copy_counts_wherever_it_is(tmp_path, both):
    a, b = both
    moved = tmp_path / "elsewhere"
    (b / "trip/0.jpg").rename(b / "renamed.jpg")
    shutil.copytree(a, moved / "2024" / "Photos")
    assert not backupcheck.check([a], b).items
    assert not backupcheck.check([a], moved).items and not backupcheck.check([a], moved, contents=False).items


def test_a_date_alone_isnt_a_difference(both):
    a, b = both
    os.utime(b / "trip/3.jpg", (1, 1))
    assert not backupcheck.check([a], b, contents=False).items


def test_a_folder_that_isnt_there_at_all_is_one_row(both):
    a, b = both
    for i in range(40):
        _write(a / f"new/sub{i % 4}/{i}.txt", f"note {i}")
    items = backupcheck.check([a], b).items
    assert [(c.path, c.is_dir) for c in items] == [(a / "new", True)] and "None of its 40 files" in items[0].detail
    shutil.copytree(a / "new/sub0", b / "new/sub0")
    assert {c.path.name for c in backupcheck.check([a], b).items} == {"sub1", "sub2", "sub3"}


def test_hidden_files_and_libraries_are_checked_too(both):
    """The other tools leave them out; here that would call a folder safe to delete that isn't."""
    a, b = both
    _write(a / ".settings", "mine")
    _write(a / "My.photoslibrary/originals/1.heic", "picture")
    _write(a / "app/tool.exe", "program")
    _write(a / "Thumbs.db")
    got = backupcheck.check([a], b)
    assert {".settings", "1.heic", "tool.exe"} == set(_found(got))


@pytest.mark.skipif(sys.platform == "win32" or not hasattr(os, "geteuid") or os.geteuid() == 0, reason="needs file permissions")
def test_what_cant_be_read_is_said(both):
    a, b = both
    (a / "trip/0.jpg").chmod(0)
    _write(a / "locked/1.txt")
    (a / "locked").chmod(0)
    try:
        got = backupcheck.check([a], b)
        assert set(_found(got)) == {"0.jpg", "locked"} and not got.notes[0].startswith("All")
    finally:
        (a / "locked").chmod(0o700)


@pytest.mark.parametrize("side", ["original", "copy"])
def test_a_read_error_is_never_called_safe(both, monkeypatch, side):
    a, b = both
    bad = (a if side == "original" else b) / "trip/4.jpg"
    real = backupcheck._checksum

    def checksum(path, cancel):
        if path == bad:
            raise OSError("I/O error")
        return real(path, cancel)

    monkeypatch.setattr(backupcheck, "_checksum", checksum)
    got = backupcheck.check([a], b)
    assert set(_found(got)) == {"4.jpg"} and "can't be read" in _found(got)["4.jpg"].lower()
    assert got.notes[0].startswith("5 of 6")


def test_files_only_in_the_cloud_arent_downloaded_or_called_safe(both, monkeypatch):
    a, b = both
    ino = (a / "trip/5.jpg").stat().st_ino
    monkeypatch.setattr(backupcheck, "cloud_only", lambda st: st.st_ino == ino and ino != 0)
    if sys.platform == "win32":
        pytest.skip("(a listing has no file numbers there)")
    assert "Only in the cloud" in _found(backupcheck.check([a], b))["5.jpg"]


def test_a_file_is_no_backup_of_itself(both):
    a, b = both
    (b / "trip/0.jpg").unlink()
    os.link(a / "trip/0.jpg", b / "trip/0.jpg")
    for contents in (True, False):
        assert "not a copy" in _found(backupcheck.check([a], b, contents))["0.jpg"]


def test_folders_that_cant_be_compared_are_refused(both, tmp_path):
    a, b = both
    for originals, backup in (([a], a), ([a / "trip"], a), ([a], tmp_path / "unplugged"), ([tmp_path / "gone"], b)):
        with pytest.raises(backupcheck.NoBackup):
            backupcheck.check(originals, backup)


def test_a_backup_inside_the_originals_isnt_checked_against_itself(both):
    a, _b = both
    shutil.copytree(a / "trip", a / "Backup/trip")
    got = backupcheck.check([a], a / "Backup")
    assert not got.items and "All 6 files" in got.notes[0]


def test_a_stopped_check_says_nothing_is_certain(both):
    a, b = both
    stop = threading.Event()
    stop.set()
    got = backupcheck.check([a], b, cancel=stop)
    assert got.cancelled and not got.items and "Stopped" in " ".join(got.notes) and "All" not in " ".join(got.notes)


def test_names_written_the_mac_way_match(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    _write(a / "Caf\u00e9.txt", "menu", 1000)
    _write(b / "Cafe\u0301.txt", "another menu", 2000)
    assert _found(backupcheck.check([a], b)) == {"Caf\u00e9.txt": "The backup has a newer version"}


@pytest.mark.parametrize("seed", range(25))
def test_only_what_has_an_identical_copy_is_left_out(tmp_path, seed):
    """Against the plain definition: a file is safe exactly when the backup holds the same bytes somewhere."""
    rng = random.Random(seed)
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    for root in (a, b):
        for _ in range(rng.randrange(1, 14)):
            _write(root / rng.choice(["", "x", "x/y", "z"]) / f"{rng.randrange(5)}.bin",
                   bytes(rng.choices(b"ab", k=rng.randrange(3))), 1000 + rng.randrange(2) * 100)
    there = {p.read_bytes() for p in b.rglob("*") if p.is_file()}
    unsafe = {p for p in a.rglob("*") if p.is_file() and p.read_bytes() not in there}
    listed = set()
    for c in backupcheck.check([a], b).items:
        listed |= {p for p in c.path.rglob("*") if p.is_file()} if c.is_dir else {c.path}
    assert listed == unsafe
