"""Scene-by-scene video encoding: the video is split at scene changes into parts that are encoded side by side
(faster on many-core processors), each part at the quality its own scenes need when Smart quality is on (quiet
scenes stop wasting space, busy ones get enough), and the parts are joined and the soundtrack, subtitles and
chapters taken from the original.

Finished parts are kept (in a hidden folder next to the video) until the whole video is done, so a video that's
stopped, or interrupted by a crash or a restart, carries on where it was the next time it's compressed with the
same settings. Parts left behind are removed after PARTS_KEEP_DAYS.

Processor encoders only (a graphics card has one encoder: nothing to run side by side). A part is exactly the
frames from one cut to the next: each starts and ends halfway between two frames, and ffmpeg's accurate seeking
keeps precisely the frames inside.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import math
import os
import re
import shutil
import threading
import time
from collections.abc import Callable
from concurrent.futures import FIRST_EXCEPTION, Future, ThreadPoolExecutor, wait
from pathlib import Path
from typing import NamedTuple

from . import steps, tools
from .fileops import in_same_job, open_to_workers, remove_quietly
from .formats import plural
from .probe import VideoInfo, probe_video
from .scanner import PARTS_PREFIX
from .settings import VideoSettings
from .video import drops_repeats, has_filter
from .video_encoders import is_gpu

PARTS_VERSION = 4
PARTS_KEEP_DAYS = 14
MIN_VIDEO_SECONDS = 90        # shorter videos are encoded as a whole
MIN_PART_SECONDS = 10.0       # parts at least this long (more parts cost more start-ups and seeks)...
MAX_PART_SECONDS = 45.0       # ...and at most this long (long scenes are split evenly)...
# ...or this, when each part's quality is measured: a part is judged by its average, and in a longer one an easy
# stretch hid a hard one (4 seconds at 92 in a part that scored 95). It costs little: encoders start afresh
# (a keyframe) every 5 to 8 seconds anyway.
MEASURED_PART_SECONDS = 12.0
# Every seventh frame of a try is scored. Encoders store some frames better than the ones between, in a rhythm of
# 2, 4, 8... (SVT-AV1) or 5 (x265): every fourth or fifth scored up to 6 VMAF points above the whole, every seventh
# within 1.
SCORED_FRAMES = 7
MAX_PARTS = 1200
SCENE_THRESHOLD = 12          # ffmpeg scdet: how different two frames must be to count as a cut (0-100)


def applies(info: VideoInfo, s: VideoSettings, encoder: str) -> bool:
    """Not for TV recordings and DVDs: they have no index, so FFmpeg can't start at an exact frame and every part
    would miss some."""
    return (s.video_chunked and not is_gpu(encoder) and info.duration >= MIN_VIDEO_SECONDS
            and info.container not in ("mpegts", "mpeg")
            and info.fps > 0 and not drops_repeats(info, s))


# ---------------------------------------------------------------- where the cuts go
def scene_cuts(src: Path, info: VideoInfo, cancel: threading.Event | None = None) -> list[float]:
    """Times (seconds) of the first frame of each new scene, found on a small copy of the picture."""

    if not has_filter("scdet"):
        return []
    ffmpeg = tools.require("ffmpeg")
    args = [ffmpeg, *tools.FFMPEG_BASE, "-v", "info", "-i", str(src), "-map", f"0:{info.main_video_index}",
            "-an", "-sn", "-dn", "-vf", f"scale=-2:180,scdet=threshold={SCENE_THRESHOLD}", "-f", "null", "-"]
    if cancel is not None and cancel.is_set():
        raise tools.Cancelled()
    proc = tools.run(args, timeout=max(600.0, info.duration * 3), check=False)
    return sorted({float(t) for t in re.findall(r"lavfi\.scd\.time:\s*([0-9.]+)", proc.stderr)})


def plan_parts(duration: float, fps: float, cuts: list[float], measured: bool = False) -> list[tuple[float, float]]:
    """(start, end) of each part, in seconds; boundaries halfway between frames, the last part open-ended
    (end 0: to the end of the video). ``measured``: each part's quality is chosen by measuring it."""
    half = 0.5 / fps
    shortest = max(MIN_PART_SECONDS, duration / MAX_PARTS)
    longest = max(MEASURED_PART_SECONDS if measured else MAX_PART_SECONDS, 2 * duration / MAX_PARTS)
    edges = [0.0]
    for cut in cuts:
        at = cut - half
        if at - edges[-1] >= shortest and duration - at >= shortest:
            edges.append(at)
    edges.append(duration)
    starts: list[float] = []
    for a, b in zip(edges, edges[1:], strict=False):
        pieces = max(1, math.ceil((b - a) / longest - 1e-6))
        step = (b - a) / pieces
        for k in range(pieces):
            # (split points inside a scene fall halfway between frames too)
            starts.append(a if k == 0 else (round((a + k * step) * fps) - 0.5) / fps)
    return [(start, starts[i + 1] if i + 1 < len(starts) else 0.0) for i, start in enumerate(starts)]


