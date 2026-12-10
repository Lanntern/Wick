"""Wick: one place for real disk savings.

Copyright (C) 2026 Lanntern. Licensed under the GNU General Public License, version 3 only (see LICENSE).

Converts images (JPEG/PNG -> JPEG XL or WebP) and videos (-> AV1 or HEVC)
using well-known command-line encoders, verifies every result, and only then
replaces the original (which goes to the Recycle Bin / Trash so it can be
undone).
"""

import sys

__version__ = "0.3.0"
APP_NAME = "Wick"
IS_WINDOWS = sys.platform == "win32"     # (the one place each system is named: import these)
IS_MAC = sys.platform == "darwin"
FORMER_NAMES = ("Compressor",)   # earlier names: settings and History are carried over from them once
DESCRIPTION = "Shrink photos, videos and music safely: every result verified, every change undoable."
