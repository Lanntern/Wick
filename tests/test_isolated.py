"""Whole steps done in the restricted worker (wick/isolated.py): Pillow, pikepdf, fontTools and archives never open a
file you're compressing or converting in Wick itself, and what the worker answers is checked before it's used."""

import dataclasses
import errno
import importlib
import os
import pkgutil
import re
import threading
import time
from pathlib import Path

import pytest
from PIL import Image

import wick
from wick import convert, documents, engine, fileops, images, isolated, pdftools, sandbox, tools
from wick.convert import ConvertOptions
from wick.formats import ImageInfo
from wick.plan import Plan
from wick.probe import StreamInfo, VideoInfo
from wick.scanner import scan
from wick.settings import Settings
from wick.subfonts import FontPlan

from . import isolated_steps as step


@pytest.fixture(autouse=True)
def fresh_workers():
    sandbox.shutdown()
    yield
    sandbox.shutdown()


def _photo(path: Path, size=(320, 240)) -> Path:
    Image.effect_noise(size, 60).convert("RGB").save(path, quality=95)
    return path


def test_steps_run_in_a_worker_and_in_wick_where_workers_cant_be_used(monkeypatch):
    assert step.where() != os.getpid()
    monkeypatch.setenv("WICK_NO_SANDBOX", "1")
    assert step.where() == os.getpid()


def test_a_step_that_writes_goes_to_a_worker_only_while_a_file_is_worked_on(tmp_path):
    seen = []
    with fileops.working_beside(tmp_path / "a.jpg"):
        assert step.counts(lambda *n: seen.append(n)) == [1, 2]
    assert seen == [(0.5,), (1, 2)] and len(sandbox._all) == 1


def test_pictures_are_never_opened_in_wick_while_compressing(tmp_path, monkeypatch):
    photo = _photo(tmp_path / "a.jpg")
    entry = scan([photo], Settings()).entries[0]

    def opened(*_a, **_k):
        raise AssertionError("Pillow opened a picture in Wick itself")
    monkeypatch.setattr(Image, "open", opened)              # (in this process only: the worker has its own)
    plan = Plan(True, "WebP", ".webp", route="webp")
    s = Settings(image_quality=40, smart_quality=True, min_savings_kb=0, output_mode="suffix")
    result = engine.process_file(entry, plan, s, None)
    assert result.status == engine.DONE, result.message
    assert "quality" in plan.outcome                         # (what Smart quality chose came back)
    assert [p.name for p in tmp_path.iterdir() if p.name.startswith(".")] == []


def test_pdfs_and_fonts_are_never_opened_in_wick_while_converting(tmp_path, monkeypatch):
    import pikepdf

    _photo(tmp_path / "a.jpg")
    with fileops.working_beside(tmp_path / "a.pdf"):
        made = fileops.work_name(tmp_path, ".pdf")
        pdftools.combine([tmp_path / "a.jpg"], made)
        pdf = tmp_path / "a.pdf"
        os.replace(made, pdf)

    def opened(*_a, **_k):
        raise AssertionError("pikepdf opened a PDF in Wick itself")
    monkeypatch.setattr(pikepdf, "open", opened)
    with fileops.working_beside(pdf):
        assert documents.optimize(pdf).stat().st_size > 0
        pages = convert.convert_pdf(pdf, "png", ConvertOptions())
        assert [p.name for p in pages.iterdir()] == ["page 001.png"]
        with pytest.raises(pdftools.WrongPassword):
            locked = convert.convert_pdf(pdf, "protect", ConvertOptions(pdf_password="x"))
            convert.convert_pdf(locked, "unlock", ConvertOptions(pdf_password="y"))


def test_a_step_s_errors_arrive_as_they_were(tmp_path):
    with fileops.working_beside(tmp_path / "a.jpg"):
        with pytest.raises(step.Own, match="mine"):
            step.fail("own")
        with pytest.raises(tools.ToolMissing) as missing:
            step.fail("missing")
        assert missing.value.name == "cjxl"
        with pytest.raises(tools.ToolError, match=r"cjxl failed \(exit 3\): bad input") as failed:
            step.fail("tool")
        assert failed.value.returncode == 3
        with pytest.raises(OSError, match="No space left") as full:
            step.fail("disk")
        assert full.value.errno == errno.ENOSPC
        with pytest.raises(RuntimeError, match="something odd"):
            step.fail("odd")
    assert len(sandbox._all) == 1                            # (failing is no reason to replace the worker)


