"""Installing updates from the app (wick/selfupdate.py), and the release files it reads (packaging/update_files.py):
only the files that changed are downloaded, each is checked, and a failed swap puts every file back."""

import hashlib
import importlib.util
import io
import json
import os
import sys
import threading
import urllib.request
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from wick import https, selfupdate, updates

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("update_files", ROOT / "packaging" / "update_files.py")
update_files = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(update_files)


# ----- a release server: GitHub's redirect to a signed address, ranges, and signatures that expire ----------------

class _Server:
    def __init__(self, files: dict[str, bytes]):
        self.files = files
        self.ranges = True
        self.expire_after: int | None = None     # the zip's signed address refused after this many uses
        self.signed_uses = 0
        self.sent = 0
        self.requests: list[str] = []
        server = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                server.requests.append(self.path)
                if self.path.startswith("/dl/"):
                    # (The address is built from the server's own file names, never from the request.)
                    known = next((n for n in server.files if n == self.path[4:]), None)
                    if known is None:
                        self.send_error(404)
                        return
                    self.send_response(302)
                    self.send_header("Location", f"/signed/{known}?sig=1")
                    self.end_headers()
                    return
                name = self.path[len("/signed/"):].partition("?")[0]
                server.signed_uses += name.endswith(".zip")
                if name.endswith(".zip") and server.expire_after is not None and server.signed_uses > server.expire_after:
                    server.expire_after = None
                    self.send_error(403)
                    return
                data = server.files[name]
                rng = self.headers.get("Range")
                if rng and server.ranges:
                    start, _, end = rng.removeprefix("bytes=").partition("-")
                    a, b = int(start), min(int(end), len(data) - 1)
                    body = data[a:b + 1]
                    self.send_response(206)
                    self.send_header("Content-Range", f"bytes {a}-{b}/{len(data)}")
                else:
                    body = data
                    self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                server.sent += len(body)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def url(self, name: str) -> str:
        return f"http://127.0.0.1:{self.httpd.server_address[1]}/dl/{name}"

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def _plain_http(monkeypatch):
    monkeypatch.setattr(selfupdate, "https_url", lambda url: url)
    monkeypatch.setattr(https, "open_url", lambda req, timeout: urllib.request.urlopen(req, timeout=timeout))


def _write(folder: Path, files: dict[str, bytes]) -> None:
    for rel, data in files.items():
        (folder / rel).parent.mkdir(parents=True, exist_ok=True)
        (folder / rel).write_bytes(data)


def _contents(folder: Path) -> dict[str, bytes]:
    return {p.relative_to(folder).as_posix(): p.read_bytes() for p in sorted(folder.rglob("*")) if p.is_file()}


OLD = {"Wick.exe": b"old program " * 5000, "_internal/base.dll": os.urandom(300_000),
       "_internal/gone.pyd": b"a module the new version doesn't have", "README.md": b"read me"}
NEW = {"Wick.exe": b"new program " * 5000, "_internal/base.dll": OLD["_internal/base.dll"],
       "_internal/added/new.pyd": b"a new module " * 100, "README.md": b"read me"}


@pytest.fixture
def release(tmp_path, monkeypatch):
    """An installed old version in tmp/app, and the new version's release on a local server."""
    _plain_http(monkeypatch)
    built = {}
    for version, files in (("1.0", OLD), ("2.0", NEW)):
        src = tmp_path / f"build-{version}" / "Wick"
        _write(src, files)
        zip_path = tmp_path / f"Wick-windows-{version}.zip"
        update_files.make_zip(src, zip_path)
        built[version] = (zip_path.read_bytes(), update_files.manifest(zip_path, version))
    app = tmp_path / "app"
    _write(app, OLD)
    zip_bytes, new_manifest = built["2.0"]
    manifest_bytes = json.dumps(new_manifest).encode()
    files = {"Wick-windows.zip": zip_bytes, "Wick-windows.files.json": manifest_bytes}
    files["SHA256SUMS.txt"] = "".join(f"{hashlib.sha256(data).hexdigest()}  {name}\n"
                                      for name, data in files.items()).encode()
    server = _Server(files)
    rel = updates.Release("2.0", updates.PAGE, False, "", {n: (server.url(n), len(d)) for n, d in files.items()})
    monkeypatch.setattr(selfupdate, "_old_manifest", lambda plat: built["1.0"][1])
    yield rel, server, app
    server.close()


