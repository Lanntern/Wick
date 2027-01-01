"""What a video is like before it is encoded: black bars, film grain, a screen recording, silent or repeated
tracks."""

from __future__ import annotations

import hashlib
import re
import threading
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, TypeVar

from . import audio as audio_mod
from . import tools
from .probe import AudioInfo, StreamInfo, VideoInfo
from .settings import VideoSettings
from .video_args import BANDING_GRAIN, packs_as_flac

# Film grain: the noise level (standard deviation, 8-bit scale) in flat areas -> SVT-AV1 film-grain level. Below
# the first step the video counts as clean (digital cameras, animation, screen recordings).
GRAIN_STEPS = ((1.6, 0), (2.5, 6), (3.5, 10), (5.0, 14), (float("inf"), 18))
GRAIN_SAMPLES = 6

_TEXT_SUBTITLES = {"subrip", "srt", "ass", "ssa", "webvtt", "mov_text", "text"}


def find_duplicate_subtitles(src: Path, info: VideoInfo) -> None:
    """Mark text subtitle tracks that repeat another one in the same language (same lines at the same times,
    styling aside). Of each set, a styled (ASS) track is kept over a plain one, else the first."""

    seen: dict[tuple[Any, ...], StreamInfo] = {}
    tracks = sorted((t for t in info.subtitle_streams() if t.codec in _TEXT_SUBTITLES),
                    key=lambda t: (t.codec not in ("ass", "ssa"), t.index))
    ffmpeg = tools.require("ffmpeg")
    for t in tracks:
        p = tools.run([ffmpeg, *tools.FFMPEG_QUIET, "-i", str(src), "-map", f"0:{t.index}",
                       "-f", "srt", "-"], timeout=300, check=False, untrusted=True)
        if p.returncode != 0 or not (p.stdout or "").strip():
            continue
        text = re.sub(r"<[^>]*>|\{[^}]*\}", "", p.stdout)
        key = (t.language, t.forced, hashlib.sha256(re.sub(r"[ \t]+", " ", text).strip().encode()).hexdigest())
        if key in seen:
            t.duplicate = True
        else:
            seen[key] = t


def analyse_audio(src: Path, info: VideoInfo, s: VideoSettings, mp4: bool) -> None:
    """Listen to the soundtracks where the answer changes what's done: silent ones (when they may be left out),
    stereo with identical channels (stored as mono when the track is encoded), and talk (a lower bitrate)."""

    if s.video_dup_audio:
        try:
            find_duplicate_subtitles(src, info)
        except tools.Cancelled:
            raise
        except Exception:  # noqa: BLE001 - every subtitle track stays
            from .log import ignored
            ignored("video_look.find_duplicate_subtitles")
    for st in info.audio_streams():
        one = AudioInfo(st.codec, 0, st.channels, st.bits, "", info.duration, st.bit_rate, st.index)
        encoded = bool(s.audio_bitrate) or packs_as_flac(st, mp4)
        try:
            if s.video_drop_silent:
                st.silent = _silent(src, st.index)
            if s.audio_mono and st.channels == 2 and encoded and not st.silent:
                st.identical = audio_mod.identical_channels(src, one, exact=packs_as_flac(st, mp4)
                                                            and not s.audio_bitrate)
            if (s.audio_speech and s.audio_bitrate and not st.silent
                    and info.duration >= audio_mod.SPEECH_MIN_SECONDS):
                st.speech = audio_mod.is_speech(src, one)
        except tools.Cancelled:
            raise
        except Exception:  # noqa: BLE001 - can't tell: the track is treated as before
            from .log import ignored
            ignored("video_look.analyse_audio")


def _silent(src: Path, index: int) -> bool:
    ffmpeg = tools.require("ffmpeg")
    p = tools.run([ffmpeg, *tools.FFMPEG_BASE, "-i", str(src), "-map", f"0:{index}", "-af", "volumedetect",
                   "-f", "null", "-"], timeout=3600, check=False, untrusted=True)
    m = re.search(r"max_volume:\s*(-?inf|-?[0-9.]+) dB", p.stderr or "")
    return p.returncode == 0 and m is not None and (m.group(1).endswith("inf") or float(m.group(1)) <= -60.0)


def detect_bars(src: Path, info: VideoInfo, cancel: threading.Event | None = None) -> tuple[int, int, int, int] | None:
    """Black bars around the picture, found at several points of the video (the area kept is the union of what
    every point shows, so nothing that's ever on screen is cut). None if there are none worth removing."""

    ffmpeg = tools.require("ffmpeg")
    seconds = max(1.0, info.duration)
    points = [seconds * f for f in (0.1, 0.25, 0.4, 0.55, 0.7, 0.85)] if seconds > 20 else [0.0]
    x0, y0, x1, y1 = info.width, info.height, 0, 0
    found = False
    for at in points:
        if cancel is not None and cancel.is_set():
            raise tools.Cancelled()
        proc = tools.run([ffmpeg, *tools.FFMPEG_BASE, "-ss", f"{at:.2f}", "-i", str(src), "-t", "2",
                          "-map", f"0:{info.main_video_index}", "-vf", "cropdetect=limit=0.094:round=2:reset=0",
                          "-f", "null", "-"], timeout=300, check=False, untrusted=True)
        crops = re.findall(r"crop=(\d+):(\d+):(\d+):(\d+)", proc.stderr or "")
        if not crops:
            continue
        w, h, x, y = map(int, crops[-1])
        if w <= 0 or h <= 0:
            continue
        found = True
        x0, y0, x1, y1 = min(x0, x), min(y0, y), max(x1, x + w), max(y1, y + h)
    if not found:
        return None
    w, h = (x1 - x0) // 2 * 2, (y1 - y0) // 2 * 2
    # Only when there's really something to remove (2% or more), and never a sliver of a picture.
    if w < info.width * 0.3 or h < info.height * 0.3 or (w >= info.width * 0.98 and h >= info.height * 0.98):
        return None
    return w, h, x0, y0


