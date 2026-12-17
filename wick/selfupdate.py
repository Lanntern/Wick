"""Installing a new version from the app (Install and Restart in the update dialog).

How depends on how this copy was installed (``method``):

* ``"manager"``: Scoop, winget or Homebrew keep track of it, so the app gives their update command instead.
* ``"installer"`` (Windows, installed with Wick-setup.exe): the new installer is downloaded, checked against the
  release's SHA256SUMS.txt, and run silently once Wick has closed, for the same user or everyone as before. It
  starts Wick again when it's done. (Windows' list of apps and the uninstaller stay right.)
* ``"files"`` (the Windows zip, or the Mac app): only the files that changed are downloaded. The release has a
  manifest of every file's SHA-256 (``Wick-<platform>.files.json``, itself in SHA256SUMS.txt); files that already
  match are kept, and each changed one is read out of the release's zip with HTTP range requests (the zip's
  directory says where each file starts and ends), so a typical update downloads a few MB instead of ~190. Every
  file is checked against the manifest before it's kept. When the server can't send parts of a file, or most of
  the files changed, the whole zip is downloaded instead (checked against SHA256SUMS.txt).
  The new files wait in ``<app>/.wick-update`` until Wick closes; then ``Wick --apply-update`` (the old program,
  in a process of its own) swaps them in: each old file is renamed to ``*.wick-old`` first, so if any step fails
  every file is put back and the old version starts again. Leftovers are removed the next time Wick starts.
* ``"page"``: running from source, from a disk image, or a folder Wick can't write to: the download page.

Nothing here touches the person's own files, only the app's.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import shutil
import struct
import subprocess
import sys
import threading
import time
import zlib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import __version__, https, updates, walk
from .tools import https_url

STAGING = ".wick-update"
OLD_SUFFIX = ".wick-old"
FAILED = ".wick-update-failed.txt"     # (left in the app folder when an update had to be undone)
SUMS = "SHA256SUMS.txt"
SETUP = "Wick-setup.exe"
WHOLE_ZIP_SHARE = 0.6        # changes bigger than this share of the zip: download the whole zip instead
GAP = 64 * 1024              # unchanged files this small between two changed ones are fetched along with them
TIMEOUT = 30
INSTALLER_KEY = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\{49ABA96C-4A22-4472-A899-293EBE89FF34}_is1"

Progress = Callable[[int, int], None]     # (bytes downloaded, bytes to download)


class UpdateFailed(Exception):
    """Says what went wrong, for the dialog (the download page is always the way out)."""


class Cancelled(Exception):
    pass


class _NoRanges(Exception):
    """The server sent the whole file when asked for part of it."""


# ----- What this copy is ---------------------------------------------------------------------------------------

def platform_name(plat: str = sys.platform, machine: str | None = None) -> str | None:
    """The release files' name for this computer ("windows", "macos-arm64"), or None when there are none."""
    if plat == "win32":
        return "windows"
    if plat == "darwin" and (machine or platform.machine()) == "arm64":
        return "macos-arm64"
    return None


def zip_name(plat: str) -> str:
    return f"Wick-{plat}.zip"


def manifest_name(plat: str) -> str:
    return f"Wick-{plat}.files.json"


def app_root(exe: str | None = None, plat: str = sys.platform) -> Path | None:
    """The folder the release zip unpacks to: the app folder on Windows, Wick.app on a Mac (None from source)."""
    if exe is None:
        if not getattr(sys, "frozen", False):
            return None
        exe = sys.executable
    path = Path(exe).resolve()
    if plat == "darwin":
        bundle = path.parents[2] if len(path.parents) > 2 else path
        return bundle if bundle.suffix == ".app" and path.parent.name == "MacOS" else None
    return path.parent


