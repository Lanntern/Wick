"""Make a picture or video fit an upload limit, in a format Discord shows inline (its preview and player).

The best quality that fits, not the smallest file: what already fits and plays is left as it is. Otherwise
* photos become JPEG and pictures with transparency WebP, at the highest quality that fits (smaller only when even
  low quality doesn't);
* videos (and animations too big for their format) become MP4 (H.264 and AAC, which every Discord app plays) at the
  bitrate that fills the limit, smaller in size when that bitrate is too low for the picture, HDR made SDR.
The original is never changed: results go to a folder of their own (``out_dir``).
"""

from __future__ import annotations

import io
import shutil
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from . import tools
from .formats import human
from .isolated import isolated

# Discord's upload limits (bytes; a little under, as Discord measures in MB). Nitro Basic and Nitro raise them.
LIMITS = {"discord": 10_000_000, "discord_basic": 50_000_000, "discord_nitro": 500_000_000}
LIMIT_LABELS = {"discord": "10 MB (free)", "discord_basic": "50 MB (Nitro Basic)", "discord_nitro": "500 MB (Nitro)"}
MARGIN = 0.98                     # aim this far under the limit (containers and Discord's own counting)

STILL_OK = {"JPEG", "PNG", "WEBP", "GIF"}         # pictures Discord previews as they are
ANIMATION_OK = {"GIF", "WEBP"}
VIDEO_CODECS_OK = {"h264", "vp8", "vp9"}          # (HEVC and AV1 don't play in every Discord app)
VIDEO_CONTAINERS_OK = {"mov", "mp4", "webm"}       # (ffprobe names several at once: "mov,mp4,m4a,...")
SHORT_SIDES = (2160, 1440, 1080, 720, 540, 480, 360, 240)
MIN_BPP = 0.06                    # bits per pixel per frame under which H.264 falls apart: use a smaller picture
QUALITIES = (95, 92, 90, 87, 84, 80, 76, 72, 68, 64, 60, 55, 50, 45, 40)

Progress = Callable[[float, str], None]


class ShareError(Exception):
    """Why a file couldn't be made to fit (shown to the person as it is)."""


@dataclass(frozen=True)
class Shared:
    path: Path            # the file to paste (the original itself when it already fits and plays)
    note: str             # what was done, for the notification ("Already fits", "JPEG, quality 87")


def prepare_dir(root: Path, keep_hours: float = 24) -> Path:
    """A new folder under ``root`` for one run's results; runs older than ``keep_hours`` are removed (their files
    have long been pasted: Discord uploads a copy)."""
    root.mkdir(parents=True, exist_ok=True)
    cutoff = time.time() - keep_hours * 3600
    for old in root.iterdir():
        try:
            if old.is_dir() and old.stat().st_mtime < cutoff:
                shutil.rmtree(old, ignore_errors=True)
        except OSError:
            continue
    out = root / time.strftime("%Y%m%d-%H%M%S")
    n = 1
    while out.exists():
        out = root / f"{time.strftime('%Y%m%d-%H%M%S')}-{n}"
        n += 1
    out.mkdir()
    return out


def fit(src: Path, out_dir: Path, limit: int, progress: Progress | None = None,
        cancel: threading.Event | None = None) -> Shared:
    """``src`` as a file Discord previews, at most ``limit`` bytes. Raises ShareError when it can't be done."""
    say = progress or (lambda _f, _m: None)
    target = int(limit * MARGIN)
    size = src.stat().st_size
    picture = _open_picture(src)
    if picture is not None:
        fmt, frames = picture
        if frames <= 1:
            if size <= limit and fmt in STILL_OK:
                return Shared(src, "Already fits")
            with tools.cancelling(cancel or threading.Event()):
                data, ext, note = _fit_still(src, target, say)
            out = _free_name(out_dir, src.stem, ext)
            out.write_bytes(data)
            return Shared(out, note)
        if size <= limit and fmt in ANIMATION_OK:
            return Shared(src, "Already fits")
        say(0.0, "Making a video of the animation")       # (an MP4 is far smaller than a GIF of the same frames)
    from .probe import probe_video

    info = probe_video(src)
    if info is None or info.duration <= 0:
        raise ShareError(f"{src.name} isn't a picture or video")
    if (size <= limit and info.codec in VIDEO_CODECS_OK and VIDEO_CONTAINERS_OK & set(info.container.split(","))
            and info.pix_fmt in ("yuv420p", "yuvj420p") and not info.hdr):
        return Shared(src, "Already fits")
    return _fit_video(src, out_dir, info, target, say, cancel)


