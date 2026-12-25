"""JPEGs made smaller without changing a pixel: the same coefficients, stored in the progressive layout that comes out
smallest."""

from __future__ import annotations

from typing import cast

try:                                      # (optional: native/mft, not built for the Mac)
    import wick_mft as native
except ImportError:
    native = None


def optimize(data: bytes, markers: bool = True, threads: int = 1) -> bytes:
    """``markers``: keep the metadata, colour profile and everything else beside the picture. ValueError when it
    isn't a readable JPEG.

    The native code makes the very same file as mozjpeg, about three times as fast, for ordinary pictures; mozjpeg
    does the rest (CMYK, damaged ones), and everything on a Mac."""
    if native is not None:
        out = native.optimize_jpeg(data, markers, threads)
        if out is not None:
            return cast(bytes, out)
    import mozjpeg_lossless_optimization as mozjpeg

    copy = mozjpeg.COPY_MARKERS.ALL if markers else mozjpeg.COPY_MARKERS.NONE
    return cast(bytes, mozjpeg.optimize(data, copy=copy))


__all__ = ["optimize"]
