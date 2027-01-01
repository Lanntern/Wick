"""Video conversion with ffmpeg (AV1 / HEVC, GPU or CPU) and verification."""

from __future__ import annotations

import dataclasses
import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar

from . import audio as audio_mod
from . import steps, tools
from . import video_encoders as encoders
from .audio import SPEECH_KBPS
from .detected import detected
from .fileops import remove_quietly, scratch_dir, work_name
from .formats import human, plural
from .images import NotWorthIt, VerificationFailed
from .log import log
from .plan import Plan

if TYPE_CHECKING:
    from . import quality
    from .subfonts import FontPlan

from .probe import NOT_MEASURED, AudioInfo, StreamInfo, VideoInfo, detect_cadence, is_camera_original, probe_video
from .settings import VideoSettings, my_languages

# Audio codecs that can be copied into MP4 as-is; anything else becomes AAC.
_MP4_AUDIO_OK = {"aac", "mp3", "ac3", "eac3", "alac", "opus", "flac"}
_TEXT_SUBS = {"mov_text", "subrip", "srt", "ass", "ssa", "webvtt", "text"}


HW_DECODE = True    # decode sources on the GPU where possible (falls back to the CPU per file)


# Film grain: the noise level (standard deviation, 8-bit scale) in flat areas -> SVT-AV1 film-grain level. Below
# the first step the video counts as clean (digital cameras, animation, screen recordings).
GRAIN_STEPS = ((1.6, 0), (2.5, 6), (3.5, 10), (5.0, 14), (float("inf"), 18))
BANDING_GRAIN = 4       # "banding": a light grain on clean videos, nothing removed first (not one of GRAIN_STEPS)
GRAIN_SAMPLES = 6


def measures_quality(s: VideoSettings) -> bool:
    """Whether the quality is chosen by measuring samples (Visually identical, or Smart quality's target).
    A Custom value is used as it is."""
    return s.video_quality == "identical" or (s.smart_quality and s.video_quality != "custom")


def source_rate_limit(info: VideoInfo, s: VideoSettings, encoder: str) -> int:
    """Picture bitrate ceiling in kbps when savings are required. Leave room for muxing and savings.

    Audio is excluded: a lossless soundtrack must not inflate the picture's budget. Missing stream rates
    and encoders without capped constant-quality mode rely on the final file-size check instead.
    This bounds spending on an already compressed picture; it does not denoise or restore lost detail.
    """
    if not s.require_savings or info.video_bit_rate <= 0:
        return 0
    if encoder not in ("av1_nvenc", "hevc_nvenc", "libsvtav1", "libx265"):
        return 0
    fraction = max(0.01, 1 - s.min_savings_pct / 100)
    # Rate-control buffers can overshoot on short clips. Keep 10% headroom; the final byte-size check is
    # still authoritative (a bitrate ceiling is not an exact file-size guarantee).
    return max(1, int(info.video_bit_rate * fraction * 0.90 / 1000))


def check_quality_budget(score, info: VideoInfo, s: VideoSettings, encoder: str) -> None:
    """A bitrate ceiling must not silently override a measured quality target."""
    target = "identical" if s.video_quality == "identical" else s.smart_target
    if score is not None and source_rate_limit(info, s, encoder) and measures_quality(s) and not score.meets(target):
        raise NotWorthIt("Result misses the requested video quality within the bitrate budget; original kept")


LOCATION_KEYS = ("location", "location-eng", "com.apple.quicktime.location.ISO6709")
DEVICE_KEYS = ("make", "model", "com.apple.quicktime.make", "com.apple.quicktime.model",
               "com.apple.quicktime.software", "com.android.manufacturer", "com.android.model", "encoder",
               "artist", "author", "comment", "description", "copyright", "title")


def metadata_args(policy: str, info: VideoInfo | None = None) -> list[str]:
    """ffmpeg arguments that apply a metadata policy to the container (streams untouched)."""
    if policy == "keep":
        return ["-map_metadata", "0"]
    if policy in ("strip_gps", "strip_private"):
        args = ["-map_metadata", "0"]
        keys = LOCATION_KEYS + (DEVICE_KEYS if policy == "strip_private" else ())
        for key in keys:
            args += ["-metadata", f"{key}="]
        return args
    args = ["-map_metadata", "-1", "-fflags", "+bitexact"]
    if policy == "strip_all_keep_date" and info is not None and info.creation_time:
        args += ["-metadata", f"creation_time={info.creation_time}"]
    return args


def parallel_videos(s: VideoSettings) -> int:
    """Videos encoded at once. NVIDIA GPUs from the RTX 40 series up have two NVENC encoders, so two GPU
    encodes run side by side at nearly full speed each; CPU encoders already use every core."""
    if s.video_jobs:
        return s.video_jobs
    try:
        return 2 if encoders.choose_encoder(codec_for(None, s), s.video_encoder).endswith("_nvenc") else 1
    except Exception:  # noqa: BLE001 - encoder detection runs probe encodes; on failure, one video at a time
        from wick.log import ignored
        ignored("video.parallel_videos")
        return 1


def codec_for(info: VideoInfo | None, s: VideoSettings) -> str:
    """Automatic: HEVC for videos straight from a camera or phone (grain and fine detail, where AV1 encoders
    smooth too much; and more devices play it), AV1 for everything else."""
    if s.video_codec != "auto":
        return s.video_codec

    if info is not None and is_camera_original(info):
        return "hevc"
    # A Mac has no AV1 encoder in hardware: HEVC on Apple's media engine is many times faster than AV1 on the
    # processor, at a modestly larger size. (The processor's AV1 when "Processor" is chosen.)
    if sys.platform == "darwin" and s.video_encoder != "cpu" and encoders.encoder_works("hevc_videotoolbox"):
        return "hevc"
    return "av1"


def select_tracks(info: VideoInfo, s: VideoSettings) -> tuple[list[StreamInfo], list[StreamInfo], list[StreamInfo]]:
    """(audio kept, subtitles kept, dropped) under the "only my languages" option.

    Kept: tracks in my languages, untagged tracks (their language is unknown), and the main soundtrack (the
    default track, else the first), so a film always keeps its original audio. Nothing is dropped when
    the option is off."""
    from .languages import track_codes

    audio, subs = info.audio_streams(), info.subtitle_streams()
    keep_a, keep_s = audio, subs
    if s.video_tracks == "mine":
        codes = track_codes(my_languages(s))
        main = next((a for a in audio if a.default), audio[0] if audio else None)

        def mine(st: StreamInfo) -> bool:
            return not st.language or st.language in codes

        keep_a = [a for a in audio if mine(a) or a is main]
        keep_s = [t for t in subs if mine(t)]
    if s.video_dup_audio:
        copies = lower_copies(keep_a)
        keep_a = [a for a in keep_a if a not in copies]
    if s.video_drop_silent:
        keep_a = [a for a in keep_a if not a.silent]
    if s.video_dup_audio:
        keep_s = [t for t in keep_s if not t.duplicate]
    dropped = [x for x in audio + subs if x not in keep_a and x not in keep_s]
    return keep_a, keep_s, dropped