# ---------------------------------------------------------------- pictures

@isolated(reads_only=True)
def _open_picture(src: Path) -> tuple[str, int] | None:
    """(format, frames) when Pillow reads it as a picture, else None (a video)."""
    from PIL import Image, UnidentifiedImageError

    try:
        from pillow_heif import register_heif_opener

        register_heif_opener()
    except ImportError:
        pass
    try:
        with Image.open(src) as im:
            return str(im.format or ""), int(getattr(im, "n_frames", 1))
    except (UnidentifiedImageError, OSError, ValueError):
        return None


def _has_transparency(im) -> bool:
    if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
        alpha = im.convert("RGBA").getchannel("A")
        return bool(alpha.getextrema()[0] < 255)
    return False


@isolated(reads_only=True, raises=(ShareError,))
def _fit_still(src: Path, target: int, say: Progress) -> tuple[bytes, str, str]:
    """(the picture as a file that fits, its extension, what was done)."""
    from PIL import Image, ImageOps

    with Image.open(src) as opened:
        im = ImageOps.exif_transpose(opened)
        icc = opened.info.get("icc_profile")
        im.load()
    alpha = _has_transparency(im)
    im = im.convert("RGBA" if alpha else "RGB")
    fmt, ext = ("WEBP", ".webp") if alpha else ("JPEG", ".jpg")
    scale = 1.0
    for step in range(8):                     # each round a smaller picture, when no quality fits
        frame = im if scale == 1.0 else im.resize((max(1, round(im.width * scale)), max(1, round(im.height * scale))),
                                                  Image.Resampling.LANCZOS)
        if alpha and step == 0:
            say(0.05, "Trying lossless WebP")
            data = _encode(frame, fmt, None, icc)
            if len(data) <= target:
                return data, ext, f"WebP, lossless · {human(len(data))}"
        best = _best_quality(frame, fmt, icc, target, say, step)
        if best is not None:
            q, data = best
            size_note = "" if scale == 1.0 else f", {frame.width}×{frame.height}"
            return data, ext, f"{'WebP' if alpha else 'JPEG'}, quality {q}{size_note} · {human(len(data))}"
        scale *= 0.8
    raise ShareError(f"{src.name} doesn't fit in {human(target)} even made much smaller")


def _encode(im, fmt: str, quality: int | None, icc) -> bytes:
    buf = io.BytesIO()
    extra = {"icc_profile": icc} if icc else {}
    if fmt == "JPEG":
        q = quality or 90
        im.save(buf, "JPEG", quality=q, optimize=True, progressive=True, subsampling=0 if q >= 90 else 2, **extra)
    elif quality is None:
        im.save(buf, "WEBP", lossless=True, method=4, **extra)
    else:
        im.save(buf, "WEBP", quality=quality, method=5, **extra)
    return buf.getvalue()


def _best_quality(im, fmt: str, icc, target: int, say: Progress, step: int) -> tuple[int, bytes] | None:
    """The highest of QUALITIES whose result fits (a binary search: sizes fall as quality does)."""
    lo, hi, found = 0, len(QUALITIES) - 1, None
    while lo <= hi:
        mid = (lo + hi) // 2
        q = QUALITIES[mid]
        say(min(0.95, 0.1 + 0.1 * step + 0.05 * (lo + 1)), f"Trying quality {q}")
        data = _encode(im, fmt, q, icc)
        if len(data) <= target:
            found, hi = (q, data), mid - 1
        else:
            lo = mid + 1
    return found


