"""Which video encoder to use, and how to set it up: the GPU encoders (NVIDIA, Intel, AMD, Apple) each checked
with a short test encode on this computer, the CPU encoders (SVT-AV1, x265), and each one's quality scale and
tuning options. Used by video.py, which does the encoding."""

from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

from . import tools
from .detected import detected
from .settings import VideoSettings

# GPU encoders, tried in this order: NVIDIA (NVENC), Intel (Quick Sync), AMD (AMF), Apple (VideoToolbox: Macs have
# no AV1 encoder). Each is used only if a short test encode with its real settings works on this computer
# (encoder_works); otherwise the next, then the CPU.
GPU_ENCODERS = {"av1": ("av1_nvenc", "av1_qsv", "av1_amf"),
                "hevc": ("hevc_nvenc", "hevc_qsv", "hevc_amf", "hevc_videotoolbox")}


CPU_ENCODERS = {"av1": "libsvtav1", "hevc": "libx265"}


# Constant-quality values per encoder for high / balanced / small. NVENC: CQ; Quick Sync: ICQ (1-51); AMF: a
# constant QP (HEVC 0-51; AV1 0-255, so about four times the others' numbers); VideoToolbox: quality 1-100
# (higher is better); CPU: CRF.
_QUALITY = {
    "av1_nvenc": {"high": 26, "balanced": 32, "small": 38},
    "hevc_nvenc": {"high": 22, "balanced": 27, "small": 32},
    "av1_qsv": {"high": 24, "balanced": 30, "small": 36},
    "hevc_qsv": {"high": 22, "balanced": 26, "small": 30},
    "av1_amf": {"high": 100, "balanced": 124, "small": 148},
    "hevc_amf": {"high": 22, "balanced": 26, "small": 30},
    # VideoToolbox's constant quality (Apple silicon): 1-100, higher is better.
    "hevc_videotoolbox": {"high": 72, "balanced": 64, "small": 56},
    "libsvtav1": {"high": 26, "balanced": 32, "small": 38},
    "libx265": {"high": 20, "balanced": 24, "small": 28},
}


def is_gpu(encoder: str) -> bool:
    return encoder.endswith(("_nvenc", "_qsv", "_amf", "_videotoolbox"))


def quality_label(encoder: str) -> str:
    """How each encoder names its quality number ("CRF 24", "CQ 27"...)."""
    return {"_nvenc": "CQ", "_qsv": "ICQ", "_amf": "QP", "_videotoolbox": "quality"}.get(
        encoder[encoder.rfind("_"):], "CRF")


NVENC_BASIC = ("-preset", "p6", "-tune", "hq")


# Best first; the first one this GPU and ffmpeg accept is used (ultra high quality: RTX 40 and later, ffmpeg 7.1+
# for HEVC and newer for AV1; a deeper preset and look-ahead everywhere else they work).
NVENC_TUNINGS = (("-preset", "p7", "-tune", "uhq", "-rc-lookahead", "32"),
                 ("-preset", "p7", "-tune", "hq", "-rc-lookahead", "32"))


SPLIT_FROM_PIXELS = 3840 * 2160 * 0.9   # 4K and up: both encoders of a two-encoder GPU work on each frame


@detected
def nvenc_tuning(encoder: str) -> tuple[str, ...]:
    """The best NVENC settings this computer takes (each tried once with a tiny encode)."""
    ffmpeg = tools.find_tool("ffmpeg")
    for tuning in NVENC_TUNINGS:
        if ffmpeg and _test_encode(ffmpeg, encoder, tuning):
            return tuning
    return NVENC_BASIC


@detected
def nvenc_split(encoder: str) -> bool:
    """Whether split-frame encoding works here (GPUs with two or more encoders, recent drivers): tried once
    with a 4K frame, the size it's used for."""
    ffmpeg = tools.find_tool("ffmpeg")
    if not ffmpeg:
        return False
    return _test_encode(ffmpeg, encoder, (*nvenc_tuning(encoder), "-split_encode_mode", "forced"), size="3840x2160")


def _nvenc_args(encoder: str, pixels: int = 0) -> list[str]:
    split = ["-split_encode_mode", "forced"] if pixels >= SPLIT_FROM_PIXELS and nvenc_split(encoder) else []
    return [*nvenc_tuning(encoder), *split]