def _prepare(rel, app, **kw):
    return selfupdate.prepare(rel, "files", exe=str(app / "Wick.exe"), plat="win32", **kw)


def test_only_the_changed_files_are_downloaded_and_the_app_becomes_the_new_version(release):
    rel, server, app = release
    seen = []
    ready = _prepare(rel, app, progress=lambda done, total: seen.append((done, total)))
    assert ready.kind == "files" and (app / selfupdate.STAGING / "plan.json").is_file()
    assert _contents(app / selfupdate.STAGING / "files") == {          # (only what changed, already checked)
        "Wick.exe": NEW["Wick.exe"], "_internal/added/new.pyd": NEW["_internal/added/new.pyd"]}
    zip_size = len(server.files["Wick-windows.zip"])
    assert server.sent - len(server.files["Wick-windows.files.json"]) < zip_size / 3     # not the whole zip
    assert seen and seen[-1][0] == seen[-1][1]
    assert _contents(app) != NEW                                         # (nothing changes until Wick closes)

    assert selfupdate.apply(app / selfupdate.STAGING, relaunch=False)
    assert _contents(app) == NEW                         # changed, added, and the old version's file removed


def test_the_helper_process_installs_it_once_wick_has_exited(release):
    """``Wick --apply-update``, as Wick starts it when it quits: waits for that process, swaps, exits."""
    import subprocess

    rel, _server, app = release
    _prepare(rel, app)
    staging = app / selfupdate.STAGING
    plan = json.loads((staging / "plan.json").read_text())
    plan["relaunch"] = []                                       # (don't start anything here)
    (staging / "plan.json").write_text(json.dumps(plan))
    quitting = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(1)"])
    threading.Thread(target=quitting.wait, daemon=True).start()     # (its parent reaps it as it ends)
    command = selfupdate.apply_command(staging, quitting.pid, sys.executable)
    helper = subprocess.run([command[0], "-c", "import sys; from wick.cli import main; sys.exit(main(sys.argv[1:]))",
                             *command[1:]], cwd=ROOT, capture_output=True, text=True, timeout=60)
    assert quitting.poll() is not None                          # (it waited for that process)
    assert helper.returncode == 0, helper.stderr
    assert _contents(app) == NEW


def test_the_signed_address_is_asked_for_again_when_it_expires(release):
    rel, server, app = release
    server.expire_after = 2                  # (its directory and the first file read, then refused for the next)
    _prepare(rel, app)
    assert selfupdate.apply(app / selfupdate.STAGING, relaunch=False) and _contents(app) == NEW
    assert sum(r.startswith("/dl/Wick-windows.zip") for r in server.requests) >= 2


def test_without_ranges_the_whole_zip_is_downloaded_and_checked(release):
    rel, server, app = release
    server.ranges = False
    _prepare(rel, app)
    assert selfupdate.apply(app / selfupdate.STAGING, relaunch=False) and _contents(app) == NEW


def test_a_file_that_doesnt_match_the_manifest_changes_nothing(release):
    rel, server, app = release
    zip_bytes = bytearray(server.files["Wick-windows.zip"])
    with zipfile.ZipFile(io.BytesIO(bytes(zip_bytes))) as z:
        info = z.getinfo("Wick/Wick.exe")
    zip_bytes[info.header_offset + 30 + len(info.filename) + 5] ^= 0xFF     # (inside its compressed data)
    server.files["Wick-windows.zip"] = bytes(zip_bytes)
    with pytest.raises(selfupdate.UpdateFailed):
        _prepare(rel, app)
    assert _contents(app) == OLD and not (app / selfupdate.STAGING).exists()


def test_a_manifest_that_doesnt_match_the_checksums_is_refused(release):
    rel, server, app = release
    server.files["Wick-windows.files.json"] = server.files["Wick-windows.files.json"].replace(b"2.0", b"2.1")
    with pytest.raises(selfupdate.UpdateFailed, match="checksums"):
        _prepare(rel, app)
    assert _contents(app) == OLD


