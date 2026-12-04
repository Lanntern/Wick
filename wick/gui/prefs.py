"""Reading the app's own settings (QSettings) with their types."""

from __future__ import annotations

from typing import TypeVar

from PySide6.QtCore import QSettings

T = TypeVar("T", bool, int, float, str)


def stored(qs: QSettings, key: str, default: T) -> T:
    """The setting ``key``, of the same type as ``default`` (a bool, int, float or str); ``default`` when it isn't
    set or can't be read as that type (an .ini file edited by hand, a value from an older version)."""
    kind = type(default)
    value = _as(qs.value(key), kind)
    return value if isinstance(value, kind) else default


def _as(raw: object, kind: type) -> object:
    """``raw`` as the registry, a plist or an .ini file gives it back (already typed, or text), turned into
    ``kind``; None when it can't be (Qt itself would quietly make an unreadable number 0)."""
    if raw is None or isinstance(raw, kind) and not (kind is int and isinstance(raw, bool)):
        return raw
    text = str(raw).strip()
    if kind is bool:
        return {"true": True, "1": True, "false": False, "0": False}.get(text.lower())
    try:
        return kind(text)
    except ValueError:
        return None
