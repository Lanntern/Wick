"""Scene-by-scene encoding, carrying on after a stop, film-grain detection and the extra quality measures."""

import hashlib
import itertools
import json
import math
import re
import subprocess
import threading
from pathlib import Path

import pytest

from tests.conftest import have
from wick import chunked, detected, engine, quality, tools, video, video_args, video_encoders, video_look, video_quality
from wick.plan import Plan
from wick.probe import VideoInfo, probe_video
from wick.settings import Settings

pytestmark = pytest.mark.skipif(not have("ffmpeg", "ffprobe"), reason="needs ffmpeg")
FFMPEG = tools.find_tool("ffmpeg") or "ffmpeg"     # (on Windows: the app's tools folder, not PATH)
FFPROBE = tools.find_tool("ffprobe") or "ffprobe"


def _frames(path: Path) -> int:
    out = subprocess.run([FFPROBE, "-v", "error", "-count_frames", "-select_streams", "v:0", "-show_entries",
                          "stream=nb_read_frames", "-of", "csv=p=0", str(path)], capture_output=True, text=True)
    return int(out.stdout.strip())


def _frame_times(path: Path) -> list[float]:
    out = subprocess.run([FFPROBE, "-v", "error", "-select_streams", "v:0", "-show_entries", "packet=pts_time",
                          "-of", "csv=p=0", str(path)], capture_output=True, text=True)
    return sorted(float(t.strip(",")) for t in out.stdout.split())


@pytest.fixture
def scenes(tmp_path: Path) -> Path:
    """12 s, 25 fps, 320x180: four 3-second scenes that look nothing alike, with sound."""
    src = tmp_path / "scenes.mp4"
    subprocess.run([FFMPEG, "-v", "error", "-y",
                    "-f", "lavfi", "-i", "testsrc2=s=320x180:r=25:d=3",
                    "-f", "lavfi", "-i", "mandelbrot=s=320x180:r=25",
                    "-f", "lavfi", "-i", "smptebars=s=320x180:r=25:d=3",
                    "-f", "lavfi", "-i", "life=s=320x180:r=25:mold=10:ratio=0.1",
                    "-f", "lavfi", "-i", "sine=f=440:d=12",
                    "-filter_complex", "[1:v]trim=duration=3,setpts=PTS-STARTPTS[m];"
                    "[3:v]trim=duration=3,setpts=PTS-STARTPTS,format=yuv420p[l];"
                    "[0:v][m][2:v][l]concat=n=4:v=1:a=0,format=yuv420p[v]",
                    "-map", "[v]", "-map", "4:a", "-c:v", "libx264", "-crf", "16", "-c:a", "aac", str(src)],
                   check=True)
    return src


@pytest.fixture
def small_parts(monkeypatch):
    monkeypatch.setattr(chunked, "MIN_VIDEO_SECONDS", 5)
    monkeypatch.setattr(chunked, "MIN_PART_SECONDS", 1.5)
    monkeypatch.setattr(chunked, "MAX_PART_SECONDS", 4)
    monkeypatch.setattr(chunked, "MEASURED_PART_SECONDS", 4)


def test_parts_split_at_scene_changes_halfway_between_frames():
    parts = chunked.plan_parts(120.0, 25.0, [15.0, 15.4, 40.0, 119.0])
    starts = [a for a, _ in parts]
    rounded = [round(a, 2) for a in starts]
    assert starts[0] == 0.0 and parts[-1][1] == 0.0
    assert all(abs(a * 25 - round(a * 25 - 0.5) - 0.5) < 1e-6 for a in starts[1:])   # mid-frame
    assert 14.98 in rounded and 39.98 in rounded
    assert 15.38 not in rounded and 118.98 not in rounded          # too close to a cut / the end
    assert len(parts) == 4                                          # the 80 s scene split in two
    assert all(b - a <= chunked.MAX_PART_SECONDS + 0.05 for a, b in parts[:-1])
    assert all(a < b for (a, b) in parts[:-1]) and all(parts[i][1] == parts[i + 1][0] for i in range(len(parts) - 1))


