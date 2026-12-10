"""The contracts of History (wick/journal.py) and of resuming a job (wick/pending.py), checked as properties.

Each counterexample found while writing these down has its own test (named for it) that failed before the fix.
The two concurrency and crash claims are also model-checked for every interleaving of a small model:
docs/specs/JournalFile.tla (one lock per History file is enough; without it a rewrite loses a line) and
docs/specs/PendingStart.tla (a tick counts only for its own job, whatever moment the app stops at).
"""

from __future__ import annotations

import dataclasses
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, get_args

import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from wick import journal, pending
from wick.journal import FileRecord, Run

FAST = settings(max_examples=60, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])


@pytest.fixture
def history(tmp_path, monkeypatch):
    monkeypatch.setattr(journal, "runs_dir", lambda: tmp_path)
    monkeypatch.setattr(journal, "data_dir", lambda: tmp_path)
    monkeypatch.setattr(pending, "data_dir", lambda: tmp_path)
    monkeypatch.setattr(journal, "ENABLED", True)
    monkeypatch.setattr(pending, "_current", {}, raising=False)
    return tmp_path


def rec(original: str, **changes: Any) -> FileRecord:
    base = FileRecord(original=original, output=original + ".jxl", original_size=10, output_size=5, kind="jpeg",
                      method="test", reversible=False, trashed_at=0.0)
    return dataclasses.replace(base, **changes)


def summary(run: Run | None) -> list[tuple[Any, ...]]:
    assert run is not None
    return [dataclasses.astuple(f) for f in run.files]


# ---------------------------------------------------------------- resuming a job (pending)

@pytest.mark.skipif(sys.platform == "win32", reason="Windows file names can't hold a line break")
def test_a_file_name_with_a_line_break_ticks_off_only_itself(history, tmp_path):
    """Counterexample: the done list was one path per line, so finishing "<dir>/c\\n<dir>/a" ticked off "<dir>/a"
    (never done: skipped on resume) and left itself on the list (done twice)."""
    a = tmp_path / "a"
    tricky = Path(str(tmp_path / "c") + "\n" + str(a))
    tricky.parent.mkdir(parents=True)
    for p in (a, tricky):
        p.write_text("x")
    pending.start("compress", {}, str(tmp_path), [str(a), str(tricky)])
    pending.done("compress", str(tricky))
    loaded = pending.load("compress")
    assert loaded is not None and loaded.remaining == (str(a),)


def test_a_tick_from_an_earlier_job_never_skips_a_file_of_the_next(history, tmp_path):
    """Counterexample (PendingStart.tla, Tagged = FALSE): job 1 finishes a; job 2 (on a again) has written its job
    file when the app stops, before the done list is emptied; resuming would skip a."""
    a = tmp_path / "a"
    a.write_text("x")
    pending.start("compress", {}, str(tmp_path), [str(a)])
    pending.done("compress", str(a))                       # job 1 stops here (a crash: nothing else written)
    done_list = (history / "pending" / "compress.done").read_text("utf-8")
    pending.start("compress", {}, str(tmp_path), [str(a)])  # job 2 ...
    (history / "pending" / "compress.done").write_text(done_list, "utf-8")   # ... stopped before emptying it
    loaded = pending.load("compress")
    assert loaded is not None and loaded.remaining == (str(a),)


