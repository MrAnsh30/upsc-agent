#!/usr/bin/env python3
"""End-of-run validation checklist + report.

    python final_report.py --start   # first workflow step: remember when the run began
    python final_report.py           # last workflow step: print + save output/run_report.md

The report has the eight parts of the spec (fixes, Instagram link, formatting, videos, Sheet update, deleted
records, processing time, errors) followed by the final validation checklist. It never fails the workflow.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import sys
import time
from pathlib import Path
from zoneinfo import ZoneInfo

# --start runs BEFORE `pip install` in the workflow, so this module must import only the standard library
# at the top; `common` (which needs `requests`) is imported lazily by the report itself.
OUT = Path(__file__).resolve().parent / "output"
START_FILE = OUT / "run_start.json"
EXPECTED = {1: {"GS1", "GS2"}, 2: {"GS3", "GS4"}, 3: {"EDITORIAL"}, 4: {"IR"}}
RESOLUTIONS = {
    "youtube": "The rendered video is kept in the run artifacts. 'uploadLimitExceeded' = the channel's daily upload cap from too many test uploads: wait ~24 h or verify the channel (youtube.com/verify). Otherwise check the YouTube quota / OAuth token, then run again.",
    "instagram": "The rendered video is kept in the run artifacts; check the Instagram token / Meta app, then run the workflow again.",
    "duration": "Speaking speed was adjusted automatically; if it still failed, shorten or lengthen ITEMS_PER_VIDEO.",
    "video content": "Fewer stories than needed arrived for that theme today; recap stories are used when available.",
    "dedupe": "Duplicate check will run again on the next update.",
    "purge_records": "Retention check will run again on the next update; nothing was deleted without being logged.",
}


def _load(path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def mark_start() -> None:
    OUT.mkdir(exist_ok=True)
    START_FILE.write_text(json.dumps({"epoch": time.time(),
                                      "at": dt.datetime.now(ZoneInfo("Asia/Kolkata")).isoformat(timespec="seconds")}))


def _last(events: list[dict], kind: str) -> dict | None:
    hits = [e for e in events if e["kind"] == kind]
    return hits[-1] if hits else None


def _mark(ok: bool | None) -> str:
    return "➖" if ok is None else ("✅" if ok else "❌")


def caption_issues(videos: list[dict], sheet_url: str) -> list[str]:
    """Rebuild each video's Instagram caption exactly as the uploader does and validate it."""
    import uploader
    from common import env, sheet_link
    problems = []
    link = sheet_link(env("SHEET_ID"), sheet_url)
    for v in videos:
        text = uploader.build_description(v, sheet_url, for_ig=True)
        problems += [f"video {v.get('video_number')}: {i}" for i in uploader.validate_caption(text, link, uploader.IG_LIMIT)]
    return problems