class Picture(NamedTuple):
    """When the main video's picture is shown, in seconds of the file's own time (``zero``: what the file calls 0,
    as MPEG-TS clocks start anywhere). Sound can start before it and go on after it."""
    first: float
    last: float
    zero: float


def picture_times(src: Path, info: VideoInfo) -> Picture:
    """The times of the picture's first and last frame."""
    ffprobe = tools.require("ffprobe")
    # From shortly before the end: FFprobe goes back to the last keyframe, wherever the picture ends. Some formats
    # can't be searched like that: all of it is read then (only the packets, nothing is decoded).
    for near_end in (["-read_intervals", f"{max(0.0, info.duration - 1):.3f}%"], []):
        proc = tools.run([ffprobe, "-v", "error", "-select_streams", _video_stream_number(info), *near_end,
                          "-show_entries", "packet=pts_time:stream=start_time:format=start_time", "-of", "json",
                          str(src)], timeout=600, check=False)
        try:
            found = json.loads(proc.stdout)
        except ValueError:
            continue
        times = [float(p["pts_time"]) for p in found.get("packets", []) if "pts_time" in p]
        if times:
            zero = float(found.get("format", {}).get("start_time", 0))
            first = float((found.get("streams") or [{}])[0].get("start_time", zero))
            return Picture(max(0.0, first - zero), max(times) - zero, zero)
    return Picture(0.0, info.duration - 1 / info.fps, 0.0)


def edge_frames(src: Path, info: VideoInfo, parts: list[tuple[float, float]],
                picture: Picture) -> tuple[list[float], list[float]]:
    """The times in the original of each part's first and last frame. Parts are joined at exactly the first ones (so
    nothing drifts against the soundtrack, whatever the frame rate, steady or variable); the last ones say how long
    each part must come out, when the frames around a cut are far apart."""
    from .video import two_at_a_time

    ffprobe = tools.require("ffprobe")

    def around(part: tuple[float, float]) -> tuple[float, float]:
        start = part[0]
        at = start + picture.zero
        # (an end time, not "+4": that counts from the keyframe FFprobe goes back to, and can end before the cut)
        proc = tools.run([ffprobe, "-v", "error", "-select_streams", _video_stream_number(info),
                          "-read_intervals", f"{max(0.0, at - 2):.3f}%{at + 2:.3f}", "-show_entries", "frame=pts_time",
                          "-of", "csv=p=0", str(src)], timeout=300, check=False)
        times = [float(t) - picture.zero for t in re.findall(r"^\s*([0-9.]+)", proc.stdout, re.M)]
        half = 0.5 / info.fps
        return (max((t for t in times if t < start), default=start - half),
                min((t for t in times if t >= start), default=start + half))

    edges = two_at_a_time(around, parts[1:])
    return [picture.first, *(first for _, first in edges)], [*(last for last, _ in edges), picture.last]


