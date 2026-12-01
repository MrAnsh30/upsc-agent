#!/usr/bin/env python3
"""Script 4 — Delete each short video N days (default 10) after it was published.

Deletes, for every expired record in state/published.json:
  * the YouTube Short          (YouTube Data API v3  videos.delete)
  * the Instagram Reel         (Graph API  DELETE /{media-id}; needs the instagram_manage_contents permission)
  * the local video file       (plus any leftover local .mp4 / temp audio older than N days)

It never touches the Drive PDFs: those are managed by the 5-day cycle (cycle.py / fetch_and_cluster.py).

Safe by design: a record is kept (and retried every day) until every platform confirms the deletion.
Set CLEANUP_DRY_RUN=1 to only print what would be deleted.

Three modes (CLEANUP_MODE; the daily scheduled run always uses "normal"):
  normal : delete videos older than VIDEO_RETENTION_DAYS (default 10)                      - no confirmation needed
  older  : "Delete older videos" - delete videos older than OLDER_THAN_DAYS (default 2) and KEEP the newer ones.
           Needs DELETE_CONFIRM = "DELETE". Refuses to run if it would delete everything (use "all" for that).
  all    : "Delete all videos" - delete every tracked video. Needs DELETE_CONFIRM = "DELETE ALL".
Without the right confirmation text, older/all only print what they WOULD delete (a dry run). Nothing is removed.
Retention 0 is treated as "all" so it cannot wipe everything without the confirmation.
"""
from __future__ import annotations

import datetime as dt
import shutil
import sys
from pathlib import Path

import requests

import state_store
from common import OUT, ROOT, env

MODE = (env("CLEANUP_MODE", "normal") or "normal").strip().lower()
OLDER_DAYS = int(env("OLDER_THAN_DAYS", "2") or 2)
CONFIRM = env("DELETE_CONFIRM", "").strip()
NEEDED = {"older": "DELETE", "all": "DELETE ALL"}
DAYS = int(env("VIDEO_RETENTION_DAYS", "10"))
DRY = env("CLEANUP_DRY_RUN", "0") == "1"
ONLY_IG = env("CLEANUP_ONLY", "all") == "instagram"   # test mode: touch Instagram Reels only, leave YouTube + local files alone
GRAPH = f"https://graph.facebook.com/{env('GRAPH_VERSION', 'v23.0')}"


def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def is_due(rec: dict, now: dt.datetime, days: float | None = None) -> bool:
    """True when the record is at least `days` old. published_at is stored in UTC, so the comparison is timezone-safe;
    a record whose timestamp cannot be read is KEPT (never deleted by guesswork)."""
    try:
        published = dt.datetime.fromisoformat(rec["published_at"])
        if published.tzinfo is None:
            published = published.replace(tzinfo=dt.timezone.utc)
    except (KeyError, ValueError, TypeError):
        return False
    return now - published >= dt.timedelta(days=DAYS if days is None else days)


def plan(records: list[dict], now: dt.datetime, mode: str, retention_days: int, older_days: int,
         confirm: str, dry_run: bool) -> dict:
    """Decide what this run may delete. Pure function (no network), unit-tested below.

    Returns {"mode", "days", "dry", "notes": [...], "due": [records to delete]}.
    """
    notes: list[str] = []
    mode = mode if mode in ("normal", "older", "all") else "normal"
    if mode == "normal" and retention_days <= 0:
        mode = "all"                       # 0 days would delete everything: demand the "all" confirmation
        notes.append("retention of 0 days means DELETE ALL, so the 'delete all' confirmation is required")
    days = {"normal": retention_days, "older": older_days, "all": 0}[mode]
    due = [r for r in records if (mode == "all" and bool(r)) or is_due(r, now, days)]
    dry = dry_run
    if mode in NEEDED and confirm != NEEDED[mode]:
        dry = True
        notes.append(f"confirmation text is not '{NEEDED[mode]}' -> DRY RUN only, nothing is deleted")
    if mode == "older" and records and len(due) == len(records):
        dry = True
        notes.append("every video is older than the cutoff, so this would delete the newest ones too -> refused; "
                     "use mode 'all' if you really want that, or raise the number of days")
    return {"mode": mode, "days": days, "dry": dry, "notes": notes, "due": due}