def is_lossless_audio(st: StreamInfo) -> bool:
    return (st.codec in _LOSSLESS_AUDIO or st.codec.startswith("pcm_")
            or (st.codec == "dts" and "MA" in st.profile.upper().split()))


def lower_copies(audio: list[StreamInfo]) -> list[StreamInfo]:
    """Lossy soundtracks that only repeat a lossless one in the same language (a Blu-ray's TrueHD or DTS-HD MA
    track with its AC-3 copy for older players): with no more channels than the lossless one, and neither a
    commentary. Untagged tracks are never compared (they may be in different languages)."""
    copies = []
    for a in audio:
        if not a.language or a.commentary or is_lossless_audio(a):
            continue
        if any(b.language == a.language and not b.commentary and is_lossless_audio(b)
               and b.channels >= a.channels for b in audio):
            copies.append(a)
    return copies


def tracks_note(info: VideoInfo, s: VideoSettings) -> str:
    """What happens to the audio and subtitle tracks, in words ("" when nothing is left out)."""
    _a, _s, dropped = select_tracks(info, s)
    if not dropped:
        return ""
    copies = sum(1 for a in dropped if a.kind == "audio" and a in lower_copies(info.audio_streams()))
    copies = copies if s.video_dup_audio else 0
    silent = sum(1 for a in dropped if a.kind == "audio" and a.silent) if s.video_drop_silent else 0
    twins = sum(1 for t in dropped if t.kind == "subtitle" and t.duplicate) if s.video_dup_audio else 0
    other = len(dropped) - copies - silent - twins
    parts = []
    if other:
        parts.append(f"{plural(other, 'track')} in other languages left out")
    if copies:
        parts.append(f"{copies} lower-quality cop{'ies' if copies != 1 else 'y'} of a soundtrack left out")
    if silent:
        parts.append(f"{plural(silent, 'silent soundtrack')} left out")
    if twins:
        parts.append(f"{plural(twins, 'duplicate subtitle track')} left out")
    return ", ".join(parts)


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
            ignored("video.find_duplicate_subtitles")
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
            ignored("video.analyse_audio")


def _silent(src: Path, index: int) -> bool:
    ffmpeg = tools.require("ffmpeg")
    p = tools.run([ffmpeg, *tools.FFMPEG_BASE, "-i", str(src), "-map", f"0:{index}", "-af", "volumedetect",
                   "-f", "null", "-"], timeout=3600, check=False, untrusted=True)
    m = re.search(r"max_volume:\s*(-?inf|-?[0-9.]+) dB", p.stderr or "")
    return p.returncode == 0 and m is not None and (m.group(1).endswith("inf") or float(m.group(1)) <= -60.0)


def _hdr10_params(info: VideoInfo, encoder: str) -> str:
    """Encoder parameters that carry HDR10 mastering-display and content-light metadata (CPU encoders)."""
    if info.hdr != "HDR10" or encoder not in ("libx265", "libsvtav1"):
        return ""
    m = info.mastering
    keys = ("green_x", "green_y", "blue_x", "blue_y", "red_x", "red_y", "white_point_x", "white_point_y",
            "max_luminance", "min_luminance")
    parts = []
    if all(k in m for k in keys):
        gx, gy, bx, by, rx, ry, wx, wy, lmax, lmin = (m[k] for k in keys)
        if encoder == "libx265":
            c = [round(v / 0.00002) for v in (gx, gy, bx, by, rx, ry, wx, wy)]
            parts.append(f"master-display=G({c[0]},{c[1]})B({c[2]},{c[3]})R({c[4]},{c[5]})WP({c[6]},{c[7]})"
                         f"L({round(lmax / 0.0001)},{round(lmin / 0.0001)})")
        else:
            parts.append(f"mastering-display=G({gx:.4f},{gy:.4f})B({bx:.4f},{by:.4f})R({rx:.4f},{ry:.4f})"
                         f"WP({wx:.4f},{wy:.4f})L({lmax:.4f},{lmin:.4f})")
    if m.get("max_content") or m.get("max_average"):
        cll = f"{m.get('max_content', 0)},{m.get('max_average', 0)}"
        parts.append(f"max-cll={cll}" if encoder == "libx265" else f"content-light={cll}")
    if encoder == "libx265":
        parts = ["hdr10=1", "repeat-headers=1"] + parts
    return ":".join(parts)


@detected
def has_filter(name: str) -> bool:
    try:
        out = tools.run([tools.require("ffmpeg"), "-hide_banner", "-filters"], timeout=30, check=False).stdout
        return f" {name} " in out
    except tools.RUN_ERRORS:
        from wick.log import ignored
        ignored("video.has_filter")
        return False


def display_filter(info: VideoInfo) -> str:
    """Filters that make frames look right on a normal screen (HDR tone-mapped to SDR, fields joined)."""
    parts = []
    if info.interlaced:
        parts.append("bwdif=mode=send_frame")
    if info.hdr and has_filter("zscale"):
        parts.append("zscale=t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,tonemap=hable:desat=0,"
                     "zscale=t=bt709:m=bt709:r=tv,format=yuv420p")
    return ",".join(parts)


def drops_repeats(info: VideoInfo, s: VideoSettings) -> bool:
    """Whether repeated (padding) frames are removed, restoring the original frame rate."""
    return bool(s.video_fix_cadence and info.cadence > 0)


def output_fps(info: VideoInfo, s: VideoSettings) -> float | None:
    """The capped frame rate, or None if the frame rate isn't capped."""
    fps = info.content_fps if drops_repeats(info, s) else info.fps
    if s.video_max_fps and fps and fps > s.video_max_fps + 0.5:
        return float(s.video_max_fps)
    return None


def picture_size(info: VideoInfo) -> tuple[int, int]:
    """The picture's size before scaling: without black bars when they're removed."""
    return (info.crop[0], info.crop[1]) if info.crop else (info.width, info.height)


def frame_size(info: VideoInfo, s: VideoSettings) -> tuple[int, int]:
    """The output frame size (bars removed, then the size limit from the options)."""
    return s.video_target_size(*picture_size(info))


def crop_filter(info: VideoInfo) -> str:
    return "crop={}:{}:{}:{}".format(*info.crop) if info.crop else ""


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


FIT_HEIGHTS = (2160, 1440, 1080, 720, 540, 480, 360, 240)
FIT_MIN_BPP = 0.035          # bits per pixel per frame below which HEVC/AV1 pictures fall apart