# Extra settings tried one by one on top of the tuning; each is kept if this GPU and driver accept it.
# NVENC: a full-resolution first pass, temporal AQ (more bits where motion hides less), B-frames as references.
NVENC_EXTRAS: tuple[tuple[str, ...], ...] = (("-multipass", "fullres"), ("-temporal-aq", "1"),
                                             ("-b_ref_mode", "middle"))


# Quick Sync: look-ahead with the extended rate control (LA-ICQ: bits go where they're seen).
QSV_EXTRAS: tuple[tuple[str, ...], ...] = (("-extbrc", "1", "-look_ahead_depth", "40"),)


@detected
def gpu_extras(encoder: str) -> tuple[str, ...]:
    """The extra settings (NVENC_EXTRAS, QSV_EXTRAS) this GPU takes, each tried once with a tiny encode."""
    ffmpeg = tools.find_tool("ffmpeg")
    if not ffmpeg:
        return ()
    kept: list[str] = []
    if encoder.endswith("_nvenc"):
        base = nvenc_tuning(encoder)
        for extra in NVENC_EXTRAS:
            if _test_encode(ffmpeg, encoder, (*base, *kept, *extra)):
                kept += extra
    elif encoder.endswith("_qsv"):
        for extra in QSV_EXTRAS:
            if _test_encode(ffmpeg, encoder, (*kept, *extra)):
                kept += extra
    return tuple(kept)


# AMF: quality-defined VBR with pre-analysis and variance-based AQ spends bits where they're seen, unlike a
# constant QP for every frame. Its quality level (1-51, higher is better) has no fixed relation to a QP, so each
# QP Wick would use is matched once to the level that gives the same size on a short test clip.
AMF_EXTRAS: tuple[tuple[str, ...], ...] = (("-preanalysis", "1", "-vbaq", "1"), ("-preanalysis", "1"), ())


_TEST_CLIP = "testsrc2=s=640x360:r=30:d=1,noise=alls=12:allf=t"


def _clip_size(ffmpeg: str, encoder: str, args: list[str]) -> int | None:
    """Bytes ``encoder`` makes of a short test clip with ``args`` (None if it refused)."""
    try:
        proc = tools.run([ffmpeg, "-hide_banner", "-nostdin", "-v", "error", "-f", "lavfi", "-i", _TEST_CLIP,
                          "-c:v", encoder, *args, "-pix_fmt", "nv12", "-f", "nut", "-"],
                         timeout=120, check=False, text=False)
    except Exception:  # noqa: BLE001
        from wick.log import ignored
        ignored("video._clip_size")
        return None
    return len(proc.stdout) if proc.returncode == 0 and proc.stdout else None


def _qvbr(level: int, extras: tuple[str, ...]) -> list[str]:
    return ["-quality", "quality", "-rc", "qvbr", "-qvbr_quality_level", str(level), *extras]


@detected
def amf_extras(encoder: str) -> tuple[str, ...] | None:
    """The pre-analysis settings this AMD GPU takes with QVBR, or None if it doesn't do QVBR."""
    ffmpeg = tools.find_tool("ffmpeg")
    for extras in AMF_EXTRAS:
        if ffmpeg and _clip_size(ffmpeg, encoder, _qvbr(30, extras)):
            return extras
    return None


@detected
def amf_qvbr_level(encoder: str, qp: int) -> int | None:
    """The QVBR level that makes about the same size as constant QP ``qp`` on the test clip (None: use the QP)."""
    ffmpeg = tools.find_tool("ffmpeg")
    extras = amf_extras(encoder)
    if not ffmpeg or extras is None:
        return None
    target = _clip_size(ffmpeg, encoder, ["-quality", "quality", "-rc", "cqp", "-qp_i", str(qp), "-qp_p", str(qp)])
    low, high = _clip_size(ffmpeg, encoder, _qvbr(1, extras)), _clip_size(ffmpeg, encoder, _qvbr(51, extras))
    if not target or not low or not high or high <= low:
        return None                       # (not the expected direction: don't guess)
    lo, hi = 1, 51
    while hi - lo > 1:
        mid = (lo + hi) // 2
        size = _clip_size(ffmpeg, encoder, _qvbr(mid, extras))
        if size is None:
            return None
        if size < target:
            lo = mid
        else:
            hi = mid
    return lo