def test_a_job_saved_by_the_previous_version_still_resumes(history, tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    for p in (a, b):
        p.write_text("x")
    folder = history / "pending"
    folder.mkdir(exist_ok=True)
    (folder / "compress.json").write_text(json.dumps({"tool": "compress", "started": 1, "root": str(tmp_path),
                                                       "settings": {}, "paths": [str(a), str(b)]}), "utf-8")
    (folder / "compress.done").write_text(str(a) + "\n", "utf-8")
    loaded = pending.load("compress")
    assert loaded is not None and loaded.remaining == (str(b),)


names = st.text(st.characters(blacklist_categories=("Cs",), blacklist_characters="/\\\0"), min_size=1, max_size=8)


@FAST
@given(files=st.lists(names, min_size=1, max_size=6, unique_by=os.path.normcase), data=st.data())
def test_remaining_is_exactly_the_files_not_done_and_still_there(history, tmp_path, files, data):
    """Post-condition of load(): remaining = paths − ticked − gone, in the job's order (any names, line breaks
    and quotes included). Counterexample found here: a name with U+0085 was never ticked off (splitlines)."""
    folder = tmp_path / f"job{len(list(tmp_path.iterdir()))}"
    folder.mkdir()
    paths = []
    for name in files:
        p = folder / name
        try:
            p.write_text("x")
        except OSError:                     # (a name this file system can't hold, such as "." or "..")
            continue
        paths.append(str(p))
    ticked = data.draw(st.sets(st.sampled_from(paths))) if paths else set()
    gone = data.draw(st.sets(st.sampled_from(paths))) if paths else set()
    pending.start("compress", {}, str(folder), paths)
    for p in paths:
        if p in ticked:
            pending.done("compress", p)
    for p in gone:
        os.remove(p)
    loaded = pending.load("compress")
    assert loaded is not None
    assert loaded.paths == tuple(paths)
    assert loaded.remaining == tuple(p for p in paths if p not in ticked and p not in gone)


def test_remaining_can_only_be_files_of_the_job_in_its_order():
    """The type holds the contract: a Pending whose remaining isn't an ordered part of its files can't be made."""
    ok = pending.Pending("t", 0, "", {}, ("a", "b", "c"), ("a", "c"))
    assert ok.remaining == ("a", "c")
    for bad in (("d",), ("c", "a"), ("a", "a")):
        with pytest.raises(ValueError):
            pending.Pending("t", 0, "", {}, ("a", "b", "c"), bad)


def test_nothing_is_ticked_off_without_a_started_job(history):
    pending.done("compress", "/x")                          # (no job: nothing written)
    assert not (history / "pending" / "compress.done").exists()


# ---------------------------------------------------------------- reading History back (journal.load_run)

json_values = st.recursive(st.none() | st.booleans() | st.integers() | st.floats(allow_nan=False) | st.text(max_size=5),
                           lambda inner: st.lists(inner, max_size=3) | st.dictionaries(st.text(max_size=8), inner,
                                                                                         max_size=4), max_leaves=8)
keys = st.sampled_from(["type", "run_id", "started", "root", "settings", "original", "output", "original_size",
                        "output_size", "kind", "method", "reversible", "trashed_at", "n", "note", "mode", "undone"])
record_like = st.dictionaries(keys, json_values | st.sampled_from(["run", "file", "undo", "void", "amend"]),
                              max_size=12)


@FAST
@given(lines=st.lists(st.one_of(st.text(max_size=20), json_values.map(json.dumps), record_like.map(json.dumps)),
                      max_size=12))
@example(lines=["[]"])
@example(lines=['{"type": "run"}'])
@example(lines=['{"type": "run", "run_id": "r", "started": 0, "root": "/"}', '{"type": "file"}'])
def test_reading_history_never_raises(tmp_path, lines):
    """Counterexamples: a line that is valid JSON but not a record ("[]", a run line without its id, a file line
    without its fields) raised, and with it the whole History page."""
    p = tmp_path / "r.jsonl"
    p.write_text("\n".join(lines), "utf-8")
    run = journal.load_run(p)
    if run is not None:
        for f in run.files:                                  # past the parser every field has its type
            assert isinstance(f.original, str) and isinstance(f.original_size, int)
            assert isinstance(f.trashed_at, (int, float)) and isinstance(f.reversible, bool)


def _load_run_before(path: Path) -> Run | None:
    """load_run as it was before the typed parser (for the differential test below)."""
    run = None
    by_original: dict[str, FileRecord] = {}
    numbered: list[FileRecord] = []
    for line in path.read_text("utf-8").splitlines():
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        t = obj.pop("type", None)
        if t == "run":
            run = Run(obj["run_id"], obj["started"], obj["root"], obj.get("settings", {}))
        elif t == "file" and run is not None:
            r = FileRecord(**{k: v for k, v in obj.items() if k in FileRecord.__dataclass_fields__})
            run.files.append(r)
            numbered.append(r)
            by_original[r.original] = r
        elif t == "undo" and obj.get("original") in by_original:
            r = by_original[obj["original"]]
            r.undone, r.undo_note = True, obj.get("note", "")
        elif t in ("void", "amend") and run is not None:
            n = obj.pop("n", None)
            named = (numbered[n] if isinstance(n, int) and 0 <= n < len(numbered)
                     and numbered[n].original == obj.get("original") else by_original.get(obj.get("original", "")))
            if named is None:
                continue
            if t == "amend":
                for k, v in obj.items():
                    if k in FileRecord.__dataclass_fields__ and k != "original":
                        setattr(named, k, v)
                continue
            run.files = [f for f in run.files if f is not named]
            if by_original.get(named.original) is named:
                del by_original[named.original]
                earlier = [f for f in run.files if f.original == named.original]
                if earlier:
                    by_original[named.original] = earlier[-1]
    return run


ops = st.lists(st.tuples(st.sampled_from(["add", "void", "amend", "undo"]), st.integers(0, 3), st.integers(0, 9)),
               max_size=14)


def _play(w: journal.RunWriter, steps) -> None:
    """A writer's life: records added (originals a..d, repeats included), voided, amended and undone."""
    live: list[FileRecord] = []
    for op, who, k in steps:
        original = "abcd"[who]
        if op == "add":
            r = rec(original, output_size=k)
            w.add(r)
            live.append(r)
        elif live and op == "void":
            r = live.pop(k % len(live))
            w.void(r)
        elif live and op == "amend":
            w.amend(live[k % len(live)], mode="moved", moved_to=f"/kept/{k}")
        elif live and op == "undo":
            journal.mark_undone(w.run.run_id, live[k % len(live)].original, f"note {k}")


@FAST
@given(steps=ops)
def test_the_typed_reader_reads_every_journal_the_old_one_did_the_same_way(history, steps):
    """The refactoring (lines parsed into typed records first) preserves behaviour: on every journal a writer can
    produce, the new reader and the old one give the same run; and that run is what the writer holds."""
    w = journal.RunWriter(history, {"tool": "test"})
    _play(w, steps)
    w.close()
    new, old = journal.load_run(w.path), _load_run_before(w.path)
    assert summary(new) == summary(old)
    undo_free = [dataclasses.astuple(dataclasses.replace(f, undone=False, undo_note="")) for f in w.run.files]
    assert [dataclasses.astuple(dataclasses.replace(f, undone=False, undo_note="")) for f in new.files] == undo_free
    # The writer's private numbering: one number per live record, keyed by records that are alive.
    assert set(w._numbers) == {id(f) for f in w.run.files}


# ---------------------------------------------------------------- writing History (concurrency)

def test_a_record_written_while_history_is_being_trimmed_is_kept(history, monkeypatch):
    """Counterexample (JournalFile.tla, Locked = FALSE): Remove from History reads the file, a worker appends a
    record, the rewrite puts back what was read: the new record (an original in the bin) was gone from History."""
    w = journal.RunWriter(history, {})
    w.add(rec("keep"))
    w.add(rec("drop"))
    late = rec("late")
    replace = os.replace
    worker: list[threading.Thread] = []

    def replace_while_a_worker_writes(src, dst):
        t = threading.Thread(target=w.add, args=(late,))
        t.start()
        worker.append(t)
        t.join(0.3)                     # with the lock it waits for the rewrite; without, it lands in between
        replace(src, dst)

    monkeypatch.setattr(journal.os, "replace", replace_while_a_worker_writes)
    assert journal.forget_files(w.run.run_id, ["drop"]) == 1
    worker[0].join()
    assert [f.original for f in journal.load_run(w.path).files] == ["keep", "late"]


def test_trimming_history_keeps_void_and_amend_on_the_same_records(history):
    """Counterexample: void and amend name a record by its number among the file lines; removing an earlier
    file's lines shifted the numbers, and a void meant for one record of an original hit a later one of it."""
    w = journal.RunWriter(history, {})
    x, y_first, y_second = rec("x"), rec("y", output_size=1), rec("y", output_size=2)
    for r in (x, y_first, y_second):
        w.add(r)
    w.void(y_first)                                   # n = 1
    w.amend(y_second, mode="moved", moved_to="/kept/y")
    journal.forget_files(w.run.run_id, ["x"])
    run = journal.load_run(w.path)
    assert [(f.original, f.output_size, f.mode) for f in run.files] == [("y", 2, "moved")]


@pytest.mark.parametrize("name", ["\x85", "a\u2028b", "c\x1cd", "e\rf"])
def test_a_file_name_with_a_unicode_line_break_keeps_its_record(history, name):
    """Counterexample (found by the remaining-files property): History was read with str.splitlines(), which also
    breaks at U+0085, U+2028, U+001C...; records are written with those characters as they are, so the record of
    a file named like that was dropped: its original was in the bin with nothing in History to undo it."""
    w = journal.RunWriter(history, {})
    w.add(rec(name))
    w.add(rec("other"))
    w.close()
    assert [f.original for f in journal.load_run(w.path).files] == [name, "other"]
    journal.forget_files(w.run.run_id, ["other"])
    assert [f.original for f in journal.load_run(w.path).files] == [name]


def test_records_written_after_the_run_was_deleted_are_still_a_run(history):
    """Delete from History mid-job: what the job does next (originals into the bin) is still undoable."""
    w = journal.RunWriter(history, {})
    w.add(rec("before"))
    journal.delete_runs([w.run.run_id])
    w.add(rec("after"))
    w.close()
    assert [f.original for f in journal.load_run(w.path).files] == ["after"]


def _wait_for(w: journal.RunWriter, original: str) -> None:
    deadline = time.monotonic() + 10
    while not any(f.original == original for f in list(w.run.files)):
        assert time.monotonic() < deadline, f"{original} was never added"
        time.sleep(0.0005)


def test_many_workers_undo_and_trim_at_once_lose_nothing(history):
    """Four workers add (and some void and amend) while Undo and Remove from History run: History ends up as the
    writer's own list minus what was removed, with each undo on its record."""
    w = journal.RunWriter(history, {})
    barrier = threading.Barrier(6)
    undone: list[str] = []

    def worker(i: int) -> None:
        barrier.wait()
        for k in range(25):
            r = rec(f"w{i}-{k}")
            w.add(r)
            if k % 5 == 0:
                w.void(r)
            elif k % 7 == 0:
                w.amend(r, mode="copy")

    def undoer() -> None:
        barrier.wait()
        for k in (1, 4, 7, 13, 16, 19, 22):        # (none a multiple of 5: those are voided)
            original = f"w0-{k}"
            _wait_for(w, original)
            journal.mark_undone(w.run.run_id, original, "undone")
            undone.append(original)

    def trimmer() -> None:
        barrier.wait()
        for k in (2, 9, 13):
            _wait_for(w, f"w3-{k}")
            journal.forget_files(w.run.run_id, [f"w3-{k}"])

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
    threads += [threading.Thread(target=undoer), threading.Thread(target=trimmer)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    w.close()
    run = journal.load_run(w.path)
    forgotten = {f"w3-{k}" for k in (2, 9, 13)}
    expected = sorted(f.original for f in w.run.files if f.original not in forgotten)
    assert sorted(f.original for f in run.files) == expected
    assert {f.original for f in run.files if f.undone} == set(undone)
    assert {f.original for f in run.files if f.mode == "copy"} == \
        {f.original for f in w.run.files if f.mode == "copy" and f.original not in forgotten}


def test_two_runs_started_at_once_never_share_a_file(history):
    """The comment on _new_run_id, as a property: claimed names are unique across threads (and processes: the
    claim is an exclusive create)."""
    ids: list[str] = []
    barrier = threading.Barrier(16)

    def start() -> None:
        barrier.wait()
        ids.append(journal._new_run_id())

    threads = [threading.Thread(target=start) for _ in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(set(ids)) == 16


def test_a_crash_right_after_a_record_never_loses_it(tmp_path):
    """The module's promise ("a crash never loses what was already done"): a process killed straight after add()
    returns leaves that record readable."""
    code = (
        "import os, sys; from pathlib import Path; from wick import journal\n"
        f"journal.runs_dir = lambda: Path({str(tmp_path)!r}); journal.ENABLED = True\n"
        "w = journal.RunWriter(Path('.'), {})\n"
        "w.add(journal.FileRecord('a', 'a.jxl', 1, 1, 'jpeg', 'm', False, 0.0))\n"
        "print(w.path, flush=True); os._exit(9)\n"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False,
                         cwd=Path(__file__).resolve().parent.parent)
    assert out.returncode == 9, out.stderr
    assert [f.original for f in journal.load_run(Path(out.stdout.strip())).files] == ["a"]


# ---------------------------------------------------------------- record modes (journal.RecordMode)

@pytest.mark.parametrize("mode", get_args(journal.RecordMode))
def test_every_record_mode_has_an_honest_undo_answer(mode, tmp_path):
    """Each mode Wick writes is undone by its own route, or Undo says why it can't. Counterexample: "uninstall"
    fell to the bin route and said "Original isn't in the Trash any more (emptied?)", though an uninstaller never
    puts anything there."""
    from wick import engine

    replaced_family = {"replace", "deleted"}       # undone by engine._undo_replaced (the default route)
    routes = set(engine._UNDO_BY_MODE) | set(engine._NOT_UNDOABLE) | replaced_family
    assert mode in routes
    assert set(engine._UNDO_BY_MODE) | set(engine._NOT_UNDOABLE) <= set(get_args(journal.RecordMode))
    if mode in engine._NOT_UNDOABLE:
        r = rec(str(tmp_path / "gone"), mode=mode)
        assert engine.undo_record("run", r) == (False, engine._NOT_UNDOABLE[mode])
