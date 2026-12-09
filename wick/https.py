"""Opening https:// addresses with certificates checked against the system's trusted roots.

On a Mac the app's own Python has no list of trusted certificates (python.org's installer adds one with "Install
Certificates.command"; a packaged app has nothing), so every https request failed its certificate check, and the
update check said "No connection to GitHub". There, the roots come from macOS's own keychain of system roots
(what Safari trusts), read once with the ``security`` tool. Windows and Linux Python already use the system's.
"""

from __future__ import annotations

import functools
import ssl
import subprocess
import sys
from typing import Any

SYSTEM_ROOTS = "/System/Library/Keychains/SystemRootCertificates.keychain"


def keychain_pem() -> str:
    """macOS's trusted root certificates, as PEM text ("" if they couldn't be read)."""
    try:
        return subprocess.run(["/usr/bin/security", "find-certificate", "-a", "-p", SYSTEM_ROOTS],
                              capture_output=True, text=True, timeout=30).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


@functools.cache
def context(platform: str = sys.platform) -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    if platform == "darwin":
        pem = keychain_pem()
        if pem:
            ctx.load_verify_locations(cadata=pem)
    return ctx


def open_url(request: Any, timeout: float) -> Any:
    """urllib.request.urlopen, with the certificates checked as above."""
    import urllib.request

    return urllib.request.urlopen(request, timeout=timeout, context=context())  # noqa: S310 - callers pass https only


def certificate_problem(e: BaseException) -> bool:
    """Whether a failed request failed its certificate check (rather than having no connection)."""
    reason = getattr(e, "reason", e)
    return isinstance(reason, ssl.SSLCertVerificationError)


__all__ = ["context", "open_url", "certificate_problem", "keychain_pem"]
