"""Apps on a Mac: when each was last opened and how much space it takes, uninstalling one with the files it keeps
in your Library, and folders that apps you've removed left behind.

A Mac app is a single bundle in Applications, so uninstalling moves it to the Trash, as dragging it there does,
and History can put it back. What it keeps in ~/Library goes with it when it can be tied to that app by its bundle
identifier (com.example.App): its container, caches, settings, saved window state, web data and launch agents.
Nothing is taken when another installed copy has the same identifier, and folders that belong to another
installed app (one whose identifier is longer, like com.example.App.Helper's own app) stay. A folder only named
like the app (Application Support/Example) can hold your own work, like a game library or projects, so it stays
and the result says so; App Leftovers lists it once it's quiet.

Leftovers of apps removed earlier are only suggestions: folders in ~/Library named by a bundle identifier (or, in
Application Support, by a name) that no installed app accounts for, unchanged for months. They're never selected
for you.
"""

from __future__ import annotations

import os
import plistlib
import re
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .apps import opened_ago
from .common import Candidate, ProgressFn, ScanResult, cancelled, folder_size, newest_mtime

IS_MAC = sys.platform == "darwin"
UNUSED_DAYS = 180
LEFTOVER_QUIET_DAYS = 90
LEFTOVER_MIN = 1024 * 1024
OWN_ID = "com.lanntern.wick"
_BUNDLE_ID = re.compile(r"[a-z0-9-]+(\.[a-z0-9_-]+){2,}", re.I)
_TEAM_PREFIX = re.compile(r"[A-Z0-9]{10}\.(.+)")       # a Group Container: TEAMID.identifier
# Application Support folders macOS itself, or several apps, use under a plain name.
_NEVER_LEFTOVER = {
    "addressbook", "animoji", "appstore", "callhistorydb", "callhistorytransactions", "clouddocs", "controlcenter",
    "crashreporter", "differentialprivacy", "diskimages", "dock", "facetime", "fileprovider", "icloud", "knowledge",
    "mobilesync", "quick look", "syncservices", "caches", "wick", "google", "microsoft", "adobe", "apple",
    "mozilla", "jetbrains", "steam", "minecraft", "obs-studio", "code", "cef", "chromium", "electron",
}


@dataclass
class MacApp:
    name: str
    bundle_id: str
    path: Path
    version: str = ""
    size: int = 0
    last_used: float | None = None
    writable: bool = True


def supported() -> bool:
    return IS_MAC


def app_roots() -> list[Path]:
    return [Path("/Applications"), Path.home() / "Applications"]


def _read_app(bundle: Path) -> MacApp | None:
    try:
        with open(bundle / "Contents" / "Info.plist", "rb") as f:
            info = plistlib.load(f)
    except (OSError, plistlib.InvalidFileException, ValueError):
        return None
    bundle_id = str(info.get("CFBundleIdentifier") or "").strip()
    if not bundle_id:
        return None
    name = str(info.get("CFBundleDisplayName") or info.get("CFBundleName") or bundle.stem).strip() or bundle.stem
    return MacApp(name=name, bundle_id=bundle_id, path=bundle,
                  version=str(info.get("CFBundleShortVersionString") or "").strip(),
                  writable=os.access(bundle, os.W_OK) and os.access(bundle.parent, os.W_OK))


def installed(roots: list[Path] | None = None) -> list[MacApp]:
    """Apps in Applications and ~/Applications, and one folder down (a vendor's folder, Utilities). Apple's own
    apps that macOS protects, and Wick, aren't listed."""
    found: list[MacApp] = []
    for root in roots if roots is not None else app_roots():
        try:
            entries = sorted(root.iterdir())
        except OSError:
            continue
        for entry in entries:
            if entry.is_symlink():
                continue
            bundles = [entry] if entry.suffix == ".app" else []
            if not bundles and entry.is_dir():
                try:
                    bundles = sorted(p for p in entry.iterdir() if p.suffix == ".app" and not p.is_symlink())
                except OSError:
                    continue
            for bundle in bundles:
                app = _read_app(bundle)
                if app is None or app.bundle_id.lower() == OWN_ID:
                    continue
                if app.bundle_id.lower().startswith("com.apple.") and not app.writable:
                    continue
                found.append(app)
    return sorted(found, key=lambda a: a.name.lower())


def last_used(paths: list[Path]) -> dict[Path, float]:
    """When each app was last opened, from Spotlight (kMDItemLastUsedDate); apps Spotlight has no date for are
    left out."""
    out: dict[Path, float] = {}
    for start in range(0, len(paths), 200):
        chunk = paths[start:start + 200]
        try:
            raw = subprocess.run(["/usr/bin/mdls", "-name", "kMDItemLastUsedDate", "-raw", *map(str, chunk)],
                                 capture_output=True, timeout=60).stdout
        except (OSError, subprocess.SubprocessError):
            return out
        out.update(parse_mdls(chunk, raw))
    return out


