"""Regression tests for the reporting periods and the existing tariff history."""

from datetime import date, datetime, timezone
from decimal import Decimal
from unittest import TestCase

from custom_components.regie_eaux_montpellier.history import PARIS, Reading
from custom_components.regie_eaux_montpellier.periods import Periods, periods
from custom_components.regie_eaux_montpellier.tariffs import Tariff


def row(day, index, volume, hour=0):
    local = datetime.fromisoformat(day).replace(hour=hour, tzinfo=PARIS)
    return Reading(local.astimezone(timezone.utc), index, volume)


class CalendarTests(TestCase):
    def setUp(self):
        self.today = date(2026, 2, 3)
        self.rows = (
            row("2025-12-31", 0, None),
            row("2026-01-01", 100, 100),
            row("2026-01-03", 500, 400),
            row("2026-02-01", 2500, 2000),
            row("2026-02-03", 3100, 600),
        )
        self.rates = (
            Tariff(date(2026, 1, 1), Decimal("2.50")),
            Tariff(date(2026, 2, 2), Decimal("4.00")),
        )

    def test_empty(self):
        self.assertEqual(periods((), self.today, ()), Periods())

    def test_date_totals_and_exact_comparison(self):
        result = periods(self.rows, self.today, self.rates)
        self.assertEqual(result.previous_m3, 0.5)
        self.assertFalse(result.previous_partial)
        self.assertEqual(result.change_pct, 50)
        self.assertEqual(result.comparison_hours, 48)
        self.assertEqual(result.month_eur, Decimal("7.40"))
        self.assertEqual(result.year_eur, Decimal("8.65"))

    def test_costs_disabled(self):
        result = periods(self.rows, self.today, ())
        self.assertIsNone(result.month_eur)
        self.assertIsNone(result.year_eur)
        self.assertEqual(result.change_pct, 50)

    def test_cutoff_mid_month(self):
        result = periods(self.rows[2:], self.today, self.rates)
        self.assertEqual(result.previous_m3, 0.4)
        self.assertTrue(result.previous_partial)
        self.assertIsNone(result.change_pct)

    def test_no_division_by_zero(self):
        rows = (row("2026-01-01", 10, None), row("2026-02-01", 10, 0),
                row("2026-02-03", 300, 290))
        self.assertIsNone(periods(rows, self.today, ()).change_pct)

    def test_no_comparison_with_unverified_volume(self):
        rows = self.rows[:-1] + (row("2026-02-03", 3100, 700),)
        self.assertIsNone(periods(rows, self.today, self.rates).change_pct)

    def test_free_rate_and_future_rate(self):
        rates = (Tariff(date(2026, 2, 1), Decimal(0)),)
        self.assertEqual(periods(self.rows, self.today, rates).month_eur, 0)
        future = (Tariff(date(2026, 3, 1), Decimal(4)),)
        self.assertIsNone(periods(self.rows, self.today, future).year_eur)

    def test_january_transition(self):
        rows = (row("2025-12-01", 1, None), row("2025-12-11", 201, 200),
                row("2026-01-01", 301, 100), row("2026-01-11", 401, 100))
        data = periods(rows, date(2026, 1, 11), self.rates)
        self.assertEqual(data.previous_m3, 0.2)
        self.assertEqual(data.change_pct, -50)
        self.assertEqual(data.year_eur, Decimal("0.5"))

    def test_shorter_month(self):
        rows = (row("2026-02-01", 0, None), row("2026-03-01", 280, 280),
                row("2026-03-29", 560, 280), row("2026-03-31", 607, 47))
        data = periods(rows, date(2026, 3, 31), ())
        self.assertEqual(data.comparison_hours, 28 * 24)
        self.assertEqual(data.change_pct, 0)

    def test_summer_time(self):
        rows = (row("2026-03-01", 0, None), row("2026-04-01", 743, 743),
                row("2026-04-02", 767, 24))
        data = periods(rows, date(2026, 4, 2), ())
        self.assertAlmostEqual(data.change_pct, 0)
        self.assertEqual(data.comparison_hours, 24)

    def test_initial_empty_month(self):
        data = periods(self.rows[:3], self.today, self.rates)
        self.assertIsNone(data.month_eur)
        self.assertIsNone(data.change_pct)
        self.assertEqual(data.year_eur, Decimal("1.25"))

    def test_unmeasured_boundary(self):
        rows = (row("2026-01-01", 0, None), row("2026-01-31", 300, 300),
                row("2026-02-02", 340, 40))
        result = periods(rows, self.today, ())
        self.assertEqual(result.comparison_hours, 24)
        self.assertAlmostEqual(result.change_pct, 100)