def test_cancel_stops_the_download_and_keeps_the_old_version(release):
    rel, _server, app = release
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(selfupdate.Cancelled):
        _prepare(rel, app, cancel=cancel)
    assert _contents(app) == OLD and not (app / selfupdate.STAGING).exists()


def test_a_swap_that_fails_halfway_puts_every_file_back(release):
    rel, _server, app = release
    _prepare(rel, app)
    staging = app / selfupdate.STAGING
    plan = json.loads((staging / "plan.json").read_text())
    plan["replace"].append("_internal/never-downloaded.dll")      # (its file isn't there: the swap fails)
    (staging / "plan.json").write_text(json.dumps(plan))
    assert not selfupdate.apply(staging, relaunch=False)
    assert _contents(app) == {**OLD, selfupdate.FAILED: (app / selfupdate.FAILED).read_bytes()}
    assert selfupdate.remove_leftovers(app) == "2.0"              # (said once, at the next start)
    assert _contents(app) == OLD


def test_leftovers_are_removed_at_the_next_start(tmp_path):
    _write(tmp_path, {"Wick.exe": b"x", "Wick.exe" + selfupdate.OLD_SUFFIX: b"old",
                      "_internal/a.dll" + selfupdate.OLD_SUFFIX: b"old", f"{selfupdate.STAGING}/files/x": b"x"})
    assert selfupdate.remove_leftovers(tmp_path) is None
    assert _contents(tmp_path) == {"Wick.exe": b"x"}


def test_the_plan_never_reaches_outside_the_app_folder(tmp_path):
    for bad in ("../evil.dll", "/etc/passwd", "C:/x", "a/../../b", "a\\..\\b", f"{selfupdate.STAGING}/x"):
        with pytest.raises(selfupdate.UpdateFailed):
            selfupdate.parse_manifest(json.dumps({"format": 1, "root": "Wick", "files": {bad: {"sha256": "0"}}}).encode())
    staging = tmp_path / "app" / selfupdate.STAGING
    staging.mkdir(parents=True)
    (staging / "plan.json").write_text(json.dumps({"replace": [], "delete": ["../outside.txt"]}))
    (tmp_path / "outside.txt").write_text("mine")
    assert not selfupdate.apply(staging, relaunch=False)
    assert (tmp_path / "outside.txt").read_text() == "mine"


def test_how_each_kind_of_copy_updates(tmp_path, monkeypatch):
    assets = {n: ("https://github.com/x", 1) for n in (selfupdate.SUMS, selfupdate.SETUP, "Wick-windows.zip",
                                                         "Wick-windows.files.json", "Wick-macos-arm64.zip",
                                                         "Wick-macos-arm64.files.json")}
    rel = updates.Release("9.0", updates.PAGE, False, "", assets)
    assert selfupdate.method(rel) == "page"                                           # running from source
    portable = tmp_path / "Wick"
    portable.mkdir()
    assert selfupdate.method(rel, str(portable / "Wick.exe"), "win32") == "files"
    (portable / "unins000.exe").write_bytes(b"")
    assert selfupdate.method(rel, str(portable / "Wick.exe"), "win32") == "installer"
    bundle = tmp_path / "Wick.app" / "Contents" / "MacOS"
    bundle.mkdir(parents=True)
    assert selfupdate.method(rel, str(bundle / "Wick"), "darwin", "arm64") == "files"
    assert selfupdate.method(rel, str(bundle / "Wick"), "darwin", "x86_64") == "page"  # (no Intel build)
    older = updates.Release("9.0", updates.PAGE, False, "", {selfupdate.SUMS: ("https://github.com/x", 1)})
    assert selfupdate.method(older, str(portable.parent / "p" / "Wick.exe"), "win32") == "page"
    monkeypatch.setattr(updates, "install_source", lambda exe=None: "scoop")
    assert selfupdate.method(rel) == "manager"


