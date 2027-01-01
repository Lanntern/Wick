"""Invariants the code relies on without saying so, checked exhaustively where the space is small.

The core one is placing a result (engine.place_output), made in a job's work folder. Every file-system, journal and
relabelling step it takes can fail
(OSError) or the process can stop there (a crash). Each configuration runs with every subset of up to three failing
steps and with a crash at each step. After every run:
- the original is somewhere on disk, unless it was deleted for good on purpose and the result is in its place;
- a file that Save As overwrote is somewhere on disk too;
- a failure that says "original kept" means the original is at its place, unchanged;
- no live journal record describes a change that didn't happen;
- an original in the bin always has a journal record, so it can be undone;
- a success leaves the result at its destination and exactly the records it should.
Undo gets the same treatment: after a successful placement, undo either finishes or leaves things as they were,
and never loses the original or the result.
"""

from __future__ import annotations

import itertools
import os
import shutil
import threading
import time
import types
from pathlib import Path

import pytest

from wick import engine, journal, ntfs, trash_restore, undo
from wick.cleanup import actions
from wick.plan import Plan
from wick.scanner import FileEntry
from wick.settings import Settings

ORIG, RESULT, OTHER = b"ORIGINAL", b"RESULT", b"OTHER-FILE"
STEPS = 11           # faults go into the first STEPS steps (no configuration takes more)
MAX_FAULTS = 3


class Crash(BaseException):
    """The process stopping at this step."""


class Faults:
    def __init__(self, fail=(), crash=None):
        self.fail, self.crash, self.n, self.log = set(fail), crash, 0, []

    def hit(self, name):
        k = self.n
        self.n += 1
        self.log.append(name)
        if k == self.crash:
            raise Crash(name)
        if k in self.fail:
            raise OSError(f"injected failure in {name}")

    def failed(self, name):
        return any(k < len(self.log) and self.log[k] == name for k in self.fail)


class World:
    """A folder with a bin and a journal whose every step can be made to fail."""

    def __init__(self, root: Path, faults: Faults):
        self.root, self.faults = root, faults
        self.bin = root / "BIN"
        self.bin.mkdir()
        self.items: list[trash_restore.TrashedItem] = []
        self.records: list[journal.FileRecord] = []
        self.undone: list[str] = []

    def replace(self, a, b):
        self.faults.hit("os.replace")
        os.replace(a, b)

    def rename(self, a, b):
        self.faults.hit("os.rename")
        os.rename(a, b)

    def remove(self, p):
        self.faults.hit("os.remove")
        os.remove(p)

    def move(self, a, b):
        self.faults.hit("shutil.move")
        shutil.move(a, b)

    def trash(self, p, size=None):
        self.faults.hit("move_to_trash")
        data = self.bin / f"{len(self.items)}-{Path(p).name}"
        os.rename(p, data)
        self.items.append(trash_restore.TrashedItem(Path(p), time.time(), data, data))

    def find_trashed(self, original, not_before=0.0, bins=None):
        self.faults.hit("find_trashed")
        here = [i for i in self.items if i.original == Path(original) and i.data_path.exists()]
        return trash_restore._closest(here, not_before)

    def restore(self, item):
        self.faults.hit("restore")
        if item.original.exists():
            raise FileExistsError(str(item.original))
        os.rename(item.data_path, item.original)

    def relabel(self, p):
        self.faults.hit("trusted_again")      # (Windows: the worker's result labelled an ordinary file again)

    def mark_undone(self, run_id, original, note):
        self.faults.hit("journal.undo")
        self.undone.append(original)

    def contents(self):
        found: dict[bytes, list[Path]] = {}
        for p in self.root.rglob("*"):
            if p.is_file():
                found.setdefault(p.read_bytes(), []).append(p)
        return found


class Writer:
    """journal.RunWriter's three writes, each of which can fail."""

    def __init__(self, world):
        self.world = world

    def add(self, rec):
        self.world.faults.hit("journal.add")
        self.world.records.append(rec)

    def void(self, rec):
        self.world.faults.hit("journal.void")
        self.world.records = [r for r in self.world.records if r is not rec]

    def amend(self, rec, **fields):
        self.world.faults.hit("journal.amend")
        for k, v in fields.items():
            setattr(rec, k, v)