def method(release: updates.Release, exe: str | None = None, plat: str = sys.platform,
           machine: str | None = None) -> str:
    """How this copy can be updated: "manager", "installer", "files" or "page" (see the module's description)."""
    if updates.install_source(exe) in updates.PACKAGE_MANAGERS:
        return "manager"
    if exe is None and not getattr(sys, "frozen", False):
        return "page"
    root = app_root(exe, plat)
    name = platform_name(plat, machine)
    if root is None or name is None or SUMS not in release.assets:
        return "page"
    if plat == "win32" and (root / "unins000.exe").is_file():
        return "installer" if SETUP in release.assets else "page"
    # A Mac app opened where it was downloaded runs from a read-only copy (App Translocation), and one on its
    # disk image can't be changed either.
    if "/AppTranslocation/" in str(root) or not os.access(root, os.W_OK):
        return "page"
    if zip_name(name) in release.assets and manifest_name(name) in release.assets:
        return "files"
    return "page"


# ----- Downloads -----------------------------------------------------------------------------------------------

def _request(url: str, headers: dict[str, str] | None = None) -> Any:
    import urllib.request  # (here: loading the network code slows start-up, and --apply-update needs none)

    return urllib.request.Request(https_url(url), headers={  # noqa: S310 - https only (https_url)
        "User-Agent": f"Wick/{__version__}", **(headers or {})})


def _fetch_small(url: str, limit: int = 8 << 20) -> bytes:
    try:
        with https.open_url(_request(url), TIMEOUT) as r:
            data = r.read(limit + 1)
    except OSError as e:                 # (urllib's errors are OSErrors)
        raise UpdateFailed(_no_connection(e)) from e
    if len(data) > limit:
        raise UpdateFailed(f"{url.rsplit('/', 1)[-1]} is larger than expected")
    return bytes(data)


def _no_connection(e: BaseException) -> str:
    if https.certificate_problem(e):
        return "GitHub's certificate couldn't be checked, so nothing was downloaded."
    code = getattr(e, "code", None)
    if isinstance(code, int):
        return f"GitHub answered {code} while downloading the update."
    return "The update couldn't be downloaded: no connection to GitHub."


def _copy(response: Any, out: Any, length: int | None, progress: Callable[[int], None],
          cancel: threading.Event | None, digest: Any = None) -> int:
    """Copy a response's body to ``out``, telling ``progress`` each chunk's size. Returns the bytes copied."""
    copied = 0
    while length is None or copied < length:
        if cancel is not None and cancel.is_set():
            raise Cancelled
        chunk = response.read(1 << 16 if length is None else min(1 << 16, length - copied))
        if not chunk:
            break
        out.write(chunk)
        if digest is not None:
            digest.update(chunk)
        copied += len(chunk)
        progress(len(chunk))
    return copied


class _Remote:
    """A release file read in parts. GitHub redirects each download to a signed address that works for a few
    minutes: it's used for every part, and asked for again when it expires."""

    def __init__(self, url: str, size: int = 0) -> None:
        self.url = url
        self.direct: str | None = None
        self.size = size

    def open(self, start: int, end: int) -> Any:
        """The response for bytes ``start``..``end`` (inclusive). Raises _NoRanges if the server ignores ranges."""
        for _ in range(2):
            target = self.direct or self.url
            try:
                r = https.open_url(_request(target, {"Range": f"bytes={start}-{end}"}), TIMEOUT)
            except OSError as e:
                if self.direct and getattr(e, "code", None) in (401, 403, 404, 410):   # (the signature expired)
                    self.direct = None
                    continue
                raise
            if r.status != 206:
                r.close()
                raise _NoRanges
            total = (r.headers.get("Content-Range") or "").rpartition("/")[2]
            if total.isdigit():
                self.size = int(total)
            self.direct = r.geturl()
            return r
        raise UpdateFailed("GitHub refused the download.")

    def read(self, start: int, end: int) -> bytes:
        with self.open(start, end) as r:
            return bytes(r.read(end - start + 1))


def _sums(release: updates.Release) -> dict[str, str]:
    text = _fetch_small(release.assets[SUMS][0], 1 << 20).decode("ascii", errors="replace")
    sums: dict[str, str] = {}
    for line in text.splitlines():
        digest, _, name = line.strip().partition("  ")
        if len(digest) == 64 and name:
            sums[name.strip().lstrip("*")] = digest.lower()
    return sums


def _verified(release: updates.Release, sums: dict[str, str], name: str) -> bytes:
    data = _fetch_small(release.assets[name][0])
    if name not in sums or hashlib.sha256(data).hexdigest() != sums[name]:
        raise UpdateFailed(f"{name} doesn't match the release's checksums, so nothing was changed.")
    return data