# ----------------------------------------------------------------------------- platforms
def yt_delete(video_id: str) -> None:
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build
    from googleapiclient.errors import HttpError

    creds = Credentials(None, refresh_token=env("YT_REFRESH_TOKEN", required=True),
                        token_uri="https://oauth2.googleapis.com/token",
                        client_id=env("YT_CLIENT_ID", required=True),
                        client_secret=env("YT_CLIENT_SECRET", required=True),
                        scopes=["https://www.googleapis.com/auth/youtube"])
    yt = build("youtube", "v3", credentials=creds, cache_discovery=False)
    try:
        yt.videos().delete(id=video_id).execute()
    except HttpError as e:
        if e.resp.status == 404:  # already removed (e.g. by hand) -> that is fine
            return
        raise


class IGRefused(RuntimeError):
    """Instagram answered 'no' (a 4xx error): retrying tomorrow will not help, a person has to delete the Reel."""


def ig_delete(media_id: str) -> None:
    token = env("IG_ACCESS_TOKEN", required=True)
    r = requests.delete(f"{GRAPH}/{media_id}", params={"access_token": token}, timeout=60)
    try:
        data = r.json()
    except ValueError:
        data = {"raw": r.text[:200]}
    if r.status_code == 200 and data.get("success", True):
        return
    msg = f"Instagram delete failed (HTTP {r.status_code}): {data}"
    raise (IGRefused(msg) if 400 <= r.status_code < 500 else RuntimeError(msg))   # 5xx = temporary, retried tomorrow


# ----------------------------------------------------------------------------- local files
def delete_local(rel_path: str) -> None:
    p = (ROOT / rel_path) if rel_path else None
    if p and p.exists():
        p.unlink()
        print(f"[local] deleted {rel_path}")


def sweep_local(now: dt.datetime) -> None:
    cutoff = now.timestamp() - DAYS * 86400
    for p in list((OUT / "videos").glob("*.mp4")) + list((OUT / "tmp").rglob("*.mp3")):
        if p.stat().st_mtime < cutoff:
            print(f"[local] {'would delete' if DRY else 'deleted'} old file {p.relative_to(ROOT)}")
            if not DRY:
                p.unlink()
    tmp = OUT / "tmp"
    if tmp.exists() and not DRY:
        for d in tmp.iterdir():
            if d.is_dir() and not any(d.iterdir()):
                shutil.rmtree(d, ignore_errors=True)


