"""The FFmpeg commands for encoding a video: which tracks go in, picture filters, encoder settings, soundtracks and
metadata. Nothing here reads or writes a file."""

from __future__ import annotations

import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NamedTuple

from . import tools
from . import video_encoders as encoders
from .audio import SPEECH_KBPS
from .detected import detected
from .formats import plural
from .probe import StreamInfo, VideoInfo, is_camera_original
from .settings import VideoSettings, my_languages

# Audio codecs that can be copied into MP4 as-is; anything else becomes AAC.
_MP4_AUDIO_OK = {"aac", "mp3", "ac3", "eac3", "alac", "opus", "flac"}
_TEXT_SUBS = {"mov_text", "subrip", "srt", "ass", "ssa", "webvtt", "text"}
BANDING_GRAIN = 4       # "banding": a light grain on clean videos, nothing removed first (not one of GRAIN_STEPS)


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
        ignored("video_args.parallel_videos")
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
        ignored("video_args.has_filter")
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


FIT_HEIGHTS = (2160, 1440, 1080, 720, 540, 480, 360, 240)
FIT_MIN_BPP = 0.035          # bits per pixel per frame below which HEVC/AV1 pictures fall apart


class Fit(NamedTuple):
    """What fits a size limit (fit_bitrates): the bitrates, and the picture size they're enough for."""
    video_kbps: int
    audio_kbps: int
    size: tuple[int, int]


def fit_bitrates(info: VideoInfo, s: VideoSettings, audio_tracks: int) -> Fit:
    """The bitrates (the audio's per track) and frame size for a file of at most ``s.fit_under_kb``. The picture is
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
            return Fit(video_kbps, audio_kbps, (width, height))
    return Fit(video_kbps, audio_kbps, (w, h))


@dataclass(frozen=True)
class Tuning:
    """How the encoder works on one encode, apart from the person's settings."""
    grain: int = 0             # AV1 film-grain synthesis level (0: none)
    threads: int = 0           # the encoder's threads, when parts are encoded side by side (0: all it wants)
    probe: bool = False        # a quick encode with a faster preset, for choosing the quality (scene by scene)
    fit: Fit | None = None     # a size limit: an average bitrate instead of a constant quality


class Joined(NamedTuple):
    """A video encoded already (the parts, joined)."""
    path: Path
    delay: float               # how long after the start its picture begins


def build_args(src: Path, dst: Path, info: VideoInfo, s: VideoSettings, encoder: str, q: int | None = None, *,
               tuning: Tuning = Tuning(), segment: tuple[float, float] | None = None, joined: Joined | None = None,
               remux: bool = False, hw_decode: bool = False, progress: bool = True, fonts=None) -> list[str]:
    """ffmpeg command for the full encode, or (with ``segment=(start, length)``) a sample or one part of a
    scene-by-scene encode (video only). ``joined``: copy the picture from there, and take everything else from
    ``src``. ``remux``: copy the video as it is and only leave out tracks (audio/subtitles in other languages).
    ``fonts``: a subfonts.FontPlan for the subtitle fonts. ``fonts.covers``: MP4 cover pictures stored smaller.
    ``info.screen``: a screen recording (SVT-AV1's screen-content tools)."""
    mp4 = is_mp4(dst.suffix)
    if q is None and not remux:
        q = encoders.encoder_quality(s, encoder)
    args, picture_input = _input_args(src, segment, progress, hw_decode, joined,
                                      fonts.covers if fonts is not None and not segment else {})
    keep_audio, mapped = _mapped_streams(info, s, mp4, segment, fonts)
    for st in mapped:
        args += ["-map", "1:v:0" if joined and st.index == info.main_video_index
                 else f"{picture_input[st.index]}:0" if st.index in picture_input else f"0:{st.index}"]
    args += metadata_args(s.metadata, info)
    args += ["-map_chapters", "-1" if segment else "0", "-c", "copy"]

    # Output index of the main video stream among output video streams.
    videos = [st for st in mapped if st.kind == "video"]
    v_out = videos.index(next(st for st in mapped if st.index == info.main_video_index))
    for n, st in enumerate(videos):
        if st.attached_pic and mp4:
            args += [f"-disposition:v:{n}", "attached_pic"]
    if remux or joined:
        if joined:
            args += _color_args(info, v_out)
            if mp4 and codec_for(info, s) == "hevc":
                args += [f"-tag:v:{v_out}", "hvc1"]
        args += audio_args(keep_audio, s, mp4, tuning.fit, remux=remux) + default_audio_args(info, keep_audio)
        args += _container_args(dst, s, mapped, fonts, "copy" if remux else f"{encoder} scenes", tuning.grain,
                                live_photo_id(info))
        args.append(str(dst))
        return args
    args += _encode_args(info, s, encoder, q, tuning, segment, mp4, v_out)
    if not segment:
        args += audio_args(keep_audio, s, mp4, tuning.fit) + default_audio_args(info, keep_audio)
        args += _container_args(dst, s, mapped, fonts,
                                f"{encoder} {'size limit' if tuning.fit else q}", tuning.grain, live_photo_id(info))
    args.append(str(dst))
    return args


