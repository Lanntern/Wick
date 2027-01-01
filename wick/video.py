"""Compressing a video with ffmpeg (AV1 / HEVC, GPU or CPU): looked at, encoded, checked and measured."""

from __future__ import annotations

import dataclasses
import tempfile
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import steps, tools
from . import video_encoders as encoders
from .fileops import remove_quietly, scratch_dir, work_name
from .formats import human
from .images import NotWorthIt
from .plan import Plan
from .probe import NOT_MEASURED, StreamInfo, VideoInfo, detect_cadence
from .settings import VideoSettings
from .video_args import (
    BANDING_GRAIN,
    Fit,
    Tuning,
    audio_args,
    audio_note,
    build_args,
    codec_for,
    dolby_vision_base,
    fit_bitrates,
    frame_size,
    is_mp4,
    measures_quality,
    select_tracks,
    tracks_note,
)
from .video_check import verify_video
from .video_look import analyse_audio, detect_bars, grain_level, screen_recording, two_at_a_time
from .video_quality import WholeTries, check_quality_budget, measure, smart_quality

if TYPE_CHECKING:
    from .subfonts import FontPlan


HW_DECODE = True    # decode sources on the GPU where possible (falls back to the CPU per file)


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
            or audio_args(keep_audio, s, is_mp4(out.suffix), None, remux=True)):
        raise NotWorthIt("Nothing to change without re-encoding the picture; original kept")
    try:
        steps.report("Copying the video without the tracks in other languages" if dropped
                     else "Copying the video with smaller subtitle fonts")
        tools.run_ffmpeg_progress(build_args(src, out, info, s, "copy", remux=True, fonts=fonts), info.duration,
                                  on_progress, cancel)
        steps.report("Checking the result")
        verify_video(info, out, info.codec, audio_tracks=len(keep_audio), src_path=src, copied=True)
        done = ["picture untouched", "rewrapped from a TV recording" if info.container == "mpegts" else "",
                tracks_note(info, s), audio_note(keep_audio, s, is_mp4(out.suffix), True),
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
    kept: Any = None                 # the finished video's score, when it's known already (WholeTries, chunked)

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
            part_notes, self.kept = chunked.encode(self.src, self.out, self.info, self.s, self.encoder, self.grain,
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
            self.kept = None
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
        tools.run_ffmpeg_progress(build_args(self.src, out, self.info, self.s, self.encoder, q,
                                             tuning=Tuning(grain=grain), fonts=self.fonts), self.info.duration, None, self.cancel)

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

    def _ffmpeg(self, hw: bool = False) -> None:
        tools.run_ffmpeg_progress(build_args(self.src, self.out, self.info, self.s, self.encoder, self.q,
                                             tuning=Tuning(grain=self.grain), fonts=self.fonts, hw_decode=hw),
                                  self.info.duration, self.on_progress, self.cancel)

    def _encode(self, hw: bool) -> None:
        steps.report(f"Encoding {self.codec.upper()} video ({self.encoder})")
        try:
            self._ffmpeg(hw)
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
        self.notes.extend((tracks_note(info, s), audio_note(self.keep_audio, s, is_mp4(self.out.suffix))))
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
            fit = Fit(video_kbps, audio_kbps, size)
            try:
                tools.run_ffmpeg_progress(build_args(src, out, info, s, encoder, tuning=Tuning(fit=fit), fonts=fonts),
                                          info.duration,
                                          on_progress, cancel)
            except tools.ToolError:
                if s.video_encoder != "auto" or encoder == encoders.CPU_ENCODERS[codec]:
                    raise
                remove_quietly(out)
                encoder = encoders.CPU_ENCODERS[codec]
                tools.run_ffmpeg_progress(build_args(src, out, info, s, encoder, tuning=Tuning(fit=fit), fonts=fonts),
                                          info.duration,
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
