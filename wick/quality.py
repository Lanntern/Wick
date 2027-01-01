"""Perceptual quality measurement for Smart quality.

Images: SSIMULACRA2 (libjxl's ``ssimulacra2`` tool) when available, else luma SSIM via ffmpeg.
Videos: VMAF (ffmpeg built with libvmaf) when available, else luma SSIM via ffmpeg. Other measures can be
chosen (Settings.video_metric): XPSNR (ffmpeg 7.1+), and SSIMULACRA2 or Butteraugli on frames taken at the same
moments of both videos. One that isn't available falls back to the default.

Each metric has its own thresholds for the three targets. "identical" means
differences are not visible in normal viewing.
"""

from __future__ import annotations

import importlib.util
import itertools
import math
import os
import re
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from functools import lru_cache
from io import BytesIO
from pathlib import Path
from typing import TYPE_CHECKING, Literal, TypeVar, cast

from . import tools
from .detected import detected
from .fileops import remove_quietly, scratch_dir, work_name
from .isolated import isolated
from .probe import ffprobe
from .video_args import BANDING_GRAIN

if TYPE_CHECKING:
    from PIL import Image

try:                                      # (optional: see native/mft)
    import wick_mft as native
except ImportError:
    native = None

# metric -> target -> minimum score
THRESHOLDS = {
    # libjxl guidance: 90 ≈ visually lossless at 1:1, 80 ≈ not noticeable in normal viewing, 70 ≈ medium.
    "SSIMULACRA2": {"identical": 85.0, "high": 80.0, "good": 70.0},
    "VMAF": {"identical": 95.0, "high": 93.0, "good": 90.0},
    # Fallback: SSIM on luma (brightness), which tracks visible differences far better than RGB SSIM.
    "SSIM": {"identical": 0.985, "high": 0.970, "good": 0.950},
    "SSIM-video": {"identical": 0.980, "high": 0.970, "good": 0.955},
    # Frames seen in motion hide a little more than a still photo does.
    "SSIMULACRA2-video": {"identical": 80.0, "high": 74.0, "good": 65.0},
    # XPSNR (perceptually weighted PSNR, dB, brightness): about 40+ is transparent for typical material.
    "XPSNR": {"identical": 44.0, "high": 41.0, "good": 38.0},
    # Butteraugli 3-norm distance: lower is better; 1.0 is about one "just noticeable difference".
    "Butteraugli": {"identical": 1.0, "high": 1.5, "good": 2.2},
}
LOWER_IS_BETTER = {"Butteraugli"}
VIDEO_METRICS = ("auto", "vmaf", "ssimulacra2", "xpsnr", "butteraugli")
VIDEO_METRIC_LABELS = {"auto": "Automatic (VMAF)", "vmaf": "VMAF", "ssimulacra2": "SSIMULACRA2",
                       "xpsnr": "XPSNR", "butteraugli": "Butteraugli"}
VIDEO_METRIC_HELP = {     # (shown under the choice: for people who don't know these names)
    "auto": "Recommended. Uses VMAF, the usual choice for video.",
    "vmaf": "Made by Netflix to predict how people rate a video's quality. A good all-round choice.",
    "ssimulacra2": "Compares still frames the way the eye sees detail and texture. Strict about blur and "
                   "blocky patches.",
    "xpsnr": "A quick measure of how much the picture changed, with some weight on what the eye notices. Less "
             "like a person's judgment. Needs FFmpeg 7.1 or newer.",
    "butteraugli": "The strictest measure. It looks for the smallest difference a careful viewer could spot in a "
                   "still frame.",
}
TARGET_LABELS = {"identical": "Visually identical", "high": "High", "good": "Good"}