def _safe_rel(rel: str) -> bool:
    parts = rel.split("/")
    return bool(rel) and not rel.startswith("/") and ":" not in rel and "\\" not in rel and \
        all(p not in ("", ".", "..") for p in parts) and parts[0] != STAGING


def parse_manifest(data: bytes) -> dict[str, Any]:
    try:
        m = json.loads(data)
    except ValueError as e:
        raise UpdateFailed("The update's list of files couldn't be read.") from e
    if not isinstance(m, dict) or m.get("format") != 1 or not isinstance(m.get("files"), dict) or \
            not isinstance(m.get("root"), str) or not isinstance(m.get("links", {}), dict):
        raise UpdateFailed("The update's list of files is in a format this version doesn't know.")
    for rel, entry in m["files"].items():
        if not _safe_rel(rel) or not isinstance(entry, dict) or not isinstance(entry.get("sha256"), str):
            raise UpdateFailed("The update's list of files has an entry this version won't use.")
    for rel, target in m.get("links", {}).items():
        if not _safe_rel(rel) or not isinstance(target, str) or target.startswith("/"):
            raise UpdateFailed("The update's list of files has a link this version won't use.")
    return m


def _old_manifest(plat: str) -> dict[str, Any] | None:
    """This version's own manifest (to know which of its files the new version no longer has), or None."""
    base = f"https://github.com/{updates.REPO}/releases/download/v{__version__}/"
    try:
        with https.open_url(_request(base + SUMS), TIMEOUT) as r:
            sums = r.read(1 << 20).decode("ascii", errors="replace")
        with https.open_url(_request(base + manifest_name(plat)), TIMEOUT) as r:
            data = r.read(8 << 20)
    except OSError:
        return None                     # (a version from before manifests: nothing is deleted)
    if f"{hashlib.sha256(data).hexdigest()}  {manifest_name(plat)}" not in sums:
        return None
    try:
        return parse_manifest(data)
    except UpdateFailed:
        return None


# ----- Which files change --------------------------------------------------------------------------------------

def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def _matches(path: Path, entry: dict[str, Any]) -> bool:
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size != entry.get("size", -1):
            return False
        return file_sha256(path) == str(entry["sha256"])
    except OSError:
        return False


@dataclass
class Plan:
    fetch: list[str]                    # files to download (new or changed)
    delete: list[str]                   # files the new version no longer has
    links: dict[str, str]               # symbolic links to make (Mac): path -> target
    executable: list[str]               # downloaded files to mark executable


def plan(root: Path, new: dict[str, Any], old: dict[str, Any] | None,
         cancel: threading.Event | None = None) -> Plan:
    fetch = []
    for rel, entry in sorted(new["files"].items()):
        if cancel is not None and cancel.is_set():
            raise Cancelled
        if not _matches(root / rel, entry):
            fetch.append(rel)
    links = {}
    for rel, target in sorted(new.get("links", {}).items()):
        here = root / rel
        if not (here.is_symlink() and os.readlink(here) == target):
            links[rel] = target
    delete = []
    if old is not None:
        gone = (set(old["files"]) | set(old.get("links", {}))) - set(new["files"]) - set(new.get("links", {}))
        for rel in sorted(gone):
            here = root / rel
            if rel in old.get("links", {}):
                if here.is_symlink():
                    delete.append(rel)
            elif _matches(here, old["files"][rel]):      # (only the old version's own file, unchanged)
                delete.append(rel)
    return Plan(fetch, delete, links, [rel for rel in fetch if new["files"][rel].get("exec")])


# ----- Reading files out of the release's zip ------------------------------------------------------------------

@dataclass
class _Entry:
    name: str
    method: int
    compressed: int
    offset: int                 # the entry's local header
    end: int = 0                # where the next entry (or the zip's directory) starts


