#!/usr/bin/env python3
"""Generate self-hosted GitHub contribution streak SVGs from GraphQL."""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


UTC = timezone.utc
WINDOW_DAYS = 365
GRAPHQL_URL = "https://api.github.com/graphql"
GRAPHQL_QUERY = """
query ProfileContributionCalendar($login: String!, $from: DateTime!, $to: DateTime!) {
  user(login: $login) {
    login
    contributionsCollection(from: $from, to: $to) {
      contributionCalendar {
        totalContributions
        weeks {
          contributionDays {
            date
            contributionCount
          }
        }
      }
    }
  }
}
"""


class StreakError(Exception):
    """A safe, user-facing generation error."""


@dataclass(frozen=True)
class ContributionStats:
    start_date: date
    end_date: date
    total_contributions: int
    current_streak: int
    longest_streak: int
    last_contribution_date: date | None


def utc_window(now: datetime) -> tuple[date, date, datetime, datetime]:
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")

    end_date = now.astimezone(UTC).date()
    start_date = end_date - timedelta(days=WINDOW_DAYS - 1)
    from_time = datetime.combine(start_date, time.min, tzinfo=UTC)
    to_time = now.astimezone(UTC)
    return start_date, end_date, from_time, to_time


def _graphql_datetime(value: datetime) -> str:
    return value.isoformat(timespec="seconds").replace("+00:00", "Z")


def fetch_calendar(
    login: str, token: str, from_time: datetime, to_time: datetime
) -> dict[str, Any]:
    body = json.dumps(
        {
            "query": GRAPHQL_QUERY,
            "variables": {
                "login": login,
                "from": _graphql_datetime(from_time),
                "to": _graphql_datetime(to_time),
            },
        }
    ).encode("utf-8")
    request = Request(
        GRAPHQL_URL,
        data=body,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": "profile-streak-generator",
        },
        method="POST",
    )

    try:
        with urlopen(request, timeout=30) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except HTTPError as error:
        if error.code in (401, 403):
            raise StreakError(
                "GitHub GraphQL authorization failed. Check the "
                "PROFILE_CONTRIBUTIONS_TOKEN secret and its read:user access."
            ) from None
        raise StreakError(
            f"GitHub GraphQL request failed with HTTP {error.code}."
        ) from None
    except URLError as error:
        raise StreakError(f"Could not reach GitHub GraphQL: {error.reason}.") from None
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise StreakError("GitHub GraphQL returned an invalid JSON response.") from None

    if not isinstance(payload, dict):
        raise StreakError("GitHub GraphQL returned an unexpected response.")
    errors = payload.get("errors")
    if errors:
        messages = [
            item.get("message", "Unknown GraphQL error")
            for item in errors
            if isinstance(item, dict)
        ]
        raise StreakError(
            "GitHub GraphQL returned errors: "
            + ("; ".join(messages) if messages else "unknown error")
        )

    data = payload.get("data")
    user = data.get("user") if isinstance(data, dict) else None
    if not isinstance(user, dict):
        raise StreakError(
            f"GitHub GraphQL did not return a user for login '{login}'."
        )
    returned_login = user.get("login")
    if not isinstance(returned_login, str):
        raise StreakError("GitHub GraphQL returned an invalid account.")
    if returned_login.casefold() != login.casefold():
        raise StreakError("GitHub GraphQL returned a different account than requested.")

    collection = user.get("contributionsCollection")
    calendar = (
        collection.get("contributionCalendar")
        if isinstance(collection, dict)
        else None
    )
    if not isinstance(calendar, dict):
        raise StreakError("GitHub GraphQL omitted the contribution calendar.")
    return calendar