def _encode_args(info: VideoInfo, s: VideoSettings, encoder: str, q: int | None, tuning: Tuning, segment,
                 mp4: bool, v_out: int) -> list[str]:
    """The main video stream's encoder, quality, pixel format, colors and filters (output video ``v_out``)."""
    args = [f"-c:v:{v_out}", encoder]
    if info.hdr == "Dolby Vision" and _encoder_option(encoder, "dolbyvision"):
        args += ["-dolbyvision", "0"]          # (the Dolby Vision layer isn't carried over: the base layer is kept)
    rate, pix = _rate_args(info, s, encoder, q, tuning)
    args += [*rate, f"-pix_fmt:v:{v_out}", pix]
    args += _color_args(info, v_out)        # (essential for HDR: without it the picture looks washed out)
    filters = _video_filters(info, s, tuning.fit, segment)
    if filters:
        args += [f"-filter:v:{v_out}", ",".join(filters)]
    if mp4 and (encoder.startswith("hevc_") or encoder == "libx265"):
        args += [f"-tag:v:{v_out}", "hvc1"]  # plays in Windows/Apple players
    return args


def _input_args(src: Path, segment, progress: bool, hw_decode: bool, joined: Joined | None,
                pictures: dict[int, Any]) -> tuple[list[str], dict[int, int]]:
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
    if joined:
        args += ["-itsoffset", f"{joined.delay:.6f}", "-i", str(joined.path)]
    picture_input: dict[int, int] = {}
    for n, (index, path) in enumerate(sorted(pictures.items())):
        args += ["-i", str(path)]
        picture_input[index] = (2 if joined else 1) + n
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


def _svt_params(info: VideoInfo, tuning: Tuning, hdr10: str, cap: int) -> str:
    """SVT-AV1's own settings: the tuning, screen content, HDR10, film grain, threads and a bitrate cap."""
    grain, threads = tuning.grain, tuning.threads
    denoise = int(grain != BANDING_GRAIN)       # (the banding grain goes on top: nothing is removed first)
    parts = (encoders.svt_tuning(), "scm=1" if info.screen else "", hdr10,
             f"film-grain={grain}:film-grain-denoise={denoise}" if grain else "",
             f"lp={threads}" if threads else "", f"mbr={min(cap, 100000)}" if cap else "")
    return ":".join(p for p in parts if p)


def _x265_params(hdr10: str, threads: int) -> str:
    return ":".join(p for p in ("log-level=error", hdr10, f"pools={threads}" if threads else "") if p)


def _rate_args(info: VideoInfo, s: VideoSettings, encoder: str, q: int | None, tuning: Tuning) -> tuple[list[str], str]:
    """The encoder's quality (or, with a size limit, bitrate) settings, and the pixel format it encodes.
    With a size limit an average bitrate, else a constant quality ``q``."""
    fit = tuning.fit
    ten_bit = info.is_10bit or bool(info.hdr) or encoder in ("av1_nvenc", "libsvtav1")
    hdr10 = _hdr10_params(info, encoder)
    out_w, out_h = fit.size if fit is not None else frame_size(info, s)
    cap = source_rate_limit(info, s, encoder) if fit is None else 0
    kbps = fit.video_kbps if fit is not None else 0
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
            args = ["-crf", str(q), "-preset", str(encoders.SVT_PROBE_PRESET if tuning.probe else encoders.svt_preset(s))]
        svt = _svt_params(info, tuning, hdr10, cap)
        if svt:
            args += ["-svtav1-params", svt]
        return args, "yuv420p10le"              # (SVT-AV1 caps its own rate: mbr above)
    else:  # libx265
        if fit is not None:
            args = ["-preset", s.video_effort, "-b:v", f"{kbps}k", "-maxrate", f"{int(kbps * 1.5)}k",
                    "-bufsize", f"{kbps * 2}k"]
        else:
            args = ["-crf", str(q), "-preset", "veryfast" if tuning.probe else s.video_effort]
        args += ["-x265-params", _x265_params(hdr10, tuning.threads)]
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
    tw, th = fit.size if fit is not None else frame_size(info, s)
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
    if fit is not None and fit.audio_kbps:
        return lossy, fit.audio_kbps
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


def audio_args(keep_audio: list[StreamInfo], s: VideoSettings, mp4: bool, fit, remux: bool = False) -> list[str]:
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


def audio_note(keep_audio: list[StreamInfo], s: VideoSettings, mp4: bool, remux: bool = False) -> str:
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