def read_directory(remote: _Remote) -> dict[str, _Entry]:
    """The zip's entries, from its central directory (two range requests)."""
    tail_start = max(0, remote.size - (1 << 16) - 22) if remote.size else 0
    if not remote.size:
        remote.read(0, 0)                                 # (learn the size)
        tail_start = max(0, remote.size - (1 << 16) - 22)
    tail = remote.read(tail_start, remote.size - 1)
    at = tail.rfind(b"PK\x05\x06")
    if at < 0 or len(tail) - at < 22:
        raise _NoRanges
    count, cd_size, cd_offset = struct.unpack("<6xHII", tail[at + 4:at + 20])[0:3]
    if 0xFFFF in (count,) or 0xFFFFFFFF in (cd_size, cd_offset):
        raise _NoRanges                                   # (a zip64 file: read whole instead)
    if cd_offset >= tail_start:
        cd = tail[cd_offset - tail_start:cd_offset - tail_start + cd_size]
    else:
        cd = remote.read(cd_offset, cd_offset + cd_size - 1)
    entries: list[_Entry] = []
    pos = 0
    while pos + 46 <= len(cd) and cd[pos:pos + 4] == b"PK\x01\x02":
        (flags, method, _crc, csize, _usize, nlen, xlen, clen, offset) = struct.unpack(
            "<8xHH4xIIIHHH8xI", cd[pos:pos + 46])
        raw = cd[pos + 46:pos + 46 + nlen]
        name = raw.decode("utf-8" if flags & 0x800 else "cp437")
        entries.append(_Entry(name, method, csize, offset))
        pos += 46 + nlen + xlen + clen
    entries.sort(key=lambda e: e.offset)
    for e, following in zip(entries, [*entries[1:], None], strict=True):
        e.end = following.offset if following else cd_offset
    return {e.name: e for e in entries}


def _inflate(src: Any, entry: _Entry, out_path: Path, want: str) -> None:
    """The entry's data at ``src``'s position (after its local header) into ``out_path``, checked."""
    header = src.read(30)
    if len(header) != 30 or header[:4] != b"PK\x03\x04":
        raise UpdateFailed("The update's zip isn't what its directory says.")
    nlen, xlen = struct.unpack("<HH", header[26:30])
    src.read(nlen + xlen)
    if entry.method not in (0, 8):
        raise UpdateFailed(f"{entry.name} is compressed in a way this version can't read.")
    inflater = zlib.decompressobj(-15) if entry.method == 8 else None
    digest = hashlib.sha256()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    left = entry.compressed
    with open(out_path, "wb") as out:
        while left:
            chunk = src.read(min(1 << 20, left))
            if not chunk:
                raise UpdateFailed("The download ended early.")
            left -= len(chunk)
            try:
                data = inflater.decompress(chunk) if inflater else chunk
            except zlib.error as e:
                raise UpdateFailed(f"{entry.name} arrived damaged, so nothing was changed.") from e
            digest.update(data)
            out.write(data)
        if inflater:
            data = inflater.flush()
            digest.update(data)
            out.write(data)
    if digest.hexdigest() != want:
        raise UpdateFailed(f"{entry.name} doesn't match the update's list of files, so nothing was changed.")


def _groups(entries: list[_Entry]) -> list[list[_Entry]]:
    """Entries next to each other (or nearly) in the zip, fetched with one request each."""
    groups: list[list[_Entry]] = []
    for e in sorted(entries, key=lambda e: e.offset):
        if groups and e.offset - groups[-1][-1].end <= GAP:
            groups[-1].append(e)
        else:
            groups.append([e])
    return groups


def fetch_parts(remote: _Remote, entries: list[_Entry], files: dict[str, dict[str, Any]], prefix: str,
                dest: Path, progress: Callable[[int], None], cancel: threading.Event | None) -> None:
    part = dest.parent / "part.bin"
    for group in _groups(entries):
        start, end = group[0].offset, group[-1].end
        with remote.open(start, end - 1) as r, open(part, "wb") as out:
            if _copy(r, out, end - start, progress, cancel) != end - start:
                raise UpdateFailed("The download ended early.")
        with open(part, "rb") as src:
            for e in group:
                src.seek(e.offset - start)
                rel = e.name[len(prefix):]
                _inflate(src, e, dest / rel, files[rel]["sha256"])
    part.unlink(missing_ok=True)