def _free_name(folder: Path, stem: str, ext: str) -> Path:
    out, n = folder / f"{stem}{ext}", 2
    while out.exists():
        out, n = folder / f"{stem} {n}{ext}", n + 1
    return out


# ---------------------------------------------------------------- videos

def _fit_video(src: Path, out_dir: Path, info, target: int, say: Progress,
               cancel: threading.Event | None) -> Shared:
    from .video_args import display_filter

    seconds = max(0.5, info.duration)
    has_audio = bool(info.audio_streams())
    total_kbps = target * 8 / 1000 * 0.97 / seconds          # (3% for the MP4 container)
    audio_kbps = (128 if total_kbps > 2000 else 96 if total_kbps > 600 else 64) if has_audio else 0
    video_kbps = int(total_kbps - audio_kbps)
    if video_kbps < 80:
        raise ShareError(f"{src.name} is too long to fit in {human(target)} at a watchable quality "
                         f"({_duration(seconds)})")
    fps = info.content_fps or info.fps or 30
    if fps > 30.5 and video_kbps < 4000:
        fps = 30                    # (a low bitrate goes further at 30 frames a second)
    short, long_ = sorted((max(2, info.width), max(2, info.height)))
    side = short
    for s in (short, *(x for x in SHORT_SIDES if x < short)):
        side = s
        if video_kbps * 1000 / ((s * long_ / short) * s * fps) >= MIN_BPP:
            break
    ceiling = int((side * long_ / short) * side * fps * 0.25 / 1000)   # (more than this isn't visible in H.264)
    video_kbps = min(video_kbps, max(ceiling, 500))
    out = _free_name(out_dir, src.stem, ".mp4")
    filters = [f for f in (display_filter(info),) if f]
    if side < short:
        filters.append(f"scale='if(gt(iw,ih),-2,{side})':'if(gt(iw,ih),{side},-2)':flags=lanczos")
    else:
        filters.append("scale=trunc(iw/2)*2:trunc(ih/2)*2")
    if fps < (info.fps or 0) - 0.5:
        filters.append(f"fps={fps:g}")
    filters.append("format=yuv420p")
    ffmpeg = tools.require("ffmpeg")
    for _attempt in range(3):
        args = [ffmpeg, *tools.FFMPEG_JOB, "-i", str(src), "-map", f"0:{info.main_video_index}"]
        args += ["-map", "0:a:0"] if has_audio else []
        args += ["-vf", ",".join(filters), "-c:v", "libx264", "-preset", "faster", "-profile:v", "high",
                 "-b:v", f"{video_kbps}k", "-maxrate", f"{int(video_kbps * 1.5)}k", "-bufsize", f"{video_kbps * 2}k",
                 "-map_metadata", "-1", "-movflags", "+faststart"]
        args += ["-c:a", "aac", "-b:a", f"{audio_kbps}k", "-ac", "2"] if has_audio else []
        say(0.0, f"Encoding H.264 at {video_kbps:,} kbps" + (f", {side}p" if side < short else ""))
        tools.run_ffmpeg_progress([*args, str(out)], seconds, lambda f: say(f, ""), cancel)
        got = out.stat().st_size
        if got <= target:
            size_note = f", {side}p" if side < short else ""
            return Shared(out, f"MP4 (H.264){size_note} · {human(got)}")
        video_kbps = int(video_kbps * target / got * 0.95)      # overshot: again a little lower
        out.unlink(missing_ok=True)
        if video_kbps < 80:
            break
    raise ShareError(f"{src.name} doesn't fit in {human(target)}")


def _duration(seconds: float) -> str:
    m, s = divmod(int(seconds), 60)
    return f"{m} min {s} s" if m else f"{s} s"


__all__ = ["LIMITS", "LIMIT_LABELS", "Shared", "ShareError", "fit", "prepare_dir"]
