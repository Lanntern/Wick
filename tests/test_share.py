"""Compress for Discord (wick/share.py): every result fits the limit, is a format Discord shows inline, and the
original is never touched; what already fits and plays is left as it is."""

from __future__ import annotations

import dataclasses
import hashlib
import subprocess

import pytest
from PIL import Image

from wick import share, tools
from wick.probe import probe_video


def digest(p) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()

DISCORD = share.APPS["discord"]


def noisy(path, size, alpha=False):
    im = Image.effect_noise(size, 70).convert("RGBA" if alpha else "RGB")
    if alpha:
        im.putalpha(Image.linear_gradient("L").resize(size))
    im.save(path)
    return path


@pytest.mark.parametrize(("name", "alpha", "fmt"), [("photo.png", False, "JPEG"), ("photo.tiff", False, "JPEG"),
                                                    ("screen.png", True, "WEBP")])
def test_a_picture_too_big_fits_in_a_format_discord_shows(tmp_path, name, alpha, fmt):
    src = noisy(tmp_path / name, (1600, 1200), alpha)
    before = digest(src)
    limit = src.stat().st_size // 4
    out = share.prepare_dir(tmp_path / "out")
    r = share.fit(src, out, DISCORD, limit)
    assert r.path.parent == out and r.path.stat().st_size <= limit
    with Image.open(r.path) as im:
        assert im.format == fmt
        assert (im.mode in ("RGBA", "LA")) == alpha        # transparency kept where there was some
    assert digest(src) == before


def test_what_already_fits_and_shows_is_left_as_it_is(tmp_path):
    src = tmp_path / "small.jpg"
    Image.new("RGB", (64, 48), "teal").save(src)
    r = share.fit(src, tmp_path, DISCORD)
    assert r.path == src and r.note == "Already fits"


def test_a_picture_discord_doesnt_show_is_converted_even_when_small(tmp_path):
    src = tmp_path / "small.bmp"
    Image.new("RGB", (64, 48), "teal").save(src)
    out = share.prepare_dir(tmp_path / "out")
    r = share.fit(src, out, DISCORD)
    assert r.path.parent == out and r.path.suffix == ".jpg"


def test_a_picture_that_cant_fit_at_any_quality_gets_smaller(tmp_path):
    src = noisy(tmp_path / "huge.png", (2000, 1500))
    r = share.fit(src, tmp_path, DISCORD, 60_000)
    assert r.path.stat().st_size <= 60_000
    with Image.open(r.path) as im:
        assert im.width < 2000


def test_not_media_is_refused_plainly(tmp_path):
    src = tmp_path / "notes.txt"
    src.write_text("hello")
    with pytest.raises(share.ShareError, match="isn't a picture or video"):
        share.fit(src, tmp_path, DISCORD)


def test_old_runs_are_cleared_and_each_run_gets_its_own_folder(tmp_path):
    import os
    import time

    old = tmp_path / "20200101-000000"
    old.mkdir()
    os.utime(old, (time.time() - 3 * 86400, time.time() - 3 * 86400))
    a, b = share.prepare_dir(tmp_path), share.prepare_dir(tmp_path)
    assert a != b and a.is_dir() and b.is_dir() and not old.exists()


def _ffmpeg():
    return tools.find_tool("ffmpeg")


