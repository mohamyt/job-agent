import unittest
from datetime import datetime

from controller import _scheduled_events_between


class ControllerScheduleTests(unittest.TestCase):
    def test_returns_missed_search_and_apply_events_in_chronological_order(self):
        events = _scheduled_events_between(
            datetime(2026, 11, 13, 9, 10),
            datetime(2026, 11, 13, 14, 0),
            ["09:00", "13:00", "18:00"],
            ["09:30", "13:30", "18:30"],
        )

        self.assertEqual(
            [(kind, label) for _at, kind, label in events],
            [("apply", "09:30"), ("search", "13:00"), ("apply", "13:30")],
        )

    def test_schedule_event_is_due_only_after_its_time(self):
        events = _scheduled_events_between(
            datetime(2026, 11, 13, 9, 29),
            datetime(2026, 11, 13, 9, 31),
            ["09:00"],
            ["09:30"],
        )

        self.assertEqual([(kind, label) for _at, kind, label in events], [("apply", "09:30")])

    def test_catches_up_across_midnight(self):
        events = _scheduled_events_between(
            datetime(2026, 11, 13, 23, 59),
            datetime(2026, 11, 14, 9, 31),
            ["09:00"],
            ["09:30"],
        )

        self.assertEqual(
            [(at.date().isoformat(), kind, label) for at, kind, label in events],
            [("2026-11-14", "search", "09:00"), ("2026-11-14", "apply", "09:30")],
        )

    def test_ignores_invalid_schedule_values(self):
        events = _scheduled_events_between(
            datetime(2026, 11, 13, 0, 0),
            datetime(2026, 11, 13, 23, 59),
            ["bad", "24:00"],
            ["09:30"],
        )

        self.assertEqual([(kind, label) for _at, kind, label in events], [("apply", "09:30")])


if __name__ == "__main__":
    unittest.main()
