"""Checksums: for comparing contents (duplicate files, pixels before and after), and SHA-256 where it's written down."""

from __future__ import annotations

import hashlib
from pathlib import Path


def hasher():
    """BLAKE3 where it's installed (several times faster, still cryptographic: a file made to collide can't pose
    as a duplicate), else BLAKE2b. Both release Python's lock while hashing, so readers run in parallel."""
    try:
        from blake3 import blake3

        return blake3()
    except ImportError:
        return hashlib.blake2b(digest_size=32)



def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


__all__ = ["hasher", "file_sha256"]