def build_report() -> str:
    from common import env, read_events, sheet_link
    manifest, bundle = _load(OUT / "manifest.json"), _load(OUT / "bundle.json")
    purge, events = _load(OUT / "purge_log.json"), read_events()
    videos = manifest.get("videos", [])
    sheet_url = manifest.get("sheet_url") or bundle.get("sheet_url") or ""
    errors = [e for e in events if e["kind"] == "error"]
    fixes = [e for e in events if e["kind"] == "fix"]
    fmt, dedupe = _last(events, "format"), _last(events, "dedupe")
    upd, purged = _last(events, "sheet_update"), _last(events, "purge_records")
    status = _last(events, "sheet_status")
    link_ok = bool(sheet_url) and sheet_link("", sheet_url) == sheet_url
    try:
        cap_problems = caption_issues(videos, sheet_url) if videos else ["no videos"]
    except Exception as e:  # noqa: BLE001
        cap_problems = [f"caption check could not run: {e}"]
    expected_n = int(env("MAX_VIDEOS", "4") or 4)
    preview = env("PREVIEW_MODE", "0") == "1"      # a preview run never touches the Sheet: those checks are "skipped", not failed

    # ---------------------------------------------------------------- checklist
    by_video = {int(v["video_number"]): v for v in videos if v.get("video_number")}
    secs = {n: {i.get("section", "") for i in v["items"]} for n, v in by_video.items()}
    covers = {n: bool(secs.get(n)) and secs[n] <= EXPECTED[n] for n in EXPECTED}
    checks = [
        (link_ok, "Google Sheet link is correctly formatted"),
        (not cap_problems if videos else None, "Instagram description generated successfully (link on its own line, valid length)"),
        (fmt["ok"] if fmt else None, "Sheet formatting issues fixed (frozen header, widths, borders, wrapping, row heights)"),
        (fmt["ok"] if fmt else None, "Data visible properly (readability check passed)"),
        (len(videos) >= min(4, expected_n), f"{len(videos)} of {min(4, expected_n)} videos generated"),
        (all(v.get("duration_ok") for v in videos) if videos else False, "Every video is between 1 and 2 minutes"),
        (covers[1] if 1 in by_video else False, "Video 1 covers GS1 and GS2 (Polity, Governance, Social Justice)"),
        (covers[2] if 2 in by_video else False, "Video 2 covers GS3 and GS4"),
        (covers[3] if 3 in by_video else False, "Video 3 covers Important Articles & Editorials (newspaper)"),
        (covers[4] if 4 in by_video else False, "Video 4 covers International Relations and International News"),
        (None if preview else upd is not None, "Google Sheet updated successfully"),
        (None if preview else dedupe is not None, "Duplicate records removed / prevented"),
        (None if preview else purged is not None, "News records older than 5 years deleted (checked every run)"),
        (not errors, "Workflow completed without errors"),
    ]

    L: list[str] = ["# Daily run report", ""]
    L += ["## 1. Fixes applied", ""]
    L += ["- Instagram/YouTube description: the Sheet link is cleaned (invisible characters, `?usp=` tails, trailing punctuation), "
          "validated, placed on its own line near the top, and never cut off when the text is shortened.",
          "- Sheet formatting is re-applied on every update: frozen centred header, set column widths, wrapping, borders, auto-fitted row heights.",
          "- Content is split into four fixed 1-2 minute videos with title, script, key points and description.",
          "- News records older than 5 years are deleted from every Sheet tab and logged on every run."]
    L += [f"- Automatic fix this run: {f['what']}" for f in fixes] + [""]

    L += ["## 2. Instagram link status", ""]
    L += [f"- Link: `{sheet_url or '(none)'}` - {'valid' if link_ok else 'NOT valid'}"]
    for v in videos:
        L.append(f"- Video {v.get('video_number')}: link {'ok' if v.get('link_ok', link_ok) else 'missing'}; "
                 f"Instagram: {v.get('instagram_url') or 'not posted this run'}")
    L += [f"- Caption check: {'passed' if not cap_problems else cap_problems}", ""]

    L += ["## 3. Google Sheet formatting status", ""]
    if fmt:
        L += [f"- Tabs formatted: {', '.join(fmt['tabs']) or 'none'}",
              f"- Readability check: {'passed' if fmt['ok'] else 'issues: ' + '; '.join(fmt['issues'])}", ""]
    else:
        L += ["- Not run (preview mode or the run stopped early).", ""]

    L += ["## 4. Video generation summary", ""]
    for v in sorted(videos, key=lambda x: x.get("video_number", 0)):
        n_recap = sum(1 for i in v["items"] if i.get("recap"))
        L += [f"### Video {v.get('video_number')} - {v.get('theme')}",
              f"- Title: {v['title']}",
              f"- Duration: {v['duration']} s ({'within 60-120 s' if v.get('duration_ok') else 'OUTSIDE 60-120 s'})",
              f"- Items: {len(v['items'])}" + (f" ({n_recap} recap)" if n_recap else ""),
              "- Key points: " + " | ".join(v.get("key_points", [])),
              f"- Description: {v.get('description', '')}",
              f"- YouTube: {v.get('youtube_url') or 'not uploaded this run'}", ""]
    if not videos:
        L += ["- No videos were generated.", ""]

    L += ["## 5. Google Sheet update summary", ""]
    if upd:
        L += [f"- New rows: " + (", ".join(f"{k}: {n}" for k, n in upd['added'].items()) or "none")]
    L += [f"- Duplicates removed: " + (", ".join(f"{k}: {n}" for k, n in dedupe['removed'].items() if n) or "none") if dedupe else "- Duplicate check: not run"]
    if status:
        L += [f"- Rows marked Published: {status['published']}"]
    L += [""]

    L += ["## 6. Deleted records", ""]
    arts, threads = purge.get("records", []), purge.get("threads", [])
    L += [f"- News records older than 5 years: {len(arts)}"]
    L += [f"  - [{a['Section']}] {a['Topic_Name']} ({a['Date']})" for a in arts]
    L += [f"- Expired topic threads purged: {len(threads)}", ""]

    L += ["## 7. Processing time", ""]
    start = _load(START_FILE)
    if start.get("epoch"):
        secs_total = int(time.time() - start["epoch"])
        L += [f"- {secs_total // 60} min {secs_total % 60} s (started {start['at']})", ""]
    else:
        L += ["- Not measured (the start marker was not written).", ""]

    L += ["## 8. Errors and resolutions", ""]
    if errors:
        for e in errors:
            res = next((r for k, r in RESOLUTIONS.items() if k in e.get("where", "")), "Check the step log in GitHub Actions.")
            L += [f"- **{e.get('where', '?')}**: {e.get('msg', '')}", f"  - Resolution: {res}"]
    else:
        L += ["- None."]
    L += ["", "## Final validation checklist", ""]
    L += [f"- {_mark(ok)} {text}" for ok, text in checks]
    return "\n".join(L) + "\n"


def main() -> int:
    if "--start" in sys.argv:
        mark_start()
        return 0
    try:
        text = build_report()
        (OUT / "run_report.md").write_text(text, encoding="utf-8")
        print(text)
        summary = os.environ.get("GITHUB_STEP_SUMMARY")
        if summary:
            with open(summary, "a", encoding="utf-8") as f:
                f.write(text)
    except Exception as e:  # noqa: BLE001 - a report problem must never fail the workflow
        print(f"[warn] could not build the final report: {e}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
