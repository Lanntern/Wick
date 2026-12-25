"""Lossless JPEG optimization: the native code makes mozjpeg's very file, and leaves alone what it doesn't know."""

import io
import os
import random

import pytest
from PIL import Image, ImageChops

from wick import jpegopt

native = pytest.mark.skipif(jpegopt.native is None and not os.environ.get("WICK_REQUIRE_NATIVE"),
                            reason="native/mft isn't built")


def _picture(r: random.Random, size: tuple[int, int]) -> Image.Image:
    kind = r.randrange(3)
    if kind == 0:
        return Image.new("RGB", size, (r.randrange(256), 40, 90))
    noise = Image.effect_noise(size, r.randrange(2, 110)).convert("RGB")
    if kind == 1:
        return noise
    photo = Image.effect_mandelbrot(size, (-2.2, -1.25, 0.2 + r.random(), 1.25), 60).convert("RGB")
    return ImageChops.blend(photo, noise, r.random() / 2)


def _jpeg(img: Image.Image, **options) -> bytes:
    buf = io.BytesIO()
    img.save(buf, "JPEG", **options)
    return buf.getvalue()


def _random_jpeg(r: random.Random) -> bytes:
    size = r.choice([(1, 1), (8, 8), (17, 9), (7, 33), (r.randrange(1, 400), r.randrange(1, 300))])
    options = {"quality": r.choice([5, 20, 50, 75, 90, 95, 100]), "progressive": r.random() < 0.4,
               "optimize": r.random() < 0.5, "comment": r.choice([b"", b"hello"]), "dpi": r.choice([(0, 0), (300, 72)])}
    if r.random() < 0.3:
        options["restart_marker_blocks"] = r.choice([1, 3, 50])
    if r.random() < 0.3:
        options["exif"] = b"Exif\0\0" + bytes(50)
    img = _picture(r, size)
    return _jpeg(img.convert("L"), **options) if r.random() < 0.2 else \
        _jpeg(img, subsampling=r.choice([0, 1, 2]), **options)


@native
def test_the_native_code_makes_mozjpegs_very_file():
    import mozjpeg_lossless_optimization as mozjpeg

    r = random.Random(7)
    pictures = [_random_jpeg(r) for _ in range(150)]
    pictures.append(_jpeg(_picture(random.Random(3), (1600, 1200)), quality=95))        # (large enough for threads)
    for i, data in enumerate(pictures):
        for markers, copy in ((True, mozjpeg.COPY_MARKERS.ALL), (False, mozjpeg.COPY_MARKERS.NONE)):
            made = [jpegopt.native.optimize_jpeg(data, markers, threads) for threads in (1, 4)]
            assert made == [mozjpeg.optimize(data, copy=copy)] * 2, i


@native
def test_the_native_code_leaves_odd_and_damaged_jpegs_to_mozjpeg():
    r = random.Random(11)
    img = _picture(r, (200, 150))
    whole = _jpeg(img, quality=90)
    for data in (_jpeg(img.convert("CMYK")), b"", b"\xff\xd8", b"not a picture", whole[:len(whole) // 2], whole[:-2]):
        assert jpegopt.native.optimize_jpeg(data, True, 1) is None
    # Bytes changed at random: refused, or a picture that still decodes to what the damaged file did.
    for _ in range(300):
        data = bytearray(r.choice([whole, _jpeg(img, quality=60, progressive=True)]))
        for _ in range(r.randrange(1, 4)):
            data[r.randrange(2, len(data))] = r.randrange(256)
        out = jpegopt.native.optimize_jpeg(bytes(data), True, 1)
        if out is not None:
            with Image.open(io.BytesIO(data)) as a, Image.open(io.BytesIO(out)) as b:
                assert a.size == b.size and a.tobytes() == b.tobytes()


def test_a_cmyk_jpeg_is_optimized_too():
    data = _jpeg(_picture(random.Random(2), (300, 200)).convert("CMYK"), quality=90)
    out = jpegopt.optimize(data)
    assert len(out) < len(data)
    with Image.open(io.BytesIO(data)) as a, Image.open(io.BytesIO(out)) as b:
        assert b.mode == "CMYK" and a.tobytes() == b.tobytes()
    with pytest.raises(ValueError):
        jpegopt.optimize(b"not a picture")