@pytest.mark.skipif(not have("ffmpeg"), reason="needs ffmpeg")
def test_scene_by_scene_is_frame_exact_and_carries_on(scenes, small_parts, monkeypatch):
    if not video_encoders.encoder_works("libsvtav1"):
        pytest.skip("no SVT-AV1")
    info = probe_video(scenes)
    s = Settings(video_codec="av1", video_encoder="cpu", video_quality="custom", video_crf=45)
    s.validate()
    assert chunked.applies(info, s, "libsvtav1")
    assert [round(t) for t in chunked.scene_cuts(scenes, info)] == [3, 6, 9]
    # Stop while the third part is being encoded: the first two are kept...
    real = tools.run_ffmpeg_progress
    started: list[str] = []
    cancel = threading.Event()

    def counting(args, duration, on_progress=None, c=None):
        if "part-" in str(args[-1]):
            started.append(str(args[-1]))
            if len(started) == 3:          # stopped as this part starts (a 3 s part can finish before a stop lands)
                cancel.set()
                raise tools.Cancelled()
        return real(args, duration, on_progress, c)

    monkeypatch.setattr(tools, "run_ffmpeg_progress", counting)
    monkeypatch.setattr(chunked, "part_workers", lambda info, s: (1, 2))   # one part at a time: a fixed order
    with pytest.raises(tools.Cancelled):
        video.convert_video(scenes, info, Plan(True, target_ext=".mkv"), s, cancel=cancel)
    folder = next(scenes.parent.glob(chunked.PARTS_PREFIX + "*"))
    assert len(list(folder.glob("part-*.ok"))) == 2
    # ...and the next run encodes only the rest. Every frame is there, in step with the original.
    started.clear()
    plan = Plan(True, target_ext=".mkv")
    out, _ = video.convert_video(scenes, info, plan, s)
    assert len(started) == 2 and "2 carried over" in plan.outcome
    assert _frames(out) == _frames(scenes) == 300
    assert len(probe_video(out).audio_streams()) == 1
    stamps = sorted(float(t) for t in subprocess.run(
        [FFPROBE, "-v", "error", "-select_streams", "v:0", "-show_entries", "packet=pts_time", "-of", "csv=p=0",
         str(out)], capture_output=True, text=True).stdout.split())
    assert {round(b - a, 3) for a, b in zip(stamps, stamps[1:], strict=False)} == {0.04}   # no gap or overlap
    assert not folder.exists()                                     # parts removed once the video is done


@pytest.mark.skipif(not have("ffmpeg"), reason="needs ffmpeg")
def test_a_video_s_parts_are_encoded_in_restricted_workers_too(scenes, small_parts, monkeypatch):
    """Parts are encoded several at a time on threads of their own: each is part of the job all the same, so its
    encoder runs in a worker (sandbox.py), writing to the parts folder, which the worker may write to."""
    from wick import fileops, sandbox

    if not video_encoders.encoder_works("libsvtav1"):
        pytest.skip("no SVT-AV1")
    info = probe_video(scenes)
    s = Settings(video_codec="av1", video_encoder="cpu", video_quality="custom", video_crf=45)
    s.validate()
    in_worker: list[str] = []
    real = sandbox.run_tool

    def spy(cmd, *a, **k):
        if "-progress" in cmd:                         # (the encodes: each part is checked in a worker anyway)
            in_worker.append(Path(cmd[-1]).name)
        return real(cmd, *a, **k)

    planned: list[int] = []
    real_plan = chunked.plan_parts
    monkeypatch.setattr(chunked, "plan_parts", lambda *a: (lambda p: (planned.append(len(p)), p)[1])(real_plan(*a)))
    monkeypatch.setattr(sandbox, "run_tool", spy)
    monkeypatch.setattr(chunked, "part_workers", lambda info, s: (2, 2))
    with fileops.working_beside(scenes):
        out, _ = video.convert_video(scenes, info, Plan(True, target_ext=".mkv"), s)
        assert _frames(out) == 300
    parts = {name for name in in_worker if name.startswith("part-") and name.endswith(".tmp.mkv")}
    assert planned and len(parts) == planned[0] > 1


