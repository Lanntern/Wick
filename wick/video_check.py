"""Checking that a finished video is whole and plays, before it replaces the original."""

from __future__ import annotations

import re
from pathlib import Path

from . import tools
from .images import VerificationFailed
from .log import log
from .probe import VideoInfo, probe_video
from .video_args import live_photo_id
from .video_look import two_at_a_time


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
