"""Direct checks for workspace calendar boundaries and stored UTC instants."""

import os
import time
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from zoneinfo import ZoneInfo

from ascend import clock, worktime


class WorkspaceCalendarTests(TestCase):
    def test_blank_zone_uses_machine_default(self):
        for name in ("", "   "):
            with self.subTest(name=name):
                self.assertIsNone(worktime.workspace_zone(SimpleNamespace(timezone=name)))

    def test_unknown_zone_explains_how_to_fix_config(self):
        config = SimpleNamespace(timezone="Invalid/Nowhere")
        with self.assertRaisesRegex(
            worktime.TimeError, "Invalid/Nowhere.*ascend config set timezone NAME"
        ):
            worktime.workspace_zone(config)

    def test_workspace_date_before_local_midnight(self):
        config = SimpleNamespace(timezone="America/New_York")
        zone = worktime.workspace_zone(config)
        self.assertEqual(zone.key, config.timezone)
        instant = datetime(2024, 3, 11, 3, 30, tzinfo=UTC)
        self.assertEqual(worktime.local_date(instant, zone), date(2024, 3, 10))
        with patch.object(clock, "now", return_value=instant):
            self.assertEqual(worktime.today(config), date(2024, 3, 10))
            self.assertEqual(worktime.days_ago(1, config), "2024-03-09")

    def test_calendar_lookback_across_spring_forward(self):
        config = SimpleNamespace(timezone="America/New_York")
        # At 00:30 on March 11, subtracting 24 hours lands on March 9.
        instant = datetime(2024, 3, 11, 4, 30, tzinfo=UTC)
        with patch.object(clock, "now", return_value=instant):
            self.assertEqual(worktime.days_ago(1, config), "2024-03-10")

    def test_excessive_lookback_returns_minimum_date(self):
        config = SimpleNamespace(timezone="UTC")
        with patch.object(clock, "now", return_value=datetime(2024, 1, 1, tzinfo=UTC)):
            self.assertEqual(worktime.days_ago(1_000_000, config), "0001-01-01")


class SyncBoundaryTests(TestCase):
    def setUp(self):
        self.zone = ZoneInfo("America/New_York")

    def test_midnights_around_spring_forward(self):
        # The transition day lasts 23 hours between local midnights.
        for day, hour in ((10, 5), (11, 4)):
            with self.subTest(day=day):
                local_day = date(2024, 3, day)
                expected = datetime(2024, 3, day, hour, tzinfo=UTC).isoformat()
                start = worktime.day_start(local_day, self.zone)
                since = worktime.parse_since(local_day.isoformat(), self.zone)
                self.assertEqual(start.isoformat(), expected)
                self.assertEqual(since.isoformat(), expected)

    def test_since_uses_workspace_only_when_offset_is_absent(self):
        for text, expected in (
            ("2024-03-10T03:30:00", "2024-03-10T07:30:00+00:00"),
            ("2024-03-10T03:30:00+05:30", "2024-03-09T22:00:00+00:00"),
            ("2024-03-10T03:30:00Z", "2024-03-10T03:30:00+00:00"),
        ):
            with self.subTest(text=text):
                self.assertEqual(worktime.parse_since(text, self.zone).isoformat(), expected)

    def test_invalid_since_raises_time_error(self):
        with self.assertRaisesRegex(worktime.TimeError, "--since"):
            worktime.parse_since("2024-02-30", self.zone)


class StoredTimestampTests(TestCase):
    def test_iso_utc_converts_offset_across_midnight(self):
        moment = datetime.fromisoformat("2024-06-01T23:15:00-04:00")
        self.assertEqual(worktime.iso_utc(moment), "2024-06-02T03:15:00+00:00")
        self.assertIsNone(worktime.iso_utc(None))

    def test_parse_instant_returns_aware_utc(self):
        for text in ("2024-06-02 03:15:00", "2024-06-01T23:15:00-04:00", "2024-06-02T03:15:00Z"):
            with self.subTest(text=text):
                moment = worktime.parse_instant(text)
                self.assertEqual(moment, datetime(2024, 6, 2, 3, 15, tzinfo=UTC))
                self.assertEqual(moment.utcoffset(), timedelta(0))

    def test_offset_free_timestamp_on_non_utc_host(self):
        try:
            with patch.dict(os.environ, TZ="EST5"):
                time.tzset()
                moment = worktime.parse_instant("2024-06-02 03:15:00")
                self.assertEqual(moment, datetime(2024, 6, 2, 3, 15, tzinfo=UTC))
                self.assertEqual(moment.utcoffset(), timedelta(0))
        finally:
            time.tzset()

    def test_unreadable_timestamps_return_none(self):
        for text in (None, 42, "  ", "not a timestamp", "2024-02-30T12:00:00Z"):
            with self.subTest(text=text):
                self.assertIsNone(worktime.parse_instant(text))
