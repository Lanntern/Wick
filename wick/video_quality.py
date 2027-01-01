"""Choosing a video's quality by measuring samples (Smart quality), and measuring the finished video."""

from __future__ import annotations

import os
import threading
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import steps, tools
from . import video_encoders as encoders
from .fileops import remove_quietly, work_name
from .images import NotWorthIt
from .probe import VideoInfo
from .settings import VideoSettings
from .video_args import Tuning, build_args, frame_size, measures_quality, reference_filter, source_rate_limit
from .video_look import two_at_a_time

if TYPE_CHECKING:
    from . import quality


def check_quality_budget(score, info: VideoInfo, s: VideoSettings, encoder: str) -> None:
    """A bitrate ceiling must not silently override a measured quality target."""
    target = "identical" if s.video_quality == "identical" else s.smart_target
    if score is not None and source_rate_limit(info, s, encoder) and measures_quality(s) and not score.meets(target):
        raise NotWorthIt("Result misses the requested video quality within the bitrate budget; original kept")


SMART_STEPS = {  # best quality first
    "av1_nvenc": [20, 24, 28, 30, 32, 34, 36, 38, 40, 42, 44],
    "libsvtav1": [20, 24, 28, 30, 32, 34, 36, 38, 40, 42, 44],
    "hevc_nvenc": [18, 21, 24, 26, 28, 30, 32, 34, 36],
    "libx265": [16, 19, 22, 24, 26, 28, 30, 32, 34],
    "av1_qsv": [18, 21, 24, 26, 28, 30, 32, 34, 36, 38],
    "hevc_qsv": [18, 21, 24, 26, 28, 30, 32, 34],
    "av1_amf": [80, 96, 108, 116, 124, 132, 140, 148, 156, 164],
    "hevc_amf": [18, 21, 24, 26, 28, 30, 32, 34],
    "hevc_videotoolbox": [80, 76, 72, 68, 64, 60, 56, 52],
}
# Where the search starts, and how much VMAF a step costs (measured on 19 real clips, for all three targets: 2.5
# tries on average for AV1 and 2.8 for HEVC; by halves, 3.8 and 3.4). They change how long it takes, not the choice.
SEARCH_HINTS = {"libsvtav1": (36, 0.3), "libx265": (24, 1.5)}
SAMPLE_SECONDS = 4.0


def search_setting(encoder: str, metric: str, target: str, attempt: Callable[[int], tuple[bool, quality.Score]],
                   at_most: int | None = None) -> tuple[int, quality.Score] | None:
    """The most compressed setting of ``encoder`` that ``attempt`` finds good enough (quality.search). ``at_most``: a
    setting that probably is, tried first; none beyond it is."""
    from . import quality

    ladder = SMART_STEPS[encoder]
    first, per_step = SEARCH_HINTS.get(encoder, (None, None))
    if at_most is not None:
        ladder, first = ladder[:ladder.index(at_most) + 1], at_most
    return quality.search(ladder, attempt, quality.guide(metric, target, per_step), first)


def sample_segments(duration: float) -> list[tuple[float, float]]:
    """Up to three short, spread-out segments (the whole clip if it's short)."""
    if duration <= 3 * SAMPLE_SECONDS * 1.5:
        return [(0.0, max(0.5, duration))]
    return [(max(0.0, duration * f - SAMPLE_SECONDS / 2), SAMPLE_SECONDS) for f in (0.2, 0.5, 0.8)]


@dataclass
class WholeTries:
    """For a clip so short that the sample is all of it: each try is the finished video itself, and the chosen one
    is left at ``out``, scored, so it needn't be encoded and measured again."""
    out: Path
    encode: Callable[[int, int, Path], None]       # (setting, grain, file)
    score: Any = None                              # the kept try's; None: nothing kept


def smart_quality(src: Path, info: VideoInfo, s: VideoSettings, encoder: str,
                  cancel: threading.Event | None = None, grain: int = 0,
                  whole: WholeTries | None = None) -> tuple[int, str]:
    """Pick the most compressed quality setting whose samples meet the perceptual target."""
    from . import quality

    metric = quality.video_metric(s.video_metric)

    target = "identical" if s.video_quality == "identical" else s.smart_target
    size = frame_size(info, s)
    segments = sample_segments(info.duration)
    samples: list[Path] = []

    if len(segments) > 1:
        whole = None
    asked_grain = grain

    ladder = SMART_STEPS[encoder]

    def attempt(number: int, q: int) -> tuple[bool, quality.Score]:
        start, length = segments[number]
        steps.report(f"Testing {encoders.quality_label(encoder)} {q}: sample {number + 1} of {len(segments)}")
        if cancel is not None and cancel.is_set():
            raise tools.Cancelled()
        sample = work_name(src.parent, whole.out.suffix if whole else ".mkv", "-sample")
        samples.append(sample)
        if whole is not None:
            whole.encode(q, grain, sample)
            score = quality.score_video_output(src, sample, start, length, size, reference_filter(info, s), metric, grain)
            # (or the best there is, as asked for: it's used if none does)
            if score.meets(target) or (q == ladder[0] and grain == asked_grain):
                os.replace(sample, whole.out)
                whole.score = score
        else:
            tools.run(build_args(src, sample, info, s, encoder, q, segment=(start, length), progress=False,
                                 tuning=Tuning(grain=grain)), timeout=1800)
            score = quality.score_video_segment(src, start, length, sample, size, reference_filter(info, s), metric,
                                                grain)
        remove_quietly(sample)
        return score.meets(target), score

    def choose() -> int | None:
        """Every sample has to meet the target, as the finished video is judged by its worst stretch (measure). The
        first one settles a setting; the others usually only confirm it, and search below it when they miss."""
        q = None
        for number in range(len(segments)):
            found = search_setting(encoder, metric, target, partial(attempt, number), at_most=q)
            if found is None:
                return None
            q = found[0]
        return q

    try:
        chosen = choose()
        if chosen is None and grain:
            # Some textures don't survive the denoising: if the target can't be reached with grain re-created,
            # keep the grain instead (the caller sees grain 0 in the choice).
            grain = 0
            chosen = choose()
            if chosen is not None:
                return chosen, f"{encoders.quality_label(encoder)} {chosen} (grain kept)"
    finally:
        remove_quietly(*samples)
    name = encoders.quality_label(encoder)
    if chosen is None:
        if source_rate_limit(info, s, encoder):
            raise NotWorthIt("Requested video quality cannot be reached within the source bitrate budget; original kept")
        return ladder[0], f"{name} {ladder[0]} (target not reached)"
    return chosen, f"{name} {chosen}"


def measure(src: Path, info: VideoInfo, out: Path, s: VideoSettings, cancel: threading.Event | None = None,
            grain: int = 0):
    """How close the finished video is to the original (VMAF, or the measure chosen in the settings) over up to
    three short stretches, the worst one counting. None if it can't be measured."""
    from . import quality

    size = frame_size(info, s)
    metric = quality.video_metric(s.video_metric)

    def score(stretch: tuple[float, float]):
        return quality.score_video_output(src, out, *stretch, size, reference_filter(info, s), metric, grain)

    if cancel is not None and cancel.is_set():
        return None
    try:
        scores = two_at_a_time(score, sample_segments(info.duration))
    except tools.Cancelled:
        raise
    except Exception:  # noqa: BLE001 - a score is information, never a reason to fail
        from .log import log

        log.warning("Video quality measurement unavailable for %s", src, exc_info=True)
        return None
    return quality.worst(scores) if scores else None