# ----------------------------------------------------------------------------- main
def main() -> int:
    global DRY, DAYS
    now = utcnow()
    records = state_store.load()
    keep: list[dict] = []
    failures = 0
    manual: list[str] = []
    pl = plan(records, now, MODE, DAYS, OLDER_DAYS, CONFIRM, DRY)
    DRY, DAYS = pl["dry"], pl["days"]            # sweep_local() uses the same threshold
    due_ids = {id(r) for r in pl["due"]}
    label_mode = {"normal": f"older than {DAYS} days", "older": f"older than {DAYS} days (newer ones are KEPT)",
                  "all": "ALL videos"}[pl["mode"]]
    print(f"[info] mode '{pl['mode']}': {len(records)} published record(s); deleting {label_mode}"
          + ("  (DRY RUN)" if DRY else ""))
    for n in pl["notes"]:
        print(f"[safety] {n}")
    kept_new = [r for r in records if id(r) not in due_ids]
    print(f"[plan] would delete {len(pl['due'])}, keep {len(kept_new)}"
          + (": newest kept = " + ", ".join(r.get("published_at", "?")[:16] for r in kept_new[-3:]) if kept_new else ""))

    for rec in records:
        if id(rec) not in due_ids or (ONLY_IG and not rec.get("instagram_id")):
            keep.append(rec)
            continue
        label = rec.get("title", "?")[:60]
        print(f"[due] {label} (published {rec['published_at']})")
        if DRY:
            print(f"      would delete YouTube={rec.get('youtube_id') or '-'}  Instagram={rec.get('instagram_id') or '-'}"
                  f"  local={rec.get('file') or '-'}")
            keep.append(rec)
            continue

        if rec.get("youtube_id") and not ONLY_IG:
            try:
                yt_delete(rec["youtube_id"])
                rec["youtube_id"] = ""
                print("      YouTube: deleted")
            except Exception as e:  # noqa: BLE001
                failures += 1
                print(f"      [error] YouTube delete failed, will retry tomorrow: {e}")
        if rec.get("instagram_id"):
            try:
                ig_delete(rec["instagram_id"])
                rec["instagram_id"] = ""
                print("      Instagram: deleted")
            except IGRefused as e:
                manual.append(rec.get("instagram_url", ""))
                rec["instagram_id"] = ""      # stop retrying: only a person can remove it now
                print(f"      [ACTION NEEDED] Instagram refused to delete this Reel ({e}).")
                print(f"      Please delete it by hand in the Instagram app: {rec.get('instagram_url', '')}")
            except Exception as e:  # noqa: BLE001
                failures += 1
                print(f"      [error] Instagram delete failed (temporary), will retry tomorrow: {e}")

        if not ONLY_IG:
            delete_local(rec.get("file", ""))
        if rec.get("youtube_id") or rec.get("instagram_id"):
            keep.append(rec)        # something is still online -> keep the record and retry
        else:
            print("      record complete and removed from tracking")

    if not DRY:
        state_store.save(keep)
        if not ONLY_IG:
            sweep_local(now)
    if manual:
        print(f"[summary] {len(manual)} Instagram Reel(s) must be deleted by hand: " + ", ".join(manual))
    return 1 if (failures or manual) else 0     # a red run = GitHub e-mails you


def _selftest() -> None:
    now = dt.datetime(2026, 12, 1, 12, 0, tzinfo=dt.timezone.utc)
    ago = lambda h: {"published_at": (now - dt.timedelta(hours=h)).isoformat(), "title": f"{h}h"}
    recs = [ago(100), ago(60), ago(50), ago(10), ago(1)]            # 4.2d, 2.5d, 2.1d, 10h, 1h
    # older (2 days): deletes the 3 oldest, keeps the 2 newest
    p = plan(recs, now, "older", 10, 2, "DELETE", False)
    assert [r["title"] for r in p["due"]] == ["100h", "60h", "50h"] and not p["dry"], p
    # wrong / missing confirmation -> dry run
    assert plan(recs, now, "older", 10, 2, "", False)["dry"]
    assert plan(recs, now, "older", 10, 2, "delete", False)["dry"]
    # older with a cutoff that would take everything -> refused (dry run)
    p = plan(recs, now, "older", 10, 0, "DELETE", False)
    assert p["dry"] and any("newest" in n for n in p["notes"])
    # all: needs the exact phrase
    assert plan(recs, now, "all", 10, 2, "DELETE", False)["dry"]
    p = plan(recs, now, "all", 10, 2, "DELETE ALL", False)
    assert not p["dry"] and len(p["due"]) == 5
    # retention 0 cannot bypass confirmation
    assert plan(recs, now, "normal", 0, 2, "", False)["dry"]
    assert not plan(recs, now, "normal", 0, 2, "DELETE ALL", False)["dry"]
    # normal retention: nothing is 10 days old -> nothing due, no confirmation needed
    p = plan(recs, now, "normal", 10, 2, "", False)
    assert p["due"] == [] and not p["dry"]
    # unreadable timestamp is kept; naive timestamp is treated as UTC; an IST timestamp compares correctly
    bad = {"published_at": "garbage", "title": "bad"}
    assert plan([bad, ago(100)], now, "older", 10, 2, "DELETE", False)["due"] == [ago(100)]
    ist = {"published_at": "2026-11-28T12:00:00+05:30", "title": "ist"}     # = 06:30 UTC on 28 Nov -> 3.2 days old
    assert is_due(ist, now, 3) and not is_due(ist, now, 4)
    assert is_due({"published_at": "2026-11-28T06:30:00"}, now, 3)
    print("cleanup self-test OK")


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        _selftest()
    else:
        sys.exit(main())
