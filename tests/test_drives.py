"""Spinning drives are read one file at a time; duplicates are hashed in parallel elsewhere (wick/drives.py)."""

import random
import threading
from pathlib import Path

from wick import drives
from wick.cleanup import duplicates, similar


def test_one_reader_when_any_file_is_on_a_spinning_drive(tmp_path, monkeypatch):
    a, b = tmp_path / "a", tmp_path / "b"
    a.write_bytes(b"x")
    b.write_bytes(b"y")
    monkeypatch.setattr(drives, "spinning", lambda p: False)
    assert drives.readers([a, b], 4) == 4
    monkeypatch.setattr(drives, "spinning", lambda p: True)
    assert drives.readers([a, b], 4) == 1
    assert drives.readers([tmp_path / "missing"], 4) == 4              # (unreadable: no change)
    assert drives.spinning(tmp_path) in (True, False)                  # (asks the real system without failing)


def test_duplicates_found_the_same_way_in_parallel(tmp_path, monkeypatch):
    for i in range(6):
        (tmp_path / f"same{i}.bin").write_bytes(b"A" * 300_000)
    (tmp_path / "other.bin").write_bytes(b"A" * 299_999 + b"B")      # same size, differs at the end
    for readers in (1, 4):
        monkeypatch.setattr(drives, "readers", lambda paths, n, r=readers: r)
        result = duplicates.find_duplicates([tmp_path], min_size=1)
        dupes = {Path(c.path).name for c in result.items}
        assert len(result.items) == 5 and "other.bin" not in dupes


def test_blake3_is_used_when_installed():
    h = duplicates._hasher()
    h.update(b"wick")
    assert len(h.digest()) == 32


def test_a_stopped_scan_finds_nothing(tmp_path, monkeypatch):
    for name in "ab":
        (tmp_path / name).write_bytes(b"x" * 10)
    stop = threading.Event()
    monkeypatch.setattr(duplicates, "_distinct_data", lambda groups: (stop.set(), groups)[1])
    result = duplicates.find_duplicates([tmp_path], min_size=1, cancel=stop)
    assert result.cancelled and not result.items


def test_duplicates_of_every_size_are_told_apart(tmp_path):
    edge = duplicates.PARTIAL
    for size in (10, edge, 2 * edge, 2 * edge + 2, 5 * edge):
        data = bytearray(random.Random(size).randbytes(size))
        for name in "ab":
            (tmp_path / f"{size}{name}").write_bytes(data)
        data[size // 2] ^= 1                                # (differs in the middle only)
        (tmp_path / f"{size}-other").write_bytes(data)
    found = duplicates.find_duplicates([tmp_path], min_size=1).items
    assert len(found) == 5 and all(str(c.path)[:-1] == str(c.keeper)[:-1] for c in found)


def test_look_alike_pairs_are_the_ones_comparing_every_photo_finds():
    rnd = random.Random(3)
    hashes = [rnd.getrandbits(64) for _ in range(40)]
    for h in hashes[:]:
        hashes += [h ^ (1 << rnd.randrange(64)), h ^ sum(1 << b for b in rnd.sample(range(64), 3)), h ^ 0xF000F]
    hashes += [hashes[0]] * 5
    ratios = [rnd.choice([1.5, 1.33]) for _ in hashes]
    want = {(i, j) for i in range(len(hashes)) for j in range(i + 1, len(hashes))
            if (hashes[i] ^ hashes[j]).bit_count() <= 3 and ratios[i] == ratios[j]}
    assert set(similar._close_pairs(hashes, ratios, 3, None)) == want and want
    assert similar._close_pairs([], [], 3, None) == similar._close_pairs([1], [1.0], 3, None) == []
