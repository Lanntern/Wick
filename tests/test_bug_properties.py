"""Every bug fixed so far that can be stated as a property, checked with generated inputs (Hypothesis).

Each test names the bug it guards against (the PR or commit that fixed it). The bugs left out need Windows,
a GPU, a real desktop, or are about CI and packaging; tests/test_invariants.py covers placing and undoing results
exhaustively.
"""

from __future__ import annotations

import math
import os
import re
import shutil
import struct
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import pytest
from hypothesis import HealthCheck, assume, example, given, settings
from hypothesis import strategies as st
from hypothesis.stateful import Bundle, RuleBasedStateMachine, invariant, rule

from wick import chunked, engine, formats, index, journal, jpegparts, motionphoto, tools, trash_restore, walk
from wick.cleanup import actions, game_results
from wick.plan import Plan
from wick.scanner import FileEntry
from wick.settings import Settings

SCALE = int(os.environ.get("WICK_PROPERTY_SCALE", "1"))      # more examples for a deeper search (e.g. 20)
FS = settings(max_examples=60 * SCALE, deadline=None, suppress_health_check=[HealthCheck.too_slow])
FAST = settings(max_examples=300 * SCALE, deadline=None)


@contextmanager
def scratch():
    d = Path(tempfile.mkdtemp(prefix="wick-prop-"))
    try:
        yield d
    finally:
        shutil.rmtree(d, ignore_errors=True)


# ---------------------------------------------------------------- folder walks (#32: a junction loop walked twice)

@st.composite
def trees(draw):
    """Folders (as paths of indexes from the root) and links between them, back up included."""
    dirs = [()]
    for _ in range(draw(st.integers(0, 12))):
        parent = draw(st.sampled_from(dirs))
        dirs.append((*parent, len(dirs)))
    links = draw(st.lists(st.tuples(st.sampled_from(dirs), st.sampled_from(dirs)), max_size=8))
    return dirs, links


@FS
@given(trees())
def test_a_walk_lists_each_real_folder_once_and_never_goes_through_a_link(tree):
    dirs, links = tree
    with scratch() as root:
        def where(d):
            return root.joinpath(*(f"d{i}" for i in d)) if d else root

        for d in dirs:
            where(d).mkdir(parents=True, exist_ok=True)
        for n, (at, to) in enumerate(links):
            (where(at) / f"link{n}").symlink_to(where(to), target_is_directory=True)
        got = [f.path for f in walk.folders([root])]
        assert len(got) == len(set(got))
        assert sorted(got) == sorted(where(d) for d in dirs)
        for g in got:                        # (below the root only: macOS's temp folder is under a link itself)
            below = g.relative_to(root).parts
            assert not any(root.joinpath(*below[:i + 1]).is_symlink() for i in range(len(below)))


# ---------------------------------------------------------------- names (#7: the naming race; 6ccad50: unsafe names)