@dataclass
class Score:
    metric: str
    value: float

    def meets(self, target: str) -> bool:
        limit = THRESHOLDS[self.metric][target]
        return self.value <= limit if self.metric in LOWER_IS_BETTER else self.value >= limit

    def above(self, target: str) -> float:
        """How far above the target, in steps of the Smart quality list (roughly)."""
        return (self.value - THRESHOLDS[self.metric][target]) / SCORE_PER_STEP[self.metric]

    def verdict(self) -> str:
        """In words: how the result looks next to the original."""
        for target, words in (("identical", "looks identical"), ("high", "differences hard to see"),
                              ("good", "small visible differences")):
            if self.meets(target):
                return words
        return "visible differences"

    def __str__(self) -> str:
        name = {"SSIM-video": "SSIM", "SSIMULACRA2-video": "SSIMULACRA2"}.get(self.metric, self.metric)
        if name == "SSIM":
            return f"SSIM {self.value:.3f}"
        if name == "Butteraugli":
            return f"Butteraugli {self.value:.2f}"
        return f"{name} {self.value:.1f}{' dB' if name == 'XPSNR' else ''}"


@dataclass
class StretchScore(Score):
    """A whole stretch of video: ``value`` is its average, ``lowest`` its worst few seconds."""
    lowest: float = 0.0

    def counted(self, target: str) -> Score:
        """What counts towards ``target``: the average, unless a few seconds are more than a level worse (an average
        of "looks identical" mustn't hide a moment where differences are easy to see)."""
        levels = THRESHOLDS[self.metric]
        level = abs(levels["identical"] - levels["high"] if target == "identical" else levels["high"] - levels["good"])
        if self.metric in LOWER_IS_BETTER:
            return Score(self.metric, max(self.value, self.lowest - level))
        return Score(self.metric, min(self.value, self.lowest + level))


@dataclass
class WholeScore(Score):
    """A whole video, measured from start to end: ``value`` is what counts (its weakest part's StretchScore.counted)."""
    average: float = 0.0
    lowest: float = 0.0

    def __str__(self) -> str:
        lowest = str(Score(self.metric, self.lowest)).split(" ", 1)[1]
        return f"{Score(self.metric, self.average)} on average, {lowest} at its lowest"


T = TypeVar("T")


def worst(scores: list[Score]) -> Score:
    """The score that looks furthest from the original."""
    pick = max if scores[0].metric in LOWER_IS_BETTER else min
    return pick(scores, key=lambda x: x.value)


def mean(scores: list[Score]) -> Score:
    return Score(scores[0].metric, sum(x.value for x in scores) / len(scores))


@detected
def has_vmaf() -> bool:
    ffmpeg = tools.find_tool("ffmpeg")
    if not ffmpeg:
        return False
    try:
        out = tools.run([ffmpeg, "-hide_banner", "-filters"], timeout=30, check=False).stdout
        return " libvmaf " in out
    except tools.RUN_ERRORS:
        from wick.log import ignored
        ignored("quality.has_vmaf")
        return False


def _python_ssimulacra2_available() -> bool:
    return importlib.util.find_spec("numpy") is not None


def image_metric() -> str:
    return "SSIMULACRA2" if tools.find_tool("ssimulacra2") or _python_ssimulacra2_available() else "SSIM"


def _default_video_metric() -> str:
    return "VMAF" if has_vmaf() else "SSIM-video"


@detected
def _metric_works(metric: str) -> bool:
    """Whether a chosen measure can run here: its tool or filter exists and a tiny comparison succeeds."""
    try:
        if metric == "VMAF":
            return has_vmaf()
        if metric == "XPSNR":
            return _xpsnr_selftest()
        if metric == "Butteraugli":
            return tools.find_tool("butteraugli_main") is not None
        if metric == "SSIMULACRA2-video":
            return image_metric() == "SSIMULACRA2"
    except Exception:  # noqa: BLE001 - a metric's self-test runs encoders and libraries; on failure, it's unavailable
        from wick.log import ignored
        ignored("quality._metric_works")
        return False
    return metric == "SSIM-video"


