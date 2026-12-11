"""Update check, component versions, pinned tool downloads and the weekly upstream report."""

import io
import json
import sys
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from wick import updates

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"


def test_version_comparison():
    assert updates.parse("v1.2.10") == (1, 2, 10) and updates.parse("0.3-beta") == (0, 3)
    assert updates.newer("0.1.1", "0.1.0") and updates.newer("1.0", "0.9.9") and updates.newer("v0.2", "0.1.9")
    assert not updates.newer("0.1.0", "0.1.0") and not updates.newer("0.1", "0.1.0") and not updates.newer("x", "0.1")


class _Answer(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_check_reads_github_release(monkeypatch):
    sent = {}

    def fake(req, timeout, context=None):
        sent["ua"] = req.headers.get("User-agent")
        return _Answer(json.dumps({"tag_name": "v99.0.0", "html_url": "https://example.invalid/r",
                                   "body": "Updates FFmpeg to fix CVE-2026-12345."}).encode())

    monkeypatch.setattr(urllib.request, "urlopen", fake)
    rel = updates.check()
    assert rel.version == "99.0.0" and rel.security and rel.url == "https://example.invalid/r"
    assert sent["ua"].startswith("Wick/")          # no other identifying information
    monkeypatch.setattr(urllib.request, "urlopen",
                        lambda req, timeout, context=None: _Answer(json.dumps({"tag_name": "v0.0.1", "body": ""}).encode()))
    assert updates.check() is None                         # already newer than that


def test_check_failures_are_explained(monkeypatch):
    def missing(req, timeout, context=None):
        raise urllib.error.HTTPError(updates.API, 404, "Not Found", {}, None)

    monkeypatch.setattr(urllib.request, "urlopen", missing)
    with pytest.raises(updates.CheckFailed, match="No published releases"):
        updates.check()

    def offline(req, timeout, context=None):
        raise urllib.error.URLError("no route")

    monkeypatch.setattr(urllib.request, "urlopen", offline)
    with pytest.raises(updates.CheckFailed, match="No connection"):
        updates.check()


def test_component_versions():
    from wick import components

    v = components.versions()
    assert v["Pillow"].split(".")[0].isdigit() and "Qt" in v
    assert components.report().startswith("Wick ")


def test_tool_downloads_are_checked(monkeypatch):
    sys.path.insert(0, str(SCRIPTS))
    import fetch_tools

    good = fetch_tools.Download("demo", "1.0", "https://example.invalid/demo.zip",
                                __import__("hashlib").sha256(b"payload").hexdigest())
    fetch_tools.verify(good, b"payload", allow_unpinned=False)
    with pytest.raises(fetch_tools.ChecksumMismatch):
        fetch_tools.verify(good, b"tampered", allow_unpinned=False)
    unpinned = fetch_tools.Download("demo", "1.0", "https://example.invalid/demo.zip", None)
    with pytest.raises(fetch_tools.ChecksumMismatch, match="no recorded checksum"):
        fetch_tools.verify(unpinned, b"payload", allow_unpinned=False)
    for d in [*fetch_tools.WINDOWS, fetch_tools.LINUX_LIBJXL, fetch_tools.LINUX_FFMPEG]:
        assert d.url.startswith("https://") and (d.sha256 is None or len(d.sha256) == 64)


def test_every_shipped_tool_comes_with_its_license(monkeypatch, tmp_path):
    """A license the archive doesn't carry (gifsicle's Windows zip) is shipped from packaging/licenses."""
    import hashlib
    import zipfile

    sys.path.insert(0, str(SCRIPTS))
    import fetch_tools

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("gifsicle-1.95/gifsicle.exe", b"exe")      # no COPYING inside
    data = buf.getvalue()
    gifsicle = next(d for d in fetch_tools.WINDOWS if d.tool == "gifsicle")
    d = fetch_tools.Download("gifsicle", "1.95", "https://example.invalid/g.zip", hashlib.sha256(data).hexdigest(),
                             gifsicle.files, required=False)
    monkeypatch.setattr(fetch_tools, "download", lambda url: data)
    assert fetch_tools.fetch(d, tmp_path, force=True)
    license = (tmp_path / "LICENSE-gifsicle.txt").read_text()
    assert "GNU GENERAL PUBLIC LICENSE" in license and "Version 2" in license
    for d in fetch_tools.WINDOWS:          # every Windows tool brings a license file, from its archive or ours
        assert any(out and out.lstrip("?").startswith("LICENSE") for out in d.files.values()) or d.tool == "jpegli"


def test_weekly_report(monkeypatch):
    sys.path.insert(0, str(SCRIPTS))
    import check_updates

    monkeypatch.setattr(check_updates, "latest", lambda repo, pattern: "99.0.0")
    monkeypatch.setattr(check_updates, "audit_findings", lambda: [])
    body, attention = check_updates.report()
    assert attention and "upstream's newest is **99.0.0**" in body and "held back on purpose" in body
    monkeypatch.setattr(check_updates, "latest", lambda repo, pattern: "0.0.1")
    monkeypatch.setattr(check_updates.fetch_tools, "WINDOWS",
                        [d for d in check_updates.fetch_tools.WINDOWS if d.sha256])
    body, attention = check_updates.report()
    assert not attention                                     # nothing newer, nothing vulnerable: no issue


def test_a_tool_built_by_someone_else_is_compared_with_their_builds(monkeypatch):
    sys.path.insert(0, str(SCRIPTS))
    import urllib.request

    import check_updates

    page = (b'<a href="releases/gifsicle-1.95-win64.zip">1.95</a> <a href="releases/gifsicle-1.97-win64.zip">'
            b'1.97</a> <a href="releases/gifsicle-1.97-win32.zip">32-bit</a> <a href="gifsicle-1.98.tar.gz">src</a>')
    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout: io.BytesIO(page))
    url, pattern = check_updates.UPSTREAM["gifsicle"]
    assert not url.startswith("https://github.com/")
    assert check_updates.latest(url, pattern) == "1.97"     # the newest Windows build, not the newest source


