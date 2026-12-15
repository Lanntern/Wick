"""The decoder worker (wick/sandbox.py, wick/_decoders.py): files Wick didn't make are decoded in a separate
process with fewer rights, and whatever it sends back is checked before use."""

import os
import time
from pathlib import Path

import pytest
from PIL import Image

from wick import sandbox

from .conftest import have


@pytest.fixture(autouse=True)
def fresh_workers():
    sandbox.shutdown()
    yield
    sandbox.shutdown()


def test_pictures_come_back_as_checked_raw_pixels(tmp_path):
    Image.new("RGB", (800, 600), (10, 200, 30)).save(tmp_path / "a.jpg")
    got = sandbox.rgba("thumbnail", str(tmp_path / "a.jpg"), "jpeg", 128, max_pixels=128 * 128, timeout=60)
    assert got is not None
    w, h, pixels = got
    assert (w, h) == (128, 96) and len(pixels) == w * h * 4
    assert pixels[:3] in (bytes([10, 200, 30]), bytes([10, 200, 31]), bytes([11, 200, 30]), bytes([10, 199, 30]))
    assert sandbox.available() and len(sandbox._all) == 1       # (a worker did it, not Wick)
    applied = next(iter(sandbox._all)).applied
    assert "error" not in applied
    if os.name == "nt":
        assert applied.get("integrity") == "low" and applied.get("job") is True
    elif os.uname().sysname == "Linux":
        assert applied.get("no_new_privs") is True


def test_workers_are_reused_and_a_reply_larger_than_allowed_is_refused(tmp_path):
    Image.new("RGB", (400, 400), (200, 10, 30)).save(tmp_path / "b.png")
    assert sandbox.rgba("display_image", str(tmp_path / "b.png"), 10**6, max_pixels=10**6, timeout=60)
    first = next(iter(sandbox._all))
    t = time.monotonic()
    assert sandbox.rgba("display_image", str(tmp_path / "b.png"), 10**6, max_pixels=10**6, timeout=60)
    assert time.monotonic() - t < 5 and sandbox._all == {first}
    # The worker sends 400×400 RGBA; the caller allows less: refused, and that worker isn't trusted again.
    with pytest.raises(sandbox.DecoderFailed):
        sandbox.call("display_image", str(tmp_path / "b.png"), 10**6, timeout=60, max_bytes=1000)
    assert first not in sandbox._all


def test_a_decoder_that_crashes_or_hangs_never_takes_wick_with_it(tmp_path):
    w = sandbox._borrow()
    assert w is not None
    w.proc.kill()                        # (a decoder a crafted file crashed)
    w.proc.join()
    sandbox._give_back(w)
    found = sandbox.broken_check(tmp_path / "x.jpg", 10, False)
    assert found is not None and found[0] == "damaged" and "decoder stop" in found[1]
    assert w not in sandbox._all

    with pytest.raises(sandbox.DecoderCrashed):
        sandbox.call("_test_sleep", 30, timeout=1)            # (one that hangs)
    assert not sandbox._all                                   # (ended, not kept)
    assert sandbox.similar_fingerprint(tmp_path / "missing.jpg") is None   # the next call gets a new worker


def test_broken_and_similar_checks_run_in_a_worker(tmp_path):
    (tmp_path / "bad.jpg").write_bytes(b"\xff\xd8\xff\xe0" + b"\x00" * 100)
    assert sandbox.broken_check(tmp_path / "bad.jpg", 104, False)[0] == "unreadable"
    pic = Image.radial_gradient("L").resize((300, 200)).convert("RGB")
    pic.save(tmp_path / "g.png")
    fp = sandbox.similar_fingerprint(tmp_path / "g.png")
    assert fp is not None and fp[1:] == (300, 200)
    sharp, gray = sandbox.similar_inspect(tmp_path / "g.png", 64)
    assert sharp > 0 and gray.size == (64, 64) and gray.mode == "L"


def test_the_worker_cannot_change_your_files(tmp_path):
    """Windows: the worker runs at low integrity, so it can read your folders but not write to them."""
    if os.name != "nt":
        pytest.skip("integrity levels are Windows'")
    header, _ = sandbox.call("_test_write", str(tmp_path / "written.txt"), timeout=60)
    assert header["wrote"] is False and not (tmp_path / "written.txt").exists()
    header, _ = sandbox.call("_test_write", str(Path(sandbox.tmp_dir()) / "scratch.txt"), timeout=60)
    assert header["wrote"] is True                             # (its own temporary folder is writable)