def fit_bitrates(info: VideoInfo, s: VideoSettings, audio_tracks: int) -> tuple[int, int, tuple[int, int]]:
    """(video kbps, audio kbps per track, frame size) for a file of at most ``s.fit_under_kb``. The picture is
    made smaller when the bitrate would be too low for its size. Raises ValueError if it can't fit."""
    seconds = max(1.0, info.duration)
    total_kbps = s.fit_under_kb * 8 * 1024 / 1000 * 0.96 / seconds       # (4% for the container)
    audio_kbps = 0
    if audio_tracks:
        audio_kbps = 128 if total_kbps > 2000 else 96 if total_kbps > 600 else 64 if total_kbps > 200 else 32
    video_kbps = int(total_kbps - audio_kbps * audio_tracks)
    if video_kbps < 40:
        raise ValueError(f"It's too long to fit in {s.fit_under_kb / 1024:.1f} MB at any watchable quality")
    w, h = frame_size(info, s)
    fps = output_fps(info, s) or info.content_fps or info.fps or 30
    for height in (h, *(x for x in FIT_HEIGHTS if x < h)):
        width = max(2, round(w * height / h / 2) * 2)
        if video_kbps * 1000 / (width * height * fps) >= FIT_MIN_BPP or height == FIT_HEIGHTS[-1]:
            return video_kbps, audio_kbps, (width, height)
    return video_kbps, audio_kbps, (w, h)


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
        ignored("video.grain_level")
        return 0
    level = next(level for limit, level in GRAIN_STEPS if sigma < limit)
    return level or (BANDING_GRAIN if s.video_grain == "banding" else 0)


def build_args(src: Path, dst: Path, info: VideoInfo, s: VideoSettings, encoder: str, q: int | None = None,
               segment: tuple[float, float] | None = None, progress: bool = True, remux: bool = False,
               fit: tuple[int, int, tuple[int, int]] | None = None, hw_decode: bool = False, grain: int = 0,
               threads: int = 0, video_from: Path | None = None, video_delay: float = 0.0, probe: bool = False,
               fonts=None) -> list[str]:
    """ffmpeg command for the full encode, or (with ``segment=(start, length)``) a sample or one part of a
    scene-by-scene encode (video only). ``remux``: copy the video as it is and only leave out tracks (audio/subtitles
    in other languages). ``probe``: a quick, faster-preset encode for choosing the quality (scene by scene).
    ``grain``: AV1 film-grain synthesis level (0: none). ``threads``: limit the encoder's
    threads (parts encoded side by side). ``video_from``: the video is already encoded (the joined parts): copy it
    from there, shown ``video_delay`` seconds in, and take everything else from ``src``. ``fonts``: a
    subfonts.FontPlan for the subtitle fonts.
    ``fonts.covers``: MP4 cover pictures stored smaller. ``info.screen``: a screen recording (SVT-AV1's screen-content
    tools)."""
    mp4 = is_mp4(dst.suffix)
    if q is None and not remux:
        q = encoders.encoder_quality(s, encoder)
    args, picture_input = _input_args(src, segment, progress, hw_decode, video_from, video_delay,
                                      fonts.covers if fonts is not None and not segment else {})
    keep_audio, mapped = _mapped_streams(info, s, mp4, segment, fonts)
    for st in mapped:
        joined = video_from is not None and st.index == info.main_video_index
        args += ["-map", "1:v:0" if joined else f"{picture_input[st.index]}:0" if st.index in picture_input
                 else f"0:{st.index}"]
    args += metadata_args(s.metadata, info)
    args += ["-map_chapters", "-1" if segment else "0", "-c", "copy"]

    # Output index of the main video stream among output video streams.
    videos = [st for st in mapped if st.kind == "video"]
    v_out = videos.index(next(st for st in mapped if st.index == info.main_video_index))
    for n, st in enumerate(videos):
        if st.attached_pic and mp4:
            args += [f"-disposition:v:{n}", "attached_pic"]
    if remux or video_from is not None:
        if video_from is not None:
            args += _color_args(info, v_out)
            if mp4 and codec_for(info, s) == "hevc":
                args += [f"-tag:v:{v_out}", "hvc1"]
        args += _audio_args(keep_audio, s, mp4, fit, remux=remux) + default_audio_args(info, keep_audio)
        args += _container_args(dst, s, mapped, fonts, "copy" if remux else f"{encoder} scenes", grain,
                                live_photo_id(info))
        args.append(str(dst))
        return args
    args += _encode_args(info, s, encoder, q, fit, probe, grain, threads, segment, mp4, v_out)
    if not segment:
        args += _audio_args(keep_audio, s, mp4, fit) + default_audio_args(info, keep_audio)
        args += _container_args(dst, s, mapped, fonts,
                                f"{encoder} {'size limit' if fit is not None else q}", grain, live_photo_id(info))
    args.append(str(dst))
    return args


def _encode_args(info: VideoInfo, s: VideoSettings, encoder: str, q: int | None, fit, probe: bool, grain: int,
                 threads: int, segment, mp4: bool, v_out: int) -> list[str]:
    """The main video stream's encoder, quality, pixel format, colors and filters (output video ``v_out``)."""
    args = [f"-c:v:{v_out}", encoder]
    if info.hdr == "Dolby Vision" and _encoder_option(encoder, "dolbyvision"):
        args += ["-dolbyvision", "0"]          # (the Dolby Vision layer isn't carried over: the base layer is kept)
    rate, pix = _rate_args(info, s, encoder, q, fit, probe, grain, threads)
    args += [*rate, f"-pix_fmt:v:{v_out}", pix]
    args += _color_args(info, v_out)        # (essential for HDR: without it the picture looks washed out)
    filters = _video_filters(info, s, fit, segment)
    if filters:
        args += [f"-filter:v:{v_out}", ",".join(filters)]
    if mp4 and (encoder.startswith("hevc_") or encoder == "libx265"):
        args += [f"-tag:v:{v_out}", "hvc1"]  # plays in Windows/Apple players
    return args


def _input_args(src: Path, segment, progress: bool, hw_decode: bool, video_from: Path | None,
                video_delay: float, pictures: dict[int, Any]) -> tuple[list[str], dict[int, int]]:
    """ffmpeg and its inputs: the source (or a part of it), the already-encoded video, smaller cover pictures.
    Also, for each cover stream, the input it now comes from."""
    args = [tools.require("ffmpeg"), *tools.FFMPEG_QUIET, "-y"]
    if progress:
        args += ["-progress", "pipe:1", "-nostats"]
    if hw_decode:
        # Decode the source on the graphics card where it can (D3D11VA, CUDA, Quick Sync...): the frames come back
        # to normal memory, so filters and every encoder work as before; ffmpeg decodes on the CPU otherwise.
        args += ["-hwaccel", "auto"]
    if segment:
        if segment[0] > 0:
            args += ["-ss", f"{segment[0]:.3f}"]
        if segment[1] > 0:                                  # (0: to the end)
            args += ["-t", f"{segment[1]:.3f}"]
    args += ["-i", str(src)]
    if video_from is not None:
        args += ["-itsoffset", f"{video_delay:.6f}", "-i", str(video_from)]
    picture_input: dict[int, int] = {}
    for n, (index, path) in enumerate(sorted(pictures.items())):
        args += ["-i", str(path)]
        picture_input[index] = (2 if video_from is not None else 1) + n
    return args, picture_input