@pytest.mark.skipif(not have("ffmpeg"), reason="needs ffmpeg")
def test_pausing_a_video_in_parts_waits_between_parts(scenes, small_parts, monkeypatch):
    """Pause used to wait for the whole video: in parts it stops at the next part (the ones under way finish and
    are kept), says so, and carries on with the rest."""
    from wick import steps

    if not video_encoders.encoder_works("libsvtav1"):
        pytest.skip("no SVT-AV1")
    info = probe_video(scenes)
    s = Settings(video_codec="av1", video_encoder="cpu", video_quality="custom", video_crf=45)
    s.validate()
    real = tools.run_ffmpeg_progress
    started: list[str] = []
    pause, holding, carry_on = threading.Event(), threading.Event(), threading.Event()

    def counting(args, duration, on_progress=None, c=None):
        if "part-" in str(args[-1]):
            started.append(str(args[-1]))
            if len(started) == 2:
                pause.set()                      # paused while the second part is encoding
        return real(args, duration, on_progress, c)

    said: list[str] = []

    def report(message):
        said.append(message)
        if message.startswith("Paused: 2 of"):
            holding.set()
            carry_on.wait(60)
            pause.clear()

    monkeypatch.setattr(tools, "run_ffmpeg_progress", counting)
    monkeypatch.setattr(chunked, "part_workers", lambda info, s: (1, 2))
    plan = Plan(True, target_ext=".mkv")
    result: list = []

    def run():
        with steps.reporting(report), tools.pausing(pause):
            result.append(video.convert_video(scenes, info, plan, s))

    t = threading.Thread(target=run)
    t.start()
    assert holding.wait(120)
    assert len(started) == 2                     # nothing new started while paused
    carry_on.set()
    t.join(300)
    assert result and _frames(result[0][0]) == 300 and len(started) == len(chunked.plan_parts(
        info.duration, info.fps, chunked.scene_cuts(scenes, info)))
    assert any(m.startswith("Encoding 4 parts") for m in said[said.index(next(
        m for m in said if m.startswith("Paused: 2 of"))):])           # (and it says it's encoding again)


def test_parts_folders_are_never_scanned(tmp_path):
    from wick.scanner import scan

    folder = tmp_path / (chunked.PARTS_PREFIX + "abc")
    folder.mkdir()
    (folder / "part-0000.mkv").write_bytes(b"x" * 20_000_000)
    s = Settings(include_hidden=True, min_video_mb=0)
    assert not [e for e in scan([tmp_path], s, probe=False).entries if chunked.PARTS_PREFIX in str(e.path)]


def test_old_parts_are_pruned(tmp_path):
    folder = tmp_path / (chunked.PARTS_PREFIX + "old")
    folder.mkdir()
    chunked._note_folder(folder)
    assert chunked.prune(max_age_days=1) == 0 and folder.exists()
    assert chunked.prune(max_age_days=-1) >= 1 and not folder.exists()


def test_grain_is_measured(tmp_path):
    """The noise estimate follows the real noise; clean video gets no grain synthesis."""
    s = Settings()
    levels = []
    for strength in (0, 5, 12):
        p = tmp_path / f"g{strength}.mp4"
        subprocess.run([FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i",
                        f"color=c=0x707070:s=640x360:d=2,drawbox=x=100:y=80:w=200:h=120:color=0xc0a080:t=fill,"
                        f"noise=alls={strength}:allf=t", "-c:v", "libx264", "-crf", "2", "-pix_fmt", "yuv420p",
                        str(p)], check=True)
        info = probe_video(p)
        levels.append(video_look.grain_level(p, info, s, "libsvtav1"))
    assert levels[0] == 0 and 0 < levels[1] < levels[2]
    assert video_look.grain_level(p, info, s, "hevc_nvenc") == 0                # only SVT-AV1 re-creates grain
    assert video_look.grain_level(p, info, Settings(video_grain="off"), "libsvtav1") == 0
    args = video_args.build_args(p, tmp_path / "o.mkv", info, s, "libsvtav1", 30, tuning=video_args.Tuning(10, 4))
    svt = args[args.index("-svtav1-params") + 1]
    assert "film-grain=10:film-grain-denoise=1:lp=4" in svt and svt.startswith(video_encoders.svt_tuning())


def test_quality_measures():
    assert quality.Score("Butteraugli", 0.8).meets("identical") and not quality.Score("Butteraugli", 2.5).meets("good")
    assert quality.worst([quality.Score("Butteraugli", 0.8), quality.Score("Butteraugli", 1.9)]).value == 1.9
    assert quality.worst([quality.Score("VMAF", 97), quality.Score("VMAF", 91)]).value == 91
    assert str(quality.Score("XPSNR", 41.234)) == "XPSNR 41.2 dB"
    assert quality.video_metric("nonsense") == quality.video_metric("auto")
    if not quality._metric_works("XPSNR"):                     # (ffmpeg before 7.1)
        assert quality.video_metric("xpsnr") == quality.video_metric("auto")


