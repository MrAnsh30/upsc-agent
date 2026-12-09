#!/usr/bin/env python3
"""Afternoon safety check (13:00 IST). Tells the watchdog workflow whether today's videos were posted.

    python watchdog.py            # writes posted=true|false to $GITHUB_OUTPUT
"""
from __future__ import annotations

import datetime as dt
import json
import os
import sys

import daily_guard


def main() -> int:
    try:
        records = json.loads(daily_guard.PUBLISHED.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        records = []
    posted = daily_guard.day_complete(records, dt.datetime.now(dt.timezone.utc))
    print(f"[watchdog] today's videos {'are all posted' if posted else 'are NOT all posted'}")
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as f:
            f.write(f"posted={'true' if posted else 'false'}\n")
    return 0


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        utc = dt.timezone.utc
        now = dt.datetime(2026, 12, 9, 7, 30, tzinfo=utc)                       # 13:00 IST
        full = [{"published_at": "2026-12-09T01:00:00+00:00", "video_number": n, "youtube_url": "u", "instagram_url": "i"} for n in (1, 2, 3, 4)]
        assert daily_guard.day_complete(full, now) is True
        assert daily_guard.day_complete(full[:3], now) is False                  # half a day counts as NOT posted
        assert daily_guard.day_complete([{**r, "published_at": "2026-12-08T01:00:00+00:00"} for r in full], now) is False
        assert daily_guard.day_complete([], now) is False
        print("watchdog self-test OK")
    else:
        sys.exit(main())
