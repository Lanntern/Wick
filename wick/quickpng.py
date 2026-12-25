"""Temporary pictures for the encoders and measuring tools: uncompressed, written as fast as possible.

Pillow spends about 0.35 s on an uncompressed 12-megapixel PNG (it still tries every filter on every row); written
here, unfiltered, 0.1 s, and as a PPM, where that can hold the picture, 0.03 s."""

from __future__ import annotations

import io
import struct
import zlib
from pathlib import Path

_COLOR_TYPE = {"L": 0, "RGB": 2, "LA": 4, "RGBA": 6}


def png(img, icc: bytes | None = None) -> bytes:
    """``img`` as an uncompressed PNG with the same pixels (and its colour profile)."""
    color = _COLOR_TYPE.get(img.mode)
    if color is None or "transparency" in img.info or not (img.width and img.height):
        buf = io.BytesIO()
        img.save(buf, "PNG", compress_level=0, **({"icc_profile": icc} if icc else {}))
        return buf.getvalue()
    row = img.width * len(img.mode)
    px = memoryview(img.tobytes())
    raw = b"".join(part for at in range(0, len(px), row) for part in (b"\0", px[at:at + row]))   # (0: no filter)
    out = [b"\x89PNG\r\n\x1a\n"]
    chunks = [(b"IHDR", struct.pack(">IIBBBBB", img.width, img.height, 8, color, 0, 0, 0))]
    if icc:
        chunks.append((b"iCCP", b"ICC Profile\0\0" + zlib.compress(icc)))
    data = zlib.compress(raw, 0)
    most = 2 ** 31 - 1                                    # (the most one chunk can hold)
    chunks += [(b"IDAT", data[at:at + most]) for at in range(0, len(data), most)] if len(data) > most \
        else [(b"IDAT", data)]
    for kind, body in [*chunks, (b"IEND", b"")]:
        out += [struct.pack(">I", len(body)), kind, body, struct.pack(">I", zlib.crc32(body, zlib.crc32(kind)))]
    return b"".join(out)


def fits_ppm(img, icc: bytes | None) -> bool:
    """PPM/PGM holds plain RGB and gray, without a colour profile."""
    return img.mode in ("RGB", "L") and not icc and "transparency" not in img.info


def save_for_encoder(img, path: Path, icc: bytes | None = None) -> Path:
    """Write ``img`` for cjxl or cjpegli, which make the same file from either format. ``path``'s extension is
    replaced by the one used."""
    if fits_ppm(img, icc):
        path = path.with_suffix(".ppm")
        img.save(path, "PPM")
    else:
        path = path.with_suffix(".png")
        path.write_bytes(png(img, icc))
    return path


__all__ = ["png", "save_for_encoder"]