def fetch_whole(url: str, want: str, fetch: list[str], files: dict[str, dict[str, Any]], prefix: str,
                dest: Path, progress: Callable[[int], None], cancel: threading.Event | None) -> None:
    import zipfile

    whole = dest.parent / "whole.zip"
    digest = hashlib.sha256()
    try:
        with https.open_url(_request(url), TIMEOUT) as r, open(whole, "wb") as out:
            _copy(r, out, None, progress, cancel, digest)
    except OSError as e:
        raise UpdateFailed(_no_connection(e)) from e
    if digest.hexdigest() != want:
        raise UpdateFailed("The download doesn't match the release's checksums, so nothing was changed.")
    with zipfile.ZipFile(whole) as z:
        for rel in fetch:
            target = dest / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            with z.open(prefix + rel) as src, open(target, "wb") as out:
                shutil.copyfileobj(src, out, 1 << 20)
            if file_sha256(target) != files[rel]["sha256"]:
                raise UpdateFailed(f"{rel} doesn't match the update's list of files, so nothing was changed.")
    whole.unlink()


# ----- Getting an update ready ---------------------------------------------------------------------------------

@dataclass
class Ready:
    """A downloaded, checked update, installed by ``launch`` as Wick quits."""
    kind: str                     # "installer" or "files"
    path: Path                    # the installer, or the staging folder
    downloaded: int = 0           # bytes downloaded (for the log)

    def launch(self, pid: int | None = None) -> None:
        """Start whatever installs it once process ``pid`` (this one) has ended."""
        pid = os.getpid() if pid is None else pid
        if self.kind == "installer":
            from . import powershell

            powershell.start(installer_script(self.path, pid))
        else:
            _start(apply_command(self.path, pid))