def test_the_scoop_manifest_follows_a_release(tmp_path):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
    import update_scoop

    real = update_scoop.MANIFEST
    m = json.loads(real.read_text(encoding="utf-8"))
    assert m["version"] in m["architecture"]["64bit"]["url"] and m["extract_dir"] == "Wick"
    assert m["autoupdate"]["architecture"]["64bit"]["hash"]["url"] == "$baseurl/SHA256SUMS.txt"

    copy = tmp_path / "wick.json"
    copy.write_text(real.read_text(encoding="utf-8"), encoding="utf-8")
    sums = "11" * 32 + "  Wick-setup.exe\n" + "ab" * 32 + "  Wick-windows.zip\n"
    update_scoop.update("0.2.0", sums, copy)
    got = json.loads(copy.read_text(encoding="utf-8"))
    assert got["version"] == "0.2.0"
    assert got["architecture"]["64bit"] == {
        "url": "https://github.com/Lanntern/Wick/releases/download/v0.2.0/Wick-windows.zip", "hash": "ab" * 32}
    assert got["bin"] == m["bin"] and got["autoupdate"] == m["autoupdate"]       # everything else kept
    with pytest.raises(SystemExit):
        update_scoop.update("0.2.0", "11" * 32 + "  Wick-setup.exe\n", copy)  # no zip listed
    with pytest.raises(SystemExit):
        update_scoop.update("0.2; rm", sums, copy)


def test_package_manager_installs_are_recognised(tmp_path):
    scoop = tmp_path / "scoop"
    (scoop / "shims").mkdir(parents=True)
    exe = scoop / "apps" / "wick" / "current" / "Wick.exe"
    exe.parent.mkdir(parents=True)
    assert updates.install_source(str(exe)) == "scoop"
    assert updates.install_source(str(scoop / "apps" / "other" / "1.0" / "Wick.exe")) == ""

    installed = tmp_path / "Program Files" / "Wick"
    installed.mkdir(parents=True)
    assert updates.install_source(str(installed / "Wick.exe")) == ""          # the download page's installer
    (installed / "installed-by.txt").write_text("winget\r\n", encoding="utf-8")
    assert updates.install_source(str(installed / "Wick.exe")) == "winget"
    assert updates.PACKAGE_MANAGERS["winget"][1] == "winget upgrade Lanntern.Wick"
    assert updates.install_source() == ""                                       # running from source


def test_the_homebrew_cask_follows_a_release(tmp_path):
    import shutil

    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
    import update_cask

    cask = tmp_path / "wick.rb"
    shutil.copy(update_cask.CASK, cask)
    digest = "ab" * 32
    sums = f"{'cd' * 32}  Wick-windows.zip\n{digest}  Wick-macos-arm64.dmg\n"
    assert update_cask.update("v0.3.1", sums, cask)
    text = cask.read_text()
    assert 'version "0.3.1"' in text and f'sha256 "{digest}"' in text and "#{version}" in text
    assert not update_cask.update("0.3.2", f"{'cd' * 32}  Wick-windows.zip\n", cask)   # (no Mac image: unchanged)
    assert 'version "0.3.1"' in cask.read_text()


def test_a_mac_checks_certificates_against_the_system_roots(monkeypatch):
    """The packaged Mac app's Python has no trusted certificates of its own, so every https request failed and
    the update check said "No connection to GitHub". On a Mac the roots now come from the system keychain."""
    import ssl
    import urllib.error

    from wick import https

    paths = ssl.get_default_verify_paths()
    cafile = Path(paths.cafile or paths.openssl_cafile)
    pem = cafile.read_text(encoding="ascii") if cafile.is_file() else ""
    if "BEGIN CERTIFICATE" not in pem:
        pytest.skip("no system certificate file to borrow a root from")
    # (a Mac's cert.pem starts with notes before its first certificate)
    start, end = pem.index("-----BEGIN CERTIFICATE-----"), pem.index("-----END CERTIFICATE-----")
    first = pem[start:end + len("-----END CERTIFICATE-----")] + "\n"
    der = ssl.PEM_cert_to_DER_cert(first)
    monkeypatch.setattr(https, "keychain_pem", lambda: first)
    https.context.cache_clear()
    try:
        # (a context with no roots: as the packaged Mac app's Python starts)
        monkeypatch.setattr(https.ssl, "create_default_context", lambda: ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT))
        ctx = https.context("darwin")
        assert any(c == der for c in ctx.get_ca_certs(binary_form=True))
        assert not https.context("linux").get_ca_certs()                  # (elsewhere: the system's own list)
    finally:
        https.context.cache_clear()
    bad = urllib.error.URLError(ssl.SSLCertVerificationError(1, "certificate verify failed"))
    assert https.certificate_problem(bad) and not https.certificate_problem(urllib.error.URLError("no route"))