@pytest.mark.skipif(not have("butteraugli_main"), reason="needs butteraugli_main")
def test_frame_measures_compare_the_same_moments(scenes):
    """Butteraugli and SSIMULACRA2 score frames taken at the same moments: the video against itself is perfect,
    against a blurred copy it isn't."""
    info = probe_video(scenes)
    size = (info.width, info.height)
    same = quality.score_video_output(scenes, scenes, 1.0, 2.0, size, metric="Butteraugli")
    assert same.value < 0.05
    blurred = scenes.with_name("blurred.mp4")
    subprocess.run([FFMPEG, "-v", "error", "-y", "-i", str(scenes), "-vf", "gblur=sigma=3", "-c:a", "copy",
                    str(blurred)], check=True)
    assert quality.score_video_output(scenes, blurred, 1.0, 2.0, size, metric="Butteraugli").value > 2
    if quality.image_metric() == "SSIMULACRA2":
        assert quality.score_video_output(scenes, scenes, 1.0, 2.0, size, metric="SSIMULACRA2-video").value > 90
    # A result whose picture starts a little later in its file (room made for an audio encoder's lead-in) is
    # still compared frame for frame, not with the neighbouring frame.
    late = scenes.with_name("late.mkv")
    subprocess.run([FFMPEG, "-v", "error", "-y", "-itsoffset", "0.023", "-i", str(scenes), "-i", str(scenes),
                    "-map", "0:v", "-map", "1:a", "-c", "copy", str(late)], check=True)
    assert quality.score_video_output(scenes, late, 1.0, 2.0, size, metric="Butteraugli").value < 0.05


def test_encoder_settings_are_checked_not_assumed(monkeypatch):
    """SVT-AV1 ignores settings it doesn't know (only warning), so each extra is tried and a warning counts as
    unsupported; the combinations used here must all be accepted."""
    ffmpeg = tools.find_tool("ffmpeg")
    if not video_encoders.encoder_works("libsvtav1"):
        pytest.skip("no SVT-AV1")
    assert not video_encoders._test_encode(ffmpeg, "libsvtav1", ("-svtav1-params", "no-such-setting=1"))
    tuning = video_encoders.svt_tuning()
    assert tuning.startswith("tune=0") or tuning == ""
    used = ":".join(p for p in (tuning, "film-grain=10:film-grain-denoise=1", "lp=2") if p)
    assert video_encoders._test_encode(ffmpeg, "libsvtav1", ("-svtav1-params", used))


def test_nvenc_uses_the_best_tuning_the_gpu_takes(monkeypatch):
    """Ultra high quality where the GPU takes it, else high quality at p7, else the basic settings; split-frame
    encoding only for 4K and up, and only where it works. The availability test always uses the basic ones."""
    accepted: set[str] = {"hq"}
    seen: list[tuple] = []

    def fake(ffmpeg, encoder, options=None, size="320x240"):
        seen.append((options, size))
        if options is None:
            return True
        return options[3] in accepted and ("-split_encode_mode" not in options or "split" in accepted)

    monkeypatch.setattr(video_encoders, "_test_encode", fake)
    for accepted_now, want in (({"uhq", "hq", "split"}, "uhq"), ({"hq"}, "hq")):
        detected.forget()
        accepted.clear()
        accepted.update(accepted_now)
        args = video_encoders.gpu_quality_args("av1_nvenc", 30, pixels=3840 * 2160)
        assert args[:4] == ["-preset", "p7", "-tune", want] and "-rc-lookahead" in args
        assert ("-split_encode_mode" in args) == ("split" in accepted_now)
        assert "-split_encode_mode" not in video_encoders.gpu_quality_args("av1_nvenc", 30, pixels=1920 * 1080)
    assert video_encoders.gpu_quality_args("av1_nvenc", 30, tuned=False)[:4] == list(video_encoders.NVENC_BASIC)
    detected.forget()