def _mapped_streams(info: VideoInfo, s: VideoSettings, mp4: bool, segment, fonts) -> tuple[list[StreamInfo], list[StreamInfo]]:
    """(audio tracks kept, every input stream that goes into the output, in order)."""
    keep_audio, keep_subs, dropped = select_tracks(info, s)
    if segment:
        mapped = [st for st in info.streams if st.index == info.main_video_index]
    elif mp4:
        mapped = [st for st in info.streams if st.index == info.main_video_index]
        mapped += keep_audio
        mapped += [st for st in keep_subs if st.codec in _TEXT_SUBS]
        mapped += [st for st in info.streams if st.attached_pic and st.codec in ("mjpeg", "png")]    # covers
    else:  # mkv / webm keep everything except data streams (and tracks in languages left out)
        gone = {st.index for st in dropped} | set(fonts.replace if fonts is not None else ())
        mapped = [st for st in info.streams if st.kind != "data" and st.index not in gone
                  and not (st.kind == "subtitle" and st.codec not in _MKV_SUBTITLES)]    # (teletext: no place in MKV)
    return keep_audio, mapped


def _color_args(info: VideoInfo, v_out: int) -> list[str]:
    """The source's color description, kept on the output video."""
    args = []
    for key, opt in (("primaries", "color_primaries"), ("transfer", "color_trc"), ("space", "colorspace"),
                     ("range", "color_range")):
        if info.color.get(key):
            args += [f"-{opt}:v:{v_out}", info.color[key]]
    return args


def _svt_params(info: VideoInfo, grain: int, threads: int, hdr10: str, cap: int) -> str:
    """SVT-AV1's own settings: the tuning, screen content, HDR10, film grain, threads and a bitrate cap."""
    denoise = int(grain != BANDING_GRAIN)       # (the banding grain goes on top: nothing is removed first)
    parts = (encoders.svt_tuning(), "scm=1" if info.screen else "", hdr10,
             f"film-grain={grain}:film-grain-denoise={denoise}" if grain else "",
             f"lp={threads}" if threads else "", f"mbr={min(cap, 100000)}" if cap else "")
    return ":".join(p for p in parts if p)


def _x265_params(hdr10: str, threads: int) -> str:
    return ":".join(p for p in ("log-level=error", hdr10, f"pools={threads}" if threads else "") if p)


def _rate_args(info: VideoInfo, s: VideoSettings, encoder: str, q: int | None, fit, probe: bool, grain: int,
               threads: int) -> tuple[list[str], str]:
    """The encoder's quality (or, with a size limit, bitrate) settings, and the pixel format it encodes.
    With ``fit`` (a size limit) an average bitrate, else a constant quality ``q``."""
    ten_bit = info.is_10bit or bool(info.hdr) or encoder in ("av1_nvenc", "libsvtav1")
    hdr10 = _hdr10_params(info, encoder)
    out_w, out_h = fit[2] if fit is not None else frame_size(info, s)
    cap = source_rate_limit(info, s, encoder) if fit is None else 0
    kbps = fit[0] if fit is not None else 0
    args: list[str]
    if encoders.is_gpu(encoder):
        if fit is not None:
            args = [*encoders.gpu_rate_args(encoder, kbps, out_w * out_h)]
        else:
            quality = q if q is not None else encoders.encoder_quality(s, encoder)
            args = [*encoders.gpu_quality_args(encoder, quality, pixels=out_w * out_h)]
        pix = "p010le" if ten_bit else ("yuv420p" if encoder.endswith("_nvenc") else "nv12")   # (QSV/AMF: NV12)
        if encoder.endswith("_videotoolbox") and pix == "p010le":
            args += ["-profile:v", "main10"]    # (10-bit, HDR included: VideoToolbox needs the profile named)
    elif encoder == "libsvtav1":
        if fit is not None:
            args = ["-preset", str(encoders.svt_preset(s)), "-b:v", f"{kbps}k"]
        else:
            args = ["-crf", str(q), "-preset", str(encoders.SVT_PROBE_PRESET if probe else encoders.svt_preset(s))]
        svt = _svt_params(info, grain, threads, hdr10, cap)
        if svt:
            args += ["-svtav1-params", svt]
        return args, "yuv420p10le"              # (SVT-AV1 caps its own rate: mbr above)
    else:  # libx265
        if fit is not None:
            args = ["-preset", s.video_effort, "-b:v", f"{kbps}k", "-maxrate", f"{int(kbps * 1.5)}k",
                    "-bufsize", f"{kbps * 2}k"]
        else:
            args = ["-crf", str(q), "-preset", "veryfast" if probe else s.video_effort]
        args += ["-x265-params", _x265_params(hdr10, threads)]
        pix = "yuv420p10le" if ten_bit else "yuv420p"
    if cap:
        args += ["-maxrate", f"{cap}k", "-bufsize", f"{cap * 2}k"]
    return args, pix


def reference_filter(info: VideoInfo, s: VideoSettings) -> str:
    """Deinterlacing, black bars and repeated frames: what the original goes through too before a result is compared
    with it, or the frames wouldn't be the same ones."""
    filters = []
    if info.interlaced:
        filters.append("bwdif=mode=send_frame:deint=all")  # one progressive frame per frame, no combing
    if info.crop:
        filters.append(crop_filter(info))                  # black bars removed
    if drops_repeats(info, s):
        filters.append(f"decimate=cycle={info.cadence}")   # drops the most similar frame in each cycle
    return ",".join(filters)


def _video_filters(info: VideoInfo, s: VideoSettings, fit, segment) -> list[str]:
    """Deinterlacing, black bars, repeated frames, size and frame rate, in that order."""
    filters = [f for f in (reference_filter(info, s),) if f]
    tw, th = fit[2] if fit is not None else frame_size(info, s)
    if (tw, th) != picture_size(info):
        filters.append(f"scale={tw}:{th}:flags=lanczos")
    fps = output_fps(info, s)
    if fps:
        filters.append(f"fps={fps:g}")
    if segment:
        filters.append("setpts=PTS-STARTPTS")      # (a part starts at 0: parts are joined by their exact lengths)
    return filters


TAG = "WICK"        # container tag: the Wick version and settings that made the file (a remux or re-encode)
LIVE_PHOTO_KEY = "com.apple.quicktime.content.identifier"    # (the same in a Live Photo's photo and clip)


def is_mp4(ext: str) -> bool:
    """MP4 and QuickTime (.mov): the same family of containers, with the same limits on what they hold."""
    return ext.lower() in (".mp4", ".mov")