@pytest.mark.skipif(not have("cjxl", "djxl"), reason="libjxl tools not installed")
def test_jpeg_xl_is_decoded_in_the_workers_own_temporary_folder(tmp_path):
    from wick import tools

    Image.new("RGB", (64, 48), (90, 60, 30)).save(tmp_path / "s.png")
    tools.run([tools.require("cjxl"), "s.png", "s.jxl", "-d", "0"], cwd=tmp_path)
    before = set(os.listdir(tmp_path))
    got = sandbox.rgba("display_image", str(tmp_path / "s.jxl"), 10**6, max_pixels=10**6, timeout=120)
    assert got is not None and got[:2] == (64, 48)
    assert set(os.listdir(tmp_path)) == before                 # nothing written next to the picture


def test_without_workers_the_same_work_happens_in_wick(tmp_path, monkeypatch):
    monkeypatch.setenv("WICK_NO_SANDBOX", "1")
    Image.new("RGB", (50, 50), (1, 2, 3)).save(tmp_path / "c.png")
    got = sandbox.rgba("thumbnail", str(tmp_path / "c.png"), "png", 32, max_pixels=32 * 32, timeout=60)
    assert got is not None and got[:2] == (32, 32) and not sandbox._all


def test_a_worker_that_fails_is_logged_with_its_file(tmp_path, caplog):
    import logging

    with caplog.at_level(logging.WARNING, logger="wick"):
        with pytest.raises(sandbox.DecoderCrashed):
            sandbox.call("_test_sleep", 30, timeout=1)
        w = sandbox._borrow()
        assert w is not None
        w.proc.kill()
        w.proc.join()
        sandbox._give_back(w)
        sandbox.broken_check(tmp_path / "evil.jpg", 10, False)
    messages = [r.getMessage() for r in caplog.records]
    assert any("_test_sleep" in m for m in messages)
    assert any("broken_check" in m and "evil.jpg" in m and "exit code" in m for m in messages)


def test_a_worker_can_be_started_ahead_of_time():
    import time

    sandbox.prewarm()
    for _ in range(300):
        if sandbox._idle:
            break
        time.sleep(0.05)
    assert len(sandbox._idle) == 1


# ---- programs that read files Wick didn't make (ffprobe, comparison frames, quality measures)

PY = [os.environ.get("WICK_TEST_PYTHON") or __import__("sys").executable, "-I", "-c"]


def test_untrusted_programs_run_inside_a_worker_and_their_output_comes_back(tmp_path):
    """tools.run(untrusted=True): the program is the worker's child, so it has the worker's restrictions; its
    exit code, output and errors come back as if it had run in Wick."""
    from wick import tools

    proc = tools.run([*PY, "import os, sys; print(os.getppid()); print('oops', file=sys.stderr); sys.exit(3)"],
                     untrusted=True, check=False, cwd=tmp_path)
    parent = int(proc.stdout.split()[0])
    assert parent in {w.proc.pid for w in sandbox._all} and parent != os.getpid()
    assert proc.returncode == 3 and proc.stderr.strip() == "oops"
    with pytest.raises(tools.ToolError):
        tools.run([*PY, "raise SystemExit(1)"], untrusted=True)
    raw = tools.run([*PY, "import sys; sys.stdout.buffer.write(bytes(range(256)))"], untrusted=True, text=False)
    assert raw.stdout == bytes(range(256))


def test_cancelling_or_timing_out_an_untrusted_program_stops_it_and_keeps_the_worker(tmp_path):
    import subprocess
    import threading

    from wick import tools

    marker = tmp_path / "still running"
    slow = [*PY, f"import time; time.sleep(3); open({str(marker)!r}, 'w')"]
    cancel = threading.Event()
    threading.Timer(0.3, cancel.set).start()
    t = time.monotonic()
    with tools.cancelling(cancel), pytest.raises(tools.Cancelled):
        tools.run(slow, untrusted=True)
    assert time.monotonic() - t < 2.5
    with pytest.raises(subprocess.TimeoutExpired):
        tools.run(slow, untrusted=True, timeout=0.5)
    time.sleep(3.5)        # (past when the program would have written the marker, had it kept running)
    assert not marker.exists()                         # (stopped, not left running)
    worker = next(iter(sandbox._all))
    assert tools.run([*PY, "print('next')"], untrusted=True).stdout.strip() == "next"
    assert sandbox._all == {worker}                    # (the same worker: stopping a program doesn't end it)


def test_a_program_that_cant_start_in_a_worker_fails_as_it_would_in_wick(tmp_path):
    from wick import tools

    with pytest.raises(FileNotFoundError):
        tools.run([str(tmp_path / "missing-program")], untrusted=True)
    assert tools.run([*PY, "print(1)"], untrusted=True).stdout.strip() == "1"     # (the worker carries on)


