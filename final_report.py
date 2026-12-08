#!/usr/bin/env python3
"""End-of-run validation checklist + report.

    python final_report.py --start   # first workflow step: remember when the run began
    python final_report.py           # last workflow step: print + save output/run_report.md

The report covers fixes, link status, PDF + Drive status, videos, coverage, the 5-day cycle, processing time and
errors, followed by the final validation checklist. It never fails the workflow.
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
EXPECTED = {1: {"GS1", "GS2"}, 2: {"GS3", "GS4"}, 3: {"EDITORIAL"}, 4: {"IR"}}   # section names the video stage uses
RESOLUTIONS = {
    "youtube": "The rendered video is kept in the run artifacts. 'uploadLimitExceeded' = the channel's daily upload cap from too many test uploads: wait ~24 h or verify the channel (youtube.com/verify). Otherwise check the YouTube quota / OAuth token, then run again.",
    "instagram": "The rendered video is kept in the run artifacts; check the Instagram token / Meta app, then run the workflow again.",
    "duration": "Speaking speed was adjusted automatically; if it still failed, shorten or lengthen ITEMS_PER_VIDEO.",
    "video content": "Fewer stories than needed arrived for that theme today; recap stories are used when available.",
    "drive": "Check the three DRIVE_* secrets. invalid_grant = publish the Google OAuth app (not 'Testing') and create a new refresh token with get_drive_refresh_token.py. The PDFs are kept in the run artifacts.",
    "pdf": "Run the workflow again; the PDFs are rebuilt in full from the stored days, so nothing is lost.",
    "classify": "The AI service was busy; those stories were stored as 'needs summary' (headline + link) and are retried on the next run.",
    "feed": "That news feed was unreachable today; check its URL in fetch_and_cluster.py FEEDS.",
    "coverage": "A feed returned stories that were not accounted for; see the coverage table above.",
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


def caption_issues(videos: list[dict], drive_url: str) -> list[str]:
    """Rebuild each video's Instagram caption exactly as the uploader does and validate it."""
    import uploader
    problems = []
    link = uploader.drive_link(drive_url)
    for v in videos:
        text = uploader.build_description(v, drive_url, for_ig=True)
        problems += [f"video {v.get('video_number')}: {i}" for i in uploader.validate_caption(text, link, uploader.IG_LIMIT)]
    return problems


