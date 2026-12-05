#!/usr/bin/env python3
"""Decides whether a SCHEDULED run should do its work.

GitHub sometimes delays or silently drops scheduled runs, so the workflow has three daily start times (06:00, 08:30 and 11:30 IST).
The first one that runs posts the videos; the later ones call this guard, see that today's videos are already posted
(state/published.json, dates in Asia/Kolkata) and stop at once. Manual runs are never skipped.

    python daily_guard.py        # prints the decision and writes skip=true|false to $GITHUB_OUTPUT
"""
from __future__ import annotations

import datetime as dt
import json
import os
import sys
from pathlib import Path
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
PUBLISHED = Path(__file__).resolve().parent / "state" / "published.json"


def posted_today(records: list[dict], now: dt.datetime) -> bool:
    """True if any record published on today's IST date has a YouTube or Instagram link."""
    today = now.astimezone(IST).date()
    for r in records:
        try:
            when = dt.datetime.fromisoformat(r["published_at"])
            if when.tzinfo is None:
                when = when.replace(tzinfo=dt.timezone.utc)
        except (KeyError, ValueError, TypeError):
            continue
        if when.astimezone(IST).date() == today and (r.get("youtube_url") or r.get("instagram_url")):
            return True
    return False


def decide(event: str, records: list[dict], now: dt.datetime) -> tuple[bool, str]:
    if event != "schedule":
        return False, f"{event or 'manual'} run: always runs"
    if posted_today(records, now):
        return True, "today's videos are already posted: this backup run stops here"
    return False, "no video posted yet today: this run does the daily job"


def main() -> int:
    try:
        records = json.loads(PUBLISHED.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        records = []
    skip, why = decide(os.environ.get("GITHUB_EVENT_NAME", ""), records, dt.datetime.now(dt.timezone.utc))
    print(f"[guard] {why}")
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as f:
            f.write(f"skip={'true' if skip else 'false'}\n")
    return 0


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        utc = dt.timezone.utc
        now = dt.datetime(2026, 12, 5, 3, 0, tzinfo=utc)                     # 08:30 IST on 5 Dec
        rec = lambda iso, **k: {"published_at": iso, "youtube_url": "", "instagram_url": "", **k}
        assert decide("schedule", [], now)[0] is False
        assert decide("schedule", [rec("2026-12-05T00:50:00+00:00", instagram_url="u")], now)[0] is True       # posted 06:20 IST today
        assert decide("schedule", [rec("2026-12-04T12:05:27+00:00", youtube_url="u")], now)[0] is False        # yesterday
        assert decide("schedule", [rec("2026-12-05T00:50:00+00:00")], now)[0] is False                         # recorded but never uploaded
        assert decide("workflow_dispatch", [rec("2026-12-05T00:50:00+00:00", youtube_url="u")], now)[0] is False   # manual always runs
        # IST day boundary: 20:00 UTC on 4 Dec is 01:30 IST on 5 Dec = already "today"
        assert posted_today([rec("2026-12-04T20:00:00+00:00", youtube_url="u")], now) is True
        assert posted_today([rec("garbage", youtube_url="u"), {"youtube_url": "u"}], now) is False
        print("daily_guard self-test OK")
    else:
        sys.exit(main())
