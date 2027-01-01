"""When a job may work: right away, only while nobody uses the computer, or only at night."""

from __future__ import annotations

NOW, AWAY, NIGHT = "now", "away", "night"
AWAY_SECONDS = 300          # no keyboard or mouse input for this long: away
NIGHT_START, NIGHT_END = 23, 7


def clock(hour: int) -> str:
    return f"{hour % 12 or 12} {'AM' if hour % 24 < 12 else 'PM'}"


def in_hours(hour: int, start: int, end: int) -> bool:
    """Is ``hour`` from ``start`` up to ``end``, which may be the next morning? (The same twice: all day.)"""
    return start <= hour < end if start < end else hour >= start or hour < end


def waiting(choice: str, idle_seconds: float, hour: int, start: int = NIGHT_START, end: int = NIGHT_END) -> str:
    """Why a job must wait now, in words; "" when it may work."""
    if choice == AWAY and idle_seconds < AWAY_SECONDS:
        return f"Waiting until you've been away for {AWAY_SECONDS // 60} minutes. Press Resume to start now."
    if choice == NIGHT and not in_hours(hour, start, end):
        return f"Waiting until {clock(start)}. Press Resume to start now."
    return ""


__all__ = ["NOW", "AWAY", "NIGHT", "AWAY_SECONDS", "NIGHT_START", "NIGHT_END", "clock", "in_hours", "waiting"]
