"""When a job may work (wick/when.py)."""

import pytest

from wick import when


@pytest.mark.parametrize(("hour", "start", "end", "expected"), [
    (23, 23, 7, True), (3, 23, 7, True), (6, 23, 7, True), (7, 23, 7, False), (12, 23, 7, False), (22, 23, 7, False),
    (2, 1, 5, True), (5, 1, 5, False), (0, 1, 5, False), (15, 9, 9, True)])
def test_the_night_can_cross_midnight(hour, start, end, expected):
    assert when.in_hours(hour, start, end) is expected


def test_why_a_job_waits():
    assert when.waiting(when.NOW, 0, 12) == ""
    assert "away for 5 minutes" in when.waiting(when.AWAY, 10, 12) and when.waiting(when.AWAY, 301, 12) == ""
    assert "11 PM" in when.waiting(when.NIGHT, 999, 12) and when.waiting(when.NIGHT, 0, 2) == ""
    assert [when.clock(h) for h in (0, 1, 12, 13, 23)] == ["12 AM", "1 AM", "12 PM", "1 PM", "11 PM"]
