import unittest
from datetime import date, datetime, timedelta, timezone
from xml.etree import ElementTree

from scripts.generate_streak import (
    ContributionStats,
    StreakError,
    calculate_stats,
    read_daily_counts,
    render_svg,
    utc_window,
)


def day_map(start: date, counts: list[int]) -> dict[date, int]:
    return {
        start + timedelta(days=index): count
        for index, count in enumerate(counts)
    }


class CalculateStatsTests(unittest.TestCase):
    def test_consecutive_days_count_current_longest_and_last_date(self) -> None:
        start = date(2026, 12, 21)
        stats = calculate_stats(day_map(start, [1, 2, 1, 3]), start, date(2026, 12, 24))

        self.assertEqual(stats.current_streak, 4)
        self.assertEqual(stats.longest_streak, 4)
        self.assertEqual(stats.total_contributions, 7)
        self.assertEqual(stats.last_contribution_date, date(2026, 12, 24))

    def test_zero_contribution_day_breaks_streak_but_preserves_longest(self) -> None:
        start = date(2026, 1, 1)
        stats = calculate_stats(day_map(start, [1, 1, 0, 2, 2]), start, date(2026, 1, 5))

        self.assertEqual(stats.current_streak, 2)
        self.assertEqual(stats.longest_streak, 2)
        self.assertEqual(stats.total_contributions, 6)

    def test_current_streak_uses_yesterday_when_today_is_empty(self) -> None:
        start = date(2026, 5, 1)
        stats = calculate_stats(day_map(start, [0, 1, 1, 0]), start, date(2026, 5, 4))

        self.assertEqual(stats.current_streak, 2)
        self.assertEqual(stats.last_contribution_date, date(2026, 5, 3))

    def test_current_streak_is_zero_when_today_and_yesterday_are_empty(self) -> None:
        start = date(2026, 5, 1)
        stats = calculate_stats(day_map(start, [1, 1, 0, 0]), start, date(2026, 5, 4))

        self.assertEqual(stats.current_streak, 0)
        self.assertEqual(stats.longest_streak, 2)

    def test_empty_period_has_no_last_contribution(self) -> None:
        start = date(2026, 5, 1)
        stats = calculate_stats(day_map(start, [0, 0, 0]), start, date(2026, 5, 3))

        self.assertEqual(stats.total_contributions, 0)
        self.assertEqual(stats.current_streak, 0)
        self.assertEqual(stats.longest_streak, 0)
        self.assertIsNone(stats.last_contribution_date)

    def test_streak_continues_across_year_boundary(self) -> None:
        start = date(2025, 12, 30)
        stats = calculate_stats(day_map(start, [1, 1, 1, 1]), start, date(2026, 1, 2))

        self.assertEqual(stats.current_streak, 4)
        self.assertEqual(stats.longest_streak, 4)

    def test_missing_api_day_is_rejected(self) -> None:
        start = date(2026, 1, 1)

        with self.assertRaises(ValueError):
            calculate_stats({start: 1, start + timedelta(days=2): 1}, start, start + timedelta(days=2))


class GraphQLCalendarTests(unittest.TestCase):
    def test_calendar_parser_filters_week_padding_and_checks_total(self) -> None:
        start = date(2026, 1, 2)
        calendar = {
            "totalContributions": 3,
            "weeks": [
                {
                    "contributionDays": [
                        {"date": "2026-01-01", "contributionCount": 99},
                        {"date": "2026-01-02", "contributionCount": 1},
                        {"date": "2026-01-03", "contributionCount": 2},
                    ]
                }
            ],
        }

        counts = read_daily_counts(calendar, start, date(2026, 1, 3))

        self.assertEqual(counts, {date(2026, 1, 2): 1, date(2026, 1, 3): 2})

    def test_calendar_rejects_mismatched_total(self) -> None:
        calendar = {
            "totalContributions": 3,
            "weeks": [
                {
                    "contributionDays": [
                        {"date": "2026-01-02", "contributionCount": 1},
                    ]
                }
            ],
        }

        with self.assertRaises(StreakError):
            read_daily_counts(calendar, date(2026, 1, 2), date(2026, 1, 2))


class UtcAndSvgTests(unittest.TestCase):
    def test_window_uses_utc_date_even_near_vietnam_midnight(self) -> None:
        local_time = datetime(
            2026, 1, 1, 0, 30, tzinfo=timezone(timedelta(hours=7))
        )

        start, end, from_time, to_time = utc_window(local_time)

        self.assertEqual(end, date(2025, 12, 31))
        self.assertEqual(start, date(2025, 1, 1))
        self.assertEqual(from_time.tzinfo, timezone.utc)
        self.assertEqual(to_time.date(), end)

    def test_rendered_light_and_dark_svgs_are_valid(self) -> None:
        stats = ContributionStats(
            start_date=date(2026, 1, 1),
            end_date=date(2026, 12, 31),
            total_contributions=40,
            current_streak=4,
            longest_streak=7,
            last_contribution_date=date(2026, 12, 31),
        )

        for theme in ("light", "dark"):
            svg = render_svg(stats, theme)
            root = ElementTree.fromstring(svg)
            self.assertEqual(root.tag, "{http://www.w3.org/2000/svg}svg")
            self.assertIn("Current Streak", svg)
            self.assertIn("Longest Streak", svg)
            self.assertIn("Total Contributions", svg)
            self.assertIn("Last contribution: 2026-12-31 UTC", svg)


if __name__ == "__main__":
    unittest.main()