def test_the_installer_runs_silently_for_the_same_people_once_wick_has_closed(tmp_path):
    script = selfupdate.installer_script(tmp_path / "it's" / "Wick-setup.exe", 4242, everyone=False)
    assert "Wait-Process -Id 4242" in script and "it''s" in script
    assert "/VERYSILENT" in script and "/RELAUNCH=1" in script and "/CURRENTUSER" in script
    assert "/ALLUSERS" in selfupdate.installer_script(tmp_path / "s.exe", 1, everyone=True)
    iss = (ROOT / "packaging" / "installer.iss").read_text(encoding="utf-8")
    assert "RelaunchAfterUpdate" in iss and "{param:RELAUNCH|0}" in iss


def test_the_helper_only_takes_an_update_folder(tmp_path):
    from wick.cli import main

    assert main(["--apply-update", str(tmp_path), "1"]) == 2
    assert main(["--apply-update", str(tmp_path / selfupdate.STAGING), "x"]) == 2
    assert selfupdate.apply_command(tmp_path / selfupdate.STAGING, 7, "Wick.exe") == [
        "Wick.exe", "--apply-update", str(tmp_path / selfupdate.STAGING), "7"]


@pytest.mark.skipif(sys.platform == "win32", reason="symbolic links in a Mac app")
def test_release_zip_keeps_links_and_programs(tmp_path):
    app = tmp_path / "Wick.app"
    _write(app, {"Contents/MacOS/Wick": b"\x7fprogram", "Contents/Frameworks/Q.framework/Versions/A/Q": b"lib"})
    (app / "Contents/MacOS/Wick").chmod(0o755)
    os.symlink("A", app / "Contents/Frameworks/Q.framework/Versions/Current")
    os.symlink("Versions/Current/Q", app / "Contents/Frameworks/Q.framework/Q")
    out = tmp_path / "Wick-macos-arm64.zip"
    update_files.make_zip(app, out)
    first = out.read_bytes()
    update_files.make_zip(app, out)
    assert out.read_bytes() == first                                   # (the same files: the same zip)
    m = update_files.manifest(out, "1.0")
    assert m["root"] == "Wick.app" and m["files"]["Contents/MacOS/Wick"]["exec"] is True
    assert "exec" not in m["files"]["Contents/Frameworks/Q.framework/Versions/A/Q"]
    assert m["links"] == {"Contents/Frameworks/Q.framework/Versions/Current": "A",
                          "Contents/Frameworks/Q.framework/Q": "Versions/Current/Q"}

    # An installed copy with the link missing and the program not executable gets both back.
    installed = tmp_path / "installed" / "Wick.app"
    _write(installed, {"Contents/MacOS/Wick": b"\x7fold", "Contents/Frameworks/Q.framework/Versions/A/Q": b"lib"})
    steps = selfupdate.plan(installed, m, None)
    assert steps.fetch == ["Contents/MacOS/Wick"] and steps.executable == ["Contents/MacOS/Wick"]
    assert set(steps.links) == set(m["links"]) and steps.delete == []


def test_update_notes_leave_out_the_downloads_section():
    notes = ("## Safer\n\n**Bold** news, wrapped\nacross lines.\n\n## Downloads\n\n| File | For |\n|---|---|\n"
             "| Wick-setup.exe | Windows |\n")
    assert updates.display_notes(notes) == "## Safer\n\n**Bold** news, wrapped\nacross lines."
    assert updates.display_notes("Just text.\r\n") == "Just text."


def test_release_assets_are_only_this_projects_files(monkeypatch):
    class Answer(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    body = {"tag_name": "v9.0.0", "body": "", "assets": [
        {"name": "Wick-setup.exe", "size": 5,
         "browser_download_url": f"https://github.com/{updates.REPO}/releases/download/v9.0.0/Wick-setup.exe"},
        {"name": "SHA256SUMS.txt", "size": 1, "browser_download_url": "https://elsewhere.example/SHA256SUMS.txt"},
        "junk"]}
    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout, context=None: Answer(json.dumps(body).encode()))
    rel = updates.latest()
    assert list(rel.assets) == ["Wick-setup.exe"] and rel.assets["Wick-setup.exe"][1] == 5
