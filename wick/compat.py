"""Which programs can open the formats we write, so nobody converts photos into files they can't view."""

from __future__ import annotations

import glob
import os
import platform
import sys

from .detected import detected

# What JPEG XL gains and costs, said once (the options, the confirmation).
JXL_TRADEOFF = ("JPEG XL files are smaller than JPEGs at the same quality, but take longer to open and to make, and "
                "many websites and chat apps don't accept them yet.")
MAC_JXL_MAJOR = 14          # macOS Sonoma: Preview, Photos and Finder show JPEG XL


@detected
def jxl_viewable_here() -> bool | None:
    """Can this computer show JPEG XL files in its own photo viewer and file thumbnails?
    True / False, or None when it can't be told."""
    if sys.platform == "darwin":
        return mac_shows_jxl(platform.mac_ver()[0])
    if sys.platform == "win32":
        try:
            import winreg

            # Windows Imaging Component decoders: Photos and Explorer thumbnails use these. Microsoft's
            # "JPEG XL Image Extension" (Store) registers one.
            root = r"CLSID\{7ED96837-96F0-4812-B211-F13C24117ED3}\Instance"
            with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, root) as key:
                for i in range(winreg.QueryInfoKey(key)[0]):
                    try:
                        with winreg.OpenKey(key, winreg.EnumKey(key, i)) as dec:
                            name = str(winreg.QueryValueEx(dec, "FriendlyName")[0])
                    except OSError:
                        continue
                    if "jpeg xl" in name.lower() or "jxl" in name.lower():
                        return True
            return False
        except OSError:
            return None
    # Linux desktops: a gdk-pixbuf loader (GNOME, Xfce...) or a Qt image plugin (KDE).
    patterns = ["/usr/lib*/gdk-pixbuf-2.0/*/loaders/*jxl*", "/usr/lib/*/gdk-pixbuf-2.0/*/loaders/*jxl*",
                "/usr/lib*/qt*/plugins/imageformats/*jxl*", "/usr/lib/*/qt*/plugins/imageformats/*jxl*"]
    if any(glob.glob(p) for p in patterns):
        return True
    return False if os.path.isdir("/usr/lib") else None


def mac_shows_jxl(version: str) -> bool | None:
    """Whether macOS ``version`` ("14.5") shows JPEG XL in Preview, Photos and Finder (None: unknown)."""
    major = version.split(".")[0]
    return int(major) >= MAC_JXL_MAJOR if major.isdigit() else None


def jxl_note() -> str:
    """One paragraph for the options and the confirmation."""
    here = jxl_viewable_here()
    if sys.platform == "win32":
        pc = ("This PC can show them." if here else
              "To see them in Photos and in thumbnails, get Microsoft's free “JPEG XL Image Extension” from the "
              "Microsoft Store." if here is False else "")
    elif sys.platform == "darwin":
        pc = ("This Mac shows them." if here else
              "This Mac can't show them: Preview and Finder do from macOS 14." if here is False else "")
    else:
        pc = ("This computer's image viewer can show them." if here else
              "This computer's image viewer may not show them (install libjxl's image loader)." if here is False
              else "")
    return " ".join(x for x in (JXL_TRADEOFF, pc, "JPEGs converted losslessly can be turned back into the exact "
                                                   "original (History).") if x)


__all__ = ["jxl_viewable_here", "jxl_note", "mac_shows_jxl", "JXL_TRADEOFF"]