def _xpsnr_selftest() -> bool:
    ffmpeg = tools.find_tool("ffmpeg")
    if not ffmpeg:
        return False
    proc = tools.run([ffmpeg, *tools.FFMPEG_BASE, "-f", "lavfi", "-i", "testsrc2=s=64x64:d=0.2",
                      "-f", "lavfi", "-i", "testsrc2=s=64x64:d=0.2", "-lavfi", "[0:v][1:v]xpsnr", "-f", "null", "-"],
                     timeout=60, check=False)
    return _parse(proc.stderr, "XPSNR") is not None


def video_metric(choice: str = "auto") -> str:
    """The measure used for videos: the chosen one when it works here, else VMAF (or SSIM without VMAF)."""
    wanted = {"vmaf": "VMAF", "ssimulacra2": "SSIMULACRA2-video", "xpsnr": "XPSNR",
              "butteraugli": "Butteraugli"}.get(choice)
    return wanted if wanted and _metric_works(wanted) else _default_video_metric()


CROP = 640  # Python SSIMULACRA2 scores representative crops to keep the cost bounded


def _crops(img) -> list[tuple[int, int, int, int]]:
    """The most detailed CROP x CROP region plus the center (whole image if small)."""
    from PIL import ImageFilter, ImageStat

    w, h = img.size
    if w <= CROP * 1.5 and h <= CROP * 1.5:
        return [(0, 0, w, h)]
    cw, ch = min(CROP, w), min(CROP, h)
    edges = img.convert("L").filter(ImageFilter.FIND_EDGES)
    best: tuple[int, int, int, int] = (0, 0, cw, ch)
    best_var = -1.0
    for gy in range(3):
        for gx in range(3):
            x, y = (w - cw) * gx // 2, (h - ch) * gy // 2
            v = ImageStat.Stat(edges.crop((x, y, x + cw, y + ch))).var[0]
            if v > best_var:
                best, best_var = (x, y, x + cw, y + ch), v
    center = ((w - cw) // 2, (h - ch) // 2, (w - cw) // 2 + cw, (h - ch) // 2 + ch)
    return [best] if best == center else [best, center]


@isolated
def _python_score(reference: Path, candidate: Path) -> Score:
    from PIL import Image

    from . import _ssimulacra2

    with Image.open(reference) as a, Image.open(candidate) as b:
        ra, rb = a.convert("RGB"), b.convert("RGB")
    scores = []
    for box in _crops(ra):
        pa, pb = work_name(reference.parent, ".png", "-ra"), work_name(reference.parent, ".png", "-rb")
        try:
            ra.crop(box).save(pa)
            rb.crop(box).save(pb)
            scores.append(float(_ssimulacra2.compute_ssimulacra2(str(pa), str(pb))))
        finally:
            remove_quietly(pa, pb)
    return Score("SSIMULACRA2", min(scores))


def score_images(reference: Path, candidate: Path) -> Score:
    """Both files must be PNGs of the same size (in the same folder or with ASCII-safe names)."""
    tool = tools.find_tool("ssimulacra2")
    if tool:
        out = tools.run([tool, reference.name, candidate.name], cwd=reference.parent, timeout=600).stdout
        nums = re.findall(r"-?\d+(?:\.\d+)?", out)
        if nums:
            return Score("SSIMULACRA2", float(nums[-1]))
    if _python_ssimulacra2_available():
        return _python_score(reference, candidate)
    ffmpeg = tools.require("ffmpeg")
    proc = tools.run([ffmpeg, *tools.FFMPEG_BASE, "-i", candidate.name, "-i", reference.name,
                      "-lavfi", "[0:v]format=yuv444p[a];[1:v]format=yuv444p[b];[a][b]ssim", "-f", "null", "-"],
                     cwd=reference.parent, timeout=600, check=False)
    m = re.search(r"Y:([0-9.]+)", proc.stderr)
    if not m:
        raise RuntimeError("Couldn't measure image quality")
    return Score("SSIM", float(m.group(1)))


class Original:
    """A picture (a PNG file) to score results against. The native code prepares it once for all of them and is
    twice as fast as starting the program for each; the program does what the native code doesn't: see-through or
    16-bit pictures, unusual colour profiles and very large ones."""

    def __init__(self, path: Path, threads: int = 1):
        from PIL import Image

        self.path, self.threads = path, threads
        with Image.open(path) as im:
            self.size: tuple[int, int] = im.size
            self.icc: bytes | None = im.info.get("icc_profile")
            self._native = self._prepare(im) if native is not None else None

    def _prepare(self, im: Image.Image) -> native.Original | None:
        with open(self.path, "rb") as f:
            depth = f.read(25)[24]                 # (in the PNG's header: 8 or 16)
        space = _colour_space(self.icc)
        room = tools.encoder_memory_limit()        # (this process's too; it needs about 110 bytes a pixel)
        if native is None or im.mode not in ("RGB", "L") or depth != 8 or "transparency" in im.info \
                or space is None or im.width * im.height * 220 > room:
            return None
        return native.Original(im.convert("RGB").tobytes(), im.width, im.height, space == "p3", self.threads)

    def score(self, shown: Image.Image) -> Score:
        """``shown``: the result as decoded, in the original's own colours (every route keeps its profile). The
        measure must know both have that profile, or it takes the missing one for a difference in colour."""
        from .quickpng import png

        if self._native is not None and _opaque(shown):
            return Score("SSIMULACRA2", self._native.score(shown.convert("RGB").tobytes()))
        path = work_name(self.path.parent, ".png", "-q")
        try:
            path.write_bytes(png(shown, self.icc))
            return score_images(self.path, path)
        finally:
            remove_quietly(path)


def _opaque(img: Image.Image) -> bool:
    return img.mode != "RGBA" or cast("tuple[int, int]", img.getchannel("A").getextrema())[0] == 255


def _colour_space(icc: bytes | None) -> Literal["srgb", "p3"] | None:
    """The colour space of a profile, when it's one the native measure knows (no profile means sRGB)."""
    from PIL import ImageCms

    if icc is None:
        return "srgb"
    try:
        name = ImageCms.getProfileDescription(ImageCms.ImageCmsProfile(BytesIO(icc))).strip()
    except (ImageCms.PyCMSError, OSError):
        return None
    return "p3" if name == "Display P3" else "srgb" if name.startswith("sRGB") else None


_PATTERNS = {
    "VMAF": r"VMAF score:\s*([0-9.]+)",
    "SSIM-video": r"SSIM .*?Y:([0-9.]+)",
    # ffmpeg's xpsnr filter ends with e.g. "XPSNR average, 50 frames  y: 41.2345  u: ..." (y: brightness)
    "XPSNR": r"XPSNR[^\n]*?\by:\s*([0-9.]+)",
}


def _parse(text: str, metric: str) -> float | None:
    found = re.findall(_PATTERNS[metric], text)
    return float(found[-1]) if found else None


FRAMES_PER_STRETCH = 4      # frames compared per stretch by the frame-based measures (SSIMULACRA2, Butteraugli)


@detected
def _pairs_nearest(name: str) -> bool:
    """Whether this FFmpeg's comparing filter ``name`` can pair each frame with the nearest one in time (6.1+)."""
    try:
        return "ts_sync_mode" in tools.run([tools.require("ffmpeg"), "-hide_banner", "-h", f"filter={name}"],
                                           timeout=30, check=False).stdout
    except tools.RUN_ERRORS:
        from wick.log import ignored
        ignored("quality._pairs_nearest")
        return False


def _frame_by_frame(name: str, options: str = "") -> tuple[str, str]:
    """The comparing filter ``name``, and what its original's times need so each frame meets its own original. By
    default FFmpeg takes the last original *at or before* a frame's time, and Matroska rounds times to milliseconds:
    a frame stored at 0.033 instead of 0.0333 was compared with the one before it (at 30 fps every third frame),
    and hardly any video with movement could reach its target."""
    if _pairs_nearest(name):
        return f"{name}=" + ":".join(x for x in (options, "ts_sync_mode=nearest") if x), ""
    return name + (f"={options}" if options else ""), "-0.002/TB"


def _compare(dist: list[str], ref: list[str], length: float, size: tuple[int, int], prepare: str, metric: str,
             grain: int = 0, subsample: int = 1, whole: bool = False) -> Score:
    return Score(metric, _compare_stretches(dist, ref, length, size, prepare, metric, grain, subsample, whole)[0])


def _compare_stretches(dist: list[str], ref: list[str], length: float, size: tuple[int, int], prepare: str, metric: str,
                       grain: int, subsample: int, whole: bool, cuts: tuple[float, ...] = ()) -> list[float]:
    """Compare a stretch of a candidate (``dist``: ffmpeg input arguments) with the same stretch of the original
    (``ref``), at the candidate's size. ``prepare``: the filters the candidate's picture went through before scaling
    (video.reference_filter). ``whole``: the candidate is only this stretch, starting with its first frame; else both
    keep the times they have after seeking. ``grain``: the candidate was encoded with film-grain synthesis, so it's
    decoded without the grain and compared with a lightly denoised original (comparing grain with different
    grain would measure only the grain). ``cuts``: where to divide it (seconds from its start); each piece gets its
    own score."""
    ffmpeg = tools.require("ffmpeg")
    w, h = size
    clean = _denoise_filter(grain)
    if metric in ("SSIMULACRA2-video", "Butteraugli"):      # (single frames: no repeats to drop)
        prepare = ",".join(f for f in prepare.split(",") if not f.startswith("decimate="))
    ref_chain = ",".join(x for x in (prepare, f"scale={w}:{h}:flags=bicubic", clean) if x)   # (denoise after any
    # downscale: much quicker, and the measured stretches are short)
    no_grain = ["-export_side_data", "film_grain"] if grain else []   # (the decoder hands the grain over, unapplied)
    if metric in ("SSIMULACRA2-video", "Butteraugli"):
        return [_compare_frames(ffmpeg, no_grain + dist, ref, length, ref_chain, metric).value]
    compare, shift = _frame_by_frame(*{
        "VMAF": ("libvmaf", f"n_threads={os.cpu_count() or 4}:n_subsample={max(1, subsample)}"),
        "SSIM-video": ("ssim",), "XPSNR": ("xpsnr",)}[metric])
    times = "PTS-STARTPTS" if whole else "PTS"
    n = len(cuts) + 1
    edges = [":".join(x for x in (f"start={a:.5f}", f"end={b:.5f}" if b else "") if x)
             for a, b in itertools.pairwise([0.0, *cuts, 0.0])]
    each = [f"[d{k}]trim={e}[x{k}];[r{k}]trim={e}[y{k}];[x{k}][y{k}]{compare}" for k, e in enumerate(edges)]
    graph = ";".join([f"[0:v]format=yuv420p,setpts={times},split={n}" + "".join(f"[d{k}]" for k in range(n)),
                      f"[1:v]{ref_chain},format=yuv420p,setpts={times}{shift},split={n}" + "".join(f"[r{k}]" for k in range(n)),
                      *each]) if cuts else (f"[0:v]format=yuv420p,setpts={times}[d];"
                                            f"[1:v]{ref_chain},format=yuv420p,setpts={times}{shift}[r];[d][r]{compare}")
    proc = tools.run([ffmpeg, *tools.FFMPEG_BASE, *no_grain, *dist, *ref, "-lavfi",
                      graph, "-f", "null", "-"], timeout=3600, check=False, untrusted=True)
    values = [float(v) for v in re.findall(_PATTERNS[metric], proc.stderr)]
    if len(values) < n:
        raise RuntimeError("Couldn't measure video quality")
    return values[-n:]


def _denoise_filter(grain: int) -> str:
    """A denoise roughly matching what the encoder removes before it re-creates grain (0: none): non-local
    means at about the measured noise level (grain level 6 ≈ noise 2, 18 ≈ 6). Weaker denoisers leave enough
    noise behind that every encode would look "different"."""

    if not grain or grain == BANDING_GRAIN:       # (nothing was removed before that grain was added)
        return ""
    return f"nlmeans=s={max(1.5, grain / 3):.1f}:p=5:r=9"


def _compare_frames(ffmpeg: str, dist: list[str], ref: list[str], length: float, ref_chain: str,
                    metric: str) -> Score:
    """SSIMULACRA2 / Butteraugli: frames at the same moments of both, scored as pictures and averaged."""

    def seek_args(inputs: list[str], at: float) -> list[str]:
        # The stretch's own -ss (if any) moves on by ``at``, counted from where the file's picture starts (a
        # result can start a frame's fraction later than its original, e.g. to make room for an audio
        # encoder's lead-in: seeking to the same clock time would then compare neighbouring frames).
        at += _video_start(inputs[inputs.index("-i") + 1])
        out, i = [], 0
        while i < len(inputs):
            if inputs[i] == "-ss":
                out += ["-ss", f"{float(inputs[i + 1]) + at:.3f}"]
                i += 2
            elif inputs[i] == "-t":
                i += 2
            else:
                out.append(inputs[i])
                i += 1
        if "-ss" not in out:
            out = ["-ss", f"{at:.3f}", *out]
        return out

    values = []
    with tempfile.TemporaryDirectory(prefix="wick-q-", dir=scratch_dir()) as tmp:
        folder = Path(tmp)
        count = FRAMES_PER_STRETCH if length > 1 else 1
        for i in range(count):
            at = length * (i + 0.5) / count
            a, b = folder / f"r{i}.png", folder / f"d{i}.png"
            tools.run([ffmpeg, *tools.FFMPEG_QUIET, *seek_args(ref, at), "-frames:v", "1",
                       "-vf", ref_chain + ",format=rgb24", str(a)], timeout=600)
            tools.run([ffmpeg, *tools.FFMPEG_QUIET, *seek_args(dist, at), "-frames:v", "1",
                       "-vf", "format=rgb24", str(b)], timeout=600)
            if not (a.exists() and b.exists()):
                continue
            if metric == "Butteraugli":
                out = tools.run([tools.require("butteraugli_main"), a.name, b.name], cwd=folder, timeout=900).stdout
                m = re.search(r"3-norm:\s*([0-9.]+)", out) or re.search(r"^\s*([0-9.]+)", out)
                if m:
                    values.append(float(m.group(1)))
            else:
                values.append(score_images(a, b).value)
    if not values:
        raise RuntimeError("Couldn't measure video quality")
    return Score(metric, sum(values) / len(values))


@lru_cache(maxsize=256)
def _video_start(path: str) -> float:
    """When the first video stream's picture starts in the file's timeline (seconds; usually 0)."""
    if not tools.find_tool("ffprobe"):
        return 0.0
    streams = ffprobe(Path(path), "stream=start_time", stream="v:0").get("streams")
    return float(streams[0].get("start_time", 0)) if streams else 0.0


def _input(path: Path, start: float | None, length: float) -> list[str]:
    seek = ["-ss", f"{start:.3f}", "-t", f"{length:.3f}"] if start is not None else ["-t", f"{length:.3f}"]
    return [*seek, "-i", str(path)]


def score_video_segment(source: Path, start: float, length: float, sample: Path,
                        size: tuple[int, int], prepare: str = "", metric: str | None = None, grain: int = 0,
                        subsample: int = 1) -> Score:
    """Compare a sample encode (of ``length`` seconds from ``start``) with the same stretch of the source, at the
    sample's resolution."""
    return _compare(["-t", f"{length:.3f}", "-i", str(sample)], _input(source, start, length), length, size,
                    prepare, metric or _default_video_metric(), grain, subsample, whole=True)


STRETCH_SECONDS = 4.0


def score_part(source: Path, start: float, length: float, part: Path, size: tuple[int, int], fps: float,
               prepare: str = "", metric: str | None = None, grain: int = 0, subsample: int = 1) -> StretchScore:
    """score_video_segment, for a longer stretch: its average and its worst few seconds, in one go."""
    metric = metric or _default_video_metric()
    n = max(1, round(length / STRETCH_SECONDS)) if metric in _PATTERNS else 1     # (the others look at single frames)
    cuts = tuple((round(length * k / n * fps) - 0.5) / fps for k in range(1, n))  # (halfway between two frames)

    def compared(at: tuple[float, ...]) -> list[float]:
        return _compare_stretches(["-t", f"{length:.3f}", "-i", str(part)], _input(source, start, length), length, size,
                                  prepare, metric, grain, subsample, True, at)

    try:
        values = compared(cuts)
    except RuntimeError:          # (no frame in one of the pieces: a picture that stands still for seconds)
        if not cuts:
            raise
        values = compared(())
    return StretchScore(metric, sum(values) / len(values), max(values) if metric in LOWER_IS_BETTER else min(values))


def score_video_output(source: Path, output: Path, start: float, length: float, size: tuple[int, int],
                       prepare: str = "", metric: str | None = None, grain: int = 0) -> Score:
    """Compare a stretch of the finished video with the same stretch of the original."""
    return _compare(_input(output, start, length), _input(source, start, length), length, size, prepare,
                    metric or _default_video_metric(), grain)


def search(values: list[int], try_value: Callable[[int], tuple[bool, T]],
           margin: Callable[[T], float] | None = None, first: int | None = None) -> tuple[int, T] | None:
    """Binary search for the most compressed setting that still meets the target.

    ``values`` are ordered from best quality to most compression. ``try_value(v)`` returns
    (meets_target: bool, payload). Returns (value, payload) of the chosen setting, or None
    if even the best quality misses the target.

    ``margin``: how far a payload is above the target (below: negative), counted in steps of ``values``, roughly.
    The first tries then go where the last ones point instead of halfway (measured on pictures: 3.4 tries instead
    of 3.9, and the same choice).
    ``first``: the value to try first (else the middle one).
    """
    lo, hi = 0, len(values) - 1
    best: tuple[int, T] | None = None
    met: tuple[int, float] | None = None
    missed: tuple[int, float] | None = None
    guess = None if first is None else values.index(first)
    tries = 0
    while lo <= hi:
        at = (lo + hi) // 2 if guess is None or tries >= GUIDED_TRIES else min(max(guess, lo), hi)
        tries += 1
        ok, payload = try_value(values[at])
        if ok:
            best = (values[at], payload)
            lo = at + 1      # try more compression
        else:
            hi = at - 1      # need more quality
        if margin is not None:
            above = margin(payload)
            if ok:
                met = (at, max(above, 0.0))
            else:
                missed = (at, min(above, -1e-6))
            guess = math.floor(at + above) if met is None or missed is None else \
                math.floor(met[0] + (missed[0] - met[0]) * met[1] / (met[1] - missed[1]))   # (the last that should pass)
    return best


GUIDED_TRIES = 3     # then by halves: a picture whose scores jump about can't take more tries than that adds
# About how much one step of SMART_QUALITIES (pictures) or SMART_STEPS (videos) changes a score.
SCORE_PER_STEP = {"SSIMULACRA2": 1.5, "SSIM": 0.004, "VMAF": 0.3}


def guide(metric: str, target: str, per_step: float | None = None) -> Callable[[Score], float] | None:
    """``search``'s ``margin`` for scores of ``metric``; None (by halves) for one whose steps weren't measured.
    ``per_step``: how much a step of this encoder's list changes the score, if not SCORE_PER_STEP."""
    usual = SCORE_PER_STEP.get(metric)
    if usual is None:
        return None
    return lambda score: score.above(target) * usual / (per_step or usual)


__all__ = ["Score", "Original", "THRESHOLDS", "TARGET_LABELS", "VIDEO_METRICS", "VIDEO_METRIC_LABELS",
           "VIDEO_METRIC_HELP", "score_images",
           "score_video_segment", "score_video_output", "search", "image_metric", "video_metric", "worst", "mean"]
