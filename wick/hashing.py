"""The checksum for comparing contents (duplicate files, pixels before and after)."""

from __future__ import annotations

import hashlib


def hasher():
    """BLAKE3 where it's installed (several times faster, still cryptographic: a file made to collide can't pose
    as a duplicate), else BLAKE2b. Both release Python's lock while hashing, so readers run in parallel."""
    try:
        from blake3 import blake3

        return blake3()
    except ImportError:
        return hashlib.blake2b(digest_size=32)


__all__ = ["hasher"]