def build_report() -> str:
    from common import env, read_events
    import uploader
    manifest, bundle, cover = _load(OUT / "manifest.json"), _load(OUT / "bundle.json"), _load(OUT / "coverage.json")
    events = read_events()
    videos = manifest.get("videos", [])
    drive_url = manifest.get("drive_url") or bundle.get("drive_url") or ""
    errors = [e for e in events if e["kind"] == "error"]
    fixes = [e for e in events if e["kind"] == "fix"]
    link = uploader.drive_link(drive_url)
    link_ok = bool(link)
    try:
        cap_problems = caption_issues(videos, drive_url) if videos else ["no videos"]
    except Exception as e:  # noqa: BLE001
        cap_problems = [f"caption check could not run: {e}"]
    raw_mv = (env("MAX_VIDEOS", "4") or "4").strip().lower().replace(" ", "")     # "4", "2" or "only2" (redo one video)
    if raw_mv.startswith("only") and any(c.isdigit() for c in raw_mv[4:]):
        wanted = {int(c) for c in raw_mv[4:] if c in "1234"}
    else:
        wanted = set(range(1, (int(raw_mv) if raw_mv.isdigit() and 1 <= int(raw_mv) <= 4 else 4) + 1))
    expected_n = len(wanted)
    preview = env("PREVIEW_MODE", "0") == "1"      # a preview run never touches stored data or Drive: those checks are "skipped"
    pdf = cover.get("pdf", {})
    built, drive = pdf.get("built", {}), pdf.get("drive", {})
    cyc = cover.get("cycle", {})
    names = ["GS1", "GS2", "GS3", "GS4", "NEWSPAPER"]

    # ---------------------------------------------------------------- checklist
    by_video = {int(v["video_number"]): v for v in videos if v.get("video_number")}
    secs = {n: {i.get("section", "") for i in v["items"]} for n, v in by_video.items()}
    covers = {n: bool(secs.get(n)) and secs[n] <= EXPECTED[n] for n in EXPECTED}
    files = drive.get("files", {})
    checks = [
        (link_ok, "Google Drive folder link is correctly formatted"),
        (not cap_problems if videos else None, "Instagram description generated successfully (link on its own line, valid length)"),
        (all(n in built for n in names) if built else False, "All 5 PDFs rebuilt (GS1, GS2, GS3, GS4, Newspaper Article)"),
        (None if preview else (bool(drive.get("ok")) and all(files.get(n, {}).get("ok") for n in names)),
         "All 5 PDFs uploaded to Google Drive and verified (same file IDs, size matches)"),
        (cover.get("check_ok") if cover else None, "Coverage check: every story each feed returned was filed, was a duplicate, or was skipped as old news"),
        (None if preview else bool(cyc), "5-day cycle position recorded (and any reset logged)"),
        (len(videos) >= expected_n, f"{len(videos)} of {expected_n} videos generated"),
        (all(v.get("duration_ok") for v in videos) if videos else False, "Every video is between 1 and 2 minutes"),
        ((covers[1] if 1 in by_video else False) if 1 in wanted else None, "Video 1 covers GS1 and GS2 (without international relations)"),
        ((covers[2] if 2 in by_video else False) if 2 in wanted else None, "Video 2 covers GS3 and GS4"),
        ((covers[3] if 3 in by_video else False) if 3 in wanted else None, "Video 3 covers Newspaper Articles (editorials, opinion, explainers)"),
        ((covers[4] if 4 in by_video else False) if 4 in wanted else None, "Video 4 covers International Relations"),
        (not errors, "Workflow completed without errors"),
    ]

    L: list[str] = ["# Daily run report", ""]
    L += ["## 1. What this run does", ""]
    L += ["- Every story from every feed is stored in data/ and filed under exactly one of GS1, GS2, GS3, GS4 or Newspaper Article "
          "(non-syllabus stories go to the 'Other stories' headline index).",
          "- The five PDFs are rebuilt from the stored days and uploaded over the same Google Drive files (the share link never changes).",
          "- Four 1-2 minute videos are made; the Drive folder link is cleaned, validated and placed on its own line in every caption.",
          "- No Google Sheet is used any more."]
    L += [f"- Automatic fix this run: {f['what']}" for f in fixes] + [""]

    L += ["## 2. Instagram / YouTube link status", ""]
    L += [f"- Drive folder link: `{link or '(none yet - run the workflow once with bootstrap_drive)'}` - {'valid' if link_ok else 'NOT available'}"]
    for v in videos:
        L.append(f"- Video {v.get('video_number')}: link {'ok' if v.get('link_ok', link_ok) else 'missing'}; "
                 f"Instagram: {v.get('instagram_url') or 'not posted this run'}")
    L += [f"- Caption check: {'passed' if not cap_problems else cap_problems}", ""]

    L += ["## 3. PDF + Google Drive status", ""]
    if built:
        for n in names:
            b, f = built.get(n, {}), files.get(n, {})
            state = ("not uploaded (" + (drive.get("skipped") or "see errors") + ")") if not f else \
                (f"uploaded, {f.get('size')} bytes, modified {f.get('modified')}" if f.get("ok") else f"FAILED {f.get('error', 'size mismatch')}")
            L.append(f"- {n}: {b.get('entries', 0)} entries ({b.get('pending', 0)} awaiting summary) - {state}")
        L += [f"- Drive folder: {drive.get('folder_url') or '(not available)'}", ""]
    else:
        L += ["- PDFs were not built (the run stopped early).", ""]

    L += ["## 4. Video generation summary", ""]
    for v in sorted(videos, key=lambda x: x.get("video_number", 0)):
        n_recap = sum(1 for i in v["items"] if i.get("recap"))
        L += [f"### Video {v.get('video_number')} - {v.get('theme')}",
              f"- Title: {v['title']}",
              f"- Duration: {v['duration']} s ({'within 60-120 s' if v.get('duration_ok') else 'OUTSIDE 60-120 s'})",
              f"- Items: {len(v['items'])}" + (f" ({n_recap} recap)" if n_recap else ""),
              "- Key points: " + " | ".join(v.get("key_points", [])),
              f"- Description: {v.get('description', '')}",
              f"- QA audit: {(v.get('qa') or {}).get('status', 'not run')} - {len((v.get('qa') or {}).get('spelling', []))} text fix(es), "
              f"{len((v.get('qa') or {}).get('vocabulary', []))} simpler word(s), {len((v.get('qa') or {}).get('pronunciation', []))} voice fix(es)"
              + "".join(f"; {x}" for x in ((v.get('qa') or {}).get('problems') or [])[:3]) + " (full audit: qa_report.md in the run output)",
              f"- YouTube: {v.get('youtube_url') or 'not uploaded this run'}", ""]
    if not videos:
        L += ["- No videos were generated.", ""]

    try:
        prio = json.loads((OUT / "priority.json").read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        prio = []
    L += ["## 4b. Priority stories (picked for the videos by importance)", ""]
    if prio:
        for n, b in enumerate(prio, 1):
            L.append(f"{n}. **{b.get('headline', '')}** - Video {b.get('video')} - priority {b.get('priority')}/10"
                     + (f" - {b['priority_why']}" if b.get("priority_why") else "") + (" (recap)" if b.get("recap") else ""))
        L += ["", "- Every story is in the Drive PDFs; the ones above carry the [VIDEO FEATURE] tag there.", ""]
    else:
        L += ["- No priority list this run.", ""]

    L += ["## 5. Daily update and coverage", ""]
    if cover.get("feeds"):
        L += [f"- Stories added today: {cover.get('added', 0)}; duplicates skipped: {cover.get('duplicates_skipped', 0)}; "
              f"earlier 'needs summary' stories now summarised: {cover.get('upgraded', 0)}; still awaiting summary: {cover.get('needs_summary', 0)}",
              "- Filed today: " + (", ".join(f"{k}: {n}" for k, n in sorted(cover.get('sections_today', {}).items())) or "nothing"),
              "", "| Feed | Returned | Filed | Duplicate | Old news | Status |", "|---|---|---|---|---|---|"]
        for url, c in cover["feeds"].items():
            L.append(f"| {c['source']} {url.split('//')[1][:38]} | {c['returned']} | {c['filed']} | {c['dup_title'] + c['dup_seen']} | {c['stale']} | "
                     f"{'FEED FAILED' if c['failed'] else 'ok'} |")
        L += ["", f"- Coverage check: {'passed - nothing was lost' if cover.get('check_ok') else 'ISSUES: ' + '; '.join(cover.get('check_issues', []))}", ""]
    else:
        L += ["- Not run (the run stopped early).", ""]

    L += ["## 6. 5-day cycle", ""]
    if cyc:
        L += [f"- Mode: {cyc.get('mode')}; today is Day {cyc.get('day')} of {cyc.get('window')} (cycle started {cyc.get('cycle_start')})"]
        L += [f"- RESET today: cleared {len(cyc.get('removed', []))} stored day(s): {', '.join(cyc.get('removed', []))}" if cyc.get("reset")
              else "- No reset today."]
        L += [""]
    else:
        L += ["- Cycle information not available.", ""]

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
