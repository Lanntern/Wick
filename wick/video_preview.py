"""A short sample of a video, encoded and compared with the original, for the preview."""

from __future__ import annotations

import dataclasses
import os
import shutil
import tempfile
import threading
from dataclasses import dataclass, field
from pathlib import Path

from . import steps, tools
from . import video_encoders as encoders
from .fileops import remove_quietly, work_name
from .probe import VideoInfo
from .settings import VideoSettings
from .video_args import build_args, codec_for, display_filter, frame_size, measures_quality, reference_filter
from .video_look import detect_bars
from .video_quality import smart_quality


@dataclass
class VideoPreview:
    before: bytes          # PNG of a source frame (source resolution)
    after: bytes           # PNG of the same frame from the sample encode
    est_size: int          # whole-file size estimated from the sample's bitrate
    start: float
    length: float
    encoder: str
    note: str              # Smart quality choice and/or measured score
    frames: list[tuple[Path, Path]] = field(default_factory=list)   # [(original frame PNG path, compressed frame PNG path)]
    times: list[float] = field(default_factory=list)    # position of each frame in the video (seconds)
    folder: Path | None = None                   # temp folder holding the frames (caller removes it)


PREVIEW_SECONDS = 6.0
_DEFAULT_AUDIO_BPS = 160_000  # when the source audio bitrate isn't known


def _frame_png(path: Path, at: float, stream: str, vf: str = "") -> bytes:
    ffmpeg = tools.require("ffmpeg")
    proc = tools.run([ffmpeg, *tools.FFMPEG_QUIET, "-ss", f"{max(0.0, at):.3f}", "-i",
                      str(path), "-map", stream, *(["-vf", vf] if vf else []), "-frames:v", "1", "-f", "image2pipe",
                      "-c:v", "png", "-"], timeout=300, text=False, untrusted=True)
    if not proc.stdout:
        raise RuntimeError("Couldn't read a frame for the preview")
    return proc.stdout


def _frame_sequence(path: Path, stream: str, folder: Path, prefix: str, count: int, length: float,
                    start: float | None = None, vf: str = "") -> list[Path]:
    """``count`` evenly spaced frames (PNG files) from the first ``length`` seconds (after ``start``)."""
    ffmpeg = tools.require("ffmpeg")
    args = [ffmpeg, *tools.FFMPEG_QUIET]
    if start is not None:
        args += ["-ss", f"{start:.3f}", "-t", f"{length:.3f}"]
    chain = ",".join(x for x in (vf, f"fps={count / length:.6f}") if x)
    args += ["-i", str(path), "-map", stream, "-vf", chain, "-frames:v", str(count),
             str(folder / f"{prefix}_%03d.png")]
    tools.run(args, timeout=600, untrusted=True)
    return sorted(folder.glob(f"{prefix}_*.png"))


def preview_video(src: Path, info: VideoInfo, s: VideoSettings, cancel: threading.Event | None = None,
                  start: float | None = None, frame_count: int = 12) -> VideoPreview:
    """Encode a short sample (from the middle, or from ``start``), measure it, estimate the full result,
    and extract matching frames from the original and the sample for a side-by-side comparison."""

    from . import quality

    codec = codec_for(info, s)
    encoder = encoders.choose_encoder(codec, s.video_encoder)
    if s.video_crop_bars:
        bars = detect_bars(src, info, cancel)
        if bars:
            info = dataclasses.replace(info, crop=bars)
    q, note = None, ""
    if measures_quality(s):
        q, note = smart_quality(src, info, s, encoder, cancel)
    elif s.video_quality != "custom":           # (Custom's value is in the description already)
        note = f"{encoders.quality_label(encoder)} {encoders.encoder_quality(s, encoder)}"
    length = min(PREVIEW_SECONDS, info.duration)
    if start is None:
        start = info.duration / 2 - length / 2
    start = max(0.0, min(start, info.duration - length))
    sample = work_name(src.parent, ".mkv", "-preview")
    try:
        steps.report(f"Encoding {codec.upper()} preview sample ({encoder})")
        try:
            tools.run(build_args(src, sample, info, s, encoder, q, segment=(start, length), progress=False),
                      timeout=1800)
        except tools.ToolError:
            if s.video_encoder != "auto" or encoder == encoders.CPU_ENCODERS[codec]:
                raise
            encoder, q, note = encoders.CPU_ENCODERS[codec], None, ""
            tools.run(build_args(src, sample, info, s, encoder, segment=(start, length), progress=False),
                      timeout=1800)
        if cancel is not None and cancel.is_set():
            raise tools.Cancelled()
        video_bps = sample.stat().st_size * 8 / max(0.1, length)
        audio_bps = len(info.audio_streams()) * (s.audio_bitrate * 1000 if s.audio_bitrate else _DEFAULT_AUDIO_BPS)
        est = int((video_bps + audio_bps) * info.duration / 8)
        # Always show how close the sample is (a measured choice puts its setting in front).
        steps.report("Measuring preview quality")
        try:
            size = frame_size(info, s)
            sc = quality.score_video_segment(src, start, length, sample, size, reference_filter(info, s))
            note = f"{note}, {sc} ({sc.verdict()})" if note else f"{sc} ({sc.verdict()})"
        except tools.Cancelled:
            raise
        except Exception:  # noqa: BLE001 - the score is a bonus
            from .log import log

            log.warning("Preview quality measurement unavailable for %s", src, exc_info=True)
        mid = length / 2
        steps.report("Extracting comparison frames")
        show = display_filter(info)
        tone = show.replace("bwdif=mode=send_frame,", "").replace("bwdif=mode=send_frame", "")  # sample: progressive
        before = _frame_png(src, start + mid, f"0:{info.main_video_index}", show)
        after = _frame_png(sample, mid, "0:v:0", tone)
        # (in the decoder workers' folder: ffmpeg writes the frames from inside one, where it can't write elsewhere)
        from . import sandbox

        os.makedirs(sandbox.tmp_dir(), exist_ok=True)
        folder = Path(tempfile.mkdtemp(prefix="wick-preview-", dir=sandbox.tmp_dir()))
        frames, times = [], []
        try:
            a = _frame_sequence(src, f"0:{info.main_video_index}", folder, "a", frame_count, length, start, show)
            b = _frame_sequence(sample, "0:v:0", folder, "b", frame_count, length, vf=tone)
            frames = list(zip(a, b, strict=False))     # (the shorter sequence decides)
            times = [start + i * length / frame_count for i in range(len(frames))]
        except tools.Cancelled:
            shutil.rmtree(folder, ignore_errors=True)
            raise
        except Exception:  # noqa: BLE001 - the single middle frame still works
            from .log import log

            log.warning("Preview frame sequence unavailable for %s; using a single frame", src, exc_info=True)
        return VideoPreview(before, after, est, start, length, encoder, note, frames, times, folder)
    finally:
        remove_quietly(sample)