def settings_tag(s: VideoSettings, video: str, grain: int = 0, fonts=None) -> str:
    """What made this file, in short: "0.2.0; libsvtav1 30; preset 4; grain 6; audio 128k; fonts cut". Read
    back by the plan, so a file Wick already made isn't done again."""
    from . import __version__

    parts = [__version__, video]
    if video.startswith("libsvtav1"):
        parts.append(f"preset {encoders.svt_preset(s)}")
    elif video.startswith("libx265"):
        parts.append(f"preset {s.video_effort}")
    if grain:
        parts.append(f"grain {grain}")
    if s.audio_bitrate:
        parts.append(f"audio {s.audio_bitrate}k")
    if fonts is not None or s.video_fonts:
        parts.append("fonts cut")
    return "; ".join(parts)


def live_photo_id(info: VideoInfo) -> str:
    """The Live Photo link in a clip's metadata ("" when it isn't the clip of a Live Photo)."""
    return next((str(v) for k, v in info.tags.items() if k.lower() == LIVE_PHOTO_KEY), "")


def made_by_wick(info: VideoInfo) -> str:
    """The settings tag Wick left in this file ("" if none)."""
    return next((str(v) for k, v in info.tags.items() if k.upper() == TAG), "")


@detected
def _encoder_option(encoder: str, option: str) -> bool:
    """Does this FFmpeg's encoder take ``option`` (newer builds add some, like dolbyvision)?"""
    try:
        out = tools.run([tools.require("ffmpeg"), "-hide_banner", "-h", f"encoder={encoder}"], timeout=30,
                        check=False).stdout or ""
    except (OSError, RuntimeError, subprocess.SubprocessError):
        return False
    return f"-{option} " in out


def dolby_vision_base(info: VideoInfo) -> str:
    """For Dolby Vision profile 8 (a base layer every player shows): that layer's kind ("HLG", "HDR10", "SDR");
    "" when there's none (profile 5 and others need Dolby Vision to look right)."""
    if info.hdr != "Dolby Vision" or info.dv_profile != 8:
        return ""
    return {1: "HDR10", 2: "SDR", 4: "HLG"}.get(info.dv_compat, "")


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


def _container_args(dst: Path, s: VideoSettings, mapped: list[StreamInfo], fonts, video: str, grain: int,
                    live_id: str = "") -> list[str]:
    """Subtitles for MP4, the subtitle fonts, and the settings tag."""
    from . import subfonts

    mp4 = is_mp4(dst.suffix)
    args: list[str] = []
    if mp4 and any(st.kind == "subtitle" for st in mapped):
        args += ["-c:s", "mov_text"]
    if fonts is not None and dst.suffix.lower() == ".mkv":
        args += subfonts.args(fonts, sum(1 for st in mapped if st.kind == "attachment"))
    if live_id:
        args += ["-metadata", f"{LIVE_PHOTO_KEY}={live_id}"]   # (whatever the metadata choice: it links the pair)
    covers = mp4 and any(st.attached_pic for st in mapped)
    if not covers:      # (in MP4, custom tags need use_metadata_tags, which drops cover pictures: covers win)
        args += ["-metadata", f"{TAG}={settings_tag(s, video, grain, fonts)}"]
    if mp4:
        args += ["-movflags", "+faststart" if covers else "+faststart+use_metadata_tags"]
    return args


# Layouts the Opus encoder takes (others, like 5.1 with side speakers, are given the nearest of these).
_OPUS_LAYOUTS = ("mono", "stereo", "3.0", "quad", "5.0", "5.1", "6.1", "7.1")
_LOSSLESS_AUDIO = {"flac", "alac", "truehd", "mlp", "wavpack", "tta", "ape"}


def audio_rate(base: int, channels: int) -> int:
    """The audio setting is for stereo; surround gets more (5.1: twice, 7.1: about 2.7 times), mono less."""
    if channels <= 0 or channels == 2:
        return base
    if channels == 1:
        return max(32, round(base * 0.6))
    return min(512, round(base * max(1.0, channels / 3)))


_FLAC_PCM = {"pcm_s16le", "pcm_s16be", "pcm_s24le", "pcm_s24be", "pcm_bluray", "pcm_dvd"}


def packs_as_flac(st, mp4: bool) -> bool:
    """Uncompressed audio (WAV-style, or a Blu-ray's or DVD's LPCM) that FLAC holds exactly, in MKV."""
    return not mp4 and st.codec in _FLAC_PCM and st.bits in (0, 16, 20, 24)


def _track_codec(st: StreamInfo, s: VideoSettings, mp4: bool, fit, remux: bool, downmix: bool,
                 mono: bool) -> tuple[str, int] | None:
    """What a kept soundtrack becomes: (codec, kbps; 0 for FLAC), or None to copy it as it is. The first
    reason that applies wins: a size limit, lossless packing, what the container can't hold, the bitrate
    setting, then a mixdown or mono."""
    lossy = "aac" if mp4 else "libopus"
    channels = 2 if downmix else 1 if mono else st.channels
    if fit is not None and fit[1]:
        return lossy, fit[1]
    if packs_as_flac(st, mp4) and (not s.audio_bitrate or remux):
        return "flac", 0
    if remux and not mp4 and st.codec in _NOT_IN_MKV_AUDIO:
        return lossy, audio_rate(s.audio_bitrate or 160, channels)      # (broadcast AAC-LATM: MKV can't hold it)
    if s.audio_bitrate and not remux:
        kbps = audio_rate(s.audio_bitrate, channels)
        if st.speech:
            kbps = min(kbps, round(_speech_kbps(mp4) * (1 if channels == 1 else 1.5)))
        # Already at or under the target (and lossy, and fits the container): re-encoding would only make it
        # bigger and sound worse.
        if (not downmix and not mono and st.bit_rate and st.bit_rate <= kbps * 1000 * 1.05
                and not is_lossless_audio(st) and (not mp4 or st.codec in _MP4_AUDIO_OK)):
            return None
        return lossy, kbps
    if mp4 and st.codec not in _MP4_AUDIO_OK:
        return "aac", audio_rate(192, channels)
    if downmix:
        return lossy, audio_rate(s.audio_bitrate or (192 if mp4 else 160), 2)
    if mono and packs_as_flac(st, mp4):
        return "flac", 0
    return None