def read_daily_counts(
    calendar: dict[str, Any], start_date: date, end_date: date
) -> dict[date, int]:
    weeks = calendar.get("weeks")
    if not isinstance(weeks, list):
        raise StreakError("GitHub GraphQL returned no contribution weeks.")

    counts: dict[date, int] = {}
    for week in weeks:
        days = week.get("contributionDays") if isinstance(week, dict) else None
        if not isinstance(days, list):
            raise StreakError("GitHub GraphQL returned malformed contribution weeks.")
        for item in days:
            if not isinstance(item, dict):
                raise StreakError("GitHub GraphQL returned a malformed contribution day.")
            try:
                day = date.fromisoformat(item["date"])
                count = item["contributionCount"]
            except (KeyError, TypeError, ValueError):
                raise StreakError("GitHub GraphQL returned an invalid contribution day.") from None
            if isinstance(count, bool) or not isinstance(count, int) or count < 0:
                raise StreakError("GitHub GraphQL returned an invalid contribution count.")
            if start_date <= day <= end_date:
                if day in counts:
                    raise StreakError("GitHub GraphQL returned a duplicate contribution date.")
                counts[day] = count

    expected_dates = {
        start_date + timedelta(days=offset)
        for offset in range((end_date - start_date).days + 1)
    }
    if counts.keys() != expected_dates:
        missing = expected_dates.difference(counts)
        raise StreakError(
            "GitHub GraphQL returned an incomplete calendar "
            f"({len(missing)} date(s) missing)."
        )

    reported_total = calendar.get("totalContributions")
    if isinstance(reported_total, bool) or not isinstance(reported_total, int):
        raise StreakError("GitHub GraphQL returned an invalid calendar total.")
    if reported_total != sum(counts.values()):
        raise StreakError(
            "GitHub GraphQL calendar total does not match its daily contribution counts."
        )
    return counts


def calculate_stats(
    daily_counts: dict[date, int], start_date: date, end_date: date
) -> ContributionStats:
    if start_date > end_date:
        raise ValueError("start_date must not be after end_date")

    expected_dates = {
        start_date + timedelta(days=offset)
        for offset in range((end_date - start_date).days + 1)
    }
    if daily_counts.keys() != expected_dates:
        raise ValueError("daily_counts must contain exactly one entry for every date")
    if any(
        isinstance(value, bool) or not isinstance(value, int) or value < 0
        for value in daily_counts.values()
    ):
        raise ValueError("contribution counts must be non-negative integers")

    total = sum(daily_counts.values())
    active_dates = [day for day, count in daily_counts.items() if count > 0]
    last_contribution = max(active_dates) if active_dates else None

    streak = 0
    anchor = end_date
    if daily_counts[end_date] == 0:
        anchor -= timedelta(days=1)
    if anchor >= start_date and daily_counts[anchor] > 0:
        cursor = anchor
        while cursor >= start_date and daily_counts[cursor] > 0:
            streak += 1
            cursor -= timedelta(days=1)

    longest = 0
    current_run = 0
    cursor = start_date
    while cursor <= end_date:
        if daily_counts[cursor] > 0:
            current_run += 1
            longest = max(longest, current_run)
        else:
            current_run = 0
        cursor += timedelta(days=1)

    return ContributionStats(
        start_date=start_date,
        end_date=end_date,
        total_contributions=total,
        current_streak=streak,
        longest_streak=longest,
        last_contribution_date=last_contribution,
    )


