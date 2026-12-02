from datetime import date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import pandas as pd

from stock_report.calendar import resolve_target
from stock_report.csv_store import CsvStore


class ScheduleTests(unittest.TestCase):
    @patch("stock_report.calendar.trading_calendar")
    @patch.dict("os.environ", {"SCHEDULED_FOR": "2026-11-27T09:15:00Z"})
    def test_scheduled_uses_actual_date_and_manual_uses_close_time(self, calendar):
        friday, monday = date(2026, 11, 27), date(2026, 11, 30)
        calendar.return_value = pd.DataFrame({
            "calendar_date": [friday, monday], "is_trading_day": [1, 1],
        })
        actual = datetime.fromisoformat("2026-11-30T06:15:00+08:00")
        self.assertEqual(resolve_target(actual, scheduled=True), monday)
        self.assertEqual(calendar.call_args.args[1], monday)
        self.assertEqual(resolve_target(actual), friday)
        self.assertEqual(resolve_target(actual.replace(hour=17)), monday)

    @patch("stock_report.calendar.trading_calendar")
    def test_scheduled_daily_skips_non_trading_days(self, calendar):
        calendar.return_value = pd.DataFrame({
            "calendar_date": [date(2026, 11, 27), date(2026, 11, 28)],
            "is_trading_day": [1, 0],
        })
        actual = datetime.fromisoformat("2026-11-28T04:00:00+08:00")
        self.assertIsNone(resolve_target(actual, scheduled=True))

    def test_csv_update_keeps_newer_rows(self):
        friday, monday = date(2026, 11, 27), date(2026, 11, 30)
        with TemporaryDirectory() as directory:
            store = CsvStore(Path(directory) / "data.csv", "date", ("date", "value"))
            store.sync(pd.DataFrame({"date": [monday], "value": [2]}),
                       start=friday, end=monday, expected_dates=[monday], derive=lambda frame: frame)
            result = store.sync(pd.DataFrame({"date": [friday], "value": [1]}),
                                start=friday, end=friday, expected_dates=[friday],
                                derive=lambda frame: frame, preserve_newer=True)
            self.assertEqual(result["date"].dt.date.tolist(), [friday, monday])