@detected
def svt_tuning() -> str:
    """SVT-AV1's visual-quality tuning (instead of its default, which aims at the PSNR number) and variance boost
    (protects dark and flat areas), where the bundled build has them; tried once."""
    ffmpeg = tools.find_tool("ffmpeg")
    for params in ("tune=0:enable-variance-boost=1", "tune=0"):
        if ffmpeg and _test_encode(ffmpeg, "libsvtav1", ("-svtav1-params", params)):
            return params
    return ""


def gpu_quality_args(encoder: str, q: int, tuned: bool = True, pixels: int = 0) -> list[str]:
    """Constant-quality settings for a GPU encoder (``tuned=False``: the basic ones its availability test uses)."""
    if encoder.endswith("_nvenc"):
        tuning = [*_nvenc_args(encoder, pixels), *gpu_extras(encoder)] if tuned else list(NVENC_BASIC)
        return [*tuning, "-rc", "vbr", "-cq", str(q), "-b:v", "0", "-spatial-aq", "1"]
    if encoder.endswith("_qsv"):
        return ["-preset", "slower", "-global_quality", str(q), *(gpu_extras(encoder) if tuned else ())]
    if encoder.endswith("_videotoolbox"):
        # Constant quality, hardware only (a software fallback would be slower than x265), B-frames on.
        return ["-q:v", str(q), "-allow_sw", "0", "-realtime", "0", "-prio_speed", "0"]
    level = amf_qvbr_level(encoder, q) if tuned else None
    if level is not None:
        return _qvbr(level, amf_extras(encoder) or ())
    return ["-quality", "quality", "-rc", "cqp", "-qp_i", str(q), "-qp_p", str(q)]       # AMF


def gpu_rate_args(encoder: str, kbps: int, pixels: int = 0) -> list[str]:
    """Average-bitrate settings for a GPU encoder (a size limit)."""
    rate = ["-b:v", f"{kbps}k", "-maxrate", f"{int(kbps * 1.5)}k", "-bufsize", f"{kbps * 2}k"]
    if encoder.endswith("_nvenc"):
        return [*_nvenc_args(encoder, pixels), "-rc", "vbr", "-multipass", "fullres", *rate, "-spatial-aq", "1"]
    if encoder.endswith("_qsv"):
        return ["-preset", "slower", *rate]
    if encoder.endswith("_videotoolbox"):
        return ["-b:v", f"{kbps}k", "-allow_sw", "0", "-realtime", "0", "-prio_speed", "0"]
    return ["-quality", "quality", "-rc", "vbr_peak", *rate]


_ENCODER_CACHE_DAYS = 7


SVT_PROBE_PRESET = 10   # quick encodes for choosing the quality scene by scene (the final encode uses svt_preset)


def svt_preset(s: VideoSettings) -> int:
    """SVT-AV1's preset for a final encode: 6, or 5 when the person chose slower encodes for smaller files."""
    return 5 if s.video_effort == "slow" else 6


CRF_MAX = {"av1_nvenc": 63, "libsvtav1": 63, "hevc_nvenc": 51, "libx265": 51, "av1_qsv": 51, "hevc_qsv": 51,
           "av1_amf": 255, "hevc_amf": 51, "hevc_videotoolbox": 100}


def encoder_quality(s: VideoSettings, encoder: str) -> int:
    """The constant-quality value for ``encoder`` (Custom: the user's own, within the encoder's range)."""
    if s.video_quality == "custom":
        if encoder.endswith("_videotoolbox"):     # (its scale runs the other way: CRF 24 is about quality 64)
            return max(1, min(100, round(112 - 2 * s.video_crf)))
        value = s.video_crf * 4 if encoder == "av1_amf" else s.video_crf    # (AMF's AV1 scale is 0-255)
        return max(1, min(CRF_MAX.get(encoder, 51), value))
    return _QUALITY[encoder]["balanced" if s.video_quality == "identical" else s.video_quality]


