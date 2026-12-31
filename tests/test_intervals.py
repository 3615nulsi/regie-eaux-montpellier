"""Offline regression tests using synthetic water readings only."""

from datetime import datetime, timedelta, timezone
from unittest import TestCase

from custom_components.regie_eaux_montpellier.history import Reading, PARIS
from custom_components.regie_eaux_montpellier.intervals import (
    average_24h, high_consumption, inconsistent_count, last_hours, suspected_duplicate,
)

START = datetime(2026, 1, 1, tzinfo=timezone.utc)


def meter(hour, index, volume):
    return Reading(START + timedelta(hours=hour), index, volume)


class IntervalTests(TestCase):
    def setUp(self):
        self.rows = (meter(0, 0, None), meter(12, 300, 300), meter(72, 1500, 1200))

    def test_weighted(self):
        self.assertEqual(average_24h(self.rows), 500)
        self.assertEqual(last_hours(self.rows), 60)
        self.assertEqual(average_24h(self.rows[-2:]), 480)

    def test_raw_and_normalized(self):
        self.assertTrue(high_consumption(self.rows, 1000, False))
        self.assertFalse(high_consumption(self.rows, 1000, True))
        self.assertTrue(high_consumption(self.rows[:2], 500, True))
        self.assertFalse(high_consumption(self.rows[:2], 500, False))

    def test_strict_threshold_and_disabled(self):
        self.assertFalse(high_consumption(self.rows, 480, True))
        self.assertTrue(high_consumption(self.rows, 479, True))
        self.assertFalse(high_consumption(self.rows, 1200, False))
        self.assertFalse(high_consumption((), 0, True))

    def test_missing_baseline(self):
        self.assertIsNone(average_24h(()))
        self.assertIsNone(average_24h(self.rows[-1:]))
        self.assertIsNone(last_hours(self.rows[-1:]))
        self.assertIsNone(high_consumption(self.rows[-1:], 30, True))
        self.assertTrue(high_consumption(self.rows[-1:], 30, False))

    def test_zero_is_valid(self):
        rows = (meter(0, 10, None), meter(24, 10, 0), meter(48, 10, 0))
        self.assertEqual(average_24h(rows), 0)
        self.assertFalse(suspected_duplicate(rows))
        self.assertFalse(high_consumption(rows, 1, True))

    def test_partial_window(self):
        self.assertIsNone(average_24h(self.rows, 7))
        self.assertEqual(average_24h(self.rows, 2), 480)
        self.assertEqual(average_24h(self.rows, 3), 500)

    def test_window_interpolation(self):
        rows = (meter(0, 0, None), meter(48, 200, 200), meter(192, 2000, 1800))
        self.assertAlmostEqual(average_24h(rows, 7), 1900 / 7)
        self.assertIsNone(average_24h(rows, 30))
        self.assertEqual(average_24h((meter(0, 1, None), meter(720, 3001, 3000)), 30), 100)

    def test_missing_volume(self):
        rows = self.rows + (meter(96, 1800, None),)
        self.assertEqual(average_24h(rows), 500)
        self.assertIsNone(average_24h(rows, 2))
        self.assertIsNone(high_consumption(rows, 5, True))
        self.assertIsNone(high_consumption(rows, 5, False))

    def test_shift_duplicate(self):
        rows = self.rows + (meter(73, 1500, 1200),)
        self.assertTrue(suspected_duplicate(rows))
        self.assertEqual(inconsistent_count(rows), 1)
        self.assertFalse(suspected_duplicate(self.rows + (meter(73, 2700, 1200),)))

    def test_meter_reset(self):
        rows = self.rows + (meter(96, 5, 5),)
        self.assertIsNone(average_24h(rows, 1))
        self.assertEqual(average_24h(rows), 500)
        self.assertIsNone(high_consumption(rows, 20, True))
        self.assertEqual(inconsistent_count(rows), 1)

    def test_paris_clock_change(self):
        for month, day, expected in [(3, 29, 23), (10, 25, 25)]:
            start = datetime(2026, month, day, tzinfo=PARIS)
            rows = (Reading(start, 0, None), Reading(start + timedelta(days=1), 230, 230))
            self.assertEqual(last_hours(rows), expected)
            self.assertAlmostEqual(average_24h(rows), 230 * 24 / expected)

    def test_same_timestamp(self):
        rows = (meter(2, 0, None), meter(2, 4, 4))
        self.assertIsNone(last_hours(rows))
        self.assertIsNone(high_consumption(rows, 500, True))
        self.assertIsNone(average_24h(rows))

    def test_existing_duplicate_does_not_block_upgrade(self):
        old = self.rows + (meter(73, 1500, 1200),)
        updated = old + (meter(97, 1750, 250),)
        self.assertFalse(suspected_duplicate(updated, old))
        self.assertEqual(inconsistent_count(updated), 1)
        self.assertTrue(suspected_duplicate(updated + (meter(98, 1750, 250),), old))

    def test_backfilled_duplicate_and_correction(self):
        inserted = self.rows[:2] + (meter(71, 1500, 1200),) + self.rows[2:]
        self.assertTrue(suspected_duplicate(inserted, self.rows))
        corrected = inserted[:-1] + (meter(72, 1500, 0),)
        self.assertFalse(suspected_duplicate(corrected, inserted))