def _audio_args(keep_audio: list[StreamInfo], s: VideoSettings, mp4: bool, fit, remux: bool = False) -> list[str]:
    """Per kept track: copy it, pack it losslessly (FLAC), or encode it. ``remux``: the picture is copied, so
    only lossless packing and the chosen stereo mix happen."""
    args: list[str] = []
    for i, st in enumerate(keep_audio):
        downmix = s.video_stereo and st.channels > 2
        mono = s.audio_mono and st.identical and not downmix
        chosen = _track_codec(st, s, mp4, fit, remux, downmix, mono)
        if chosen is None:
            continue
        codec, kbps = chosen
        args += [f"-c:a:{i}", codec]
        args += [f"-compression_level:a:{i}", "12"] if codec == "flac" else [f"-b:a:{i}", f"{kbps}k"]
        if downmix:
            args += [f"-ac:a:{i}", "2"]
        elif mono:
            args += [f"-filter:a:{i}", "pan=mono|c0=c0"]          # (one channel as it is: exact for FLAC)
        elif codec == "libopus" and st.layout and st.layout not in _OPUS_LAYOUTS:
            args += [f"-filter:a:{i}", "aformat=channel_layouts=" + "|".join(reversed(_OPUS_LAYOUTS))]
    return args


_NOT_IN_MKV_AUDIO = {"aac_latm"}
_MKV_SUBTITLES = {"ass", "ssa", "subrip", "srt", "webvtt", "hdmv_pgs_subtitle", "dvd_subtitle", "dvb_subtitle",
                  "text", "mov_text"}


def _speech_kbps(mp4: bool) -> int:
    return SPEECH_KBPS["aac" if mp4 else "opus"]["balanced"]


def _audio_note(keep_audio: list[StreamInfo], s: VideoSettings, mp4: bool, remux: bool = False) -> str:
    parts = []
    identical = sum(1 for a in keep_audio if a.identical and s.audio_mono and not (s.video_stereo and a.channels > 2)
                    and (s.audio_bitrate or packs_as_flac(a, mp4)))
    if identical:
        parts.append("stereo with identical channels stored as mono")
    if not remux and s.audio_bitrate and any(a.speech for a in keep_audio):
        parts.append("speech at a lower bitrate")
    pcm = sum(1 for a in keep_audio if packs_as_flac(a, mp4)) if remux or not s.audio_bitrate else 0
    if pcm:
        parts.append(f"{'uncompressed audio' if pcm == 1 else f'{pcm} uncompressed soundtracks'} packed as FLAC")
    if s.video_stereo and any(a.channels > 2 for a in keep_audio):
        parts.append("surround mixed down to stereo")
    return ", ".join(parts)


def default_audio_args(info: VideoInfo, keep_audio: list[StreamInfo]) -> list[str]:
    """When the default soundtrack was left out as a lower-quality copy, the lossless one it copied becomes the
    default."""
    if not keep_audio or any(a.default for a in keep_audio) or not any(a.default for a in info.audio_streams()):
        return []
    was = next(a for a in info.audio_streams() if a.default)
    for i, a in enumerate(keep_audio):
        if a.language == was.language and is_lossless_audio(a):
            return [f"-disposition:a:{i}", "default"]
    return []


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
                                 grain=grain), timeout=1800)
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


def convert_video(
    src: Path,
    info: VideoInfo,
    plan: Plan,
    s: VideoSettings,
    on_progress: Callable[[float], None] | None = None,
    cancel: threading.Event | None = None,
) -> tuple[Path, str]:
    """Encode to a temp file next to ``src``; verify; return (temp path, encoder used)."""


    if plan.route == "video" and s.video_fix_cadence and info.cadence == NOT_MEASURED:
        # (left until now for videos that are re-encoded whatever it finds: see scanner.probe_entries)
        steps.report("Looking for repeated frames")
        info.cadence = detect_cadence(src, info)
    if plan.route != "video_remux" or s.video_drop_silent or s.video_dup_audio:
        steps.report("Listening to the soundtracks")
        analyse_audio(src, info, s, is_mp4(plan.target_ext))
    with tempfile.TemporaryDirectory(prefix="wick-fonts-", dir=scratch_dir()) as folder:
        fonts = _font_plan(src, info, s, plan.target_ext, Path(folder))
        return _convert(src, info, plan, s, fonts, on_progress, cancel)


def _font_plan(src: Path, info: VideoInfo, s: VideoSettings, ext: str, folder: Path):
    """The subtitle fonts' plan (subfonts.FontPlan), or None: nothing to change, or it couldn't be worked out."""
    from . import subfonts

    if is_mp4(ext):
        try:
            return subfonts.mp4_covers(src, info, folder)
        except tools.Cancelled:
            raise
        except Exception:  # noqa: BLE001 - the covers are copied as they are
            from .log import ignored
            ignored("video._font_plan.covers")
            return None
    fonts = s.video_fonts and any(subfonts.is_font(st) for st in info.streams)
    if ext.lower() != ".mkv" or not (fonts or any(subfonts.is_picture(st) for st in info.streams)):
        return None
    steps.report("Checking which characters the subtitles use" if fonts else "Checking the cover pictures")
    try:
        return subfonts.plan(src, info, select_tracks(info, s)[1], folder, fonts_too=fonts)
    except tools.Cancelled:
        raise
    except Exception:  # noqa: BLE001 - the fonts stay as they are
        from .log import log

        log.warning("Couldn't work out the subtitle fonts of %s; they're kept as they are", src.name, exc_info=True)
        return None


def _convert(src: Path, info: VideoInfo, plan: Plan, s: VideoSettings, fonts, on_progress, cancel) -> tuple[Path, str]:
    out = work_name(src.parent, plan.target_ext)
    keep_audio, _subs, dropped = select_tracks(info, s)
    if plan.route == "video_remux":   # efficient already: tracks, fonts and lossless audio packing only
        return _remux(src, out, info, plan, s, fonts, keep_audio, dropped, on_progress, cancel)
    codec = codec_for(info, s)
    if codec == "av1" and out.suffix.lower() == ".mov":
        codec = "hevc"                     # (QuickTime files can't hold AV1: a Live Photo's clip stays a .mov)
    encoder = encoders.choose_encoder(codec, s.video_encoder)
    if s.video_crop_bars:
        steps.report("Looking for black bars")
        bars = detect_bars(src, info, cancel)
        if bars:
            info = dataclasses.replace(info, crop=bars)
    limit = s.fit_under_kb * 1024
    if limit and src.stat().st_size > limit:
        return _encode_to_fit(src, out, info, plan, s, codec, encoder, len(keep_audio), on_progress, cancel, fonts)
    from . import chunked

    job = _VideoEncode(src, out, info, plan, s, fonts, on_progress, cancel, keep_audio, codec, encoder)
    job.look_at_source()
    if chunked.applies(job.info, s, encoder):
        result = job.encode_in_scenes()
        if result is not None:
            return result
    job.choose_quality()
    return job.encode_whole()