@pytest.mark.parametrize("kind", ["30 fps", "60 fps", "repeated frames", "interlaced", "older FFmpeg"])
def test_each_frame_is_compared_with_its_own_original(tmp_path, monkeypatch, kind):
    """A nearly lossless copy scores nearly perfect. Matroska's times (whole milliseconds) used to pair every third
    frame of a 30 fps video with the one before it, and a video whose repeats are dropped, or whose fields are joined,
    was compared with an original that still had them: Smart quality then always took its best (largest) setting."""
    src = tmp_path / "src.mp4"
    # (moves by a few pixels a frame: a neighbouring frame looks clearly different)
    picture = f"testsrc2=s=320x180:d=4:r={60 if kind == '60 fps' else 24 if kind == 'repeated frames' else 30}"
    chain, extra = "null", []
    if kind == "repeated frames":
        chain = "fps=30"
    elif kind == "interlaced":
        picture = "testsrc2=s=320x180:d=4:r=60"
        chain, extra = "tinterlace=interleave_top,setfield=tff", ["-flags", "+ildct+ilme", "-x264-params", "tff=1"]
    subprocess.run([FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", picture, "-vf", chain, "-c:v", "libx264", "-crf",
                    "4", "-preset", "veryfast", "-pix_fmt", "yuv420p", *extra, str(src)], check=True)
    info = probe_video(src)
    info.cadence = 5 if kind == "repeated frames" else 0
    assert info.interlaced is (kind == "interlaced")
    if kind == "older FFmpeg":
        monkeypatch.setattr(quality, "_pairs_nearest", lambda name: False)
    s = Settings(video_codec="hevc", video_encoder="cpu", video_effort="veryfast")
    size, prepare = video_args.frame_size(info, s), video_args.reference_filter(info, s)
    whole, sample = tmp_path / "whole.mkv", tmp_path / "sample.mkv"
    subprocess.run(video_args.build_args(src, whole, info, s, "libx265", 6, progress=False), check=True)
    for start in (1.0, 1.508):
        subprocess.run(video_args.build_args(src, sample, info, s, "libx265", 6, segment=(start, 2.0), progress=False),
                       check=True)
        for metric, least in (("SSIM-video", 0.985), ("VMAF", 95.0)):
            if metric == "VMAF" and not quality.has_vmaf():
                continue
            scores = {"sample": quality.score_video_segment(src, start, 2.0, sample, size, prepare, metric),
                      "whole": quality.score_video_output(src, whole, start, 2.0, size, prepare, metric)}
            assert all(x.value > least for x in scores.values()), (start, metric, scores)


@pytest.mark.parametrize("target", ["good", "identical", "out of reach"])
def test_a_short_clips_chosen_try_is_the_result(tmp_path, monkeypatch, target):
    """The sample of a short clip is all of it, so the try that's chosen (or the best there is) is used as it is:
    the same file as encoding it once more, with its sound, checked and scored."""
    if not (quality.has_vmaf() and video_encoders.encoder_works("libsvtav1")):
        pytest.skip("needs VMAF and SVT-AV1")
    src = tmp_path / "clip.mp4"
    subprocess.run([FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=320x180:d=3:r=30", "-f", "lavfi", "-i",
                    "sine=d=3", "-c:v", "libx264", "-crf", "8", "-preset", "veryfast", "-pix_fmt", "yuv420p", "-c:a",
                    "aac", str(src)], check=True)
    s = Settings(video_codec="av1", video_encoder="cpu", smart_quality=True, require_savings=False, video_grain="off",
                 smart_target="good" if target == "good" else "identical")
    if target == "out of reach":
        monkeypatch.setitem(quality.THRESHOLDS["VMAF"], "identical", 101.0)
    ran: list[list[str]] = []
    real = tools.run_ffmpeg_progress
    monkeypatch.setattr(tools, "run_ffmpeg_progress", lambda args, *a, **k: (ran.append(list(args)), real(args, *a, **k)))
    info = probe_video(src)
    plan = Plan(True, "", ".mp4", 0, route="video")
    out, _used = video.convert_video(src, info, plan, s)
    tried = [int(a[a.index("-crf") + 1]) for a in ran]
    assert len(tried) == len(set(tried)), "a setting was encoded twice"
    chosen = int(re.search(r"CRF (\d+)", plan.outcome).group(1))
    assert chosen in tried and ("target not reached" in plan.outcome) is (target == "out of reach")
    assert "VMAF" in plan.outcome and len(probe_video(out).audio_streams()) == 1
    again = tmp_path / "again.mp4"
    subprocess.run(video_args.build_args(src, again, info, s, "libsvtav1", chosen, progress=False), check=True)
    assert abs(again.stat().st_size - out.stat().st_size) <= 0.02 * again.stat().st_size
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted({"clip.mp4", "again.mp4", out.name})


