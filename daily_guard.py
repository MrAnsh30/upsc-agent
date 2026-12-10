#!/usr/bin/env python3
"""Decides whether a SCHEDULED run should do its work, and tells the uploader what is already posted today.

GitHub sometimes delays or silently drops scheduled runs, so the workflow has three daily start times (06:00, 08:30 and 11:30 IST).
A later run stops at once only when ALL FOUR videos are already on YouTube and Instagram today (state/published.json, dates in
Asia/Kolkata). If the day is half done it runs, and the uploader skips every video already posted. Manual runs are never skipped.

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


def _ist_date(r: dict, tz=IST):
    try:
        when = dt.datetime.fromisoformat(r["published_at"])
    except (KeyError, ValueError, TypeError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=dt.timezone.utc)
    return when.astimezone(tz).date()


def posted_links(records: list, video_no, now: dt.datetime) -> dict:
    """Links already posted TODAY (India date) for this video number, merged over all of today's records for it."""
    today = now.astimezone(IST).date()
    out = {"youtube_id": "", "youtube_url": "", "instagram_id": "", "instagram_url": ""}
    for r in records:
        if isinstance(r, dict) and r.get("video_number") == video_no and _ist_date(r) == today:
            for k in out:
                if r.get(k) and not out[k]:
                    out[k] = r[k]
    return out


def posted_today(records: list, now: dt.datetime) -> bool:
    """True if any record published on today's IST date has a YouTube or Instagram link."""
    today = now.astimezone(IST).date()
    return any(isinstance(r, dict) and _ist_date(r) == today and (r.get("youtube_url") or r.get("instagram_url")) for r in records)


def day_complete(records: list, now: dt.datetime, expected: int = 4) -> bool:
    """True when every video 1..expected is on BOTH YouTube and Instagram today. A half-finished day is not complete."""
    for n in range(1, expected + 1):
        links = posted_links(records, n, now)
        if not (links["youtube_url"] and links["instagram_url"]):
            return False
    return True


def decide(event: str, records: list, now: dt.datetime) -> tuple[bool, str]:
    if event != "schedule":
        return False, f"{event or 'manual'} run: always runs"
    hour = now.astimezone(IST).hour
    if not (5 <= hour < 20):          # GitHub can run a backup slot many hours late; at night it would post tomorrow's videos at 1 AM
        return True, f"it is {hour:02d}:xx in India, outside the 05:00-20:00 window for backup runs: this stale run stops here"
    if day_complete(records, now):
        return True, "all of today's videos are already on YouTube and Instagram: this backup run stops here"
    return False, "today's videos are not all posted yet: this run does the daily job (videos already posted are skipped)"


def main() -> int:
    try:
        records = json.loads(PUBLISHED.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        records = []
    try:
        skip, why = decide(os.environ.get("GITHUB_EVENT_NAME", ""), records, dt.datetime.now(dt.timezone.utc))
    except Exception as e:  # noqa: BLE001 - the guard is only a shortcut; it must never stop a run from posting
        skip, why = False, f"guard error ({e}); running the daily job to be safe"
    print(f"[guard] {why}")
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as f:
            f.write(f"skip={'true' if skip else 'false'}\n")
    return 0


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        utc = dt.timezone.utc
        now = dt.datetime(2026, 12, 5, 3, 0, tzinfo=utc)                     # 08:30 IST on 5 Dec
        today = "2026-12-05T00:50:00+00:00"                                   # 06:20 IST today
        def full(day):
            return [{"published_at": day, "video_number": n, "youtube_url": f"y{n}", "instagram_url": f"i{n}"} for n in (1, 2, 3, 4)]
        assert decide("schedule", [], now)[0] is False
        night = dt.datetime(2026, 12, 5, 19, 30, tzinfo=utc)                  # 01:00 IST on 6 Dec: a very late backup run
        assert decide("schedule", [], night)[0] is True                        # stale: does nothing
        assert decide("workflow_dispatch", [], night)[0] is False              # the 6 AM timer / manual runs are never affected
        assert decide("schedule", [], dt.datetime(2026, 12, 5, 0, 31, tzinfo=utc))[0] is False   # 06:01 IST: normal start
        assert decide("schedule", [], dt.datetime(2026, 12, 5, 14, 29, tzinfo=utc))[0] is False  # 19:59 IST: last allowed minute
        assert decide("schedule", full(today), now)[0] is True                                         # all 4 on both platforms
        assert decide("schedule", full("2026-12-04T12:05:27+00:00"), now)[0] is False                  # that was yesterday
        half = full(today)[:2]
        assert decide("schedule", half, now)[0] is False                                               # only 2 of 4: not complete
        no_ig = full(today); no_ig[3]["instagram_url"] = ""
        assert decide("schedule", no_ig, now)[0] is False                                              # video 4 missing on Instagram
        assert decide("workflow_dispatch", full(today), now)[0] is False                               # manual always runs
        # IST day boundary: 20:00 UTC on 4 Dec is 01:30 IST on 5 Dec = already "today"
        assert posted_today([{"published_at": "2026-12-04T20:00:00+00:00", "youtube_url": "u"}], now) is True
        # garbage never crashes
        assert posted_today([{"published_at": "garbage", "youtube_url": "u"}, {"youtube_url": "u"}, "x", None], now) is False
        assert day_complete(["x", None, {"video_number": 1}], now) is False
        # resume: links already posted today for one video
        recs = [{"published_at": today, "video_number": 2, "youtube_id": "yid", "youtube_url": "yu", "instagram_url": ""},
                {"published_at": today, "video_number": 2, "instagram_id": "iid", "instagram_url": "iu"},
                {"published_at": "2026-12-04T05:00:00+00:00", "video_number": 3, "youtube_url": "old"}]
        l2 = posted_links(recs, 2, now)
        assert l2["youtube_url"] == "yu" and l2["instagram_url"] == "iu" and l2["youtube_id"] == "yid"   # merged
        assert posted_links(recs, 3, now)["youtube_url"] == ""                                            # yesterday's does not count
        print("daily_guard self-test OK")
    else:
        sys.exit(main())