def _encoder_cache(ffmpeg: str) -> tuple[Path, str, dict[str, Any]]:
    """Saved test results for this exact ffmpeg build (so each launch doesn't re-test the GPU)."""

    from .journal import data_dir

    path = data_dir() / "encoders.json"
    try:
        st = os.stat(ffmpeg)
        stamp = f"{ffmpeg}|{st.st_size}|{int(st.st_mtime)}"
    except OSError:
        stamp = ffmpeg
    try:
        data = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError):
        data = {}
    return path, stamp, data


@detected
def encoder_works(encoder: str) -> bool:
    """Try a tiny test encode; NVENC is only usable with a supported NVIDIA GPU + driver.
    Results are remembered for a week per ffmpeg build (a GPU that stops working still falls back to the
    CPU encoder on Auto)."""

    ffmpeg = tools.find_tool("ffmpeg")
    if not ffmpeg:
        return False
    path, stamp, data = _encoder_cache(ffmpeg)
    hit = data.get(stamp, {}).get(encoder)
    if hit is not None and time.time() - hit[1] < _ENCODER_CACHE_DAYS * 86400:
        return bool(hit[0])
    ok = _test_encode(ffmpeg, encoder)
    data.setdefault(stamp, {})[encoder] = [ok, time.time()]
    try:
        path.write_text(json.dumps({stamp: data[stamp]}), "utf-8")   # keep only the current build's results
    except OSError:
        pass
    return ok


def _test_encode(ffmpeg: str, encoder: str, options: tuple[str, ...] | None = None, size: str = "320x240") -> bool:
    """A short test encode with the settings jobs use (so a driver that rejects one of them counts as
    unavailable, rather than failing every video later). ``options``: try these encoder settings instead (an
    optional extra, e.g. a newer tuning: the basic ones decide whether the encoder is usable at all)."""
    extra: list[str] = []
    if is_gpu(encoder):
        if options is not None and encoder.endswith("_nvenc"):
            extra = [*options, "-rc", "vbr", "-cq", "30", "-b:v", "0"]
        elif encoder in _QUALITY:
            extra = [*gpu_quality_args(encoder, _QUALITY[encoder]["balanced"], tuned=False), *(options or ())]
        extra += ["-pix_fmt", "yuv420p" if encoder.endswith("_nvenc") else "nv12"]
    elif options is not None:
        extra = [*options, "-crf", "40", "-preset", "12"]
    try:
        proc = tools.run(
            [ffmpeg, "-hide_banner", "-nostdin", "-v", "warning" if options is not None else "error", "-f", "lavfi",
             "-i", f"color=black:s={size}:r=30:d=0.2", "-c:v", encoder, *extra, "-f", "null", "-"],
            timeout=120, check=False,
        )
        # (SVT-AV1 only warns about settings it doesn't know, and carries on without them.)
        rejected = re.search(r"Error parsing option|Unrecognized option|Unknown option|not supported",
                             proc.stderr or "", re.I)
        return proc.returncode == 0 and not (options is not None and rejected)
    except Exception:  # noqa: BLE001 - logged; an encoder that can't be tried isn't offered
        from wick.log import ignored
        ignored("video._test_encode")
        return False


def available_encoders() -> dict[str, bool]:
    gpus = [e for family in GPU_ENCODERS.values() for e in family]
    return {e: encoder_works(e) for e in (*gpus, *CPU_ENCODERS.values())}


def choose_encoder(codec: str, preference: str) -> str:
    cpu = CPU_ENCODERS[codec]
    if preference == "cpu":
        return cpu
    for gpu in GPU_ENCODERS[codec]:
        if encoder_works(gpu):
            return gpu
    if preference == "gpu":
        newer = codec == "av1"
        if sys.platform == "darwin":
            raise RuntimeError(f"Macs can't encode {codec.upper()} in hardware. Pick HEVC, or Auto or CPU.")
        raise RuntimeError(
            f"No GPU can encode {codec.upper()} here (NVIDIA{' RTX 40 series or newer' if newer else ''}, "
            f"Intel{' Arc or Core Ultra' if newer else ''} or AMD{' RX 7000 or newer' if newer else ''}, "
            "with a recent driver). Pick Auto or CPU."
        )
    return cpu