def _remux(src: Path, out: Path, info: VideoInfo, plan: Plan, s: VideoSettings, fonts, keep_audio: list[StreamInfo],
           dropped: list[StreamInfo], on_progress, cancel) -> tuple[Path, str]:
    """The picture is copied as it is; only the tracks, subtitle fonts and audio packing change."""
    if not (dropped or fonts is not None or info.container == "mpegts"
            or _audio_args(keep_audio, s, is_mp4(out.suffix), None, remux=True)):
        raise NotWorthIt("Nothing to change without re-encoding the picture; original kept")
    try:
        steps.report("Copying the video without the tracks in other languages" if dropped
                     else "Copying the video with smaller subtitle fonts")
        tools.run_ffmpeg_progress(build_args(src, out, info, s, "copy", remux=True, fonts=fonts), info.duration,
                                  on_progress, cancel)
        steps.report("Checking the result")
        verify_video(info, out, info.codec, audio_tracks=len(keep_audio), src_path=src, copied=True)
        done = ["picture untouched", "rewrapped from a TV recording" if info.container == "mpegts" else "",
                tracks_note(info, s), _audio_note(keep_audio, s, is_mp4(out.suffix), True),
                fonts.note() if fonts is not None else ""]
        plan.outcome = ", ".join(x for x in done if x)
        return out, "copy"
    except BaseException:
        remove_quietly(out)
        raise


_GRAIN_NOTES = ("film grain", "a light grain")


@dataclass
class _VideoEncode:
    """One video re-encoded: looked at first (Dolby Vision, screen recording, film grain), then encoded scene by
    scene or as a whole (on the graphics card, falling back to the processor), checked and measured."""

    src: Path
    out: Path
    info: VideoInfo
    plan: Plan
    s: VideoSettings
    fonts: FontPlan | None
    on_progress: Callable[..., Any] | None
    cancel: threading.Event | None
    keep_audio: list[StreamInfo]
    codec: str
    encoder: str
    q: int | None = None
    grain: int = 0
    notes: list[str] = field(default_factory=list)
    kept: Any = None                 # the score of a try that is the finished video already (WholeTries)

    def look_at_source(self) -> None:
        base = dolby_vision_base(self.info)
        if base:
            self.notes.append(f"Dolby Vision layer left out, {base} picture kept")
        if self.encoder != "libsvtav1":
            return
        steps.report("Checking for film grain, and whether it's a screen recording")
        screen, grain = two_at_a_time(lambda look: look(), (
            self._is_screen, lambda: grain_level(self.src, self.info, self.s, self.encoder, self.cancel)))
        if screen:
            self.info = dataclasses.replace(self.info, screen=True)
            self.notes.append("screen recording: tuned for text and flat areas")
        else:
            self.grain = grain
            if self.grain == BANDING_GRAIN:
                self.notes.append("a light grain added to hide banding")
            elif self.grain:
                self.notes.append(f"film grain re-created on playback (level {self.grain})")

    def _is_screen(self) -> bool:
        try:
            return screen_recording(self.src, self.info, self.cancel)
        except tools.Cancelled:
            raise
        except Exception:  # noqa: BLE001 - logged; then it's encoded as ordinary video
            from .log import ignored
            ignored("video.screen_recording")
            return False

    def encode_in_scenes(self) -> tuple[Path, str] | None:
        """Scene by scene (chunked); None if that failed and it should be encoded as a whole."""
        from . import chunked

        try:
            _, part_notes = chunked.encode(self.src, self.out, self.info, self.s, self.encoder, self.grain,
                                           self.on_progress, self.cancel, self.fonts)
            self.notes += part_notes
            result = self.finish(self.encoder)
            chunked.finished(self.src, self.s, self.encoder, self.grain)
            return result
        except (tools.Cancelled, NotWorthIt):
            remove_quietly(self.out)            # (the finished parts stay: the next run carries on from them)
            raise
        except Exception as e:  # noqa: BLE001 - logged; encode it as a whole instead
            from .log import log

            log.warning("Scene-by-scene encoding failed for %s, encoding it as a whole: %s", self.src.name, e)
            remove_quietly(self.out)
            chunked.finished(self.src, self.s, self.encoder, self.grain)
            self.notes = [n for n in self.notes if n.startswith(_GRAIN_NOTES)] + ["encoded as a whole"]
            return None

    def choose_quality(self) -> None:
        if not measures_quality(self.s):
            return
        steps.report("Encoding short samples to choose the quality")
        # (the processor's encoders only: the graphics card's have fallbacks of their own, in encode_whole)
        whole = WholeTries(self.out, self._try) if self.encoder == encoders.CPU_ENCODERS[self.codec] else None
        try:
            self.q, choice = smart_quality(self.src, self.info, self.s, self.encoder, self.cancel, self.grain, whole)
        except BaseException:
            remove_quietly(self.out)
            raise
        self.kept = whole.score if whole else None
        if choice.endswith("(grain kept)"):
            self.grain = 0
            self.notes = [n for n in self.notes if not n.startswith(_GRAIN_NOTES)]
        self.notes.append(choice)

    def _try(self, q: int, grain: int, out: Path) -> None:
        tools.run_ffmpeg_progress(build_args(self.src, out, self.info, self.s, self.encoder, q, grain=grain,
                                             fonts=self.fonts), self.info.duration, None, self.cancel)

    def encode_whole(self) -> tuple[Path, str]:
        try:
            if self.kept is not None:
                return self.finish(self.encoder)
            try:
                self._encode(hw=self.s.video_encoder != "cpu" and HW_DECODE)   # ("CPU only": no graphics card)
            except tools.ToolError:
                # Some sources exceed GPU limits (e.g. > 8K, unusual formats). On Auto,
                # retry on the CPU; on an explicit GPU choice, report the failure.
                if self.s.video_encoder != "auto" or self.encoder == encoders.CPU_ENCODERS[self.codec]:
                    raise
                self._encode_on_the_processor()
            return self.finish(self.encoder)
        except BaseException:
            remove_quietly(self.out)
            raise

    def _ffmpeg(self, **kw) -> None:
        tools.run_ffmpeg_progress(build_args(self.src, self.out, self.info, self.s, self.encoder, self.q,
                                             grain=self.grain, fonts=self.fonts, **kw),
                                  self.info.duration, self.on_progress, self.cancel)

    def _encode(self, hw: bool) -> None:
        steps.report(f"Encoding {self.codec.upper()} video ({self.encoder})")
        try:
            self._ffmpeg(hw_decode=hw)
        except tools.ToolError:
            if not hw:
                raise
            remove_quietly(self.out)        # hardware decoding failed on this file: decode it on the CPU
            steps.report(f"Encoding {self.codec.upper()} video ({self.encoder}, decoding on the processor)")
            self._ffmpeg()

    def _encode_on_the_processor(self) -> None:
        remove_quietly(self.out)
        self.encoder, self.notes = encoders.CPU_ENCODERS[self.codec], []   # the measured choice was for the GPU encoder
        self.q, self.grain = None, 0
        if measures_quality(self.s):
            self.q, choice = smart_quality(self.src, self.info, self.s, self.encoder, self.cancel)
            self.notes.append(choice)
        steps.report(f"The graphics card couldn't encode this video: encoding {self.codec.upper()} on the processor "
                     f"({self.encoder})")
        self._ffmpeg()

    def finish(self, used: str) -> tuple[Path, str]:
        """Checked and measured; the plan says what was done."""
        info, s = self.info, self.s
        steps.report("Checking the result")
        verify_video(info, self.out, self.codec, expected_size=frame_size(info, s), audio_tracks=len(self.keep_audio),
                     src_path=self.src)
        steps.report("Measuring how close it looks to the original")
        score = self.kept or measure(self.src, info, self.out, s, self.cancel,
                                     self.grain if used == "libsvtav1" else 0)
        if score is not None:
            check_quality_budget(score, info, s, used)
            self.notes.append(f"{score} ({score.verdict()})")
        self.notes.extend((tracks_note(info, s), _audio_note(self.keep_audio, s, is_mp4(self.out.suffix))))
        if info.crop:
            self.notes.append(f"black bars removed ({info.crop[0]}×{info.crop[1]})")
        if self.fonts is not None:
            self.notes.append(self.fonts.note())
        self.plan.outcome = ", ".join(x for x in self.notes if x)
        return self.out, used


