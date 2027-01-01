"""Make a picture or video fit an app's size limit, in a format that app shows (Discord's preview and player, say).

The best quality that fits, not the smallest file: what already fits and plays is left as it is. Otherwise
* photos become JPEG and pictures with transparency WebP (PNG where WebP isn't shown), at the highest quality that
  fits (smaller only when even low quality doesn't);
* videos (and animations too big for their format) become MP4 (H.264 and AAC, which play everywhere) at the bitrate
  that fills the limit, smaller in size when that bitrate is too low for the picture, HDR made SDR.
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


@dataclass(frozen=True)
class App:
    """Where a file is going: what it's called, how big a file may be (bytes), and what it shows."""
    name: str
    limit: int
    label: str                    # in lists
    together: bool = False        # the limit is for all files together (one email)
    webp: bool = False            # shows WebP as a picture (WhatsApp makes it a sticker, mail apps an attachment)
    open_video: bool = False      # plays VP8 and VP9 as well


# Discord counts in MB; its paid plans raise the limit. WhatsApp: 64 MB for a video, its help pages say. Email:
# Outlook.com and iCloud take 20 MB for a whole message, and attachments grow by 37% in it. Messenger and Signal: 25
# and 100 MB a file.
APPS = {
    "discord": App("Discord", 10_000_000, "Discord, 10 MB (free)", webp=True, open_video=True),
    "discord_basic": App("Discord", 50_000_000, "Discord, 50 MB (Nitro Basic)", webp=True, open_video=True),
    "discord_nitro": App("Discord", 500_000_000, "Discord, 500 MB (Nitro)", webp=True, open_video=True),
    "whatsapp": App("WhatsApp", 64_000_000, "WhatsApp, 64 MB"),
    "email": App("Email", 14_000_000, "Email, 14 MB in all", together=True),
    "messenger": App("Messenger", 25_000_000, "Messenger, 25 MB"),
    "signal": App("Signal", 100_000_000, "Signal, 100 MB"),
}
MARGIN = 0.98                     # aim this far under the limit (containers, and how the app counts)

STILL_OK = {"JPEG", "PNG", "GIF"}                 # pictures every app shows as they are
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


def _plays(info, app: App) -> bool:
    """Does ``app`` play this video as it is? (HEVC and AV1 don't play in every one of Discord's apps, or others'.)"""
    codecs, containers = {"h264"}, {"mov", "mp4"}         # (ffprobe names several at once: "mov,mp4,m4a,...")
    if app.open_video:
        codecs, containers = codecs | {"vp8", "vp9"}, containers | {"webm"}
    return bool(info.codec in codecs and containers & set(info.container.split(","))
                and info.pix_fmt in ("yuv420p", "yuvj420p") and not info.hdr)


def fit(src: Path, out_dir: Path, app: App, limit: int = 0, progress: Progress | None = None,
        cancel: threading.Event | None = None) -> Shared:
    """``src`` as a file ``app`` shows, within its limit (or ``limit`` bytes: a file's share of one that counts for all
    of them). Raises ShareError when it can't be done."""
    limit = limit or app.limit
    say = progress or (lambda _f, _m: None)
    target = int(limit * MARGIN)
    size = src.stat().st_size
    picture = _open_picture(src)
    if picture is not None:
        fmt, frames = picture
        if frames <= 1:
            if size <= limit and (fmt in STILL_OK or fmt == "WEBP" and app.webp):
                return Shared(src, "Already fits")
            with tools.cancelling(cancel or threading.Event()):
                data, ext, note = _fit_still(src, target, app.webp, say)
            out = _free_name(out_dir, src.stem, ext)
            out.write_bytes(data)
            return Shared(out, note)
        if size <= limit and (fmt == "GIF" or fmt == "WEBP" and app.webp):
            return Shared(src, "Already fits")
        say(0.0, "Making a video of the animation")       # (an MP4 is far smaller than a GIF of the same frames)
    from .probe import probe_video

    info = probe_video(src)
    if info is None or info.duration <= 0:
        raise ShareError(f"{src.name} isn't a picture or video")
    if size <= limit and _plays(info, app):
        return Shared(src, "Already fits")
    return _fit_video(src, out_dir, info, target, say, cancel)


def fit_all(files: list[Path], out_dir: Path, app: App, progress: Progress | None = None,
            cancel: threading.Event | None = None) -> list[Shared]:
    """``fit`` for each of ``files``, in their order. Where the limit counts for all together (an email), the
    smallest go first and leave what they don't need to the bigger ones."""
    say = progress or (lambda _f, _m: None)
    done: dict[int, Shared] = {}
    left = app.limit
    n = len(files)
    for k, i in enumerate(sorted(range(n), key=lambda i: files[i].stat().st_size)):
        name = files[i].name if n == 1 else f"{files[i].name} ({k + 1} of {n})"

        def one(fraction: float, message: str, k: int = k, name: str = name) -> None:
            say((k + max(0.0, min(1.0, fraction))) / n, message or name)

        one(0.0, name)
        done[i] = fit(files[i], out_dir, app, left // (n - k) if app.together else 0, one, cancel)
        left -= done[i].path.stat().st_size
    return [done[i] for i in range(n)]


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
def _fit_still(src: Path, target: int, webp: bool, say: Progress) -> tuple[bytes, str, str]:
    """(the picture as a file that fits, its extension, what was done)."""
    from PIL import Image, ImageOps

    with Image.open(src) as opened:
        im = ImageOps.exif_transpose(opened)
        icc = opened.info.get("icc_profile")
        im.load()
    alpha = _has_transparency(im)
    im = im.convert("RGBA" if alpha else "RGB")
    if alpha and not webp:
        buf = io.BytesIO()
        im.save(buf, "PNG", optimize=True, **({"icc_profile": icc} if icc else {}))
        if buf.tell() <= target:
            return buf.getvalue(), ".png", f"PNG · {human(buf.tell())}"
        im = Image.alpha_composite(Image.new("RGBA", im.size, "white"), im).convert("RGB")   # (JPEG has no transparency)
        alpha = False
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


__all__ = ["APPS", "App", "Shared", "ShareError", "fit", "fit_all", "prepare_dir"]
