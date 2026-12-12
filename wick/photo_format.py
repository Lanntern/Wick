"""JPEG XL or WebP: the question asked the first time pictures are compressed, and what each answer sets. Only fills
in the defaults: the format and its modes stay in the compression options to change any time.
"""

from __future__ import annotations

from dataclasses import dataclass

from .settings import Settings


@dataclass(frozen=True)
class Choice:
    key: str
    title: str
    about: str
    jpeg_mode: str          # WebP can't hold a JPEG losslessly: its photos are re-saved
    png_mode: str


CHOICES = (
    Choice("jxl", "JPEG XL: smallest files",
           "JPEGs become about 20% smaller with every pixel kept, and can be turned back into the exact original. "
           "Slower to open, and many websites, chat apps and photo viewers can't open them yet.",
           "lossless", "lossless"),
    Choice("webp", "WebP: opens everywhere",
           "Browsers, phones, Windows, macOS and chat apps all open it, and it's quick to open. Files are a bit "
           "larger than JPEG XL, and photos are re-saved: they look the same but aren't bit-for-bit the original.",
           "lossy", "lossless"),
)
BY_KEY = {c.key: c for c in CHOICES}

# What the two compare on (shown side by side): (what, JPEG XL, WebP).
COMPARISON = (
    ("File size", "Smallest", "Small"),
    ("Opening a picture", "Slower", "Fast"),
    ("Opens in", "Few apps yet", "Almost everything"),
    ("JPEG photos", "Exact original kept", "Re-saved, look the same"),
)

KEYS = ("image_format", "jpeg_mode", "png_mode")     # what an answer sets (presets that leave the choice alone skip these)


def apply(key: str, s: Settings) -> Settings:
    """``s`` with this answer's picture format (everything else unchanged)."""
    c = BY_KEY.get(key, BY_KEY["jxl"])
    s.image_format, s.jpeg_mode, s.png_mode = c.key, c.jpeg_mode, c.png_mode
    s.validate()
    return s


def worth_asking(s: Settings) -> bool:
    """Only while the format is one of the two: someone who chose another (Keep, AVIF) already decided."""
    return s.image_format in BY_KEY


def suggest(viewable_here: bool | None) -> str:
    """JPEG XL where this computer's photo viewer shows it, else WebP (photos nobody can open aren't smaller files,
    they're a problem)."""
    return "jxl" if viewable_here else "webp"


__all__ = ["CHOICES", "COMPARISON", "KEYS", "Choice", "apply", "suggest", "worth_asking"]