@pytest.fixture
def patch_world(monkeypatch):
    def apply(world, *, has_bin=True):
        fake_os = types.SimpleNamespace(**{k: getattr(os, k) for k in dir(os) if not k.startswith("__")})
        fake_os.replace, fake_os.rename, fake_os.remove = world.replace, world.rename, world.remove
        fake_shutil = types.SimpleNamespace(**{k: getattr(shutil, k) for k in dir(shutil) if not k.startswith("__")})
        fake_shutil.move = world.move
        for module in (engine, undo):
            monkeypatch.setattr(module, "os", fake_os)
            monkeypatch.setattr(module, "shutil", fake_shutil)
            monkeypatch.setattr(module, "trash_restore",
                                types.SimpleNamespace(find_trashed=world.find_trashed, restore=world.restore))
        monkeypatch.setattr(engine, "move_to_trash", world.trash)
        monkeypatch.setattr(engine, "trash_available", lambda p: has_bin)
        monkeypatch.setattr(engine, "trusted_again", world.relabel)
        monkeypatch.setattr(engine, "notify_shell", lambda **_: None)
        monkeypatch.setattr(engine, "read_zone_mark", lambda p: None)
        monkeypatch.setattr(engine, "write_zone_mark", lambda p, m: None)
        monkeypatch.setattr(engine.journal, "mark_undone", world.mark_undone)
    return apply


def _configs():
    out = []
    for mode in ("replace", "beside", "suffix"):
        for permanent, same, moved, save_as_over in itertools.product((False, True), repeat=4):
            if mode != "replace" and (permanent or same):
                continue
            if mode == "replace" and (moved or save_as_over):
                continue
            if save_as_over and moved:
                continue
            out.append(dict(mode=mode, permanent=permanent, same=same, moved=moved, save_as_over=save_as_over))
    return out


CONFIGS = _configs()


def _cases():
    for r in range(MAX_FAULTS + 1):
        for fail in itertools.combinations(range(STEPS), r):
            yield Faults(fail)
    for crash in range(STEPS):
        yield Faults(crash=crash)


def _place(root: Path, cfg, faults, patch_world):
    world = World(root, faults)
    src = root / "photo.png"
    src.write_bytes(ORIG)
    work = root / ".cmp-work-test"          # (made by the restricted worker in the job's work folder)
    work.mkdir()
    tmp = work / ".wick-tmp.png"
    tmp.write_bytes(RESULT)
    if cfg["mode"] == "replace":
        dest = src if cfg["same"] else root / "photo.webp"
    elif cfg["save_as_over"]:
        dest = root / "chosen.webp"
        dest.write_bytes(OTHER)
    else:
        dest = root / "photo_compressed.webp"
    s = Settings(output_mode=cfg["mode"], allow_permanent_delete=cfg["permanent"], preserve_dates=False,
                 originals_to=str(root / "originals") if cfg["moved"] else "")
    st = os.stat(src)
    entry = FileEntry(src, st.st_size, "png", st.st_mtime, root)
    patch_world(world, has_bin=not cfg["permanent"])
    outcome, err = "ok", None
    try:
        engine.place_output(entry, st, tmp, dest, s, Writer(world), "test")
    except Crash as e:
        outcome, err = "crash", e
    except Exception as e:  # noqa: BLE001 - every failure is what's being checked
        outcome, err = "error", e
        tmp.unlink(missing_ok=True)                   # (process_file's finally)
    return world, src, dest, outcome, err


