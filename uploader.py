#!/usr/bin/env python3
"""Script 3 — Publish videos from output/manifest.json to YouTube Shorts and Instagram Reels,
then write the resulting URLs back into the Master Sheet (Related_Video_URL / Latest_Video_URL).

YouTube : YouTube Data API v3 resumable upload (OAuth refresh token).
Instagram: Instagram Graph API Reels publishing. Meta must be able to download the video from a
           public URL, so we stage it on Cloudinary's free tier and delete it afterwards.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import sys
import time

import requests

import sheet_format
import state_store
from common import (NEWS_SHEET, OUT, ROOT, SECTION_TABS, TOPIC_SHEET, env, log_event, open_spreadsheet, sheet_link,
                    strip_invisible)

GRAPH = f"https://graph.facebook.com/{env('GRAPH_VERSION', 'v23.0')}"   # bump if Meta retires the version
DO_YT, DO_IG = env("UPLOAD_YT", "1") == "1", env("UPLOAD_IG", "1") == "1"


LINK_LABEL = "📊 Free UPSC revision Sheet (updated daily) | पूरी रिवीज़न शीट 👇"
IG_LIMIT, YT_LIMIT = 2150, 4900            # Instagram caption max is 2,200 characters; YouTube description 5,000
_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_URL_IN_TEXT = re.compile(r"https?://\S+")


def sanitize_caption(text: str) -> str:
    """Remove characters that break display (invisible/control chars), trailing spaces and runs of blank lines."""
    text = _CTRL.sub("", strip_invisible(text))
    text = "\n".join(line.rstrip() for line in text.split("\n"))
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _nourl(text: str) -> str:
    """Only the Sheet link may be a URL in a caption: drop any other URL/www address (from credits, notes, LLM text)."""
    t = re.sub(r"(?:https?://|www\.)\S+", "", text or "")
    return re.sub(r"[ \t]{2,}", " ", t).strip()


def validate_caption(text: str, link: str, limit: int) -> list[str]:
    """Problems that would make the link broken, hidden or cut off. Empty list = safe to publish."""
    issues: list[str] = []
    if len(text) > limit:
        issues.append(f"caption is {len(text)} characters (limit {limit})")
    urls = _URL_IN_TEXT.findall(text)
    if link:
        if urls != [link]:
            issues.append(f"expected exactly one clean Sheet link, found {urls}")
        elif not any(line.strip() == link for line in text.split("\n")):
            issues.append("the Sheet link is not on a line of its own")
    elif urls:
        issues.append(f"no valid Sheet link, but the caption contains a URL: {urls}")
    return issues


def build_description(meta: dict, sheet_url: str, for_ig: bool = False) -> str:
    """Caption / description with the Sheet link on its OWN line near the top (before the 'more' fold), as a clean
    https URL with nothing attached to it. Lower-priority parts are dropped, never the link, if the text is too long."""
    link = sheet_link(env("SHEET_ID"), sheet_url)          # cleaned + validated; "" means leave the link out
    limit = IG_LIMIT if for_ig else YT_LIMIT
    days = env("VIDEO_RETENTION_DAYS", "10")
    head = ([LINK_LABEL, link, ""] if link else []) + [_nourl(meta["title"])]
    desc = _nourl((meta.get("description") or "").strip())
    points = [_nourl(p) for p in (meta.get("key_points") or []) if p] or [_nourl(f"{i['headline']} ({i['gs_paper']})") for i in meta["items"]]
    notes = [f"ℹ️ This video is removed after {days} days — the Sheet always stays online and keeps growing."]
    if for_ig and link:
        notes.append("👉 Instagram captions can't be tapped: copy the link above, or use the link in our bio.")
    safe_credits = [c for c in (re.sub(r"\s{2,}", " ", _URL_IN_TEXT.sub("", c)).strip(" -|/,;:") for c in (meta.get("credits") or [])) if c]
    credits = ("Image credits: " + "; ".join(safe_credits)) if safe_credits else ""   # credits never carry URLs: only the Sheet link may
    tags = " ".join(dict.fromkeys(list(meta["hashtags"]) + ["#CurrentAffairs", "#UPSC2027", "#IAS"] + ([] if for_ig else ["#Shorts"])))

    def assemble(desc_text: str, n_points: int, with_credits: bool) -> str:
        parts = ["\n".join(head)]
        if desc_text:
            parts.append(desc_text)
        if n_points:
            parts.append("Key points:\n" + "\n".join(f"• {p}" for p in points[:n_points]))
        parts.append("\n".join(notes))
        if with_credits and credits:
            parts.append(credits)
        parts.append(tags)
        return sanitize_caption("\n\n".join(parts))

    short = desc[:240].rsplit(" ", 1)[0] if len(desc) > 240 else desc
    for desc_text in dict.fromkeys((desc, short, "")):
        for n in range(len(points), -1, -1):
            for with_credits in (True, False):
                text = assemble(desc_text, n, with_credits)
                if len(text) <= limit:
                    return text
    return assemble("", 0, False)


# ----------------------------------------------------------------------------- YouTube
def yt_upload(meta: dict, sheet_url: str) -> tuple[str, str]:
    """Uploads and returns the YouTube video ID."""
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build
    from googleapiclient.errors import HttpError
    from googleapiclient.http import MediaFileUpload

    creds = Credentials(None, refresh_token=env("YT_REFRESH_TOKEN", required=True),
                        token_uri="https://oauth2.googleapis.com/token",
                        client_id=env("YT_CLIENT_ID", required=True),
                        client_secret=env("YT_CLIENT_SECRET", required=True),
                        scopes=["https://www.googleapis.com/auth/youtube"])  # full scope: needed to delete later
    yt = build("youtube", "v3", credentials=creds, cache_discovery=False)
    body = {
        "snippet": {"title": f"{meta['title'][:88]} #Shorts", "description": build_description(meta, sheet_url),
                    "tags": [h.lstrip("#") for h in meta["hashtags"]][:15] + ["UPSC", "current affairs"],
                    "categoryId": "27", "defaultLanguage": "en"},
        "status": {"privacyStatus": env("YT_PRIVACY", "public"), "selfDeclaredMadeForKids": False},
    }
    media = MediaFileUpload(meta["file"], mimetype="video/mp4", chunksize=-1, resumable=True)
    req = yt.videos().insert(part="snippet,status", body=body, media_body=media)
    resp, tries = None, 0
    while resp is None:
        try:
            _, resp = req.next_chunk()
        except HttpError as e:
            if e.resp.status in (500, 502, 503, 504) and tries < 5:
                tries += 1
                time.sleep(2 ** tries)
                continue
            raise
    return resp["id"], (resp.get("status") or {}).get("privacyStatus", "unknown")   # (video id, privacy YouTube really applied)


# ----------------------------------------------------------------------------- Cloudinary staging
def _cld_sign(params: dict, secret: str) -> str:
    to_sign = "&".join(f"{k}={v}" for k, v in sorted(params.items())) + secret
    return hashlib.sha1(to_sign.encode()).hexdigest()


def cloudinary_upload(path: str) -> tuple[str, str]:
    cloud, key, secret = (env("CLOUDINARY_CLOUD_NAME", required=True), env("CLOUDINARY_API_KEY", required=True),
                          env("CLOUDINARY_API_SECRET", required=True))
    pid, ts = f"upsc_{int(time.time())}", int(time.time())
    sig = _cld_sign({"public_id": pid, "timestamp": ts}, secret)
    with open(path, "rb") as f:
        r = requests.post(f"https://api.cloudinary.com/v1_1/{cloud}/video/upload",
                          data={"api_key": key, "timestamp": ts, "public_id": pid, "signature": sig},
                          files={"file": f}, timeout=300)
    r.raise_for_status()
    return r.json()["secure_url"], pid


def cloudinary_delete(pid: str) -> None:
    cloud, key, secret = (env("CLOUDINARY_CLOUD_NAME"), env("CLOUDINARY_API_KEY"), env("CLOUDINARY_API_SECRET"))
    ts = int(time.time())
    sig = _cld_sign({"public_id": pid, "timestamp": ts}, secret)
    try:
        requests.post(f"https://api.cloudinary.com/v1_1/{cloud}/video/destroy", timeout=60,
                      data={"api_key": key, "timestamp": ts, "public_id": pid, "signature": sig})
    except Exception as e:  # noqa: BLE001
        print(f"[warn] cloudinary cleanup failed: {e}")


# ----------------------------------------------------------------------------- Instagram Reels
def _graph(method: str, path: str, **kw) -> dict:
    r = requests.request(method, f"{GRAPH}/{path}", timeout=120, **kw)
    data = r.json()
    if r.status_code >= 400 or "error" in data:
        raise RuntimeError(f"Graph API error: {data}")
    return data


def ig_publish(meta: dict, sheet_url: str) -> tuple[str, str]:
    """Publishes the Reel and returns (media_id, permalink)."""
    ig_id, token = env("IG_USER_ID", required=True), env("IG_ACCESS_TOKEN", required=True)
    caption = build_description(meta, sheet_url, for_ig=True)
    issues = validate_caption(caption, sheet_link(env("SHEET_ID"), sheet_url), IG_LIMIT)
    if issues:                                          # never publish a broken or hidden link
        log_event("error", where=f"instagram caption video {meta.get('video_number')}", msg="; ".join(issues))
        raise RuntimeError(f"Instagram caption failed validation, not publishing: {issues}")
    video_url, pid = cloudinary_upload(meta["file"])
    try:
        c = _graph("POST", f"{ig_id}/media", data={
            "media_type": "REELS", "video_url": video_url, "share_to_feed": "true",
            "caption": caption, "access_token": token})["id"]
        for _ in range(60):  # up to ~10 min of processing
            st = _graph("GET", c, params={"fields": "status_code,status", "access_token": token})
            if st.get("status_code") == "FINISHED":
                break
            if st.get("status_code") in ("ERROR", "EXPIRED"):
                raise RuntimeError(f"Reel processing failed: {st}")
            time.sleep(10)
        else:
            raise RuntimeError("Reel processing timed out")
        media_id = _graph("POST", f"{ig_id}/media_publish", data={"creation_id": c, "access_token": token})["id"]
        info = _graph("GET", media_id, params={"fields": "permalink", "access_token": token})
        return media_id, info.get("permalink", f"https://www.instagram.com/{media_id}")
    finally:
        cloudinary_delete(pid)


# ----------------------------------------------------------------------------- sheet back-fill
def backfill(links: dict[str, str], thread_links: dict[str, str]) -> None:
    """Write video URLs into News_Log.Related_Video_URL and Topic_Index.Latest_Video_URL (one batch each)."""
    from gspread.utils import rowcol_to_a1

    sh = open_spreadsheet()
    ws_n, ws_t = sh.worksheet(NEWS_SHEET), sh.worksheet(TOPIC_SHEET)
    col_n = ws_n.row_values(1).index("Related_Video_URL") + 1
    col_t = ws_t.row_values(1).index("Latest_Video_URL") + 1
    n_updates = [{"range": rowcol_to_a1(i + 1, col_n), "values": [[links[nid]]]}
                 for i, nid in enumerate(ws_n.col_values(1)) if nid in links]
    t_updates = [{"range": rowcol_to_a1(i + 1, col_t), "values": [[thread_links[tid]]]}
                 for i, tid in enumerate(ws_t.col_values(1)) if tid in thread_links]
    if n_updates:
        ws_n.batch_update(n_updates, value_input_option="RAW")
    if t_updates:
        ws_t.batch_update(t_updates, value_input_option="RAW")
    marked = 0
    titles = set(SECTION_TABS.values())
    for ws in sh.worksheets():                       # GS1..GS4, Important_Articles, International_Relations
        if ws.title not in titles:
            continue
        hdr = ws.row_values(1)
        if "Record_ID" not in hdr or "Status" not in hdr:
            continue
        col_id, col_st = hdr.index("Record_ID") + 1, hdr.index("Status") + 1
        updates = [{"range": rowcol_to_a1(i + 1, col_st), "values": [["Published"]]}
                   for i, rid in enumerate(ws.col_values(col_id)) if i > 0 and rid in links]
        if updates:
            ws.batch_update(updates, value_input_option="RAW")
            marked += len(updates)
    log_event("sheet_status", published=marked)
    print(f"[sheet] {marked} section row(s) marked Published")
    sheet_format.format_all(sh)                      # keep the layout tidy after every update


def main() -> int:
    mpath = OUT / "manifest.json"
    manifest = json.loads(mpath.read_text())
    if not manifest["videos"]:
        print("[info] no videos to upload")
        return 0
    records = state_store.load()
    links: dict[str, str] = {}
    thread_links: dict[str, str] = {}
    failures = 0
    yt_blocked = False
    for meta in manifest["videos"]:
        rec = {
            "published_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
            "title": meta["title"], "video_number": meta.get("video_number"), "file": os.path.relpath(meta["file"], ROOT),
            "news_ids": [i["news_id"] for i in meta["items"]],
            "thread_ids": sorted({i["thread_id"] for i in meta["items"]}),
            "youtube_id": "", "youtube_url": "", "instagram_id": "", "instagram_url": "",
        }

        def keep(rec=rec):  # persist immediately so a crash can never lose a published video's ID
            if rec not in records:
                records.append(rec)
            state_store.save(records)

        link = sheet_link(env("SHEET_ID"), manifest["sheet_url"])      # cleaned + validated once per video
        meta["sheet_link"], meta["link_ok"] = link, bool(link)
        log_event("ig_link", video=meta.get("video_number"), ok=bool(link), url=link)
        if link != manifest["sheet_url"]:
            print(f"[fix] Sheet link normalised for captions: {manifest['sheet_url']!r} -> {link!r}")
            log_event("fix", what="Sheet link cleaned/normalised before publishing", before=manifest["sheet_url"], after=link)
        if not link:
            print("[warn] no valid Sheet link could be built; captions will be published WITHOUT a link (never a broken one)")

        if DO_YT and yt_blocked and not meta.get("youtube_url"):
            print(f"[skip] YouTube upload skipped for video {meta.get('video_number')}: the channel's daily upload limit was reached earlier in this run.")
        elif DO_YT and not meta.get("youtube_url"):
            try:
                rec["youtube_id"], actual = yt_upload(meta, manifest["sheet_url"])
                rec["youtube_url"] = meta["youtube_url"] = f"https://www.youtube.com/shorts/{rec['youtube_id']}"
                keep()
                print(f"[ok] YouTube: {rec['youtube_url']}   (privacy applied by YouTube: {actual})")
                wanted = env("YT_PRIVACY", "public")
                if actual not in ("unknown", wanted):
                    print(f"[notice] You asked for '{wanted}' but YouTube set '{actual}'. For a new API project this usually means the "
                          "compliance audit is still needed before uploads can be public.")
            except Exception as e:  # noqa: BLE001
                failures += 1
                print(f"[error] YouTube upload failed: {e}")
                log_event("error", where=f"youtube upload video {meta.get('video_number')}", msg=str(e)[:300])
                if "uploadLimitExceeded" in str(e):     # an account cap, not a glitch: more attempts in this run cannot work
                    yt_blocked = True
                    print("[notice] YouTube says this channel reached its daily upload limit (this is NOT the API quota). Too many test "
                          "uploads in 24 hours cause it. Wait ~24 hours, or verify the channel with a phone number at "
                          "youtube.com/verify (usually raises the limit). Remaining YouTube uploads are skipped; Instagram continues.")
        if DO_IG and meta.get("needs_review"):
            print(f"[skip] Instagram NOT posted for '{meta['title'][:50]}': its script has unresolved checks - please review it on YouTube first.")
        elif DO_IG and not meta.get("instagram_url"):
            try:
                rec["instagram_id"], rec["instagram_url"] = ig_publish(meta, manifest["sheet_url"])
                meta["instagram_url"] = rec["instagram_url"]
                keep()
                print(f"[ok] Instagram: {rec['instagram_url']}")
            except Exception as e:  # noqa: BLE001
                failures += 1
                print(f"[error] Instagram publish failed: {e}")
                log_event("error", where=f"instagram publish video {meta.get('video_number')}", msg=str(e)[:300])
        best = rec["youtube_url"] or rec["instagram_url"]
        if best:
            for it in meta["items"]:
                if it.get("recap"):          # a recap re-uses an older story: keep that story's own video link
                    continue
                links[it["news_id"]] = best
                thread_links[it["thread_id"]] = best
        mpath.write_text(json.dumps(manifest, ensure_ascii=False, indent=2))
    if links and env("PREVIEW_MODE", "0") != "1":     # a preview/test run must never write links into the real Sheet rows
        backfill(links, thread_links)
    elif links:
        print("[preview] Sheet links not written (preview mode)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