def test_the_guided_search_makes_the_same_choice():
    """Where the first tries go depends on the scores; what is chosen doesn't."""
    for encoder, top, slope in itertools.product(video_quality.SMART_STEPS, (99.9, 97.0, 95.0, 94.0), (0.02, 0.06, 0.2, 0.7)):
        steps = video_quality.SMART_STEPS[encoder]
        for target in ("identical", "high", "good"):
            def attempt(q, top=top, slope=slope, target=target, steps=steps):
                score = quality.Score("VMAF", top - slope * abs(q - steps[0]))
                return score.meets(target), score
            by_halves = quality.search(steps, attempt)
            assert video_quality.search_setting(encoder, "VMAF", target, attempt) == by_halves
            if by_halves:                      # (as when another stretch settled it)
                assert video_quality.search_setting(encoder, "VMAF", target, attempt, at_most=by_halves[0]) == by_halves
    assert quality.guide("Butteraugli", "good") is None


def test_videos_found_not_worth_it_by_the_old_scores_are_tried_again():
    """Scores used to compare frames with their neighbours: what was learned from those doesn't count. What
    didn't come from a score does."""
    plan = Plan(True, "", ".mp4", 0, route="video")
    old = {}
    for name, s in (("scored", Settings(smart_quality=True)), ("custom", Settings(video_quality="custom"))):
        d = {k: v for k, v in s.to_dict().items() if k not in engine._NOT_OUTPUT}
        blob = json.dumps([d, plan.route, plan.target_ext, plan.resize], sort_keys=True, default=str)
        old[name] = hashlib.sha1(blob.encode(), usedforsecurity=False).hexdigest()[:16] == engine.tried_key(s, plan)
    assert old == {"scored": False, "custom": True}


@pytest.mark.parametrize(("cores", "memory", "expected"), [(1, 16, (1, 1)), (2, 16, (1, 2)), (4, 16, (2, 4)),
                                                          (8, 32, (4, 4)), (32, 64, (6, 5)), (8, 3, (1, 8))])
def test_parts_at_once_follow_the_cores_and_the_memory(scenes, monkeypatch, cores, memory, expected):
    info = probe_video(scenes)
    info.width, info.height = 1920, 1080
    monkeypatch.setattr(chunked.os, "cpu_count", lambda: cores)
    monkeypatch.setattr(tools, "total_memory_gb", lambda: memory)
    assert chunked.part_workers(info, Settings(video_encoder="cpu", video_jobs=1)) == expected


def test_measured_parts_are_short_and_never_too_many():
    """A long part's average can hide a hard stretch, so parts whose quality is measured are short."""
    parts = chunked.plan_parts(120.0, 30.0, [40.0], measured=True)
    assert all(b - a <= chunked.MEASURED_PART_SECONDS + 0.05 for a, b in parts[:-1]) and 40.0 - 0.5 / 30 in [a for a, _ in parts]
    assert len(chunked.plan_parts(120.0, 30.0, [40.0])) < len(parts)
    for hours in (1, 2, 5, 20):
        cuts = [float(t) for t in range(13, hours * 3600, 13)]
        assert len(chunked.plan_parts(hours * 3600.0, 30.0, cuts, measured=True)) <= chunked.MAX_PARTS


def test_tries_are_scored_on_all_kinds_of_frames():
    """Encoders store every 2nd, 4th, 8th (SVT-AV1) or 5th (x265) frame better than the others: scoring in step with
    those scored a try up to 6 points too high."""
    assert all(math.gcd(chunked.SCORED_FRAMES, rhythm) == 1 for rhythm in (2, 3, 5))