def _broken(cfg, world, src, dest, outcome, err):
    found = world.contents()
    live = world.records
    bad = []

    def in_bin(data):
        return any(p.parent == world.bin for p in found.get(data, []))

    def at_place():
        return src.exists() and src.read_bytes() == ORIG

    placed = dest.exists() and dest.read_bytes() == RESULT
    if not found.get(ORIG) and not (cfg["permanent"] and placed and outcome != "error"):
        bad.append("original lost")       # (deleted for good on purpose only once the result is in its place)
    if cfg["save_as_over"] and not found.get(OTHER):
        bad.append("file Save As overwrote is lost")
    if outcome == "error":
        if not isinstance(err, engine.OriginalNotKept) and not at_place():
            bad.append("says 'original kept' but it isn't at its place")
        if at_place() and live and not world.faults.failed("journal.void"):
            bad.append("journal record for a change that didn't happen")
        if not at_place() and in_bin(ORIG) and not live:
            bad.append("original in the bin with no journal record")
        if found.get(RESULT):
            bad.append("result left behind after a failure")
    elif outcome == "ok":
        if not (dest.exists() and dest.read_bytes() == RESULT):
            bad.append("result not at its destination")
        want = 2 if cfg["save_as_over"] else 1            # (Save As over a file: that file's own record too)
        if len(live) != want:
            bad.append(f"{len(live)} journal records (want {want})")
        if cfg["mode"] == "replace" and not cfg["permanent"] and not in_bin(ORIG):
            bad.append("original not in the bin")
        if cfg["save_as_over"] and not in_bin(OTHER):
            bad.append("overwritten file not in the bin")
    elif not at_place() and in_bin(ORIG) and not live:
        bad.append("crash leaves the original in the bin with no journal record")
    return bad


@pytest.mark.parametrize("cfg", CONFIGS, ids=lambda c: "-".join(k for k, v in c.items() if v is True) or c["mode"])
def test_placing_a_result_never_loses_a_file_or_lies(cfg, tmp_path, patch_world):
    problems = []
    for n, faults in enumerate(_cases()):
        root = tmp_path / str(n)
        root.mkdir()
        world, src, dest, outcome, err = _place(root, cfg, faults, patch_world)
        problems += [f"{b}: failing {sorted(faults.fail)} crash {faults.crash}: {faults.log} -> {err!r}"
                     for b in _broken(cfg, world, src, dest, outcome, err)]
        shutil.rmtree(root)
    assert not problems, "\n".join(problems[:10])


UNDO_CONFIGS = [c for c in CONFIGS if not c["permanent"] and not c["save_as_over"]]


@pytest.mark.parametrize("cfg", UNDO_CONFIGS, ids=lambda c: "-".join(k for k, v in c.items() if v is True) or c["mode"])
def test_undo_either_finishes_or_changes_nothing(cfg, tmp_path, patch_world):
    problems = []
    for n, faults in enumerate(_cases()):
        root = tmp_path / str(n)
        root.mkdir()
        world, src, dest, outcome, _ = _place(root, cfg, Faults(), patch_world)
        assert outcome == "ok"
        rec = world.records[0]
        world.faults = faults
        before = {d: sorted(map(str, ps)) for d, ps in world.contents().items()}
        try:
            done, msg = undo.undo_record("run", rec)
        except Crash:
            done, msg = None, "crash"
        except Exception as e:  # noqa: BLE001 - undo_run catches these per file; the state is what's checked
            done, msg = False, repr(e)
        assert faults.log                       # (undoing went through the steps that can fail)
        found = world.contents()
        after = {d: sorted(map(str, ps)) for d, ps in found.items()}
        bad = []
        if not found.get(ORIG):
            bad.append("original lost")
        if done:
            if not (src.exists() and src.read_bytes() == ORIG):
                bad.append("undone, but the original isn't back")
            if found.get(RESULT):
                bad.append("undone, but the result is still there")
        elif done is False:
            if after != before:
                if not found.get(RESULT):
                    bad.append("failed undo lost the result")
                elif not (dest.exists() and dest.read_bytes() == RESULT) and \
                        not (src.exists() and src.read_bytes() == ORIG) and \
                        not any(str(p) in msg for p in found[RESULT]):        # (or it says where the result is)
                    bad.append("failed undo left neither the result nor the original in place")
        problems += [f"{b}: failing {sorted(faults.fail)} crash {faults.crash}: {faults.log} -> {msg}" for b in bad]
        shutil.rmtree(root)
    assert not problems, "\n".join(problems[:10])


# ---------------------------------------------------------------- the counterexamples found, one by one

def _item(tmp_path, original, at, data):
    p = tmp_path / f"bin-{at}"
    p.write_bytes(data)
    return trash_restore.TrashedItem(original, at, p, p)