def test_the_original_is_linked_for_the_worker_not_copied(tmp_path):
    """(On Windows the worker can't link your files itself, and a copy would write every picture to the disk again.)"""
    photo = _photo(tmp_path / "a.jpg")
    with fileops.working_beside(photo):
        assert step.linked(photo)
    assert [p.name for p in tmp_path.iterdir()] == ["a.jpg"] and photo.stat().st_nlink == 1


def test_cancelling_ends_a_step_that_doesnt_stop_by_itself(tmp_path):
    cancel = threading.Event()
    with fileops.working_beside(tmp_path / "a.jpg"):
        folder = fileops.scratch_dir()

        def press():
            while not (folder / "started").exists():
                time.sleep(0.02)
            cancel.set()
        threading.Thread(target=press, daemon=True).start()
        with tools.cancelling(cancel), pytest.raises(tools.Cancelled):
            step.stuck(Path("started"))
    assert not sandbox._all                                  # (ended, not reused)


def test_a_worker_that_crashes_fails_that_file_only(tmp_path, monkeypatch):
    photo = _photo(tmp_path / "a.jpg")
    before = photo.read_bytes()
    entry = scan([photo], Settings()).entries[0]
    monkeypatch.setattr(engine, "convert_image", lambda *_a: step.crash())
    result = engine.process_file(entry, Plan(True, "WebP", ".webp", route="webp"), Settings(), None)
    assert result.status == engine.FAILED and "decoder stop" in result.message and "original kept" in result.message
    assert photo.read_bytes() == before and [p.name for p in tmp_path.iterdir()] == ["a.jpg"]


@pytest.mark.parametrize("what", ["outside", "climbs", "link", "link inside", "wrong kind"])
def test_an_answer_that_points_elsewhere_or_is_the_wrong_kind_is_refused(tmp_path, what):
    if os.name == "nt" and what.startswith("link"):
        pytest.skip("making links needs a right the worker doesn't have")
    (tmp_path / "precious.txt").write_text("mine")
    with fileops.working_beside(tmp_path / "a.jpg"):
        with pytest.raises(isolated.Stopped):
            step.answers(what)
        assert not sandbox._all                              # (that worker isn't trusted again)
        assert step.answers("fine").read_text() == "ok"
    assert (tmp_path / "precious.txt").read_text() == "mine"


def test_records_cross_unchanged():
    video = VideoInfo(**{f.name: None for f in dataclasses.fields(VideoInfo)
                         if f.default is dataclasses.MISSING and f.default_factory is dataclasses.MISSING})
    video.streams = [StreamInfo(**{f.name: 1 for f in dataclasses.fields(StreamInfo)
                                   if f.default is dataclasses.MISSING and f.default_factory is dataclasses.MISSING})]
    for value in (Settings(), ConvertOptions(ico_sizes=(16, 32)), ImageInfo(3, 4), Plan(True, resize=(5, 6)), video,
                  FontPlan([1], [(Path("a"), "b", "c")], covers={2: Path("d")}), {"a": (1, [b"\0\xff"], {3}, None)}):
        assert isolated.decode(isolated.encode(value)) == value


def test_every_isolated_function_says_what_it_returns():
    """The worker's answer is checked against it, so it has to be there and mean something."""
    source = "".join(p.read_text("utf-8") for p in Path(wick.__file__).parent.glob("*.py"))
    names = re.findall(r"^@isolated.*\ndef (\w+)", source, re.M)
    assert len(names) > 15
    found = 0
    for m in pkgutil.iter_modules(wick.__path__):
        source = Path(wick.__file__).with_name(m.name + ".py")
        if source.exists() and "\n@isolated" in source.read_text("utf-8"):
            for fn in vars(importlib.import_module(f"wick.{m.name}")).values():
                if hasattr(fn, "isolated_raises") and fn.__module__ == f"wick.{m.name}":
                    isolated.returns(fn)
                    found += 1
    assert found == len(names)


def test_measuring_a_preview_s_quality_happens_in_the_worker(tmp_path, monkeypatch):
    photo = _photo(tmp_path / "a.jpg")
    entry = scan([photo], Settings()).entries[0]
    monkeypatch.setattr(Image, "open", lambda *_a, **_k: pytest.fail("opened in Wick itself"))
    plan = Plan(True, "WebP", ".webp", route="webp")
    with fileops.working_beside(photo):
        out = engine.preview_file(entry, plan, Settings())
        assert images.measure_quality(photo, entry.kind, entry.image, plan, Settings(), out).value > 0