def _encode_to_fit(src: Path, out: Path, info: VideoInfo, plan: Plan, s: VideoSettings, codec: str, encoder: str,
                   audio_tracks: int, on_progress, cancel, fonts=None) -> tuple[Path, str]:
    """Encode at the bitrate that fits ``s.fit_under_kb``; if the encoder overshoots, again a little lower."""

    limit = s.fit_under_kb * 1024
    try:
        video_kbps, audio_kbps, size = fit_bitrates(info, s, audio_tracks)
    except ValueError as e:
        raise tools.ToolError(["fit"], 1, str(e)) from None
    try:
        for attempt in range(3):
            steps.report(f"Encoding {codec.upper()} at {video_kbps:,} kbps to fit under {human(limit)} ({encoder})")
            fit = (video_kbps, audio_kbps, size)
            try:
                tools.run_ffmpeg_progress(build_args(src, out, info, s, encoder, fit=fit, fonts=fonts), info.duration,
                                          on_progress, cancel)
            except tools.ToolError:
                if s.video_encoder != "auto" or encoder == encoders.CPU_ENCODERS[codec]:
                    raise
                remove_quietly(out)
                encoder = encoders.CPU_ENCODERS[codec]
                tools.run_ffmpeg_progress(build_args(src, out, info, s, encoder, fit=fit, fonts=fonts), info.duration,
                                          on_progress, cancel)
            got = out.stat().st_size
            if got <= limit:
                break
            if attempt == 2:
                raise tools.ToolError(["fit"], 1, f"The encoder couldn't get it under {human(limit)} "
                                                  f"(it made {human(got)})")
            video_kbps = max(30, int(video_kbps * limit / got * 0.93))     # overshot: aim lower
        steps.report("Checking the result")
        verify_video(info, out, codec, expected_size=size,
                     audio_tracks=audio_tracks, src_path=src)
        plan.outcome = f"{video_kbps:,} kbps, {size[0]}×{size[1]} to fit under {human(limit)}"
        return out, encoder
    except BaseException:
        remove_quietly(out)
        raise


def verify_video(src: VideoInfo, out: Path, codec: str,
                 expected_size: tuple[int, int] | None = None, audio_tracks: int | None = None,
                 src_path: Path | None = None, copied: bool = False) -> None:
    """``copied``: the picture was copied as it is (a Dolby Vision layer may stay); else it must be gone."""
    got = probe_video(out)
    if got is None:
        raise VerificationFailed("Output video can't be read")
    if got.hdr == "Dolby Vision" and not copied:
        raise VerificationFailed("The Dolby Vision layer came along without its picture")
    if live_photo_id(src) and live_photo_id(got) != live_photo_id(src):
        raise VerificationFailed("The clip would lose its link to its Live Photo")
    want_codec = {"av1": "av1", "hevc": "hevc", "h264": "h264", "vp9": "vp9"}.get(codec, codec)
    if got.codec != want_codec:
        raise VerificationFailed(f"Output codec is {got.codec}, expected {want_codec}")
    tolerance = max(1.0, src.duration * 0.01)
    if abs(got.duration - src.duration) > tolerance:
        raise VerificationFailed(
            f"Output is {got.duration:.1f}s long, original {src.duration:.1f}s")
    want_audio = len(src.audio_streams()) if audio_tracks is None else audio_tracks
    if len(got.audio_streams()) != want_audio:
        raise VerificationFailed("Audio tracks are missing from the output")
    if expected_size is None:
        expected_size = (src.width - src.width % 2, src.height - src.height % 2)
    if (got.width, got.height) != tuple(expected_size):
        raise VerificationFailed(f"Output is {got.width}×{got.height}, expected {expected_size[0]}×{expected_size[1]}")
    # Decode the start and the end to catch truncated or corrupt output.

    seeks = (["-t", "3"], ["-sseof", "-3"])
    for seek, (code, messages) in zip(seeks, two_at_a_time(lambda seek: _decode_check(out, seek), seeks), strict=True):
        if code == 0 and not messages:
            continue
        where = "start" if seek[0] == "-t" else "end"
        log.info("Checking the %s of %s: FFmpeg exit %d, said:\n%s", where, out.name, code,
                 "\n".join(messages[:20]) or "(nothing)")
        if code == 0 and src_path is not None:
            # FFmpeg also reports things it shrugs off (odd timestamps, an edit list, a data track) at error level;
            # if the original gives the same messages at the same spot, they came with it and aren't damage.
            _, source_messages = _decode_check(src_path, seek)
            if set(map(_normalized, messages)) <= set(map(_normalized, source_messages)):
                log.warning("The %s of %s decodes with messages the original has too; accepted", where, out.name)
                continue
        first = messages[0] if messages else f"FFmpeg exit code {code}"
        raise VerificationFailed(f"Output video has decoding errors ({first[:160]})")


def _decode_check(path: Path, seek: list[str]) -> tuple[int, list[str]]:
    """Decode 3 s of the first video track (``-t 3``: the start, ``-sseof -3``: the end): the exit code and what
    FFmpeg reported at error level."""
    pre, post = (seek, []) if seek[0] == "-sseof" else ([], seek)
    proc = tools.run([tools.require("ffmpeg"), *tools.FFMPEG_QUIET, *pre, "-i", str(path),
                      *post, "-map", "0:v:0", "-f", "null", "-"], timeout=300, check=False, untrusted=True)
    return proc.returncode, [line.strip() for line in (proc.stderr or "").splitlines() if line.strip()]


def _normalized(message: str) -> str:
    """A message without what differs between files and runs: object addresses, numbers (timestamps, POCs)."""
    return re.sub(r"\d+", "#", re.sub(r"@ 0x[0-9a-f]+", "", message))