def _video_stream_number(info: VideoInfo) -> str:
    """ffprobe's selector for the main video stream (v:N among video streams)."""
    videos = [st.index for st in info.streams if st.kind == "video"]
    return f"v:{videos.index(info.main_video_index)}" if info.main_video_index in videos else "v:0"


def part_workers(info: VideoInfo, s: VideoSettings) -> tuple[int, int]:
    """(parts encoded at once, encoder threads each): a part for every two cores, with four threads or more, as an
    encoder doesn't keep its cores busy all the time (on 4 cores, two parts instead of one: 4-11% faster for AV1,
    18% for HEVC, and the same files; three gained nothing more at 1080p). Fewer parts when memory is short (an
    SVT-AV1 instance needs roughly 1.5 GB at 1080p, 5 GB at 4K) or when several videos run at once."""
    from .video import parallel_videos

    cores = os.cpu_count() or 4
    pixels = max(1, info.width * info.height)
    per_part_gb = 0.5 + 1.0 * pixels / (1920 * 1080)
    by_memory = max(1, int(tools.total_memory_gb() * 0.6 / per_part_gb))
    workers = max(1, min(cores // 2, 6, by_memory) // max(1, parallel_videos(s)))
    return workers, max(min(4, cores), cores // workers)


# ---------------------------------------------------------------- the parts folder
def _registry() -> Path:
    from .journal import data_dir

    return data_dir() / "video-parts.json"


def _note_folder(folder: Path) -> None:
    try:
        reg = json.loads(_registry().read_text("utf-8"))
    except (OSError, ValueError):
        reg = {}
    reg[str(folder)] = time.time()
    try:
        _registry().write_text(json.dumps(reg), "utf-8")
    except OSError:
        pass


def _forget_folder(folder: Path) -> None:
    try:
        reg = json.loads(_registry().read_text("utf-8"))
        reg.pop(str(folder), None)
        _registry().write_text(json.dumps(reg), "utf-8")
    except (OSError, ValueError):
        pass


def prune(max_age_days: float = PARTS_KEEP_DAYS) -> int:
    """Remove parts of videos that weren't carried on within ``max_age_days``. Returns how many folders."""
    try:
        reg = json.loads(_registry().read_text("utf-8"))
    except (OSError, ValueError):
        return 0
    now, removed = time.time(), 0
    for folder, used in list(reg.items()):
        if now - used > max_age_days * 86400:
            path = Path(folder)
            if path.name.startswith(PARTS_PREFIX):          # (only ever our own folders)
                shutil.rmtree(path, ignore_errors=True)
            reg.pop(folder)
            removed += 1
    try:
        _registry().write_text(json.dumps(reg), "utf-8")
    except OSError:
        pass
    return removed


def parts_folder(src: Path, s: VideoSettings, encoder: str, grain: int) -> Path:
    """Next to the video (same drive as the result, so space is checked where it's needed), named after
    everything that shapes the parts, so changed settings or a changed file start afresh."""
    st = src.stat()
    shaping = {k: v for k, v in s.to_dict().items() if k.startswith(("video_", "smart_")) and k != "video_jobs"}
    shaping.update(require_savings=s.require_savings, min_savings_pct=s.min_savings_pct)
    key = json.dumps([PARTS_VERSION, str(src.resolve()), st.st_size, st.st_mtime_ns, encoder, grain, shaping],
                     sort_keys=True, default=str)
    return src.parent / (PARTS_PREFIX + hashlib.sha256(key.encode()).hexdigest()[:16])


# ---------------------------------------------------------------- encoding
def encode(src: Path, out: Path, info: VideoInfo, s: VideoSettings, encoder: str, grain: int,
           on_progress: Callable[[float], None] | None = None,
           cancel: threading.Event | None = None, fonts=None) -> tuple[Path, list[str]]:
    """Encode ``src`` scene by scene into ``out`` (with all the other tracks; ``fonts``: a subfonts.FontPlan).
    Returns (out, notes)."""
    job = _SceneEncode(src, info, s, encoder, grain, on_progress, cancel or threading.Event())
    job.encode_parts()
    job.join(out, fonts)
    return out, job.notes()


class _SceneEncode:
    """A video encoded in parts cut at scene changes, several at a time, each at the quality its scene needs.
    The parts are kept in a folder (parts_folder) until the whole video is done, so a stopped job carries on."""

    def __init__(self, src: Path, info: VideoInfo, s: VideoSettings, encoder: str, grain: int,
                 on_progress: Callable[[float], None] | None, cancel: threading.Event):
        from . import quality
        from .video import frame_size, measures_quality

        self.src, self.info, self.s, self.encoder, self.grain = src, info, s, encoder, grain
        self.on_progress, self.cancel = on_progress, cancel
        self.pause = tools.pause_switch()      # (the job's: while it's set, no new part starts)
        self.stop = threading.Event()          # set by the user's cancel, or when a part fails: the others stop too
        self.lock = threading.Lock()
        prune()
        self.folder = parts_folder(src, s, encoder, grain)
        self.folder.mkdir(exist_ok=True)
        open_to_workers(self.folder)         # (hidden; the restricted worker that encodes the parts writes here)
        _note_folder(self.folder)
        self.state_path = self.folder / "parts.json"
        try:
            self.state = json.loads(self.state_path.read_text("utf-8"))
        except (OSError, ValueError):
            self.state = {}
        if not self.state.get("parts"):
            steps.report("Finding the scene changes")
            picture = picture_times(src, info)
            planned = plan_parts(picture.last + 1 / info.fps, info.fps, scene_cuts(src, info, cancel),
                                 measures_quality(s))
            starts, lasts = edge_frames(src, info, planned, picture)
            self.state = {"parts": planned, "starts": starts, "lasts": lasts, "q": {}, "done": []}
            self.save()
        self.parts: list[tuple[float, float]] = [tuple(p) for p in self.state["parts"]]
        self.done: set[int] = {i for i in self.state.get("done", []) if _part_ok(self.folder, i)}
        self.resumed = len(self.done)
        self.workers, self.threads = part_workers(info, s)
        self.smart = measures_quality(s)
        self.metric = quality.video_metric(s.video_metric)
        self.size = frame_size(info, s)
        starts = self.state["starts"]
        # How long each part comes out: to the end of its last frame, which is shown longer when the next one is late.
        self.expected = [last - first + 1 / info.fps for first, last in zip(starts, self.state["lasts"], strict=True)]
        # Up to just before the next part's first frame: FFmpeg counts a length from the first frame it keeps, and
        # rounds it to milliseconds, so the time between two cuts could take that frame in as well.
        self.lengths = [b - a - 0.001 for a, b in itertools.pairwise(starts)] + self.expected[-1:]
        self.progress = {i: 1.0 for i in self.done}

    def save(self) -> None:
        with self.lock:
            self.state_path.write_text(json.dumps(self.state), "utf-8")

    def report(self) -> None:
        if self.on_progress:
            with self.lock:
                got = sum(self.lengths[i] * f for i, f in self.progress.items())
            self.on_progress(min(1.0, got / max(0.001, self.info.duration)))

    def _segment(self, i: int) -> tuple[float, float]:
        start, end = self.parts[i]
        return start, self.lengths[i] if end else 0

    def choose(self, i: int) -> tuple[int, int]:
        """(quality setting, grain level) for part ``i``. A part whose target can't be reached with grain
        re-created (some textures don't survive the denoising) is encoded with its grain kept instead."""
        from .video import SMART_STEPS
        from .video_encoders import encoder_quality

        if not self.smart:
            return encoder_quality(self.s, self.encoder), self.grain
        if str(i) in self.state["q"]:
            return int(self.state["q"][str(i)]), int(self.state.get("grain", {}).get(str(i), self.grain))
        level = self.grain
        chosen = self._search(i, level)
        if chosen is None and level:
            level = 0
            chosen = self._search(i, 0)
        if chosen is None:
            from .images import NotWorthIt
            from .video import source_rate_limit

            if source_rate_limit(self.info, self.s, self.encoder):
                raise NotWorthIt("Requested video quality cannot be reached within the source bitrate budget; original kept")
        q = chosen[0] if chosen else SMART_STEPS[self.encoder][0]
        with self.lock:
            self.state["q"][str(i)] = q
            self.state.setdefault("grain", {})[str(i)] = level
        self.save()
        return q, level

    def _search(self, i: int, level: int):
        """The quality setting that meets the target for part ``i`` (encoding short probes of it)."""
        from . import quality
        from .video import build_args, reference_filter, search_setting

        s, start = self.s, self.parts[i][0]
        probe = self.folder / f"probe-{i:04d}.mkv"
        target = "identical" if s.video_quality == "identical" else s.smart_target

        def attempt(q: int):
            if self.stop.is_set():
                raise tools.Cancelled()
            try:
                tools.run(build_args(self.src, probe, self.info, s, self.encoder, q, segment=self._segment(i),
                                     progress=False, grain=level, threads=self.threads, probe=True), timeout=3600)
                score = quality.score_video_segment(self.src, start, self.lengths[i], probe, self.size,
                                                    reference_filter(self.info, s), self.metric, level,
                                                    subsample=SCORED_FRAMES)
            finally:
                remove_quietly(probe)
            return score.meets(target), score

        return search_setting(self.encoder, self.metric, target, attempt)

    def one(self, i: int) -> None:
        """Encode part ``i`` (checked for its length) and mark it done."""
        from .video import build_args

        if self.stop.is_set():
            raise tools.Cancelled()
        q, level = self.choose(i)
        target = self.folder / f"part-{i:04d}.mkv"
        tmp = self.folder / f"part-{i:04d}.tmp.mkv"

        def moved(f: float) -> None:
            with self.lock:
                self.progress[i] = f
            self.report()

        remove_quietly(tmp)                   # (one left by a stopped job: the worker may not be able to replace it)
        tools.run_ffmpeg_progress(build_args(self.src, tmp, self.info, self.s, self.encoder, q,
                                             segment=self._segment(i), grain=level, threads=self.threads),
                                  self.lengths[i], moved, self.stop)
        got = probe_video(tmp)
        if got is None or abs(got.duration - self.expected[i]) > 1.5 / self.info.fps:
            remove_quietly(tmp)
            raise tools.ToolError(["part"], 1, f"Part {i + 1} came out {got.duration if got else 0:.2f}s long, "
                                               f"expected {self.expected[i]:.2f}s")
        os.replace(tmp, target)
        (self.folder / f"part-{i:04d}.ok").write_text(str(target.stat().st_size), "utf-8")
        with self.lock:
            self.progress[i] = 1.0
            self.state["done"] = sorted(set(self.state.get("done", [])) | {i})
        self.save()
        self.report()

    def encode_parts(self) -> None:
        """The parts not done yet, several at a time; the first failure (or Stop) stops the others."""
        todo = [i for i in range(len(self.parts)) if i not in self.done]
        steps.report(f"Encoding {len(self.parts)} parts, {self.workers} at a time"
                     + (f" ({self.resumed} already done earlier)" if self.resumed else "")
                     + (": choosing the quality scene by scene" if self.smart else ""))
        self.report()
        if not todo:
            return

        def watch() -> None:                 # the user's Stop reaches every part
            while not self.stop.wait(0.2):
                if self.cancel.is_set():
                    self.stop.set()

        threading.Thread(target=watch, daemon=True).start()
        try:
            with ThreadPoolExecutor(max_workers=self.workers, thread_name_prefix="part") as pool:
                self._run_parts(pool, todo)
        finally:
            self.stop.set()

    def _run_parts(self, pool: ThreadPoolExecutor, todo: list[int]) -> None:
        """Start parts as workers free up. While the job is paused no new part starts: the ones under way finish
        and are kept, and the rest start when it carries on (here, or the next time the video is compressed)."""
        pending: list[int] = list(todo)
        running: set[Future[None]] = set()
        said = ""
        while pending or running:
            paused = self.pause is not None and self.pause.is_set()
            while pending and len(running) < self.workers and not paused and not self.stop.is_set():
                running.add(pool.submit(in_same_job(self.one), pending.pop(0)))
            if paused and pending:
                done = len(self.parts) - len(pending) - len(running)
                now = (f"Paused: {done} of {len(self.parts)} parts done" + (
                       f", {plural(len(running), 'part')} finishing" if running else ""))
                if now != said:
                    steps.report(now)
                    said = now
            elif said:
                steps.report(f"Encoding {len(self.parts)} parts, {self.workers} at a time")
                said = ""
            finished, running = wait(running, timeout=0.25, return_when=FIRST_EXCEPTION) if running else (
                set(), set())
            if not running and not finished:
                self.stop.wait(0.25)                # (paused with nothing running: wait for Carry on, or Stop)
            if self.stop.is_set() and not running and pending:
                pending.clear()
                raise tools.Cancelled()
            failed = [f for f in finished if f.exception() is not None]
            if failed:
                self.stop.set()                       # one part failed (or Stop): the rest stop too
                wait(running)
                errors = [f.exception() for f in (*failed, *running) if f.exception() is not None]
                real = [e for e in errors if not isinstance(e, tools.Cancelled)]
                raise real[0] if real and not self.cancel.is_set() else tools.Cancelled()  # type: ignore[misc]

    def join(self, out: Path, fonts) -> None:
        """The parts joined into one video, then the soundtrack, subtitles and chapters added from the source."""
        from .video import build_args

        steps.report("Joining the parts")
        listing = self.folder / "parts.txt"
        starts = self.state["starts"]
        n = len(self.parts)
        listing.write_text("ffconcat version 1.0\n" + "".join(
            f"file '{(self.folder / f'part-{i:04d}.mkv').as_posix()}'\n"
            + (f"duration {starts[i + 1] - starts[i]:.6f}\n" if i + 1 < n else "")
            for i in range(n)), "utf-8")
        joined = self.folder / "joined.mkv"
        remove_quietly(joined)
        ffmpeg = tools.require("ffmpeg")
        tools.run([ffmpeg, *tools.FFMPEG_QUIET, "-y", "-f", "concat", "-safe", "0", "-i",
                   str(listing), "-c", "copy", str(joined)], timeout=3600)
        steps.report("Adding the soundtrack, subtitles and chapters")
        tools.run_ffmpeg_progress(build_args(self.src, out, self.info, self.s, self.encoder, video_from=joined,
                                             video_delay=starts[0],
                                             grain=self.grain, fonts=fonts), self.info.duration, None, self.cancel)

    def notes(self) -> list[str]:
        notes = [f"encoded scene by scene in {len(self.parts)} parts"
                 + (f", {self.resumed} carried over" if self.resumed else "")]
        kept = sum(1 for v in self.state.get("grain", {}).values() if self.grain and not int(v))
        if kept:
            notes.append(f"grain kept in {plural(kept, 'part')} (needed for the quality target)")
        if self.smart and self.state["q"]:
            from .video_encoders import quality_label

            qs = [int(v) for v in self.state["q"].values()]
            notes.append(f"{quality_label(self.encoder)} {min(qs)}–{max(qs)} by scene" if min(qs) != max(qs)
                         else f"{quality_label(self.encoder)} {qs[0]}")
        return notes


def _part_ok(folder: Path, i: int) -> bool:
    part, mark = folder / f"part-{i:04d}.mkv", folder / f"part-{i:04d}.ok"
    try:
        return part.stat().st_size == int(mark.read_text("utf-8"))
    except (OSError, ValueError):
        return False


def finished(src: Path, s: VideoSettings, encoder: str, grain: int) -> None:
    """The video is done (or was encoded another way): its parts aren't needed any more."""
    folder = parts_folder(src, s, encoder, grain)
    shutil.rmtree(folder, ignore_errors=True)
    _forget_folder(folder)


__all__ = ["applies", "encode", "finished", "prune", "plan_parts", "scene_cuts", "PARTS_PREFIX"]