@FS
@given(st.integers(2, 8), st.sampled_from(["photo.webp", "a b.jxl", "x"]))
def test_results_finishing_together_never_get_the_same_name(n, name):
    """photo.png and photo.gif both becoming photo.webp at the same moment: before, both could pick the same free
    name (failing in Replace mode, overwriting in the others)."""
    with scratch() as d:
        target = d / name
        barrier = threading.Barrier(n)

        got: list[Path] = []
        lock = threading.Lock()

        def finish(i):
            barrier.wait(timeout=5)
            with engine._PLACE_LOCK:
                p = engine.unique_path(target)
                p.write_text(str(i))
            with lock:
                got.append(p)

        threads = [threading.Thread(target=finish, args=(i,)) for i in range(n)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert len(set(got)) == n
        assert sorted(p.read_text() for p in got) == sorted(map(str, range(n)))


@FAST
@given(st.text(max_size=40), st.text(st.characters(blacklist_characters="\x00/", blacklist_categories=["Cs"]), max_size=20))
@example("%ext%", "con.nul")
@example("  .", "con")
@example("", "...")
def test_an_output_name_is_always_a_file_name_every_system_takes(template, stem):
    name = engine.output_name(Path(stem + ".png") if stem else Path(".png"), template, now=0)
    assert name
    assert not set(name) & set('<>:"/\\|?*')
    assert all(ord(c) >= 32 for c in name)
    assert name == name.strip(" .")
    assert name.split(".")[0].upper() not in engine._RESERVED


# ---------------------------------------------------------------- the bin (#10: a busy $I record; 6ccad50: the newest)

@FAST
@given(st.text(alphabet=st.characters(blacklist_characters="\x00", blacklist_categories=["Cs"]), min_size=1,
               max_size=200),
       st.integers(0, 2**63 - 1), st.sampled_from([1, 2]))
def test_a_bin_record_reads_back_its_path_and_time(path, filetime, version):
    raw = path.encode("utf-16-le")
    assume(version == 2 or len(raw) < 520)
    head = struct.pack("<qqq", version, 123, filetime)
    data = head + (raw.ljust(520, b"\0") if version == 1 else struct.pack("<I", len(raw) // 2 + 1) + raw + b"\0\0")
    got = trash_restore.parse_windows_info(data)
    assert got is not None and got[0] == path
    assert got[1] == (filetime - 116444736000000000) / 1e7


@FAST
@given(st.binary(max_size=600))
def test_a_damaged_bin_record_is_refused_not_raised(data):
    got = trash_restore.parse_windows_info(data)
    assert got is None or isinstance(got[0], str)


@FAST
@given(st.lists(st.floats(0, 10_000, allow_nan=False), max_size=8), st.floats(1, 10_000, allow_nan=False))
def test_undo_takes_the_bin_item_nearest_its_own_time(times, when):
    items = [trash_restore.TrashedItem(Path("p"), t, Path(str(i)), Path(str(i))) for i, t in enumerate(times)]
    got = trash_restore._closest(items, when)
    window = [i for i in items if when - trash_restore.SLACK <= i.deleted_at <= when + trash_restore.WITHIN]
    if not window:
        assert got is None
    else:
        assert got in window
        assert abs(got.deleted_at - when) == min(abs(i.deleted_at - when) for i in window)


# ---------------------------------------------------------------- duplicates (6ccad50: size alone; keeper gone)

@FAST
@given(st.binary(max_size=300), st.binary(max_size=300))
def test_files_count_as_the_same_only_when_every_byte_is(a, b):
    with scratch() as d:
        (d / "a").write_bytes(a)
        (d / "b").write_bytes(b)
        assert actions._same_contents(d / "a", d / "b") == (a == b)


@FS
@given(st.binary(min_size=1, max_size=64), st.data())
def test_an_edit_keeping_size_and_modified_time_is_still_seen(data, draw):
    """(Windows CI: filecmp's cache answered by size and modified time, so a same-size edit within the clock's
    granularity came back "same".)"""
    i = draw.draw(st.integers(0, len(data) - 1))
    edited = bytearray(data)
    edited[i] ^= 0xFF
    with scratch() as d:
        keep, dup = d / "keep.bin", d / "dup.bin"
        keep.write_bytes(data)
        dup.write_bytes(data)
        st_ = os.stat(dup)
        assert actions._same_contents(keep, dup)
        dup.write_bytes(bytes(edited))
        os.utime(dup, ns=(st_.st_atime_ns, st_.st_mtime_ns))
        assert not actions._same_contents(keep, dup)


@FS
@given(st.binary(min_size=1, max_size=64), st.data())
def test_a_duplicate_edited_to_the_same_size_is_never_linked(data, draw):
    i = draw.draw(st.integers(0, len(data) - 1))
    edited = bytearray(data)
    edited[i] ^= draw.draw(st.integers(1, 255))
    with scratch() as d:
        keep, dup = d / "keep.bin", d / "dup.bin"
        keep.write_bytes(data)
        dup.write_bytes(bytes(edited))
        assert not actions._same_contents(keep, dup)


# ---------------------------------------------------------------- the journal (6ccad50: void and amend)

class JournalModel(RuleBasedStateMachine):
    """Any sequence of add / void / amend reads back from disk as the same live records, in order."""

    recs = Bundle("recs")

    def __init__(self):
        super().__init__()
        self.dir = Path(tempfile.mkdtemp(prefix="wick-journal-"))
        self.saved = journal.runs_dir
        journal.runs_dir = lambda: self.dir
        self.enabled, journal.ENABLED = journal.ENABLED, True
        self.w = journal.RunWriter(self.dir, {})
        self.model: list[journal.FileRecord] = []

    @rule(target=recs, name=st.sampled_from("abc"), mode=st.sampled_from(["replace", "copy", "deleted"]))
    def add(self, name, mode):
        r = journal.FileRecord(original=str(self.dir / name), output=str(self.dir / f"{name}.out"),
                               original_size=1, output_size=1, kind="png", method="m", reversible=False,
                               trashed_at=0.0, mode=mode)
        self.w.add(r)
        self.model.append(r)
        return r

    @rule(r=recs)
    def void(self, r):
        if any(m is r for m in self.model):
            self.w.void(r)
            self.model = [m for m in self.model if m is not r]

    @rule(r=recs, to=st.text(alphabet="xyz/", max_size=5))
    def amend(self, r, to):
        if any(m is r for m in self.model):
            self.w.amend(r, mode="moved", moved_to=to)

    @invariant()
    def reads_back(self):
        if not hasattr(self, "w"):
            return
        assert [(f.original, f.mode, f.moved_to) for f in self.w.run.files] == \
            [(m.original, m.mode, m.moved_to) for m in self.model]
        run = journal.load_run(self.w.path)
        assert run is not None
        assert [(f.original, f.mode, f.moved_to) for f in run.files] == \
            [(m.original, m.mode, m.moved_to) for m in self.model]

    def teardown(self):
        self.w.close()
        journal.runs_dir = self.saved
        journal.ENABLED = self.enabled
        shutil.rmtree(self.dir, ignore_errors=True)


JournalModel.TestCase.settings = settings(max_examples=40 * SCALE, stateful_step_count=15, deadline=None)
test_journal_reads_back_what_was_written = JournalModel.TestCase


# ---------------------------------------------------------------- the file-details cache (#31: pruned while in use)

@FS
@given(st.lists(st.tuples(st.integers(0, 4), st.integers(1, 400)), min_size=1, max_size=12),
       st.integers(40, 365))
def test_a_file_still_being_scanned_is_never_pruned_from_the_cache(scans, max_age):
    """Each step: ``days`` later, file ``n`` is found again in a scan. Files seen within ``max_age`` days of the
    end survive a prune."""
    now = [1_000_000_000.0]
    real_time = time.time
    with scratch() as d:
        old_env = os.environ.get("WICK_DATA_DIR")
        os.environ["WICK_DATA_DIR"] = str(d)
        index._state.conn, index._state.enabled = None, True
        index._stale.clear()
        index.time.time = lambda: now[0]
        try:
            files = [d / f"f{n}.png" for n in range(5)]
            index.store([(p, 1, 1.0, "png", None) for p in files])
            last_seen = {p: now[0] for p in files}
            for n, days in scans:
                now[0] += days * 86400
                index.lookup(files[n], 1, 1.0, "png")
                index.refresh_seen()
                last_seen[files[n]] = now[0]
            index.prune(max_age)
            kept = {Path(k) for (k,) in index._db().execute("SELECT path FROM files")}
            for p, seen in last_seen.items():
                if now[0] - seen <= (max_age - 31) * 86400:     # (dates are refreshed once a month)
                    assert Path(os.path.normcase(str(p))) in kept, (p, (now[0] - seen) / 86400)
        finally:
            index.time.time = real_time
            if index._state.conn is not None:
                index._state.conn.close()
            index._state.conn = None
            if old_env is None:
                os.environ.pop("WICK_DATA_DIR", None)
            else:
                os.environ["WICK_DATA_DIR"] = old_env


# ---------------------------------------------------------------- video parts (#7: dropped frames, drift)

@FAST
@given(st.floats(0.5, 4 * 3600, allow_nan=False), st.sampled_from([23.976, 24, 25, 29.97, 30, 50, 59.94, 60]),
       st.lists(st.integers(1, 10**6), max_size=40))
def test_video_parts_start_at_zero_and_cover_the_video_in_order(duration, fps, cut_frames):
    cuts = sorted({f / fps for f in cut_frames if f / fps < duration})
    parts = chunked.plan_parts(duration, fps, cuts)
    starts = [a for a, _ in parts]
    assert starts[0] == 0.0
    assert all(a < b for a, b in zip(starts, starts[1:], strict=False))
    assert all(b == c for (_, b), (c, _) in zip(parts, parts[1:], strict=False))     # joined end to start
    assert parts[-1][1] == 0.0 and starts[-1] < duration
    for a in starts[1:]:                     # every boundary falls halfway between two frames
        assert math.isclose(a * fps % 1, 0.5, abs_tol=1e-6)
    assert len(parts) <= chunked.MAX_PARTS * 2


# ---------------------------------------------------------------- the decode check (#24: a good HEVC encode rejected)

@FAST
@given(st.lists(st.from_regex(r"\[[a-z]{3,5} @ 0x[0-9a-f]{6,12}\] [a-z ]{3,20} \d{1,6}", fullmatch=True),
                min_size=1, max_size=5), st.data())
def test_messages_the_original_gives_too_are_recognised_whatever_their_numbers(msgs, data):
    """The same message from the original, with other addresses and timestamps, counts as the same."""
    def renumber(m):
        head, _, rest = m.partition("] ")
        return re.sub(r"0x[0-9a-f]+", lambda _: hex(data.draw(st.integers(0, 2**48))), head) + "] " + \
            re.sub(r"\d+", lambda _: str(data.draw(st.integers(0, 99999))), rest)
    source = [renumber(m) for m in msgs]
    from wick.video import _normalized

    assert set(map(_normalized, msgs)) <= set(map(_normalized, source))


# ---------------------------------------------------------------- JPEG extras (#29: Ultra HDR lost, Samsung skipped)

def _segment(marker: int, body: bytes) -> bytes:
    return bytes([0xFF, marker]) + struct.pack(">H", len(body) + 2) + body


def _mpf_segment(sizes_offsets: list[tuple[int, int]], endian: str) -> bytes:
    n = len(sizes_offsets)
    e = "<" if endian == "II" else ">"
    ifd = struct.pack(e + "H", 1) + struct.pack(e + "HHII", 0xB002, 7, 16 * n, 8 + 2 + 12 + 4) + b"\0\0\0\0"
    entries = b"".join(struct.pack(e + "IIIHH", (0x020000 if i == 0 else 0x020002), s, o, 0, 0)
                       for i, (s, o) in enumerate(sizes_offsets))
    tiff = endian.encode() + struct.pack(e + "HI", 42, 8) + ifd + entries
    return _segment(0xE2, b"MPF\0" + tiff)


def _picture(scan: bytes, extra_segments: bytes = b"") -> bytes:
    scan = scan.replace(b"\xff", b"\xff\x00")                     # (stuffed, as in real entropy-coded data)
    return b"\xff\xd8" + extra_segments + _segment(0xDB, b"\0" * 65) + _segment(0xDA, b"\x01\x01\0\0\x3f\0") + \
        scan + b"\xff\xd9"


@st.composite
def mpf_jpegs(draw):
    """A main picture with an MPF index and extra pictures after it (as written by phones)."""
    endian = draw(st.sampled_from(["II", "MM"]))
    extras = [_picture(draw(st.binary(min_size=1, max_size=60))) for _ in range(draw(st.integers(1, 3)))]
    main_scan = draw(st.binary(min_size=1, max_size=200))

    def build(scan):
        for _ in range(2):            # (the index's own size doesn't depend on its values)
            placeholder = _mpf_segment([(0, 0)] * (1 + len(extras)), endian)
            main = _picture(scan, placeholder)
            base = 2 + 4 + 4                       # SOI, segment header, "MPF\0"
            offsets, at = [], len(main)
            for x in extras:
                offsets.append((len(x), at - base))
                at += len(x)
            main = _picture(scan, _mpf_segment([(len(main), 0), *offsets], endian))
        return main
    return build(main_scan), extras, build(draw(st.binary(min_size=1, max_size=400)))


@FAST
@given(mpf_jpegs())
def test_extra_pictures_survive_a_rewritten_main_picture_where_the_index_says(case):
    main, extras, new_main = case
    original = main + b"".join(extras)
    assert jpegparts.primary_end(original) == len(main)
    out = jpegparts.rejoin(new_main, original)
    base, _endian, entries = jpegparts._mpf(out)
    assert entries[0][1] == len(new_main)
    for (_t, size, offset, _r), x in zip(entries[1:], extras, strict=True):
        assert out[base + offset:base + offset + size] == x


@FAST
@given(st.binary(max_size=2000))
def test_finding_the_main_pictures_end_never_fails_on_damaged_data(data):
    for d in (data, b"\xff\xd8" + data):
        assert 0 <= jpegparts.primary_end(d) <= len(d)
        jpegparts.kind(d)
        jpegparts.segments(d)


@FS
@given(st.binary(max_size=3000), st.sampled_from([b"SEFT", b"SEFH....SEFT", b""]))
def test_a_samsung_trailer_alone_isnt_a_motion_photo(body, trailer):
    """Many ordinary Samsung photos end with a SEFT trailer; only "MotionPhoto_Data" marks a clip."""
    assume(b"MotionPhoto" not in body and b"MicroVideo" not in body)
    with scratch() as d:
        p = d / "p.jpg"
        p.write_bytes(b"\xff\xd8" + body + trailer)
        assert not formats.has_embedded_video(p)
        assert motionphoto.clip_length(p.read_bytes()) == 0


@FAST
@given(st.binary(max_size=2000), st.integers(0, 10**7))
def test_a_clip_length_is_believed_only_when_it_points_at_an_mp4(data, length):
    xmp = f'<Container:Item Item:Semantic="MotionPhoto" Item:Length="{length}"/>'.encode()
    blob = b"\xff\xd8" + xmp + data
    got = motionphoto.clip_length(blob)
    assert got == 0 or (got == length and blob[len(blob) - got + 4:len(blob) - got + 8] == b"ftyp")


# ---------------------------------------------------------------- small things that were wrong once

@FAST
@given(st.integers(0, 10**9), st.sampled_from(["file", "copy", "item"]))
def test_counts_read_1_file_and_n_files(n, word):           # (#31: "file(s)")
    got = formats.plural(n, word)
    assert got == (f"1 {word}" if n == 1 else f"{n:,} {word}s")


@FAST
@given(st.text(max_size=60))
@example("http://example.com/x")
@example("file:///etc/passwd")
@example("HTTPS://example.com")
def test_downloads_take_only_https_addresses(url):          # (#37: any scheme was fetched)
    if url.lower().startswith("https://"):
        assert tools.https_url(url) == url
    else:
        with pytest.raises(ValueError):
            tools.https_url(url)


@FS
@given(st.lists(st.tuples(st.from_regex(r"[A-Za-z0-9 ]{1,12}", fullmatch=True), st.integers(1, 10**7)),
                max_size=4),
       st.from_regex(r"[A-Za-z0-9 ]{1,12}", fullmatch=True), st.booleans(), st.binary(max_size=200))
def test_a_steam_folder_gets_the_id_its_manifest_names_or_none(apps, folder, under_common, junk):
    """(#37: a folder with no Steam id looked up results under None.) Never a guess, never an error."""
    folder = folder.strip() or "x"
    with scratch() as d:
        lib = d / "steamapps"
        game = lib / ("common" if under_common else "other") / folder
        game.mkdir(parents=True)
        for i, (name, appid) in enumerate(apps):
            (lib / f"appmanifest_{i}.acf").write_text(f'"AppState"\n{{\n"appid" "{appid}"\n"installdir" "{name}"\n}}')
        (lib / "appmanifest_junk.acf").write_bytes(junk)
        got = game_results.steam_id(game)
        want = [a for n, a in apps if n.casefold() == folder.casefold()]
        if not under_common or not want:
            assert got is None or (under_common and got in [a for _n, a in apps])
        else:
            assert got in want


@FAST
@given(st.lists(st.sampled_from(["page 1.png", "page 12.jpg", "page 3.pdf", "notes.txt", "page.png", "page 2.png.bak",
                                 "Page 4.png"]), unique=True, max_size=7))
def test_undoing_a_folder_of_pages_removes_only_the_pages_it_made(names):   # (bcc4ec2: left behind)
    with scratch() as d:
        folder = d / "doc pages"
        folder.mkdir()
        for n in names:
            (folder / n).write_text(n)
        engine._remove_made_folder(folder)
        made = {n for n in names if engine._MADE.match(n)}
        left = set(os.listdir(folder)) if folder.exists() else set()
        assert left == set(names) - made
        assert folder.exists() == bool(left)


@FS
@given(st.lists(st.sampled_from(["ok", "fails", "raises"]), min_size=1, max_size=8))
def test_one_files_undo_error_never_stops_the_rest(outcomes):   # (bcc4ec2)
    recs = [journal.FileRecord(original=f"/x/{i}", output=f"/x/{i}.o", original_size=1, output_size=1, kind="png",
                               method="m", reversible=False, trashed_at=0.0, mode="copy") for i in outcomes]
    for i, r in enumerate(recs):
        r.original = f"/x/{i}"
    run = journal.Run("r", 0.0, "/x", {}, files=recs)
    tried = []

    def undo(run_id, rec):
        k = int(rec.original.rsplit("/", 1)[1])
        tried.append(k)
        if outcomes[k] == "raises":
            raise RuntimeError("boom")
        return outcomes[k] == "ok", outcomes[k]

    saved = journal.get_run, engine.undo_record
    journal.get_run, engine.undo_record = (lambda _id: run), undo
    try:
        ok, failed = engine.undo_run("r")
    finally:
        journal.get_run, engine.undo_record = saved
    assert tried == list(range(len(outcomes)))
    assert ok == outcomes.count("ok") and failed == len(outcomes) - ok


def _job(d: Path, n: int, processor):
    old_env = os.environ.get("WICK_DATA_DIR")
    os.environ["WICK_DATA_DIR"] = str(d)
    try:
        items = [(FileEntry(d / f"{i}.png", 1000 - i, "png", 0.0, d), Plan(True, "x", ".webp")) for i in range(n)]
        s = Settings()
        workers = engine.schedule(s, [e.path for e, _ in items], True, False).image_workers
        return engine.run_job(items, s, d, processor=processor), workers
    finally:
        if old_env is None:
            os.environ.pop("WICK_DATA_DIR", None)
        else:
            os.environ["WICK_DATA_DIR"] = old_env


@FS
@given(st.lists(st.sampled_from([engine.DONE, engine.FAILED, engine.SKIPPED]), min_size=1, max_size=12))
def test_every_file_of_a_job_gets_exactly_one_result(outcomes):
    with scratch() as d:
        calls: list[int] = []

        def processor(entry, plan, s, writer, cancel, progress):
            k = int(entry.path.stem)
            calls.append(k)
            return engine.FileResult(entry, outcomes[k], "")

        ((results, _), _w) = _job(d, len(outcomes), processor)
        assert sorted(calls) == list(range(len(outcomes)))
        assert sorted((int(r.entry.path.stem), r.status) for r in results) == list(enumerate(outcomes))


@FS
@given(st.integers(2, 30))
def test_a_job_that_breaks_starts_no_more_files(n):
    """(bcc4ec2: an exception in a worker let every queued file run to the end first.) The biggest file starts
    first and breaks; the others wait until the job has noticed. None of the queued files is processed."""
    with scratch() as d:
        calls: list[int] = []

        def processor(entry, plan, s, writer, cancel, progress):
            k = int(entry.path.stem)
            calls.append(k)
            if k == 0:
                raise RuntimeError("unexpected")
            assert cancel.wait(10), "the job never noticed the failure"
            return engine.FileResult(entry, engine.CANCELLED, "")

        with pytest.raises(RuntimeError):
            _job(d, n, processor)
        workers = engine.schedule(Settings(), [d / f"{i}.png" for i in range(n)], True, False).image_workers
        assert len(calls) == len(set(calls)) <= workers


@FS
@given(st.binary(max_size=64), st.sampled_from([".jpg", ".png", ".pdf", ".zip", ".mp4", ".docx", ".gif", ".webp"]))
def test_the_type_sniffer_never_fails_on_odd_contents(data, ext):     # (#11: one file ended the whole scan)
    with scratch() as d:
        p = d / f"f{ext}"
        p.write_bytes(data)
        got = formats.wrong_extension(p)
        assert got is None or (got.startswith(".") and got != ext)


@FAST
@given(st.sampled_from(["png", engine.VIDEO]), st.booleans(), st.integers(0, 60), st.integers(0, 4),
       st.integers(0, 8), st.booleans(), st.integers(1, 10**6), st.integers(0, 2 * 10**6))
def test_a_kept_result_is_smaller_unless_saved_as(kind, save_as, pct, kb, fit, require, old, new):
    s = Settings(min_savings_pct=pct, min_savings_kb=kb, fit_under_kb=fit, require_savings=require)
    plan = Plan(True, dest=Path("x")) if save_as else Plan(True)
    kept = not engine._not_worth_keeping(FileEntry(Path("f"), old, kind, 0.0, Path(".")), plan, s, old, new)
    if kept and new >= old:
        assert save_as and not (kind == engine.VIDEO and require)


@FAST
@given(st.integers(0, 6), st.sampled_from([32, 33, None]))
def test_a_bin_record_in_use_for_a_moment_is_read_again(busy_times, winerror):
    """(#10: a record an antivirus had open for a moment was taken for gone: undo said the bin was emptied.)"""
    data = struct.pack("<qqq", 2, 1, 116444736000000000) + struct.pack("<I", 2) + "a".encode("utf-16-le") + b"\0\0"
    tries = [0]
    real_open, real_sleep = open, trash_restore.time.sleep

    def fake_open(path, mode="r", *a, **k):
        if path == "rec" and tries[0] < busy_times:
            tries[0] += 1
            e = PermissionError("in use")
            e.winerror = winerror
            raise e
        return real_open(path, mode, *a, **k) if path != "rec" else __import__("io").BytesIO(data)

    trash_restore.time.sleep = lambda _s: None
    import builtins
    builtins.open, saved = fake_open, builtins.open
    try:
        got = trash_restore._read_windows_info("rec")
    finally:
        builtins.open = saved
        trash_restore.time.sleep = real_sleep
    if busy_times < 5:
        assert got == ("a", 0.0)
    else:
        assert got is None


_SETTING_VALUES = {bool: st.booleans(), int: st.integers(-2**31, 2**31 - 1),
                   float: st.floats(allow_nan=False, allow_infinity=False, width=64),
                   str: st.text(alphabet=st.characters(blacklist_categories=["Cs"], blacklist_characters="\x00"),
                                max_size=30)}


@FS
@given(st.sampled_from(list(_SETTING_VALUES)).flatmap(lambda t: st.tuples(st.just(t), _SETTING_VALUES[t])),
       st.one_of(*_SETTING_VALUES.values(), st.lists(st.text(max_size=4), max_size=3)))
def test_a_setting_reads_back_as_written_and_as_its_type_whatever_is_stored(typed, junk):
    """(#37: Qt turned an unreadable value into 0, or "abc" into True.)"""
    pytest.importorskip("PySide6")
    from PySide6.QtCore import QSettings

    from wick.gui.prefs import stored

    kind, value = typed
    default = kind()
    with scratch() as d:
        qs = QSettings(str(d / "s.ini"), QSettings.Format.IniFormat)
        qs.setValue("k", value)
        qs.setValue("junk", junk)
        qs.sync()
        again = QSettings(str(d / "s.ini"), QSettings.Format.IniFormat)
        got = stored(again, "k", default)
        assert type(got) is kind
        assert got == value
        assert type(stored(again, "junk", default)) is kind


_JSON = st.recursive(st.none() | st.booleans() | st.integers() | st.floats(allow_nan=False) | st.text(max_size=8),
                     lambda inner: st.lists(inner, max_size=3) | st.dictionaries(st.text(max_size=8), inner, max_size=3),
                     max_leaves=8)


@settings(max_examples=300, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(st.fixed_dictionaries({"jsonrpc": st.just("2.0")}, optional={
    "id": _JSON, "method": st.sampled_from(["notifications/cancelled", "initialize", "tools/call", "ping", "x"]) | _JSON,
    "params": _JSON}))
@example({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": [1]})     # (a list where an object goes)
@example({"jsonrpc": "2.0", "id": [1]})                                             # (a response with a list as its id)
@example({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "list_history", "_meta": "x"}})
def test_no_message_stops_the_mcp_server(tmp_path, message):
    """A client is a program reading untrusted text (a web page, a file) into its requests: whatever arrives, the
    server answers or ignores it and keeps serving, instead of a stray type in one field ending the connection."""
    import io

    from wick.mcp_server import Server

    out = io.BytesIO()
    server = Server([str(tmp_path)], confirm=lambda _text: False, out=out)
    server.handle(message)
    for t in getattr(server, "_threads", []):
        t.join(5)
    server.handle({"jsonrpc": "2.0", "id": 99, "method": "ping"})                 # still serving
    assert b'"id":99' in out.getvalue()