def render_svg(stats: ContributionStats, theme: str) -> str:
    if theme == "dark":
        colors = {
            "background": "#0f172a",
            "border": "#263449",
            "text": "#f8fafc",
            "muted": "#a9fef7",
            "primary": "#00f0ff",
            "secondary": "#ff00aa",
            "accent": "#f8d847",
            "divider": "#334155",
        }
    elif theme == "light":
        colors = {
            "background": "#ffffff",
            "border": "#d0d7de",
            "text": "#24292f",
            "muted": "#57606a",
            "primary": "#0969da",
            "secondary": "#bf3989",
            "accent": "#9a6700",
            "divider": "#d8dee4",
        }
    else:
        raise ValueError("theme must be 'light' or 'dark'")

    last_date = (
        stats.last_contribution_date.isoformat()
        if stats.last_contribution_date
        else "No contributions"
    )
    title = (
        f"GitHub contribution streak: {stats.current_streak} current, "
        f"{stats.longest_streak} longest"
    )
    description = (
        f"{stats.total_contributions} contributions from "
        f"{stats.start_date.isoformat()} through {stats.end_date.isoformat()} UTC. "
        f"Last contribution: {last_date}."
    )
    return f"""<svg xmlns="http://www.w3.org/2000/svg" width="720" height="210" viewBox="0 0 720 210" role="img" aria-labelledby="title description">
  <title id="title">{title}</title>
  <desc id="description">{description}</desc>
  <rect x="1" y="1" width="718" height="208" rx="12" fill="{colors['background']}" stroke="{colors['border']}" stroke-width="2"/>
  <text x="360" y="33" text-anchor="middle" fill="{colors['muted']}" font-family="Segoe UI, Ubuntu, sans-serif" font-size="14" font-weight="600">GITHUB CONTRIBUTIONS · LAST 365 UTC DAYS</text>
  <line x1="240" y1="53" x2="240" y2="157" stroke="{colors['divider']}" stroke-width="1"/>
  <line x1="480" y1="53" x2="480" y2="157" stroke="{colors['divider']}" stroke-width="1"/>
  <g text-anchor="middle" font-family="Segoe UI, Ubuntu, sans-serif">
    <text x="120" y="99" fill="{colors['primary']}" font-size="38" font-weight="700">{stats.current_streak}</text>
    <text x="120" y="128" fill="{colors['text']}" font-size="15" font-weight="600">Current Streak</text>
    <text x="120" y="150" fill="{colors['muted']}" font-size="12">days</text>
    <text x="360" y="99" fill="{colors['secondary']}" font-size="38" font-weight="700">{stats.longest_streak}</text>
    <text x="360" y="128" fill="{colors['text']}" font-size="15" font-weight="600">Longest Streak</text>
    <text x="360" y="150" fill="{colors['muted']}" font-size="12">days in this period</text>
    <text x="600" y="99" fill="{colors['accent']}" font-size="38" font-weight="700">{stats.total_contributions}</text>
    <text x="600" y="128" fill="{colors['text']}" font-size="15" font-weight="600">Total Contributions</text>
    <text x="600" y="150" fill="{colors['muted']}" font-size="12">last 365 days</text>
    <text x="360" y="184" fill="{colors['muted']}" font-size="12">Last contribution: {last_date} UTC</text>
  </g>
</svg>
"""


def write_svg(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, delete=False
    ) as temporary:
        temporary.write(content)
        temporary_path = Path(temporary.name)
    temporary_path.replace(path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=Path("dist"))
    args = parser.parse_args(argv)

    login = os.environ.get("GITHUB_USER", "").strip()
    token = os.environ.get("PROFILE_CONTRIBUTIONS_TOKEN", "")
    if not login:
        print("GITHUB_USER is required.", file=sys.stderr)
        return 1
    if not token:
        print(
            "PROFILE_CONTRIBUTIONS_TOKEN is required; add it as a GitHub Actions Secret.",
            file=sys.stderr,
        )
        return 1

    start_date, end_date, from_time, to_time = utc_window(datetime.now(UTC))
    try:
        calendar = fetch_calendar(login, token, from_time, to_time)
        daily_counts = read_daily_counts(calendar, start_date, end_date)
        stats = calculate_stats(daily_counts, start_date, end_date)
        write_svg(args.output_dir / "github-streak.svg", render_svg(stats, "light"))
        write_svg(args.output_dir / "github-streak-dark.svg", render_svg(stats, "dark"))
    except (StreakError, ValueError) as error:
        print(f"Streak generation failed: {error}", file=sys.stderr)
        return 1

    print(
        "Generated light and dark streak cards for "
        f"{start_date.isoformat()} through {end_date.isoformat()} UTC."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