def _start(command: list[str]) -> None:
    flags = 0
    if sys.platform == "win32":
        flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW | 0x01000000  # (breakaway)
    try:
        subprocess.Popen(command, close_fds=True, creationflags=flags, stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=sys.platform != "win32")
    except OSError:
        if not flags:
            raise
        subprocess.Popen(command, close_fds=True, creationflags=flags & ~0x01000000,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def installer_script(setup: Path, pid: int, everyone: bool | None = None) -> str:
    """PowerShell that waits for Wick to close, then runs the installer silently for the same people as before
    (it starts Wick again when it's done: /RELAUNCH=1, see installer.iss)."""
    from .powershell import quote

    if everyone is None:
        everyone = not _installed_for_me()
    args = ["/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/SP-", "/CLOSEAPPLICATIONS", "/RELAUNCH=1",
            "/ALLUSERS" if everyone else "/CURRENTUSER"]
    return (f"Wait-Process -Id {int(pid)} -Timeout 120 -ErrorAction SilentlyContinue\n"
            f"Start-Process -FilePath {quote(setup)} -ArgumentList {quote(' '.join(args))}\n")


def _installed_for_me() -> bool:
    if sys.platform != "win32":
        return True
    import winreg

    try:
        winreg.CloseKey(winreg.OpenKey(winreg.HKEY_CURRENT_USER, INSTALLER_KEY))
        return True
    except OSError:
        return False


def apply_command(staging: Path, pid: int, exe: str | None = None) -> list[str]:
    return [exe or sys.executable, "--apply-update", str(staging), str(int(pid))]


def _no_progress(done: int, total: int) -> None:
    pass


def download_dir() -> Path:
    from .journal import data_dir

    return data_dir() / "update"


def prepare(release: updates.Release, how: str, progress: Progress | None = None,
            cancel: threading.Event | None = None, exe: str | None = None, plat: str = sys.platform,
            machine: str | None = None) -> Ready:
    """Download and check the update (``how``: "installer" or "files", from ``method``)."""
    report = progress or _no_progress
    sums = _sums(release)
    if how == "installer":
        url, size = release.assets[SETUP]
        folder = download_dir()
        shutil.rmtree(folder, ignore_errors=True)
        folder.mkdir(parents=True, exist_ok=True)
        setup = folder / SETUP
        done = [0]

        def step(n: int) -> None:
            done[0] += n
            report(done[0], size)

        digest = hashlib.sha256()
        try:
            with https.open_url(_request(url), TIMEOUT) as r, open(setup, "wb") as out:
                _copy(r, out, None, step, cancel, digest)
        except OSError as e:
            raise UpdateFailed(_no_connection(e)) from e
        if SETUP not in sums or digest.hexdigest() != sums[SETUP]:
            setup.unlink(missing_ok=True)
            raise UpdateFailed("The installer doesn't match the release's checksums, so nothing was run.")
        return Ready("installer", setup, done[0])

    name = platform_name(plat, machine)
    root = app_root(exe, plat)
    if how != "files" or name is None or root is None:
        raise UpdateFailed("This copy of Wick can't update itself.")
    new = parse_manifest(_verified(release, sums, manifest_name(name)))
    old = _old_manifest(name)
    changes = plan(root, new, old, cancel)
    staging = root / STAGING
    shutil.rmtree(staging, ignore_errors=True)
    try:
        (staging / "files").mkdir(parents=True)
    except OSError as e:
        raise UpdateFailed("Wick can't change its own folder, so update it from the download page.") from e
    url, zip_size = release.assets[zip_name(name)]
    prefix = new["root"] + "/"
    done = [0]
    try:
        if changes.fetch:
            remote = _Remote(url)
            try:
                directory = read_directory(remote)
                missing = [rel for rel in changes.fetch if prefix + rel not in directory]
                if missing:
                    raise UpdateFailed(f"{missing[0]} isn't in the update's zip.")
                entries = [directory[prefix + rel] for rel in changes.fetch]
                needed = sum(e.end - e.offset for e in entries)
                if needed > WHOLE_ZIP_SHARE * (remote.size or zip_size):
                    raise _NoRanges
            except _NoRanges:
                entries, needed = [], 0
            except OSError as e:
                raise UpdateFailed(_no_connection(e)) from e

            def step(n: int) -> None:
                done[0] += n
                report(done[0], needed or zip_size)

            try:
                if entries:
                    fetch_parts(remote, entries, new["files"], prefix, staging / "files", step, cancel)
                else:
                    if zip_name(name) not in sums:
                        raise UpdateFailed("The release's checksums don't include its zip.")
                    fetch_whole(url, sums[zip_name(name)], changes.fetch, new["files"], prefix,
                                staging / "files", step, cancel)
            except OSError as e:
                if e.filename and not hasattr(e, "reason"):          # (the disk, not the connection)
                    raise UpdateFailed(f"The update couldn't be saved: {e.strerror}.") from e
                raise UpdateFailed(_no_connection(e)) from e
        (staging / "plan.json").write_text(json.dumps({
            "version": new.get("version"), "replace": changes.fetch, "delete": changes.delete,
            "links": changes.links, "exec": changes.executable,
            "relaunch": [str(root)] if plat == "darwin" else [str(Path(exe or sys.executable))],
        }), encoding="utf-8")
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    report(done[0], done[0])
    return Ready("files", staging, done[0])


# ----- Installing it (``Wick --apply-update``, after Wick has closed) ------------------------------------------

def _wait_for_exit(pid: int, timeout: float = 120) -> None:
    deadline = time.monotonic() + timeout
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = k32.OpenProcess(0x00100000, False, pid)          # SYNCHRONIZE
        if handle:
            k32.WaitForSingleObject(handle, int(timeout * 1000))
            k32.CloseHandle(handle)
        return
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        except PermissionError:
            pass
        time.sleep(0.1)


def apply(staging: Path, pid: int | None = None, relaunch: bool = True) -> bool:
    """Swap the staged files in (rolling every one back if any step fails), then start Wick again.

    Runs in the old program, whose own files it replaces: it imports nothing once it starts swapping (a packaged
    app reads its modules from its own .exe, which by then is the new one)."""
    if pid:
        _wait_for_exit(pid)
    root = staging.parent
    try:
        steps = json.loads((staging / "plan.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        shutil.rmtree(staging, ignore_errors=True)
        return False
    moved: list[tuple[Path, Path | None]] = []        # (file put in place, the old one it replaced)
    try:
        _swap(root, staging, steps, moved)
        ok = True
    except (OSError, KeyError, TypeError) as e:
        ok = False
        _undo(moved)
        try:
            (root / FAILED).write_text(f"{steps.get('version')}\n{e}\n", encoding="utf-8")
        except OSError:
            pass
    shutil.rmtree(staging, ignore_errors=True)
    if ok:
        _remove_old(root)
    if relaunch:
        command = steps.get("relaunch") or []
        if sys.platform == "darwin" and command:
            command = ["/usr/bin/open", "-n", command[0]]
        if command:
            try:
                _start(command)
            except OSError:
                pass
    return ok


def _set_aside(target: Path) -> Path | None:
    """``target`` renamed to ``*.wick-old`` (None if there's nothing there)."""
    if not (target.exists() or target.is_symlink()):
        return None
    old = target.with_name(target.name + OLD_SUFFIX)
    if old.exists() or old.is_symlink():
        old.unlink()
    os.replace(target, old)
    return old


def _swap(root: Path, staging: Path, steps: dict[str, Any], moved: list[tuple[Path, Path | None]]) -> None:
    for rel in [*steps["replace"], *steps.get("links", {}), *steps.get("delete", ())]:
        if not _safe_rel(rel):
            raise OSError(f"Won't change {rel}: outside the app's folder")
    for rel in steps["replace"]:
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        moved.append((target, _set_aside(target)))
        os.replace(staging / "files" / rel, target)
        if rel in steps.get("exec", ()):
            os.chmod(target, 0o755)  # noqa: S103 - a program in the app (as the release has it)
    for rel, link in steps.get("links", {}).items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        moved.append((target, _set_aside(target)))
        os.symlink(link, target)
    for rel in steps.get("delete", ()):
        old = _set_aside(root / rel)
        if old is not None:
            moved.append((root / rel, old))


def _undo(moved: list[tuple[Path, Path | None]]) -> None:
    """Back as it was: each new file out, the old one back."""
    for target, old in reversed(moved):
        try:
            if target.is_symlink() or target.is_file():
                target.unlink()
            if old is not None:
                os.replace(old, target)
        except OSError:
            pass


def remove_leftovers(root: Path | None = None) -> str | None:
    """The ``*.wick-old`` files an update left (Windows keeps a running program's files until it ends), an update
    that was downloaded but never installed, and the installer a previous update downloaded. Returns the version
    whose update had to be undone, if the last one was."""
    root = root or app_root()
    if root is None:
        return None
    if sys.platform == "win32":
        shutil.rmtree(download_dir(), ignore_errors=True)
    failed = None
    try:
        failed = (root / FAILED).read_text(encoding="utf-8").splitlines()[0] or "?"
        (root / FAILED).unlink()
    except (OSError, IndexError):
        pass
    shutil.rmtree(root / STAGING, ignore_errors=True)          # (an update downloaded but never installed)
    _remove_old(root)
    return failed


def _remove_old(root: Path) -> None:
    """(Imports nothing: ``apply`` runs it after the program's own files were replaced.)"""
    for folder in walk.folders([root]):
        for e in folder.entries:
            if not e.name.endswith(OLD_SUFFIX):
                continue
            try:
                if e.is_dir(follow_symlinks=False):
                    shutil.rmtree(e.path, ignore_errors=True)
                else:
                    os.unlink(e.path)
            except OSError:
                pass                                           # (still in use: next time)


def main(argv: list[str]) -> int:
    """``--apply-update <staging folder> <pid>``."""
    if len(argv) != 2 or not argv[1].isdigit():
        return 2
    staging = Path(argv[0])
    if staging.name != STAGING or not (staging / "plan.json").is_file():
        return 2
    code = 0 if apply(staging, int(argv[1])) else 1
    # Exit here: what usually runs after the command (launch.py) imports more of Wick, from what is now the new
    # version's program file. (This process loaded none of the libraries that make exiting hang on Windows.)
    os._exit(code)


__all__ = ["method", "prepare", "apply", "plan", "Plan", "Ready", "UpdateFailed", "Cancelled", "app_root",
           "platform_name", "zip_name", "manifest_name", "parse_manifest", "read_directory", "remove_leftovers",
           "installer_script", "apply_command", "main", "file_sha256", "STAGING", "OLD_SUFFIX"]
