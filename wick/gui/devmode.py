"""Developer settings: hidden unless switched on, either by starting with WICK_DEV=1 or by clicking the
version line in About seven times (click it seven more times to hide them again)."""

from __future__ import annotations

import os
import sys

from . import style
from .prefs import stored

KEY = "dev/enabled"
CLICKS = 7


def enabled(qs) -> bool:
    return os.environ.get("WICK_DEV", "") not in ("", "0") or stored(qs, KEY, False)


def toggle(qs) -> bool:
    """Flip the remembered switch; returns whether developer settings are now on."""
    qs.setValue(KEY, not stored(qs, KEY, False))
    return enabled(qs)


def apply(qs) -> None:
    """Apply the developer settings at start-up."""

    # Windows' own icons (Segoe Fluent / MDL2) by default on Windows; the app's drawn icons elsewhere, or when
    # turned off in the developer settings.
    style.use_fluent_icons(stored(qs, "dev/fluent_icons", fluent_default()))


def fluent_default() -> bool:
    return sys.platform == "win32"


__all__ = ["enabled", "toggle", "apply", "CLICKS"]
