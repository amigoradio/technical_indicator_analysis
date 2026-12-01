from datetime import date, datetime
from io import BytesIO
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

import pandas as pd

from stock_report.calendar import resolve_target
from stock_report.charge import main as update_charge
from stock_report.csv_store import CsvStore
from stock_report.schedule import main as resolve_schedule, planned_time


class ScheduleTests(unittest.TestCase):
    def test_daily_cron_recovers_friday_from_delayed_creation(self):
        created = datetime.fromisoformat("2026-11-27T19:24:12Z")
        self.assertEqual(planned_time("15 9 * * 1-5", created),
                         datetime.fromisoformat("2026-11-27T09:15:00Z"))
        created = datetime.fromisoformat("2026-11-28T06:00:00Z")
        self.assertEqual(planned_time("15 8 * * 1-5", created),
                         datetime.fromisoformat("2026-11-27T08:15:00Z"))

    def test_weekly_cron_recovers_friday_from_delayed_creation(self):
        created = datetime.fromisoformat("2026-11-30T12:00:00Z")
        self.assertEqual(planned_time("0 12 * * 5", created),
                         datetime.fromisoformat("2026-11-27T12:00:00Z"))

    @patch("stock_report.calendar.trading_calendar")
    def test_delayed_morning_cron_backfills_previous_session(self, calendar):
        friday, monday = date(2026, 11, 27), date(2026, 11, 30)
        created = datetime.fromisoformat("2026-11-30T10:00:00Z")
        planned = planned_time("15 22 * * 0-4", created)
        self.assertEqual(planned, datetime.fromisoformat("2026-11-29T22:15:00Z"))
        with patch.dict(os.environ, {"SCHEDULED_FOR": planned.isoformat()}):
            for monday_open, expected in ((1, friday), (0, None)):
                with self.subTest(monday_open=monday_open):
                    calendar.return_value = pd.DataFrame({
                        "calendar_date": [friday, monday], "is_trading_day": [1, monday_open],
                    })
                    self.assertEqual(resolve_target(created, scheduled=True), expected)
                    self.assertEqual(calendar.call_args.args[1], monday)

    @patch("stock_report.schedule.urlopen")
    def test_workflow_exports_planned_time_using_run_creation(self, urlopen):
        urlopen.return_value = BytesIO(b'{"created_at":"2026-11-27T19:24:12Z"}')
        with TemporaryDirectory() as directory:
            env_file = Path(directory) / "env"
            with patch.dict(os.environ, {
                "GITHUB_API_URL": "https://api.github.com",
                "GITHUB_REPOSITORY": "example/project",
                "GITHUB_RUN_ID": "123",
                "GITHUB_SCHEDULE": "15 9 * * 1-5",
                "GH_TOKEN": "test-token",
                "GITHUB_ENV": str(env_file),
            }):
                resolve_schedule()
            self.assertEqual(env_file.read_text(encoding="utf-8"),
                             "SCHEDULED_FOR=2026-11-27T09:15:00+00:00\n")
        self.assertEqual(urlopen.call_args.kwargs["timeout"], 5)

    @patch("stock_report.schedule.urlopen")
    def test_workflow_falls_back_to_runner_time_when_github_api_unavailable(self, urlopen):
        started_at = datetime.fromisoformat("2026-11-28T03:24:42+08:00")
        errors = (TimeoutError(), HTTPError("https://api.github.com", 403, "Forbidden", None, None))
        for error in errors:
            with self.subTest(error=type(error).__name__), TemporaryDirectory() as directory:
                env_file = Path(directory) / "env"
                urlopen.side_effect = error
                with patch.dict(os.environ, {
                    "GITHUB_API_URL": "https://api.github.com",
                    "GITHUB_REPOSITORY": "example/project",
                    "GITHUB_RUN_ID": "123",
                    "GITHUB_SCHEDULE": "15 9 * * 1-5",
                    "GH_TOKEN": "test-token",
                    "GITHUB_ENV": str(env_file),
                }), patch("stock_report.schedule.datetime", wraps=datetime) as clock, patch("builtins.print") as log:
                    clock.now.return_value = started_at
                    resolve_schedule()
                self.assertIn("::warning::", log.call_args_list[0].args[0])
                self.assertEqual(env_file.read_text(encoding="utf-8"),
                                 "SCHEDULED_FOR=2026-11-27T09:15:00+00:00\n")

    @patch("stock_report.calendar.trading_calendar")
    @patch.dict(os.environ, {"SCHEDULED_FOR": "2026-11-27T09:15:00Z"})
    def test_scheduled_uses_planned_date_and_manual_uses_runtime(self, calendar):
        friday, monday = date(2026, 11, 27), date(2026, 11, 30)
        calendar.return_value = pd.DataFrame({
            "calendar_date": [friday, monday], "is_trading_day": [1, 1],
        })
        actual = datetime.fromisoformat("2026-11-30T17:30:00+08:00")
        self.assertEqual(resolve_target(actual, scheduled=True), friday)
        self.assertEqual(calendar.call_args.args[1], friday)
        self.assertEqual(resolve_target(actual), monday)

    @patch("akshare.stock_zh_a_spot_em")
    @patch("stock_report.charge.resolve_target", return_value=date(2026, 11, 27))
    @patch("stock_report.charge.datetime")
    @patch("sys.argv", ["charge", "update", "--scheduled"])
    def test_delayed_market_snapshot_is_not_saved_under_planned_date(self, clock, target, snapshot):
        clock.now.return_value = datetime.fromisoformat("2026-11-28T04:00:00+08:00")
        self.assertEqual(update_charge(), 0)
        snapshot.assert_not_called()

    def test_delayed_csv_update_keeps_newer_rows(self):
        friday, monday = date(2026, 11, 27), date(2026, 11, 30)
        with TemporaryDirectory() as directory:
            store = CsvStore(Path(directory) / "data.csv", "date", ("date", "value"))
            store.sync(pd.DataFrame({"date": [monday], "value": [2]}),
                       start=friday, end=monday, expected_dates=[monday], derive=lambda frame: frame)
            result = store.sync(pd.DataFrame({"date": [friday], "value": [1]}),
                                start=friday, end=friday, expected_dates=[friday],
                                derive=lambda frame: frame, preserve_newer=True)
            self.assertEqual(result["date"].dt.date.tolist(), [friday, monday])
