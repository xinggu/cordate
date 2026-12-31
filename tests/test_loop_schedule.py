"""Deterministic tests for loop interval and daily schedule calculations."""

from datetime import datetime
from zoneinfo import ZoneInfo
import unittest

from cordate.loop_schedule import (
    initial_loop_run,
    loop_due,
    next_loop_run,
    parse_daily_at,
)


SHANGHAI = ZoneInfo("Asia/Shanghai")


def epoch(*parts):
    return datetime(*parts, tzinfo=SHANGHAI).timestamp()


class LoopScheduleTests(unittest.TestCase):
    def test_interval_waits_after_a_completed_cycle_and_zero_is_immediate(self):
        self.assertEqual(1030, next_loop_run({"interval_seconds": 30}, 1000))
        self.assertIsNone(next_loop_run({"interval_seconds": 0}, 1000))
        self.assertIsNone(next_loop_run({}, 1000))
        self.assertIsNone(initial_loop_run({"interval_seconds": 30}, 1000))

    def test_daily_schedule_picks_the_next_local_clock_time(self):
        loop = {
            "daily_at": ["09:00", "18:00"],
            "timezone": "Asia/Shanghai",
        }
        self.assertEqual(
            epoch(2026, 1, 1, 9, 0),
            initial_loop_run(loop, epoch(2026, 1, 1, 8, 30)),
        )
        self.assertEqual(
            epoch(2026, 1, 1, 18, 0),
            next_loop_run(loop, epoch(2026, 1, 1, 9, 0)),
        )
        self.assertEqual(
            epoch(2026, 1, 2, 9, 0),
            next_loop_run(loop, epoch(2026, 1, 1, 18, 0, 1)),
        )

    def test_daily_schedule_accepts_one_time_and_waits_for_interval_first(self):
        self.assertEqual(((9, 0),), parse_daily_at("09:00"))
        self.assertEqual(((9, 0), (18, 0)), parse_daily_at("18:00, 09:00".split(", ")))
        loop = {
            "interval_seconds": 7200,
            "daily_at": "09:00",
            "timezone": "Asia/Shanghai",
        }
        # Completed at 08:00 + two hours = 10:00; the next 09:00 is tomorrow.
        self.assertEqual(
            epoch(2026, 1, 2, 9, 0),
            next_loop_run(loop, epoch(2026, 1, 1, 8, 0)),
        )
        # Completed at 06:00 + two hours = 08:00; 09:00 today is still available.
        self.assertEqual(
            epoch(2026, 1, 1, 9, 0),
            next_loop_run(loop, epoch(2026, 1, 1, 6, 0)),
        )

    def test_due_check_uses_persisted_epoch(self):
        self.assertTrue(loop_due({}))
        self.assertTrue(loop_due({"next_run_at": None}))
        self.assertFalse(loop_due({"next_run_at": 1010}, now=1000))
        self.assertTrue(loop_due({"next_run_at": 1010}, now=1010))
        self.assertTrue(loop_due({"next_run_at": 1010}, now=1020))


if __name__ == "__main__":
    unittest.main()