def test_undo_finds_the_bin_item_its_run_put_there_not_the_newest(tmp_path):
    """A file compressed under its own name twice is in the bin twice: the first run's undo wants the true
    original (deleted at its own time), not the first run's result that the second run sent there."""
    orig = tmp_path / "photo.png"
    first = _item(tmp_path, orig, 1_000_000.0, b"true original")
    second = _item(tmp_path, orig, 1_000_000.0 + 86_400, b"first run's result")
    assert trash_restore._closest([first, second], 1_000_000.0) is first
    assert trash_restore._closest([first, second], 1_000_000.0 + 86_400) is second
    assert trash_restore._closest([first, second], 0) is second                 # (no time known: the newest)
    assert trash_restore._closest([second], 1_000_000.0) is None                # a day later is someone else's
    assert trash_restore.in_index({os.path.normcase(os.path.normpath(str(orig))): [second]}, orig,
                                  1_000_000.0) is False


def test_a_hard_link_needs_the_same_contents_not_just_the_same_size(tmp_path):
    keep, dup = tmp_path / "a.bin", tmp_path / "b.bin"
    keep.write_bytes(b"same-size-1")
    dup.write_bytes(b"same-size-1")
    dup_after_edit = b"same-size-2"
    assert actions._same_contents(keep, dup)
    dup.write_bytes(dup_after_edit)                     # edited after the scan, same size
    assert not actions._same_contents(keep, dup)
    assert not actions._same_contents(keep, tmp_path / "gone")


