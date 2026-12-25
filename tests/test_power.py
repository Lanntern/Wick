"""Keeping the computer awake, telling battery from mains, and pausing a job."""

import os
import threading
from pathlib import Path

import pytest
from PIL import Image

from wick import power


def _supply(root: Path, name: str, **values) -> None:
    d = root / name
    d.mkdir(parents=True)
    for k, v in values.items():
        (d / k).write_text(v + "\n")


def test_battery_or_mains_from_sysfs(tmp_path):
    assert power.linux_on_battery(tmp_path / "missing") is None
    desktop = tmp_path / "desktop"
    desktop.mkdir()
    _supply(desktop, "AC", type="Mains", online="1")
    assert power.linux_on_battery(desktop) is None                 # no battery: never "on battery"
    laptop = tmp_path / "laptop"
    _supply(laptop, "AC", type="Mains", online="1")
    _supply(laptop, "BAT0", type="Battery", status="Charging")
    assert power.linux_on_battery(laptop) is False
    (laptop / "AC" / "online").write_text("0\n")
    assert power.linux_on_battery(laptop) is True


def test_awake_nests_and_can_be_turned_off(monkeypatch):
    calls = []
    monkeypatch.setattr(power, "_hold_other", lambda: calls.append("hold"))
    monkeypatch.setattr(power, "_release_other", lambda: calls.append("release"))
    if power.os.name == "nt":
        return       # (Windows holds it per thread through the system call instead)
    with power.awake():
        with power.awake():
            pass
        assert calls == ["hold"]
    assert calls == ["hold", "release"]
    monkeypatch.setattr(power, "ENABLED", False)
    with power.awake():
        pass
    assert calls == ["hold", "release"]


def test_a_paused_job_starts_nothing_new(tmp_path):
    from wick.engine import DONE, run_job
    from wick.plan import plan_entry
    from wick.scanner import scan
    from wick.settings import Settings

    for i in range(3):
        Image.effect_noise((64, 48), 40).convert("RGB").save(tmp_path / f"{i}.png")
    s = Settings(image_format="webp", png_mode="lossy", min_image_kb=0, require_savings=False, output_mode="suffix")
    items = [(e, plan_entry(e, s)) for e in scan([tmp_path], s).entries]
    class Pause(threading.Event):
        """Notes when the job has checked it twice (so it has waited at least once)."""
        def __init__(self):
            super().__init__()
            self.checks, self.waited = 0, threading.Event()

        def is_set(self):
            self.checks += 1
            if self.checks >= 2:
                self.waited.set()
            return super().is_set()

    pause, started, results = Pause(), [], {}
    pause.set()

    class Events:
        def file_started(self, e):
            started.append(e)

        def file_progress(self, *a): ...
        def file_finished(self, r): ...
        def file_step(self, *a): ...

    t = threading.Thread(target=lambda: results.update(r=run_job(items, s, tmp_path, Events(), pause=pause)))
    t.start()
    assert pause.waited.wait(30)
    assert started == []                     # paused before anything began
    pause.clear()
    t.join(60)
    assert len(started) == 3 and all(r.status == DONE for r in results["r"][0])


def test_background_and_efficiency_modes_are_safe_everywhere():
    """Windows-only effects (background thread mode, EcoQoS); elsewhere they must simply do nothing."""
    import threading

    from wick import power

    ran = []
    with power.background():
        ran.append(threading.current_thread().name)
    assert ran
    power.set_efficiency_mode(True)
    power.set_efficiency_mode(False)


def test_an_interrupted_job_starts_nothing_new(tmp_path):
    """Ctrl+C in the command line: files still queued are cancelled, not all run to the end first."""
    from wick.engine import run_job
    from wick.plan import plan_entry
    from wick.scanner import scan
    from wick.settings import Settings

    for i in range(6):
        Image.effect_noise((64, 48), 40).convert("RGB").save(tmp_path / f"{i}.png")
    s = Settings(image_format="webp", png_mode="lossy", min_image_kb=0, require_savings=False, output_mode="suffix",
                 workers=1)
    items = [(e, plan_entry(e, s)) for e in scan([tmp_path], s).entries]
    cancel, started = threading.Event(), []

    class Events:
        def file_started(self, e):
            started.append(e)

        def file_progress(self, *a): ...
        def file_step(self, *a): ...

        def file_finished(self, r):
            raise KeyboardInterrupt      # as if Ctrl+C arrived while the first file finished

    with pytest.raises(KeyboardInterrupt):
        run_job(items, s, tmp_path, Events(), cancel)
    assert cancel.is_set() and len(started) == 1


def test_a_failing_job_stops_before_the_next_file_however_late_the_caller_looks():
    from concurrent.futures import ThreadPoolExecutor

    from wick.engine import JobEvents, _Job
    from wick.settings import Settings

    cancel, ran, finished = threading.Event(), [], threading.Event()

    def one(entry, _plan):
        if not cancel.is_set():
            ran.append(entry)
            raise KeyboardInterrupt

    class LatePool(ThreadPoolExecutor):
        def submit(self, fn, *args):                    # the last file has been through before anyone waits
            fut = super().submit(fn, *args)
            if args[0] == 5:
                self.shutdown(wait=True)
                finished.set()
            return fut

    job = _Job(Settings(), JobEvents(), cancel, None, None, None, False, "")
    with LatePool(max_workers=1) as pool, pytest.raises(KeyboardInterrupt):
        job.run_all(pool, [(i, None) for i in range(6)], one)
    assert finished.is_set() and ran == [0]


@pytest.mark.skipif(os.name != "nt", reason="the internet mark is an NTFS stream")
def test_converted_download_keeps_the_internet_mark(tmp_path):
    from wick import fileops
    from wick.engine import DONE, run_job
    from wick.plan import plan_entry
    from wick.scanner import scan
    from wick.settings import Settings

    src = tmp_path / "download.png"
    Image.effect_noise((64, 48), 40).convert("RGB").save(src)
    (tmp_path / "download.png:Zone.Identifier").write_bytes(b"[ZoneTransfer]\r\nZoneId=3\r\n")
    s = Settings(image_format="webp", png_mode="lossy", min_image_kb=0, require_savings=False, output_mode="suffix")
    items = [(e, plan_entry(e, s)) for e in scan([tmp_path], s).entries]
    results, _ = run_job(items, s, tmp_path)
    assert results and results[0].status == DONE
    assert b"ZoneId=3" in (fileops.read_zone_mark(results[0].output) or b"")