@pytest.mark.skipif(not _ffmpeg(), reason="needs ffmpeg (scripts/fetch_tools.py --ffmpeg)")
@pytest.mark.parametrize("codec", ["libx265", "libx264"])
def test_a_video_too_big_fits_as_h264_mp4(tmp_path, codec):
    src = tmp_path / "clip.mov"
    subprocess.run([_ffmpeg(), "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=1280x720:r=30:d=4,noise=alls=30:allf=t",
                    "-f", "lavfi", "-i", "sine=d=4", "-c:v", codec, "-crf", "16", "-c:a", "aac", "-shortest",
                    *(["-x265-params", "log-level=error", "-tag:v", "hvc1"] if codec == "libx265" else []),
                    str(src)], check=True)
    before = digest(src)
    limit = min(src.stat().st_size // 3, 600_000)
    out = share.prepare_dir(tmp_path / "out")
    r = share.fit(src, out, DISCORD, limit)
    assert r.path.suffix == ".mp4" and r.path.stat().st_size <= limit
    info = probe_video(r.path)
    assert info is not None and info.codec == "h264" and info.pix_fmt == "yuv420p" and info.audio_streams()
    assert digest(src) == before


@pytest.mark.skipif(not _ffmpeg(), reason="needs ffmpeg (scripts/fetch_tools.py --ffmpeg)")
def test_an_hevc_video_that_fits_is_still_made_h264_so_every_discord_app_plays_it(tmp_path):
    src = tmp_path / "phone.mov"
    subprocess.run([_ffmpeg(), "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=320x240:r=30:d=1",
                    "-c:v", "libx265", "-x265-params", "log-level=error", str(src)], check=True)
    r = share.fit(src, tmp_path, DISCORD)
    info = probe_video(r.path)
    assert r.path != src and info is not None and info.codec == "h264"


@pytest.mark.skipif(not _ffmpeg(), reason="needs ffmpeg (scripts/fetch_tools.py --ffmpeg)")
def test_a_video_too_long_for_the_limit_is_refused_with_why(tmp_path):
    src = tmp_path / "long.mov"            # (HEVC: it must be encoded again, so whether it can fit is asked)
    subprocess.run([_ffmpeg(), "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=gray:s=160x120:r=1:d=600",
                    "-c:v", "libx265", "-preset", "ultrafast", "-x265-params", "log-level=error", str(src)], check=True)
    with pytest.raises(share.ShareError, match="too long"):
        share.fit(src, tmp_path, DISCORD, 200_000)


@pytest.mark.skipif(not _ffmpeg(), reason="needs ffmpeg (scripts/fetch_tools.py --ffmpeg)")
def test_an_h264_mp4_that_fits_is_left_as_it_is(tmp_path):
    """Counterexample found while writing these: ffprobe names an MP4's format "mov,mp4,m4a,...", which never
    matched, so every video that already fitted and played was encoded again."""
    src = tmp_path / "ok.mp4"
    subprocess.run([_ffmpeg(), "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=320x240:r=30:d=1",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", str(src)], check=True)
    r = share.fit(src, tmp_path, DISCORD)
    assert r.path == src and r.note == "Already fits"


def test_transparency_goes_where_the_app_shows_it(tmp_path):
    """WhatsApp makes a WebP a sticker: PNG there, and JPEG on white when a PNG is too big."""
    src = noisy(tmp_path / "logo.webp", (300, 200), alpha=True)
    assert share.fit(src, tmp_path, DISCORD).path == src
    png = share.fit(src, tmp_path, share.APPS["whatsapp"]).path
    with Image.open(png) as im:
        assert im.format == "PNG" and im.mode == "RGBA"
    small = share.fit(src, tmp_path, share.APPS["whatsapp"], png.stat().st_size // 4)
    with Image.open(small.path) as im:
        assert im.format == "JPEG" and min(im.convert("L").crop((0, 0, 300, 4)).tobytes()) > 200     # (clear: white)


def test_an_emails_files_fit_together(tmp_path):
    """One limit for all: small files leave their room to the big ones, and the order stays."""
    big, other = noisy(tmp_path / "a.png", (1200, 900)), noisy(tmp_path / "b.png", (1200, 900))
    small = tmp_path / "c.jpg"
    Image.new("RGB", (64, 48), "teal").save(small)
    limit = max(big.stat().st_size, other.stat().st_size)
    email = dataclasses.replace(share.APPS["email"], limit=limit)
    out = share.prepare_dir(tmp_path / "out")
    got = share.fit_all([big, small, other], out, email)
    sizes = [r.path.stat().st_size for r in got]
    assert got[1].path == small and sum(sizes) <= limit and min(sizes[0], sizes[2]) > limit * 0.3
    alone = share.fit_all([big, small, other], out, dataclasses.replace(email, together=False))
    assert [r.path for r in alone] == [big, small, other]              # (a limit for each file: all fit as they are)


@pytest.mark.skipif(not _ffmpeg(), reason="needs ffmpeg (scripts/fetch_tools.py --ffmpeg)")
def test_a_webm_is_sent_as_it_is_only_where_it_plays(tmp_path):
    src = tmp_path / "clip.webm"
    subprocess.run([_ffmpeg(), "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=320x240:r=30:d=1", "-pix_fmt", "yuv420p",
                    "-c:v", "libvpx-vp9", str(src)], check=True)
    assert share.fit(src, tmp_path, DISCORD).path == src
    assert share.fit(src, tmp_path, share.APPS["whatsapp"]).path.suffix == ".mp4"
