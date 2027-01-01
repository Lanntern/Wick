"""Tools that are downloaded only when first needed, instead of making every install bigger.

Pandoc (document conversion) is 236 MB unpacked: on Windows it's downloaded the first time documents are
converted, after asking. The version and its SHA-256 are pinned here, so nothing else is ever installed; it
goes in this app's data folder, which ``tools.find_tool`` also looks in. Elsewhere Pandoc comes from the
system's package manager. (Text recognition for scans is downloaded the same way, on every system: ocr.py.)
"""

from __future__ import annotations

import hashlib
import os
import sys
import tempfile
import threading
import zipfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from . import detected
from .tools import https_url


@dataclass(frozen=True)
class Addon:
    tool: str
    version: str
    url: str
    sha256: str
    size: int                  # bytes to download
    member: str                # the program inside the archive
    license: str               # its license file inside the archive
    what: str                  # what it's for, in a sentence


PANDOC = Addon(
    "pandoc", "3.15",
    "https://github.com/jgm/pandoc/releases/download/3.15/pandoc-3.15-windows-x86_64.zip",
    "e2a4ef90759932b574f4e4afcf624b7f8b9b14cbba8744e86266a9096d351247", 46_261_717,
    "pandoc-3.15/pandoc.exe", "pandoc-3.15/COPYRIGHT.txt",
    "Pandoc converts documents (Word, OpenDocument, Markdown, web pages, EPUB, RTF). It's free software "
    "(GPL) by John MacFarlane.")


def folder() -> Path:
    from .journal import data_dir

    d = data_dir() / "tools"
    d.mkdir(parents=True, exist_ok=True)
    return d


def can_download(_addon: Addon) -> bool:
    """Only the Windows build is downloaded (elsewhere it comes from the system's packages)."""
    return sys.platform == "win32" and online()


def online() -> bool:
    return os.environ.get("WICK_NO_NETWORK") != "1"


def install_hint(addon: Addon) -> str:
    if sys.platform == "win32":
        return f"Wick can download {addon.tool.capitalize()} for you ({addon.size / 1e6:.0f} MB)."
    if sys.platform == "darwin":
        return f"Install it with Homebrew (brew install {addon.tool}), then add the files again."
    return f"Install it from your distribution's packages (for example: sudo apt install {addon.tool}), then " \
           "add the files again."


class Cancelled(Exception):
    pass


@contextmanager
def fetched(url: str, sha256: str, size: int, name: str, near: Path, progress: Callable[[int, int], None] | None = None,
            cancel: threading.Event | None = None) -> Iterator[Path]:
    """``url`` downloaded to a temporary file in ``near``, once its fingerprint is the expected one (it's gone after)."""
    import urllib.request

    from .https import open_url

    address = https_url(url)          # (checked before anything is written)
    fd, tmp_name = tempfile.mkstemp(prefix=".download-", suffix=".zip", dir=near)
    tmp = Path(tmp_name)
    try:
        h = hashlib.sha256()
        done = 0
        req = urllib.request.Request(address, headers={"User-Agent": "Wick"})  # noqa: S310 - https only (https_url)
        with os.fdopen(fd, "wb") as f, open_url(req, timeout=60) as r:
            while chunk := r.read(1 << 20):
                if cancel is not None and cancel.is_set():
                    raise Cancelled()
                f.write(chunk)
                h.update(chunk)
                done += len(chunk)
                if progress:
                    progress(done, size)
        if h.hexdigest() != sha256:
            raise ValueError(f"The download of {name} isn't the expected file (its fingerprint differs), so "
                             "it wasn't used.")
        yield tmp
    finally:
        tmp.unlink(missing_ok=True)


def download(addon: Addon, progress: Callable[[int, int], None] | None = None,
             cancel: threading.Event | None = None, url: str | None = None) -> Path:
    """Download, check the fingerprint, and unpack the program. Returns its path."""
    dest = folder()
    exe = dest / Path(addon.member).name
    with fetched(url or addon.url, addon.sha256, addon.size, addon.tool, dest, progress, cancel) as tmp:
        with zipfile.ZipFile(tmp) as z:
            part = exe.with_name(exe.name + ".part")
            with z.open(addon.member) as src, open(part, "wb") as out:
                while chunk := src.read(1 << 20):
                    out.write(chunk)
            os.replace(part, exe)
            try:
                (dest / f"LICENSE-{addon.tool}.txt").write_bytes(z.read(addon.license))
            except KeyError:
                pass
    detected.forget()          # (look again: a new tool can change which encoders work)
    return exe


__all__ = ["PANDOC", "Addon", "download", "fetched", "folder", "can_download", "online", "install_hint", "Cancelled"]