def test_an_original_changed_while_working_is_left_alone(tmp_path):
    src = tmp_path / "photo.png"
    src.write_bytes(ORIG)
    st = os.stat(src)
    engine._unchanged(src, st)
    src.write_bytes(b"EDITED!!")                         # same size
    os.utime(src, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
    with pytest.raises(engine.ChangedWhileWorking):
        engine._unchanged(src, st)
    src.unlink()
    with pytest.raises(engine.ChangedWhileWorking):
        engine._unchanged(src, st)


@pytest.mark.parametrize("template", ["_x:y", "%ext%", "  .", "a/b", 'q"t', "_c\\d", "x\x01y", "_ok", "%name%"])
@pytest.mark.parametrize("src", ["photo.png", "con.png", "nul.txt", "COM1.jpg", "lpt9", " ..png"])
def test_an_output_name_is_always_a_safe_file_name(template, src):
    name = engine.output_name(Path(src), template, now=0)
    assert name and not set(name) & set('<>:"/\\|?*') and all(ord(c) >= 32 for c in name)
    assert name == name.strip(" .")
    assert name.split(".")[0].upper() not in engine._RESERVED


def test_void_and_amend_survive_reading_the_journal_back(tmp_path, monkeypatch):
    monkeypatch.setattr(journal, "runs_dir", lambda: tmp_path)
    monkeypatch.setattr(journal, "ENABLED", True)

    def rec(name, mode):
        return journal.FileRecord(original=str(tmp_path / name), output=str(tmp_path / f"{name}.webp"),
                                  original_size=10, output_size=5, kind="png", method="test", reversible=False,
                                  trashed_at=0.0, mode=mode)

    w = journal.RunWriter(tmp_path, {})
    a, b, a_again = rec("a", "replace"), rec("b", "copy"), rec("a", "copy")
    w.add(a)
    w.add(b)
    w.add(a_again)
    w.void(a_again)                       # the later record of the same original goes; the earlier one stays
    w.amend(b, mode="moved", moved_to=str(tmp_path / "kept" / "b"))
    w.close()
    run = journal.load_run(w.path)
    assert run is not None
    assert [(f.original, f.mode, f.moved_to) for f in run.files] == \
        [(a.original, "replace", ""), (b.original, "moved", str(tmp_path / "kept" / "b"))]
    assert [(f.original, f.mode) for f in w.run.files] == [(a.original, "replace"), (b.original, "moved")]


def test_the_gate_never_lets_more_than_its_limit_run(monkeypatch):
    for limit, busy in [(1, False), (3, False), (4, True), (5, True)]:
        gate = engine.Gate(limit, busy=lambda b=busy: b)
        allowed = max(1, limit // 2) if busy else limit
        peak, lock = [0], threading.Lock()

        def work(g=gate, p=peak, lk=lock):
            with g:
                with lk:
                    p[0] = max(p[0], g.active)
                time.sleep(0.002)  # (stands in for work, so the threads overlap)

        threads = [threading.Thread(target=work) for _ in range(4 * limit)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert 1 <= peak[0] <= allowed and gate.active == 0


def test_a_kept_result_is_always_smaller_unless_save_as():
    sizes = [0, 1, 100, 1023, 1024, 4096, 100_000]
    for kind, dest, pct, kb, fit, require, old, new in itertools.product(
            ("png", engine.VIDEO), (None, Path("x")), (0, 5, 50), (0, 1), (0, 1, 4), (False, True), sizes, sizes):
        if not old:
            continue
        s = Settings(min_savings_pct=pct, min_savings_kb=kb, fit_under_kb=fit, require_savings=require)
        entry = FileEntry(Path("f"), old, kind, 0.0, Path("."))
        plan = Plan(convert=True, dest=dest) if dest is not None else Plan(convert=True)
        kept = not engine._not_worth_keeping(entry, plan, s, old, new)
        if kept and new >= old:
            assert dest is not None and not (kind == engine.VIDEO and require), (kind, dest, s, old, new)


def test_a_drive_tree_with_loops_is_still_walked_to_an_end(tmp_path):
    """Parent links in a damaged table can loop (a record its own parent, two records each other's): none of
    them hang off the root, so the walk from the root never meets them."""
    t = ntfs.Tree(nodes={
        ntfs.ROOT: ntfs.Node("", ntfs.ROOT, True),
        10: ntfs.Node("Users", ntfs.ROOT, True),
        11: ntfs.Node("a.txt", 10, False, 3),
        20: ntfs.Node("self", 20, True),                 # its own parent
        30: ntfs.Node("x", 31, True), 31: ntfs.Node("y", 30, True),   # each other's
        40: ntfs.Node("orphan", 999, True),
    })
    seen, stack = [], [ntfs.ROOT]
    while stack:
        d = stack.pop()
        assert d not in seen
        seen.append(d)
        stack += [c for c in t.children(d) if t.nodes[c].is_dir]
    assert sorted(seen) == [ntfs.ROOT, 10]



def test_uninstalling_a_mac_app_never_takes_another_installed_apps_files(tmp_path):
    """Every app among closely named ones (a helper with a longer identifier, a neighbour that only shares the
    start of it, a second copy), with every other subset installed: what goes with the app is never named by
    another installed app's (the one whose identifier matches most of its name), and nothing goes while another
    copy shares the app's own."""
    import plistlib

    from wick.cleanup import macapps

    ids = ["com.ex.app", "com.ex.app.helper", "com.ex.application", "com.ex.app.helper.agent", "com.ex.app"]
    home = tmp_path / "home"
    lib = home / "Library"
    for bid in set(ids):
        for rel in (f"Containers/{bid}", f"Containers/{bid}.extension", f"Group Containers/ABCDE12345.{bid}",
                    f"Preferences/{bid}.plist", f"LaunchAgents/{bid}.plist", f"Caches/{bid}"):
            (lib / rel).parent.mkdir(parents=True, exist_ok=True)
            (lib / rel).write_bytes(b"x")
    apps = []
    for i, bid in enumerate(ids):
        bundle = tmp_path / f"App{i}.app" / "Contents"
        bundle.mkdir(parents=True)
        (bundle / "Info.plist").write_bytes(plistlib.dumps({"CFBundleIdentifier": bid, "CFBundleName": f"App{i}"}))
        app = macapps._read_app(bundle.parent)
        assert app
        apps.append(app)
    for app in apps:
        rest = [a for a in apps if a is not app]
        for n in range(len(rest) + 1):
            for others in itertools.combinations(rest, n):
                gone, _kept = macapps.leftovers_of(app, list(others), home)
                other_ids = {o.bundle_id for o in others}
                if app.bundle_id in other_ids:
                    assert gone == [], (app.bundle_id, other_ids)
                for p in gone:
                    name = p.name.lower().removesuffix(".plist")
                    name = name.split(".", 1)[1] if p.parent.name == "Group Containers" else name
                    # A folder is the installed app's whose identifier matches the most of its name.
                    owner = max((i for i in other_ids | {app.bundle_id} if name == i or name.startswith(i + ".")),
                                key=len)
                    assert owner == app.bundle_id, (app.bundle_id, other_ids, p)
