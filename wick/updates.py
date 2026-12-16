"""Is a newer Wick available? (Its bundled decoders get security fixes; a new build carries them.)

One anonymous HTTPS request to GitHub's list of releases: no account, no identifier, nothing about the
user or their files. GitHub sees the IP address, like any website. Nothing is downloaded or installed until the
person chooses Install (selfupdate.py does that).
"""

from __future__ import annotations

import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

from . import __version__
from .tools import https_url

REPO = "Lanntern/Wick"
API = f"https://api.github.com/repos/{REPO}/releases/latest"
PAGE = f"https://github.com/{REPO}/releases/latest"
EVERY_DAYS = 7      # (the default: weekly)

# How often to check: the choice in Settings and in the installer ("updates/frequency"). Days between checks;
# 0 = every time the app opens, None = never.
FREQUENCIES: dict[str, tuple[str, int | None]] = {
    "launch": ("Whenever I open Wick", 0),
    "weekly": ("Weekly (recommended)", 7),
    "monthly": ("Monthly", 30),
    "never": ("Never", None),
}
DEFAULT_FREQUENCY = "weekly"
HELP = ("Wick's bundled decoders regularly get security fixes, so it checks GitHub for a newer version, weekly by "
        "default. Only the version number is fetched, and nothing about you or your files is sent, though GitHub "
        "sees your IP address like any website. A new version is only downloaded and installed when you choose "
        "Install.")


# Installed by a package manager: it updates Wick, so the app says the command instead of offering the download.
PACKAGE_MANAGERS: dict[str, tuple[str, str]] = {      # source -> (name, update command)
    "scoop": ("Scoop", "scoop update wick"),
    "winget": ("winget", "winget upgrade Lanntern.Wick"),
    "homebrew": ("Homebrew", "brew upgrade --cask wick"),
}


def install_source(exe: str | None = None) -> str:
    """"scoop", "winget", "homebrew" or "" (the installer, zip or disk image from the download page, or running from
    source)."""

    if exe is None:
        if not getattr(sys, "frozen", False):
            return ""
        exe = sys.executable
    folder = Path(exe).parent
    try:
        # Scoop: <scoop>/apps/wick/<version or "current">/Wick.exe, with <scoop>/shims beside apps.
        apps = folder.parent.parent
        if folder.parent.name.lower() == "wick" and apps.name.lower() == "apps" and (apps.parent / "shims").is_dir():
            return "scoop"
        # winget: its manifest passes /SOURCE=winget to the installer, which leaves this note.
        note = folder / "installed-by.txt"
        if note.is_file() and note.read_text(encoding="utf-8", errors="replace").strip().lower() == "winget":
            return "winget"
        # Homebrew (macOS): the cask's record of the installed version, in Homebrew's Caskroom.
        if sys.platform == "darwin" and any((Path(prefix) / "Caskroom" / "wick").is_dir()
                                            for prefix in ("/opt/homebrew", "/usr/local")):
            return "homebrew"
    except OSError:
        pass
    return ""


class CheckFailed(Exception):
    pass


@dataclass
class Release:
    version: str
    url: str
    security: bool        # the release notes mention security fixes
    notes: str
    assets: dict[str, tuple[str, int]] = field(default_factory=dict)   # file name -> (download URL, size)


def parse(version: str) -> tuple[int, ...]:
    """"v1.2.10" → (1, 2, 10); anything after the numbers (-beta…) is ignored."""
    m = re.match(r"v?(\d+(?:\.\d+)*)", version.strip())
    return tuple(int(x) for x in m.group(1).split(".")) if m else ()


def newer(candidate: str, current: str = __version__) -> bool:
    a, b = parse(candidate), parse(current)
    width = max(len(a), len(b))
    return a + (0,) * (width - len(a)) > b + (0,) * (width - len(b))


def latest(timeout: float = 15) -> Release:
    import urllib.error  # (here, not at the top: loading the network code slows start-up)
    import urllib.request

    from . import https

    req = urllib.request.Request(https_url(API), headers={"Accept": "application/vnd.github+json",  # noqa: S310 - https only (https_url)
                                               "User-Agent": f"Wick/{__version__}"})
    try:
        with https.open_url(req, timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise CheckFailed("No published releases to compare with yet") from e
        if e.code in (403, 429):
            raise CheckFailed("GitHub asked to try again later") from e
        raise CheckFailed(f"GitHub answered {e.code}") from e
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        if https.certificate_problem(e):
            raise CheckFailed("GitHub's certificate couldn't be checked") from e
        raise CheckFailed("No connection to GitHub") from e
    except ValueError as e:
        raise CheckFailed("GitHub's answer couldn't be read") from e
    tag = str(data.get("tag_name") or "")
    if not parse(tag):
        raise CheckFailed("The latest release has no version number")
    notes = str(data.get("body") or "")
    security = bool(re.search(r"\bsecurity\b|\bCVE-\d{4}-\d+", notes + " " + str(data.get("name") or ""), re.I))
    assets: dict[str, tuple[str, int]] = {}
    for a in data.get("assets") or []:
        if isinstance(a, dict) and isinstance(a.get("name"), str) and isinstance(a.get("browser_download_url"), str):
            url = a["browser_download_url"]
            if url.startswith(f"https://github.com/{REPO}/releases/download/"):    # (only this project's files)
                assets[a["name"]] = (url, int(a.get("size") or 0))
    return Release(tag.lstrip("v"), str(data.get("html_url") or PAGE), security, notes, assets)


def display_notes(markdown: str) -> str:
    """A release's notes as the update dialog shows them (Markdown): without the Downloads section and what
    follows it (which file is which, and how to open an unsigned download), which is about the download page."""
    text = markdown.replace("\r\n", "\n")
    cut = re.search(r"^#{1,6}\s*Downloads\s*$", text, re.M | re.I)
    return (text[:cut.start()] if cut else text).strip()


def check(timeout: float = 15) -> Release | None:
    """The newer release, or None when this is the newest. Raises CheckFailed."""
    rel = latest(timeout)
    return rel if newer(rel.version) else None


def frequency(qs) -> str:
    """The chosen check frequency, from QSettings ``qs``. Settings written before the choice existed kept only an
    on/off switch ("updates/auto"): off means never, on means the weekly default."""
    value = str(qs.value("updates/frequency", "") or "")
    if value in FREQUENCIES:
        return value
    if qs.contains("updates/auto"):
        return DEFAULT_FREQUENCY if qs.value("updates/auto", True, bool) else "never"
    return DEFAULT_FREQUENCY


def due(freq: str, last_check: float, now: float) -> bool:
    """Whether an automatic check should run now (``last_check``: unix time of the last successful one, 0 if none)."""
    days = FREQUENCIES.get(freq, FREQUENCIES[DEFAULT_FREQUENCY])[1]
    if days is None:
        return False
    return days == 0 or now - last_check > days * 86400


__all__ = ["check", "latest", "newer", "parse", "display_notes", "Release", "CheckFailed", "HELP", "PAGE", "EVERY_DAYS",
           "FREQUENCIES", "DEFAULT_FREQUENCY", "frequency", "due"]
