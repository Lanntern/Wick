"""The files the app's own updater reads (wick/selfupdate.py), made by the release build.

* ``zip``: an app folder or a Mac app bundle as a zip, symbolic links kept as links (a Mac bundle's frameworks
  use them) and executables marked as such. Each file is compressed on its own (as in any zip), so the updater
  can download one file out of it.
* ``manifest``: from a release zip, every file's SHA-256, size and whether it's executable, and every link's
  target, as JSON. ``SHA256SUMS.txt`` covers the manifest, and the manifest covers each file, so an update that
  downloads only the files that changed checks each of them as surely as a whole download.

Usage:
    python packaging/update_files.py zip dist/Wick.app Wick-macos-arm64.zip
    python packaging/update_files.py manifest Wick-windows.zip 0.3.3 Wick-windows.files.json
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import sys
import zipfile
from pathlib import Path

FORMAT = 1


def make_zip(src: Path, out: Path) -> None:
    """``src`` (a folder or an .app) as ``out``, its entries under ``src``'s own name, in a stable order."""
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        for folder, dirs, files in os.walk(src, followlinks=False):
            dirs.sort()
            here = Path(folder)
            for name in sorted(files) + sorted(d for d in dirs if (here / d).is_symlink()):
                path = here / name
                arc = path.relative_to(src.parent).as_posix()
                st = path.lstat()
                info = zipfile.ZipInfo(arc, date_time=(1980, 1, 1, 0, 0, 0))
                info.create_system = 3                              # (Unix: the mode bits below are read)
                if stat.S_ISLNK(st.st_mode):
                    info.external_attr = (stat.S_IFLNK | 0o755) << 16
                    z.writestr(info, os.readlink(path), zipfile.ZIP_STORED)
                else:
                    runs = os.name != "nt" and bool(st.st_mode & 0o111)     # (Windows has no such mark)
                    info.external_attr = (stat.S_IFREG | (0o755 if runs else 0o644)) << 16
                    info.compress_type = zipfile.ZIP_DEFLATED
                    with open(path, "rb") as f, z.open(info, "w") as w:
                        while chunk := f.read(1 << 20):
                            w.write(chunk)


def is_link(info: zipfile.ZipInfo) -> bool:
    return info.create_system == 3 and stat.S_ISLNK(info.external_attr >> 16)


def manifest(zip_path: Path, version: str) -> dict:
    files: dict[str, dict] = {}
    links: dict[str, str] = {}
    roots = set()
    with zipfile.ZipFile(zip_path) as z:
        for info in z.infolist():
            if info.is_dir():
                continue
            root, _, rel = info.filename.partition("/")
            if not rel:
                raise SystemExit(f"{info.filename}: every file must be inside the app's folder")
            roots.add(root)
            if is_link(info):
                links[rel] = z.read(info).decode("utf-8")
                continue
            digest = hashlib.sha256()
            with z.open(info) as f:
                while chunk := f.read(1 << 20):
                    digest.update(chunk)
            entry: dict = {"sha256": digest.hexdigest(), "size": info.file_size}
            if info.create_system == 3 and (info.external_attr >> 16) & 0o111:
                entry["exec"] = True
            files[rel] = entry
    if len(roots) != 1:
        raise SystemExit(f"{zip_path}: expected one top folder, found {sorted(roots)}")
    return {"format": FORMAT, "version": version, "root": roots.pop(), "files": files, "links": links}


def main(argv: list[str]) -> int:
    if len(argv) == 3 and argv[0] == "zip":
        make_zip(Path(argv[1]), Path(argv[2]))
        return 0
    if len(argv) == 4 and argv[0] == "manifest":
        data = manifest(Path(argv[1]), argv[2])
        Path(argv[3]).write_text(json.dumps(data, indent=0, sort_keys=True), encoding="utf-8")
        print(f"{argv[3]}: {len(data['files'])} files, {len(data['links'])} links")
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