def parse_mdls(paths: list[Path], raw: bytes) -> dict[Path, float]:
    """mdls -raw prints one value per file, separated by NUL; "(null)" when there's none."""
    out: dict[Path, float] = {}
    for path, value in zip(paths, raw.decode("utf-8", "replace").split("\0"), strict=False):
        try:
            out[path] = datetime.strptime(value.strip(), "%Y-%m-%d %H:%M:%S %z").timestamp()
        except ValueError:
            continue
    return out


def running_programs() -> list[str]:
    """Full paths of the programs running now (from ps)."""
    try:
        out = subprocess.run(["/bin/ps", "-axo", "comm="], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    return [line.strip() for line in out.splitlines() if line.strip()]


def is_running(app: MacApp, programs: list[str]) -> bool:
    inside = str(app.path).rstrip("/") + "/"
    return any(p.startswith(inside) for p in programs)


def find_apps(progress: ProgressFn | None = None, cancel: threading.Event | None = None,
              roots: list[Path] | None = None) -> ScanResult:
    """Installed apps, the ones not opened in months first. Nothing is selected for you."""
    result = ScanResult("apps")
    if progress:
        progress("Reading installed apps", 0, 0)
    apps = installed(roots)
    used = last_used([a.path for a in apps])
    now = time.time()
    for i, app in enumerate(apps):
        if cancelled(cancel):
            result.cancelled = True
            break
        if progress and i % 10 == 0:
            progress(f"Measuring {app.name}", i, len(apps))
        app.last_used = used.get(app.path)
        app.size = folder_size(app.path, cancel)[0]
        unused = app.last_used is not None and now - app.last_used > UNUSED_DAYS * 86400
        group = ("Not opened in 6 months" if unused else "Opened recently" if app.last_used is not None
                 else "No record of being opened")
        parts = [opened_ago(app.last_used, now)] + [p for p in (app.version,) if p]
        warning = "" if app.writable else "Installed for every user: macOS asks for an administrator to remove it"
        result.items.append(Candidate(app.path, app.size, title=app.name, detail=" · ".join(parts), selected=False,
                                      is_dir=True, group=group, warning=warning, extra={"app": app}))
    order = {"Not opened in 6 months": 0, "No record of being opened": 1, "Opened recently": 2}
    result.items.sort(key=lambda c: (order[c.group], -c.size))
    if not result.items:
        result.notes.append("No installed apps were found.")
    return result


# ------------------------------------------------------------------------------------------ what an app keeps


def _library(home: Path | None) -> Path:
    return (home or Path.home()) / "Library"


def _owned_by_another(name: str, bundle_id: str, others: set[str]) -> bool:
    """Whether a folder named ``name`` (which starts with ``bundle_id``) is really another installed app's, like
    com.example.App.Helper's own data when that is an app of its own."""
    low = name.lower()
    return any(o != bundle_id and o.startswith(bundle_id + ".") and (low == o or low.startswith(o + "."))
               for o in others)


def leftovers_of(app: MacApp, others: list[MacApp], home: Path | None = None) -> tuple[list[Path], list[Path]]:
    """(what goes with the app, what stays because it's only named like it). The first are its own by bundle
    identifier; nothing goes when another installed copy has the same identifier."""
    bid = app.bundle_id.lower()
    other_ids = {o.bundle_id.lower() for o in others if o.path != app.path}
    if bid in other_ids or bid.startswith("com.apple."):
        return [], []
    lib = _library(home)
    found: list[Path] = []

    def by_id(folder: str, *, exact: tuple[str, ...] = ("",), children: bool = False) -> None:
        base = lib / folder
        try:
            entries = list(os.scandir(base))
        except OSError:
            return
        for e in entries:
            low = e.name.lower()
            hit = any(low == bid + suffix for suffix in exact) or (children and low.startswith(bid + "."))
            if hit and not e.is_symlink() and not _owned_by_another(e.name, bid, other_ids):
                found.append(Path(e.path))

    for folder in ("Application Support", "Caches", "Logs", "WebKit", "HTTPStorages"):
        by_id(folder, exact=("", ".binarycookies"))
    by_id("Containers", children=True)                    # (the app's extensions and helpers have their own)
    by_id("Application Scripts", children=True)
    by_id("Saved Application State", exact=(".savedstate",))
    by_id("Cookies", exact=(".binarycookies",))
    by_id("Preferences", exact=(".plist",))
    by_id("Preferences/ByHost", children=True)            # (com.example.App.<this Mac's id>.plist)
    by_id("LaunchAgents", exact=(".plist",), children=True)
    try:
        for e in os.scandir(lib / "Group Containers"):
            m = _TEAM_PREFIX.fullmatch(e.name)
            if m and m.group(1).lower() == bid and not e.is_symlink():
                found.append(Path(e.path))
    except OSError:
        pass
    kept: list[Path] = []
    names = {app.name.lower(), app.path.stem.lower()}
    taken = {o.name.lower() for o in others if o.path != app.path} | {o.path.stem.lower() for o in others
                                                                       if o.path != app.path}
    for name in sorted(names - taken):
        if len(name) < 3 or name in _NEVER_LEFTOVER:
            continue
        for folder, keep in (("Application Support", True), ("Caches", False), ("Logs", False)):
            match = _exact_child(lib / folder, name)
            if match is not None and not match.is_symlink():
                (kept if keep else found).append(match)
    return list(dict.fromkeys(found)), list(dict.fromkeys(kept))


def _exact_child(folder: Path, name: str) -> Path | None:
    """The entry of ``folder`` whose name is ``name`` in any case (macOS folders are case-insensitive, Linux
    test folders aren't)."""
    try:
        return next((Path(e.path) for e in os.scandir(folder) if e.name.lower() == name), None)
    except OSError:
        return None


# ------------------------------------------------------------------------------------------ leftovers of removed apps


_LEFTOVER_FOLDERS = ("Containers", "Group Containers", "Application Support", "Caches", "Saved Application State",
                     "HTTPStorages", "WebKit", "Logs", "Application Scripts")


def leftover_id(folder: str, name: str) -> str:
    """The bundle identifier a Library folder is named by ("" when it's named otherwise)."""
    if folder == "Group Containers":
        m = _TEAM_PREFIX.fullmatch(name)
        name = m.group(1) if m else ""
    elif folder == "Saved Application State":
        name = name.removesuffix(".savedState")
    elif folder in ("HTTPStorages", "WebKit", "Caches", "Logs"):
        name = name.removesuffix(".binarycookies")
    return name.lower() if _BUNDLE_ID.fullmatch(name) else ""


def is_orphan(folder: str, name: str, ids: set[str], names: set[str]) -> bool:
    """Whether a folder in ~/Library belongs to no installed app. Named by a bundle identifier: no installed app's
    identifier is it or starts it (com.example.App's helpers are its own). By a plain name (Application Support
    only): no installed app's name or identifier mentions it. Apple's own, shared and tool folders never count."""
    low = name.lower()
    if low.startswith((".", "com.apple.", "group.", "apple")) or ".com.apple." in low or low in _NEVER_LEFTOVER:
        return False
    bid = leftover_id(folder, name)
    if bid:
        return not any(bid == i or bid.startswith(i + ".") or i.startswith(bid + ".") for i in ids)
    if folder != "Application Support" or len(low) < 4 or (low.islower() and low.endswith("d")):
        return False                                       # (lower-case names ending in d: system daemons)
    return not any(low in n or low in i for n in names for i in ids)


def find_leftovers(progress: ProgressFn | None = None, cancel: threading.Event | None = None,
                   apps: list[MacApp] | None = None, home: Path | None = None) -> ScanResult:
    """Folders in ~/Library that no installed app accounts for and that haven't changed in months. Only
    suggestions: never selected for you."""
    result = ScanResult("leftovers")
    apps = installed() if apps is None else apps
    ids = {a.bundle_id.lower() for a in apps} | {OWN_ID}
    names = {a.name.lower() for a in apps} | {a.path.stem.lower() for a in apps}
    lib = _library(home)
    now = time.time()
    for f_i, folder in enumerate(_LEFTOVER_FOLDERS):
        if progress:
            progress(f"Looking in {folder}", f_i, len(_LEFTOVER_FOLDERS))
        try:
            entries = list(os.scandir(lib / folder))
        except OSError:
            continue
        for entry in entries:
            if cancelled(cancel):
                result.cancelled = True
                return result
            if entry.is_symlink() or not is_orphan(folder, entry.name, ids, names):
                continue
            path = Path(entry.path)
            try:
                newest = max(path.stat().st_mtime, newest_mtime(path, limit=2000, skip_hidden=False)
                             if entry.is_dir() else 0.0)
            except OSError:
                continue
            quiet_days = (now - newest) / 86400
            if quiet_days < LEFTOVER_QUIET_DAYS:
                continue
            size = folder_size(path, cancel)[0] if entry.is_dir() else path.stat().st_size
            if size < LEFTOVER_MIN:
                continue
            result.items.append(Candidate(
                path, size, title=entry.name, is_dir=entry.is_dir(), selected=False, group=folder,
                detail=f"Unchanged for {int(quiet_days // 30)} months",
                warning="No installed app seems to use this, but Wick can't be sure. Check before removing it.",
                extra={"location": str(path)}))
    result.items.sort(key=lambda c: -c.size)
    if not result.items:
        result.notes.append("No leftovers of removed apps found.")
    return result


__all__ = ["MacApp", "supported", "installed", "find_apps", "leftovers_of", "find_leftovers", "is_orphan",
           "leftover_id", "parse_mdls", "running_programs", "is_running", "UNUSED_DAYS"]