@pytest.mark.skipif(not have("ffmpeg"), reason="needs ffmpeg")
def test_a_part_ends_before_the_next_ones_first_frame(tmp_path, monkeypatch):
    """A part's length is rounded to milliseconds: rounded up, it took in the next part's first frame too, which the
    finished video then had twice."""
    src = tmp_path / "clip.mp4"
    subprocess.run([FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=320x180:d=9:r=30", "-c:v", "libx264",
                    "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(src)], check=True)
    info = probe_video(src)
    cuts = [(n - 0.5) / 30 for n in (50, 103, 158, 214)]     # 53 and 56 frames are 1.7667 and 1.8667 s: rounded up
    edges = [0.0, *cuts]
    monkeypatch.setattr(chunked, "plan_parts", lambda *a: list(zip(edges, [*cuts, 0.0], strict=True)))
    s = Settings(video_codec="hevc", video_encoder="cpu", video_quality="custom", video_crf=40)
    counts = []
    real = chunked._SceneEncode.join

    def join(self, *a):
        counts.extend(_frames(self.folder / f"part-{i:04d}.mkv") for i in range(len(self.parts)))
        return real(self, *a)

    monkeypatch.setattr(chunked._SceneEncode, "join", join)
    out = tmp_path / "out.mp4"
    chunked.encode(src, out, info, s, "libx265", 0)
    assert counts == [50, 53, 55, 56, 56] and _frames(out) == 270


@pytest.mark.skipif(not have("ffmpeg"), reason="needs ffmpeg")
def test_a_part_may_end_in_a_gap_between_frames(tmp_path, monkeypatch):
    """Phones record unevenly: a part whose last frame is shown for long isn't a part with frames missing (the
    video was then encoded again as a whole)."""
    src = tmp_path / "clip.mkv"
    subprocess.run([FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=320x180:d=6:r=30", "-vf",
                    "select='not(between(n,80,89))'", "-fps_mode", "vfr", "-c:v", "libx264", "-preset", "ultrafast",
                    "-pix_fmt", "yuv420p", str(src)], check=True)
    cut = 89.5 / 30
    monkeypatch.setattr(chunked, "plan_parts", lambda *a: [(0.0, cut), (cut, 0.0)])
    out = tmp_path / "out.mkv"
    chunked.encode(src, out, probe_video(src), Settings(video_codec="hevc", video_encoder="cpu",
                                                        video_quality="custom", video_crf=40), "libx265", 0)
    assert _frames(out) == _frames(src) == 170
    ours, theirs = _frame_times(out), _frame_times(src)
    assert max(abs(a - b) for a, b in zip(ours, theirs, strict=True)) < 0.002


@pytest.mark.skipif(not have("ffmpeg"), reason="needs ffmpeg")
@pytest.mark.parametrize(("name", "delay", "sound"), [
    ("late.mkv", 0.7, 6.7), ("late.mp4", 0.7, 6.7), ("late-longer.mkv", 0.7, 9), ("longer.mkv", 0, 14),
    ("clock.mkv", 0, 6), ("clock-late.mkv", 0.7, 8)])
def test_sound_may_start_before_the_picture_and_end_after_it(tmp_path, monkeypatch, name, delay, sound):
    """Parts go from the picture's first frame to its last, not over the whole file: a late picture was shown too
    early, with frames twice, or the video was encoded again as a whole."""
    src = tmp_path / name
    subprocess.run([FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", f"sine=d={sound}", "-itsoffset", str(delay),
                    "-f", "lavfi", "-i", "testsrc2=s=320x180:d=6:r=30", "-map", "1:v", "-map", "0:a", "-c:a", "aac",
                    "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                    *(["-output_ts_offset", "5"] if name.startswith("clock") else []), str(src)], check=True)
    monkeypatch.setattr(chunked, "MIN_PART_SECONDS", 1)
    monkeypatch.setattr(chunked, "MAX_PART_SECONDS", 2)
    out = tmp_path / ("out" + (".mp4" if src.suffix == ".mp4" else ".mkv"))
    chunked.encode(src, out, probe_video(src), Settings(video_codec="hevc", video_encoder="cpu",
                                                        video_quality="custom", video_crf=40), "libx265", 0)

    def shown(path: Path) -> list[float]:
        zero = float(subprocess.run([FFPROBE, "-v", "error", "-show_entries", "format=start_time", "-of", "csv=p=0",
                                     str(path)], capture_output=True, text=True).stdout)
        return [t - zero for t in _frame_times(path)]

    assert len(shown(out)) == len(shown(src)) == 180
    assert max(abs(a - b) for a, b in zip(shown(out), shown(src), strict=True)) < 0.03     # (under a frame)


def test_recordings_without_an_index_are_encoded_as_a_whole():
    """FFmpeg can't start at an exact frame in them: parts came out short, and the whole was encoded after all."""
    def info(container: str) -> VideoInfo:
        return VideoInfo("mpeg2video", 1920, 1080, "yuv420p", 25, 600, 8_000_000, 0, container=container)

    s = Settings(video_encoder="cpu")
    assert chunked.applies(info("matroska,webm"), s, "libsvtav1")
    assert not chunked.applies(info("mpegts"), s, "libsvtav1") and not chunked.applies(info("mpeg"), s, "libsvtav1")


def test_a_good_average_does_not_hide_a_bad_moment():
    part = quality.StretchScore("VMAF", 96.0, 85.0)
    assert not part.counted("identical").meets("identical")
    assert quality.StretchScore("VMAF", 96.0, 94.0).counted("identical").meets("identical")
    worse = quality.THRESHOLDS["Butteraugli"]
    assert not quality.StretchScore("Butteraugli", worse["identical"], worse["good"] * 2).counted("identical").meets("identical")


def _clip(path: Path, *filters: str) -> VideoInfo:
    subprocess.run([FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=320x180:d=12:r=30", *filters,
                    "-c:v", "libx264", "-crf", "12", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(path)], check=True)
    info = probe_video(path)
    assert info is not None
    return info


def test_the_worst_seconds_of_a_part_are_found(tmp_path):
    """Two bad seconds inside a good part: the average alone said little about them."""
    _clip(tmp_path / "src.mkv")
    _clip(tmp_path / "bad.mkv", "-vf", "boxblur=6:enable='between(t,5,7)'")
    got = quality.score_part(tmp_path / "src.mkv", 0, 12, tmp_path / "bad.mkv", (320, 180), 30)
    assert got.lowest < got.value - 10


def test_a_picture_that_stands_still_is_measured_too(tmp_path):
    """No frames at all in some of its seconds."""
    _clip(tmp_path / "src.mkv", "-vf", "select='not(between(n,90,270))'", "-fps_mode", "vfr")
    got = quality.score_part(tmp_path / "src.mkv", 0, 12, tmp_path / "src.mkv", (320, 180), 30)
    assert got.value > 90


def test_a_part_that_misses_its_target_is_encoded_again_better(scenes, small_parts, tmp_path, monkeypatch):
    """Every part is measured as it was finally encoded, and only the weak one is done again."""
    s = Settings(video_codec="hevc", video_encoder="cpu", video_grain="off", smart_quality=True)
    encoded: list[tuple[int, int]] = []
    real_encode, real_score = chunked._SceneEncode._encode, chunked._SceneEncode._score

    def encode(self, i, tmp, q, *rest):
        encoded.append((i, q))
        real_encode(self, i, tmp, q, *rest)

    def score(self, i, part, level):
        got = real_score(self, i, part, level)
        if i == 1 and ".tmp" in part.name and len([e for e in encoded if e[0] == 1]) == 1:
            return quality.StretchScore(got.metric, 80.0, 80.0)
        return quality.StretchScore(got.metric, 99.0, 99.0) if ".tmp" in part.name else got

    monkeypatch.setattr(chunked._SceneEncode, "_encode", encode)
    monkeypatch.setattr(chunked._SceneEncode, "_score", score)
    monkeypatch.setattr(chunked._SceneEncode, "choose", lambda self, i: (28, 0))
    notes, whole = chunked.encode(scenes, tmp_path / "out.mp4", probe_video(scenes), s, "libx265", 0)
    parts = {i for i, _ in encoded}
    assert len(encoded) == len(parts) + 1 and len(parts) > 2
    first, second = [q for i, q in encoded if i == 1]
    assert second < first and whole is not None and whole.average == pytest.approx(99.0), notes


def test_a_long_videos_score_covers_all_of_it(small_parts, tmp_path, monkeypatch):
    """Scene by scene for real (not encoded as a whole after an error), with the score of every part."""
    monkeypatch.setattr(video_quality, "measure", lambda *a, **k: pytest.fail("only three stretches measured"))
    s = Settings(video_codec="hevc", video_encoder="cpu", video_grain="off", smart_quality=True)
    src = tmp_path / "src.mkv"
    info = _clip(src)
    plan = Plan(True, target_ext=".mp4")
    video.convert_video(src, info, plan, s)
    assert "scene by scene" in plan.outcome and "on average" in plan.outcome and "at its lowest" in plan.outcome