_T = TypeVar("_T")
_R = TypeVar("_R")


def two_at_a_time(step: Callable[[_T], _R], items: Iterable[_T]) -> list[_R]:
    """Each item's result, in order, two FFmpegs at once (one waits on the disk and its own start much of the time;
    more than two gained nothing measurable). They stop with this thread's job."""
    cancel = tools.cancel_switch() or threading.Event()

    def run(item: _T) -> _R:
        with tools.cancelling(cancel):
            return step(item)

    with ThreadPoolExecutor(max_workers=2) as pool:
        return list(pool.map(run, items))


def noise_sigma(src: Path, info: VideoInfo, cancel: threading.Event | None = None) -> float:
    """How grainy the picture is: the noise's standard deviation (8-bit scale) in flat areas of a few frames, at
    full resolution (scaling down would hide grain). Uses Immerkær's estimator on the flattest blocks, so edges and
    texture don't count, and leaves out clipped (black or white) areas, which hold no grain."""
    import numpy as np

    ffmpeg = tools.require("ffmpeg")
    w = min(info.width, 1280) // 16 * 16
    h = min(info.height, 720) // 16 * 16
    if w < 64 or h < 64:
        return 0.0

    def frame(i: int) -> bytes:
        if cancel is not None and cancel.is_set():
            raise tools.Cancelled()
        at = info.duration * (0.15 + 0.7 * i / max(1, GRAIN_SAMPLES - 1))
        return tools.run([ffmpeg, *tools.FFMPEG_QUIET, "-ss", f"{at:.3f}", "-i", str(src),
                          "-map", f"0:{info.main_video_index}", "-frames:v", "1",
                          "-vf", f"crop={w}:{h},format=gray", "-f", "rawvideo", "-"], timeout=300, check=False,
                         text=False, untrusted=True).stdout or b""

    def blocks(a: np.ndarray) -> np.ndarray:
        """The mean of each 16x16 block."""
        rows = np.add.reduceat(a, np.arange(0, h, 16), axis=0, dtype=np.int32)
        return (np.add.reduceat(rows, np.arange(0, w, 16), axis=1) / 256).astype(np.float32)

    sigmas = []
    for data in two_at_a_time(frame, range(GRAIN_SAMPLES)):
        if len(data) < w * h:
            continue
        y = np.frombuffer(data[: w * h], dtype=np.uint8).reshape(h, w).astype(np.int16)
        # |I * M| (M: the Laplacian-difference kernel, [1 -2 1] both ways) and the local detail, per 16x16 block
        conv = np.zeros_like(y)
        conv[1:-1, 1:-1] = np.abs(np.diff(np.diff(y, 2, axis=0), 2, axis=1))
        steepness = np.zeros_like(y)
        steepness[:, 1:] = np.abs(np.diff(y, axis=1))
        steepness[1:] += np.abs(np.diff(y, axis=0))
        noise, detail, level = blocks(conv), blocks(steepness), blocks(y)
        usable = (level > 20) & (level < 235)
        if usable.sum() < 8:
            continue
        flat = detail[usable] <= np.percentile(detail[usable], 25)
        sigmas.append(float(np.sqrt(np.pi / 2) / 6 * noise[usable][flat].mean()))
    return float(np.median(sigmas)) if sigmas else 0.0


def grain_level(src: Path, info: VideoInfo, s: VideoSettings, encoder: str,
                cancel: threading.Event | None = None) -> int:
    """The film-grain synthesis level for this video (0: none). Only for SVT-AV1, and not for interlaced video
    (its combing looks like noise)."""
    if s.video_grain not in ("auto", "banding") or encoder != "libsvtav1" or info.interlaced:
        return 0
    try:
        sigma = noise_sigma(src, info, cancel)
    except tools.Cancelled:
        raise
    except Exception:  # noqa: BLE001 - no estimate: no grain synthesis
        from wick.log import ignored
        ignored("video_look.grain_level")
        return 0
    level = next(level for limit, level in GRAIN_STEPS if sigma < limit)
    return level or (BANDING_GRAIN if s.video_grain == "banding" else 0)


def screen_recording(src: Path, info: VideoInfo, cancel: threading.Event | None = None) -> bool:
    """A recording of a screen (slides, apps, a desktop): large areas of exactly one colour and no camera noise,
    in three frames spread over the video. Films, even animated ones, keep grain or gradients."""
    import numpy as np

    if info.duration <= 0:
        return False
    ffmpeg = tools.require("ffmpeg")
    for at in (0.2, 0.5, 0.8):
        if cancel is not None and cancel.is_set():
            raise tools.Cancelled()
        w, h = info.width, info.height
        p = tools.run([ffmpeg, *tools.FFMPEG_QUIET, "-ss", f"{info.duration * at:.2f}", "-i",
                       str(src), "-map", f"0:{info.main_video_index}", "-frames:v", "1", "-f", "rawvideo",
                       "-pix_fmt", "gray", "-"], timeout=120, check=False, text=False, untrusted=True)
        frame = np.frombuffer(p.stdout or b"", dtype=np.uint8)
        if p.returncode != 0 or frame.size != w * h:
            return False
        img = frame.reshape(h, w)
        same = np.count_nonzero(img[:, 1:] == img[:, :-1])         # pixels exactly like their neighbour
        if same <= 0.6 * h * (w - 1):
            return False                                           # (one such frame settles it: most videos stop here)
    return True
