"""Parse and aggregate Montpellier meter readings in whole litres."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, DecimalException
from zoneinfo import ZoneInfo

from .intervals import average_24h

PARIS = ZoneInfo("Europe/Paris")
UTC = timezone.utc


class InvalidReadings(ValueError):
    """The response is not a recognised batch of meter readings."""


@dataclass(frozen=True)
class Reading:
    """A meter index and an optional volume for the interval ending here."""

    measured_at: datetime
    index_litres: int
    volume_litres: int | None

    @property
    def day(self) -> date:
        """Return the date at the meter."""
        return self.measured_at.astimezone(PARIS).date()


def _whole_litres(value: object, scale: int = 1) -> int:
    if type(value) not in (str, int, float, Decimal):
        raise InvalidReadings("Unexpected numeric field")
    try:
        number = Decimal(str(value)) * scale
    except DecimalException:
        raise InvalidReadings("Invalid numeric field") from None
    if not number.is_finite() or not 0 <= number <= 10**15:
        raise InvalidReadings("Invalid numeric field")
    if number != number.to_integral_value():
        raise InvalidReadings("Expected whole litres")
    return int(number)


def _measurement_time(value: object) -> datetime:
    if not isinstance(value, str):
        raise InvalidReadings("Missing reading date")
    try:
        iso_date = value[:-1] + "+00:00" if value.endswith("Z") else value
        parsed = datetime.fromisoformat(iso_date)
    except ValueError:
        raise InvalidReadings("Invalid reading date") from None
    if parsed.utcoffset() is None:
        raise InvalidReadings("Reading date has no UTC offset")
    return parsed.astimezone(UTC)


def _volume(row: dict) -> int | None:
    litres = row.get("volumeConsoEnLitres")
    cubic_metres = row.get("volumeConsoEnM3")
    if litres is not None:
        return _whole_litres(litres)
    if cubic_metres is not None:
        return _whole_litres(cubic_metres, scale=1000)
    return None


def parse_readings(payload: object, contract: str) -> tuple[Reading, ...]:
    """Validate and normalise the portal response, rejecting mixed contracts."""
    if not isinstance(payload, dict) or not isinstance(rows := payload.get("resultats"), list):
        raise InvalidReadings("Missing results list")
    count = payload.get("nbTotalResultats", len(rows))
    if type(count) is not int or count < len(rows):
        raise InvalidReadings("Invalid results count")
    if count > len(rows):
        raise InvalidReadings("Results are paginated")

    by_time: dict[datetime, Reading] = {}
    for row in rows:
        if not isinstance(row, dict) or str(row.get("numeroContratAbonnement")) != contract:
            raise InvalidReadings("Unexpected contract in results")
        instant = _measurement_time(row.get("dateReleve"))
        reading = Reading(instant, _whole_litres(row.get("valeurIndex")), _volume(row))
        if instant in by_time and by_time[instant] != reading:
            raise InvalidReadings("Conflicting readings at the same time")
        by_time[instant] = reading

    return tuple(by_time[instant] for instant in sorted(by_time))


def merge_readings(
    known: tuple[Reading, ...], returned: tuple[Reading, ...]
) -> tuple[Reading, ...]:
    """Merge rolling readings without discarding previously reported volumes."""
    by_time = {reading.measured_at: reading for reading in known}
    for reading in returned:
        prior = by_time.get(reading.measured_at)
        if prior is not None and reading.volume_litres is None:
            reading = replace(reading, volume_litres=prior.volume_litres)
        by_time[reading.measured_at] = reading
    return tuple(by_time[instant] for instant in sorted(by_time))


def encode_history(readings: tuple[Reading, ...]) -> dict:
    """Serialise only the data required to rebuild historical statistics."""
    return {
        "readings": [
            [r.measured_at.isoformat(), r.index_litres, r.volume_litres] for r in readings
        ]
    }


def decode_history(data: dict) -> tuple[Reading, ...]:
    """Restore stored readings with canonical UTC timestamps."""
    return tuple(
        Reading(_measurement_time(instant), index, volume)
        for instant, index, volume in data["readings"]
    )


def spread_missing_days(readings: tuple[Reading, ...]) -> tuple[Reading, ...]:
    """Share a volume covering several Paris days evenly over those days.

    When the portal skips a day, the next reading carries the consumption of
    every day since the previous one. The added readings are estimates placed
    at the same Paris wall-clock time on each skipped day; they are only used
    for totals and statistics, never stored. A reading published later for a
    skipped day replaces the estimate, because the gap then no longer exists.
    """
    result: list[Reading] = []
    previous: Reading | None = None
    for reading in readings:
        days = (reading.day - previous.day).days if previous is not None else 0
        if previous is None or reading.volume_litres is None or days < 2:
            result.append(reading)
            previous = reading
            continue

        share, remainder = divmod(reading.volume_litres, days)
        local = reading.measured_at.astimezone(PARIS)
        index = previous.index_litres
        for days_before in range(days - 1, 0, -1):
            index += share
            instant = (local - timedelta(days=days_before)).astimezone(UTC)
            result.append(Reading(instant, index, share))
        result.append(replace(reading, volume_litres=share + remainder))
        previous = reading
    return tuple(result)


@dataclass(frozen=True)
class Summary:
    """Volumes grouped by the Paris dates on which readings were measured."""

    average_litres: float | None
    month_m3: float | None
    year_m3: float | None


def summarize(readings: tuple[Reading, ...], today: date) -> Summary:
    """Keep calendar totals by reading date and average over elapsed time."""
    by_day: dict[date, int] = defaultdict(int)
    for reading in readings:
        if reading.volume_litres is not None:
            by_day[reading.day] += reading.volume_litres

    monthly = [
        litres
        for day, litres in by_day.items()
        if day.year == today.year and day.month == today.month
    ]
    yearly = [litres for day, litres in by_day.items() if day.year == today.year]
    return Summary(
        average_24h(readings),
        sum(monthly) / 1000 if monthly else None,
        sum(yearly) / 1000 if yearly else None,
    )


@dataclass(frozen=True)
class HourlyTotal:
    """An external-statistics point with a cumulative consumption in litres."""

    start: datetime
    total_litres: int


def hourly_totals(readings: tuple[Reading, ...]) -> list[HourlyTotal]:
    """Put each reported interval at its measurement hour, seeding the prior hour."""
    by_hour: dict[datetime, int] = defaultdict(int)
    for reading in readings:
        if reading.volume_litres is None:
            continue
        hour = reading.measured_at.replace(minute=0, second=0, microsecond=0)
        by_hour.setdefault(hour - timedelta(hours=1), 0)
        by_hour[hour] += reading.volume_litres

    result = []
    total = 0
    for hour in sorted(by_hour):
        total += by_hour[hour]
        result.append(HourlyTotal(hour, total))
    return result


def history_overview(readings: tuple[Reading, ...], now: datetime) -> dict[str, int | None]:
    """Describe the cached history for diagnostics without dates or volumes."""
    if not readings:
        return {
            "readings": 0,
            "readings_with_volume": 0,
            "history_span_days": None,
            "latest_reading_age_hours": None,
        }
    first, latest = readings[0], readings[-1]
    return {
        "readings": len(readings),
        "readings_with_volume": sum(r.volume_litres is not None for r in readings),
        "history_span_days": (latest.day - first.day).days,
        "latest_reading_age_hours": max(
            0, int((now - latest.measured_at).total_seconds() // 3600)
        ),
    }


def reading_kind(payload: object, latest: Reading, contract: str) -> str | None:
    """Only accept unambiguous labels from the right date and contract."""
    if not isinstance(payload, dict) or not isinstance(payload.get("consommations"), list):
        return None
    labels = {"reel": "actual", "réel": "actual", "estime": "estimated", "estimé": "estimated"}
    matches = []
    exact = []
    for row in payload["consommations"]:
        if not isinstance(row, dict):
            return None
        for key in ("numeroContrat", "numeroContratAbonnement"):
            if key in row and str(row[key]) != contract:
                return None
        raw = row.get("dateReleve")
        if not isinstance(raw, str):
            return None
        try:
            stamp = datetime.fromisoformat(raw)
        except ValueError:
            return None
        local = stamp.astimezone(PARIS) if stamp.tzinfo else stamp.replace(tzinfo=PARIS)
        if local.date() != latest.day or row.get("valeurIndex") is None:
            continue
        if _whole_litres(row["valeurIndex"]) != latest.index_litres:
            continue
        label = labels.get(str(row.get("typeAgregat")).strip().casefold())
        matches.append(label)
        if stamp.tzinfo and stamp.astimezone(UTC) == latest.measured_at:
            exact.append(label)
    # A daily chart may label the day at midnight instead of the meter time.
    candidates = exact or matches
    return candidates[0] if len(candidates) == 1 else None
