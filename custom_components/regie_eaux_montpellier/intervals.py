"""Duration-aware metrics derived exclusively from local, dated readings."""

from __future__ import annotations

from datetime import timedelta, timezone
from itertools import pairwise
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .history import Reading

DAY = timedelta(days=1)


def _elapsed(a: Reading, b: Reading) -> timedelta:
    return b.measured_at.astimezone(timezone.utc) - a.measured_at.astimezone(timezone.utc)


def _usable(a: Reading, b: Reading) -> bool:
    return (
        b.volume_litres is not None
        and b.volume_litres >= 0
        and b.index_litres - a.index_litres == b.volume_litres
        and _elapsed(a, b) > timedelta(0)
    )


def inconsistent_count(rows: tuple[Reading, ...]) -> int:
    """Count known volumes that do not match successive meter readings."""
    return sum(
        1 for a, b in zip(rows, rows[1:])
        if b.volume_litres is not None and not _usable(a, b)
    )


def _duplicate_pairs(rows: tuple[Reading, ...]) -> set[tuple[Reading, Reading]]:
    """Identify positive volumes repeated on consecutive unchanged indexes."""
    return {
        (a, b)
        for a, b in pairwise(rows)
        if b.volume_litres is not None
        and b.volume_litres > 0
        and b.volume_litres == a.volume_litres
        and b.index_litres == a.index_litres
    }


def suspected_duplicate(
    rows: tuple[Reading, ...], known: tuple[Reading, ...] = ()
) -> bool:
    """Reject only new duplicate pairs, never block updates on a legacy pair."""
    found = _duplicate_pairs(rows)
    return bool(found and found.difference(_duplicate_pairs(known)))


def last_hours(rows: tuple[Reading, ...]) -> float | None:
    """Hours between two index readings, even if the volume is unavailable."""
    if len(rows) < 2:
        return None
    hours = _elapsed(rows[-2], rows[-1]).total_seconds() / 3600
    return hours if hours > 0 else None


def average_24h(rows: tuple[Reading, ...], days: int | None = None) -> float | None:
    """Average over elapsed time. Only interpolate at the start of a fixed window.

    A sliding window ends at the newest reading. It requires full coverage.
    The overall mean uses only intervals with a known, consistent volume.
    """
    if days is not None and days <= 0:
        raise ValueError("Window must be positive")
    window = days * DAY if days is not None else None
    covered = timedelta()
    total = 0.0
    for i in range(len(rows) - 1, 0, -1):
        a, b = rows[i - 1], rows[i]
        if not _usable(a, b):
            if window is not None:
                return None
            continue
        duration = _elapsed(a, b)
        assert b.volume_litres is not None
        if window is not None and covered + duration >= window:
            total += b.volume_litres * ((window - covered) / duration)
            covered = window
            break
        total += b.volume_litres
        covered += duration
    if not covered or (window is not None and covered < window):
        return None
    return total / (covered / DAY)


def high_consumption(rows: tuple[Reading, ...], threshold: int, per_day: bool) -> bool | None:
    """Compare before rounding, retaining the original raw-volume default."""
    if threshold == 0:
        return False
    if not rows or rows[-1].volume_litres is None:
        return None
    if not per_day:
        return rows[-1].volume_litres > threshold
    if len(rows) < 2 or not _usable(rows[-2], rows[-1]):
        return None
    duration = _elapsed(rows[-2], rows[-1])
    micros = (duration.days * 86400 + duration.seconds) * 1000000 + duration.microseconds
    return rows[-1].volume_litres * 86400000000 > threshold * micros