def test_untrusted_programs_cannot_change_your_files(tmp_path):
    """Windows: a program started from the worker inherits its low integrity, so it can't write to your folders."""
    if os.name != "nt":
        pytest.skip("integrity levels are Windows'")
    from wick import tools

    target = tmp_path / "written.txt"
    proc = tools.run([*PY, f"open({str(target)!r}, 'w').write('x')"], untrusted=True, check=False)
    assert proc.returncode != 0 and not target.exists()


def test_metadata_is_read_in_a_worker(tmp_path):
    from wick import metaclean

    img = Image.new("RGB", (40, 30), (1, 2, 3))
    exif = Image.Exif()
    exif[0x010F], exif[0x0110] = "Canon", "EOS 5D"
    img.save(tmp_path / "m.jpg", exif=exif)
    got = metaclean.summarize_isolated(tmp_path / "m.jpg")
    assert got == metaclean.summarize(tmp_path / "m.jpg") and "Canon" in got.camera
    assert sandbox._all                                   # (a worker read it)


def test_metadata_a_worker_sends_is_checked_before_use():
    from wick import metaclean

    s = metaclean._summary_from({"gps": 5, "camera": "x" * 1000, "people": ["a", 3, "b" * 500] + ["c"] * 50,
                                 "other": -4, "editable": "yes", "error": None, "extra": "ignored"})
    assert s.gps == "" and len(s.camera) == 300 and s.people[:2] == ["a", "b" * 80] and len(s.people) == 20
    assert s.other == 0 and s.editable is True and s.error == ""
    assert metaclean._summary_from("not a dict").error == "malformed reply"


def test_a_file_that_stops_the_worker_while_reading_metadata_says_so(tmp_path, monkeypatch):
    from wick import metaclean

    def crashed(*_a, **_k):
        raise sandbox.DecoderCrashed("stopped")

    monkeypatch.setattr(sandbox, "call", crashed)
    s = metaclean.summarize_isolated(tmp_path / "evil.jpg")
    assert "decoder stop" in s.error and not s.editable


def test_picture_details_for_the_scan_are_read_in_a_worker(tmp_path):
    """GIF, TIFF, HEIC and the other formats a large decoder reads have their details read in a worker; JPEG,
    WebP and PNG headers by small parsers in Wick. Either way the scan gets the same details."""
    from wick import formats

    Image.new("RGB", (40, 30)).save(tmp_path / "a.gif")
    Image.new("RGB", (41, 31)).save(tmp_path / "b.tif")
    Image.new("RGB", (42, 32)).save(tmp_path / "c.jpg")
    for name, kind in (("a.gif", formats.GIF), ("b.tif", formats.TIFF), ("c.jpg", formats.JPEG)):
        assert formats.read_image_info_isolated(tmp_path / name, kind) == formats.read_image_info(tmp_path / name, kind)
    assert sandbox._all                                   # (a worker read the GIF and the TIFF)
    assert formats.image_info_from({"width": 0, "height": 5}) is None
    assert formats.image_info_from({"width": 9, "height": 9, "frames": 1, "bit_depth": 8, "pages": 1,
                                    "lossless_source": True, "mode": "RGB" * 20, "motion": False,
                                    "extras": ""}).mode == "RGBRGBRGBRGBRGBR"


# ------------------------------------------------------------------------------ compressing and converting


def _work_folders(folder: Path) -> list[Path]:
    from wick.fileops import WORK_PREFIX

    return [p for p in folder.iterdir() if p.name.startswith(WORK_PREFIX)]


def test_while_a_file_is_worked_on_its_programs_run_in_a_worker_and_write_only_to_its_work_folder(tmp_path):
    """Compressing or converting: every program the job runs is the worker's child (on Windows low integrity, so it
    can write only to the job's work folder beside the original, not beside the original itself), and the work
    folder goes when the job ends."""
    from wick import fileops, tools

    original = tmp_path / "photo.png"
    original.write_bytes(b"x")
    with fileops.working_beside(original):
        out = fileops.work_name(tmp_path, ".txt")
        assert out.parent.parent == tmp_path and out.parent != tmp_path      # (a folder of its own, beside it)
        proc = tools.run([*PY, "import os, sys; print(os.getppid()); open(sys.argv[1], 'w').write('made')", out.name],
                         cwd=out.parent)
        assert int(proc.stdout) in {w.proc.pid for w in sandbox._all}
        assert out.read_text() == "made"
        beside = tmp_path / "beside.txt"
        proc = tools.run([*PY, f"open({str(beside)!r}, 'w').write('x')"], check=False)
        if os.name == "nt":
            assert proc.returncode != 0 and not beside.exists()
        elsewhere = fileops.work_name(tmp_path / "other", ".txt")
        assert elsewhere.parent == tmp_path / "other"                       # (only the original's folder)
    assert not _work_folders(tmp_path) and fileops.scratch_dir() is None


