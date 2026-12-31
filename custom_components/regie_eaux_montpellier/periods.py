"""Local reporting periods, without creating any additional Recorder statistics."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from .history import PARIS, Reading
from .intervals import _usable
from .tariffs import Tariff, estimate_costs


@dataclass(frozen=True)
class Periods:
    previous_m3: float | None = None
    month_eur: Decimal | None = None
    year_eur: Decimal | None = None
    change_pct: float | None = None
    comparison_hours: float | None = None
    previous_partial: bool = True


def _midnight(day: date) -> datetime:
    return datetime.combine(day, datetime.min.time(), PARIS).astimezone(timezone.utc)


def _volume(rows: tuple[Reading, ...], start: datetime, end: datetime) -> float | None:
    """Prorate only intervals intersecting a boundary. Require complete coverage."""
    if not rows or start >= end or rows[0].measured_at > start or rows[-1].measured_at < end:
        return None
    total = 0.0
    for a, b in zip(rows, rows[1:]):
        if b.measured_at <= start:
            continue
        if a.measured_at >= end:
            break
        if not _usable(a, b):
            return None
        assert b.volume_litres is not None
        duration = b.measured_at - a.measured_at
        overlap = min(b.measured_at, end) - max(a.measured_at, start)
        total += b.volume_litres * (overlap / duration)
    return total


def periods(rows: tuple[Reading, ...], today: date, tariffs: tuple[Tariff, ...]) -> Periods:
    """Use published dates for totals, matched elapsed time for the comparison."""
    first = today.replace(day=1)
    previous = (first - timedelta(days=1)).replace(day=1)
    prev_start, start = _midnight(previous), _midnight(first)
    previous_litres = [
        r.volume_litres for r in rows
        if previous <= r.day < first and r.volume_litres is not None
    ]
    year_eur = month_eur = None
    prior = Decimal(0)
    # Reuse the exact Energy cost model, including historical tariff changes.
    for point in estimate_costs(rows, tariffs):
        change = point.total_eur - prior
        prior = point.total_eur
        day = point.start.astimezone(PARIS).date()
        if day.year == today.year and day <= today:
            year_eur = (year_eur or Decimal(0)) + change
            if day >= first:
                month_eur = (month_eur or Decimal(0)) + change
    # Reference points are not readings. A period without priced volumes is unknown.
    priced = [r.day for r in rows if tariffs and r.volume_litres is not None
              and tariffs[0].effective_from <= r.day <= today and r.day.year == today.year]
    if not priced:
        year_eur = month_eur = None
    elif priced[-1] < first:
        month_eur = None

    pct = hours = None
    if rows and first <= rows[-1].day <= today:
        span = min(rows[-1].measured_at - start, start - prev_start)
        current = _volume(rows, start, start + span)
        past = _volume(rows, prev_start, prev_start + span)
        if current is not None and past is not None and past > 0:
            pct = (current - past) * 100 / past
            hours = span.total_seconds() / 3600
    return Periods(
        previous_m3=sum(previous_litres) / 1000 if previous_litres else None,
        month_eur=month_eur,
        year_eur=year_eur,
        change_pct=pct,
        comparison_hours=hours,
        previous_partial=_volume(rows, prev_start, start) is None,
    )