def test_an_encode_in_a_worker_reports_its_progress_as_it_goes_and_can_be_stopped(tmp_path):
    """run_ffmpeg_progress from a worker: progress arrives while the encode runs (not all at the end), a failure
    says what the program said, and Stop ends it."""
    import threading

    from wick import fileops, tools

    steps = ("import sys, time\n"
             "for us in (250000, 500000, 750000, 1000000):\n"
             "    print(f'out_time_us={us}', flush=True); time.sleep(0.3)\n")
    seen: list[tuple[float, float]] = []
    with fileops.working_beside(tmp_path / "clip.mp4"):
        t = time.monotonic()
        tools.run_ffmpeg_progress([*PY, steps], 1.0, lambda f: seen.append((f, time.monotonic() - t)))
        assert [f for f, _ in seen] == [0.25, 0.5, 0.75, 1.0]
        assert seen[0][1] < seen[-1][1] - 0.5                  # (as it went)
        with pytest.raises(tools.ToolError, match="no space left"):
            tools.run_ffmpeg_progress([*PY, "import sys; print('no space left', file=sys.stderr); sys.exit(1)"], 1.0)
        cancel = threading.Event()
        threading.Timer(0.3, cancel.set).start()
        t = time.monotonic()
        with pytest.raises(tools.Cancelled):
            tools.run_ffmpeg_progress([*PY, "import time; time.sleep(10)"], 1.0, None, cancel)
        assert time.monotonic() - t < 3
    assert len(sandbox._all) >= 1


def test_programs_that_need_the_gpu_or_their_own_windows_stay_in_wick(tmp_path):
    from wick import fileops, tools

    assert not tools._in_worker(["ffmpeg", "-i", "a.mp4", "b.mp4"], False)          # (not in a job)
    with fileops.working_beside(tmp_path / "a.mp4"):
        assert tools._in_worker(["ffmpeg", "-i", "a.mp4", "-c:v", "libx265", "b.mp4"], False)
        assert not tools._in_worker(["ffmpeg", "-i", "a.mp4", "-c:v", "hevc_nvenc", "b.mp4"], False)
        assert not tools._in_worker(["ffmpeg", "-hwaccel", "d3d11va", "-i", "a.mp4", "b.mp4"], False)
        assert not tools._in_worker(["soffice", "--headless"], False, in_wick=True)


@pytest.mark.skipif(not have("cjxl"), reason="libjxl tools not installed")
def test_compressing_runs_the_encoder_in_a_worker_and_leaves_no_work_folder(tmp_path, monkeypatch):
    """A whole compression: the encoder runs in a worker, the verified result is put in place from the work
    folder, which is gone afterwards, also when the encoder fails. On Windows the result is an ordinary file
    again: a low-integrity worker can't change it."""
    from wick import engine, tools
    from wick.plan import plan_entry
    from wick.scanner import scan
    from wick.settings import Settings

    Image.effect_noise((200, 150), 40).convert("RGB").save(tmp_path / "noise.png")
    s = Settings(image_format="jxl", png_mode="lossless", min_image_kb=0, min_savings_pct=0, require_savings=False)
    ran: list[str] = []
    real = sandbox.run_tool
    monkeypatch.setattr(sandbox, "run_tool", lambda cmd, *a, **k: (ran.append(Path(cmd[0]).stem), real(cmd, *a, **k))[1])
    entry = scan([tmp_path], s).entries[0]
    result = engine.process_file(entry, plan_entry(entry, s), s, None)
    assert result.status == engine.DONE, result.message
    assert "cjxl" in ran and result.output is not None and result.output.parent == tmp_path
    assert not _work_folders(tmp_path)
    if os.name == "nt":
        header, _ = sandbox.call("_test_write", str(result.output))
        assert header["wrote"] is False

    Image.effect_noise((200, 150), 40).convert("RGB").save(tmp_path / "again.png")

    def broken(cmd, *a, **k):
        if Path(cmd[0]).stem == "cjxl":
            raise tools.ToolError(cmd, 1, "broken")
        return real(cmd, *a, **k)

    monkeypatch.setattr(sandbox, "run_tool", broken)
    entry = next(e for e in scan([tmp_path], s).entries if e.path.name == "again.png")
    assert engine.process_file(entry, plan_entry(entry, s), s, None).status == engine.FAILED
    assert not _work_folders(tmp_path) and (tmp_path / "again.png").exists()
