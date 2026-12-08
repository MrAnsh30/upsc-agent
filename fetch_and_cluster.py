#!/usr/bin/env python3
"""Script 1 - Capture ALL current affairs -> classify + summarise -> day file in data/ -> rebuild 5 PDFs -> upload to Drive.

Every story from every feed is stored (nothing is dropped silently): exam-relevant ones go to exactly one of GS1, GS2, GS3,
GS4 or Newspaper Article with a short own-words summary; the rest go to an "Other stories" headline index; stories the model
could not summarise are stored as "needs summary" (headline + link) and retried on the next run.
Writes output/bundle.json (for the video stage) and output/coverage.json (for the final report).

    python fetch_and_cluster.py              # normal daily run
    python fetch_and_cluster.py --bootstrap  # only create the Drive folder + 5 PDFs from what is stored (first-time setup)
"""
from __future__ import annotations

import datetime as dt
import html
import json
import re
import sys
from collections import Counter, defaultdict

import feedparser
import requests

import cycle
import drive_store
import pdf_builder
import retention
import store
from common import IST, OUT, env, llm_json, log_event, sha, slugify, today_ist

# Verify these URLs once; feeds occasionally move. Failed feeds are skipped (and shown in the report), not fatal.
FEEDS = [
    ("The Hindu", "https://www.thehindu.com/news/national/feeder/default.rss"),
    ("The Hindu", "https://www.thehindu.com/news/international/feeder/default.rss"),
    ("The Hindu", "https://www.thehindu.com/business/Economy/feeder/default.rss"),
    ("The Hindu", "https://www.thehindu.com/sci-tech/science/feeder/default.rss"),
    ("The Hindu", "https://www.thehindu.com/opinion/editorial/feeder/default.rss"),
    ("The Hindu", "https://www.thehindu.com/opinion/lead/feeder/default.rss"),
    ("The Hindu", "https://www.thehindu.com/news/states/feeder/default.rss"),
    # Indian Express blocks GitHub's servers (HTTP 403 on every run), so it is not listed. Other newspapers replace it:
    ("Hindustan Times", "https://www.hindustantimes.com/feeds/rss/india-news/rssfeed.xml"),
    ("Hindustan Times", "https://www.hindustantimes.com/feeds/rss/world-news/rssfeed.xml"),
    ("Hindustan Times", "https://www.hindustantimes.com/feeds/rss/editorials/rssfeed.xml"),
    ("Times of India", "https://timesofindia.indiatimes.com/rssfeeds/-2128936835.cms"),
    ("Times of India", "https://timesofindia.indiatimes.com/rssfeeds/296589292.cms"),
    ("BusinessLine", "https://www.thehindubusinessline.com/economy/feeder/default.rss"),
    ("Mint", "https://www.livemint.com/rss/economy"),
    ("ThePrint", "https://theprint.in/feed/"),
    ("PIB", "https://pib.gov.in/RssMain.aspx?ModId=6&Lang=1&Regid=3"),
]
UA = {"User-Agent": "Mozilla/5.0 (compatible; UPSC-CA-Agent/1.0)"}
LOOKBACK_HOURS = int(env("LOOKBACK_HOURS", "30"))
PREVIEW = env("PREVIEW_MODE", "0") == "1"   # rebuild videos WITHOUT changing stored data or Drive
STALE_ARTICLE_DAYS = int(env("STALE_ARTICLE_DAYS", "21"))
MAX_ITEMS = int(env("MAX_ITEMS", "150"))                  # most stories sent to the model per run; the rest are stored as "needs summary"
ITEMS_PER_BATCH = int(env("ITEMS_PER_BATCH", "6"))
TEXT_FETCH_MAX = int(env("TEXT_FETCH_MAX", "60"))         # page-text lookups per run (context for the model only)
MIN_ITEMS_PER_VIDEO = int(env("MIN_ITEMS_PER_VIDEO", "3"))
TOPIC_KEEP_DAYS = 120

CATEGORIES = ["Polity & Governance", "Economy", "International Relations", "Environment & Ecology",
              "Science & Technology", "Internal Security & Defence", "Social Issues & Welfare",
              "History, Art & Culture", "Geography", "Ethics & Misc"]


# ----------------------------------------------------------------------------- fetch
def clean(s: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", s or ""))).strip()


def fetch_articles() -> tuple[list[dict], dict[str, dict]]:
    """All fresh stories from every feed, plus per-feed counts: returned (usable entries), dup_title (same title already
    taken from another feed) and failed (feed could not be read)."""
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=LOOKBACK_HOURS)
    arts, seen, cov = [], set(), {}
    for source, url in FEEDS:
        c = cov.setdefault(url, {"source": source, "returned": 0, "dup_title": 0, "dup_seen": 0, "stale": 0, "filed": 0, "failed": False})
        try:
            r = requests.get(url, headers=UA, timeout=25)
            r.raise_for_status()
            feed = feedparser.parse(r.content)
        except Exception as e:  # noqa: BLE001
            print(f"[warn] feed failed {url}: {e}")
            c["failed"] = True
            log_event("error", where=f"feed {url}", msg=str(e)[:200])
            continue
        for e in feed.entries:
            link, title = (e.get("link") or "").strip(), clean(e.get("title", ""))
            if not link or not title:
                continue
            ts = e.get("published_parsed") or e.get("updated_parsed")
            if ts and dt.datetime(*ts[:6], tzinfo=dt.timezone.utc) < cutoff:
                continue
            c["returned"] += 1
            key = re.sub(r"[^a-z0-9]", "", title.lower())
            if key in seen:
                c["dup_title"] += 1
                continue
            seen.add(key)
            arts.append({"id": sha(link), "source": source, "title": title, "link": link, "feed": url,
                         "published": dt.datetime(*ts[:6]).strftime("%Y-%m-%d") if ts else "",
                         "snippet": clean(e.get("summary", ""))[:500]})
    print(f"[info] fetched {len(arts)} fresh articles from {len(FEEDS)} feeds")
    return arts, cov


def article_info(url: str) -> tuple[str, str]:
    """Returns (text, page_date). Text is context for the LLM only - we never republish it."""
    try:
        import trafilatura
        r = requests.get(url, headers=UA, timeout=20)
        text = (trafilatura.extract(r.text, include_comments=False) or "")[:1500]
        meta = trafilatura.extract_metadata(r.text)
        return text, (getattr(meta, "date", "") or "")
    except Exception:  # noqa: BLE001
        return "", ""


# ----------------------------------------------------------------------------- LLM stage
def classify_batch(batch: list[dict], topics: dict[str, dict]) -> list[dict]:
    active = sorted(topics.items(), key=lambda kv: kv[1]["last"], reverse=True)[:250]
    thread_list = "\n".join(f"{k} | {v['title']}" for k, v in active) or "(none yet)"
    arts = "\n\n".join(
        f"[{i}] SOURCE: {a['source']} | PUBLISHED: {a['published']} | PAGE DATE: {a.get('page_date') or 'unknown'}\n"
        f"TITLE: {a['title']}\nSNIPPET: {a['snippet']}\nTEXT: {a.get('text', '')}" for i, a in enumerate(batch))
    prompt = f"""You build UPSC revision notes. For EVERY article below decide where it is filed and, if it is useful for
the UPSC syllabus, write short notes in YOUR OWN WORDS (never copy sentences from the source).

FILING - choose exactly one value for "file":
- GS1: Indian heritage and culture, history, society, geography.
- GS2: polity, governance, constitution, social justice, welfare, health, education, and ALL international relations
  (India's ties, UN, BRICS, QUAD, G20, geopolitics, world affairs of exam relevance).
- GS3: economy, agriculture, environment and ecology, science and technology, internal security and defence, disaster management.
- GS4: ethics, integrity, aptitude, public-administration values, case-study style stories.
- NEWSPAPER: editorials, opinion/analysis pieces and explainers (they argue, analyse or explain an issue rather than report news).
- OTHER: not useful for the UPSC syllabus (sports results, crime, celebrity, routine local news, advertorials). For OTHER give
  only i, file and exam_relevant=false - no notes.
Each article gets ONE file. Set is_international=true if it is mainly about another country, a multilateral body or India's
foreign relations (even when file is NEWSPAPER).

RULES
- Reuse an EXISTING thread if the article continues the same story/issue; otherwise thread_id=null plus new_thread_title
  (broad, durable titles such as "Russia-Ukraine War", never date-specific).
- category must be one of: {json.dumps(CATEGORIES)}
- syllabus_mapping like "GS2 - International Relations: India and neighbourhood".
- image_query: 2-4 words for something concrete you can photograph that shows THIS story, or "" if nothing fits.
- ACCURACY: use only facts in the article text/snippet. Keep every qualifier (proposed vs approved, "according to a report").
  Do not add outside facts, names, numbers or results.
- PRIORITY: give every non-OTHER article "priority" 1-10 for how much it deserves a short video today. Judge (a) national or
  global IMPACT, (b) URGENCY (a fresh decision, ruling, launch, deadline or crisis beats background), (c) PUBLIC and UPSC
  relevance. 9-10 = major development that many people are affected by and that is certain to matter for the exam (rare, at most
  1 in 10 articles); 7-8 = important; 4-6 = useful but routine; 1-3 = minor. Spread your scores - do not give everything 8.
  "priority_why" = <=14 words naming the reason. "video_hook" = ONE English sentence (<=18 words) that would make a viewer
  stop scrolling, ONLY when priority >= 7, otherwise "".
- FRESHNESS: today is {today_ist().isoformat()}. Set is_current=false if the article mainly describes events from an earlier
  year rather than a fresh development.

EXISTING THREADS (id | title):
{thread_list}

ARTICLES:
{arts}

Return JSON: {{"items":[{{"i":0,"file":"GS2","exam_relevant":true,"thread_id":null,"new_thread_title":"","category":"",
"sub_topic":"","headline":"<=90 chars","summary":"60-80 words, UPSC angle","key_points":["","",""],"prelims_facts":[],
"gs_paper":"","syllabus_mapping":"","is_international":false,"is_editorial":false,"is_current":true,"image_query":"","priority":5,"priority_why":"","video_hook":""}}]}}"""
    res = llm_json(prompt)
    items = res if isinstance(res, list) else res.get("items", [])
    out = []
    for it in items:
        i = it.get("i")
        if isinstance(i, int) and 0 <= i < len(batch):
            it["_art"] = batch[i]
            out.append(it)
    return out


def assign_thread(it: dict, topics: dict) -> None:
    tid = it.get("thread_id")
    if tid in topics:
        it["_thread_id"], it["_thread_title"] = tid, topics[tid]["title"]
        return
    title = (it.get("new_thread_title") or it.get("headline") or "").strip() or "Misc"
    tid = f"{slugify(title)[:40]}-{sha(title, 4)}"
    it["_thread_id"], it["_thread_title"] = tid, topics.get(tid, {}).get("title", title)


# ----------------------------------------------------------------------------- video bundle
def bundle_item(r: dict, recap: bool = False) -> dict | None:
    v = store.video_for(r)
    if v is None or r.get("status") != "ok" or not r.get("summary"):
        return None
    sec = "EDITORIAL" if r["section"] == "NEWSPAPER" else ("IR" if v == 4 else r["section"])   # names the video stage understands
    return {"news_id": r["id"], "thread_id": r.get("thread_id") or r["id"], "thread_title": r.get("thread_title") or r["title"],
            "headline": r.get("headline") or r["title"], "summary": r["summary"], "key_points": r.get("key_points", []),
            "prelims_facts": r.get("prelims_facts", []), "category": r.get("category", ""),
            "gs_paper": r["section"] if r["section"].startswith("GS") else "", "source": r["source"],
            "image_query": r.get("image_query", ""), "ongoing": True, "section": sec, "video": v, "recap": recap,
            "priority": store.clamp_priority(r.get("priority")), "priority_why": r.get("priority_why", ""),
            "video_hook": r.get("video_hook", ""), "id": r["id"]}


def recap_items(need: dict[int, int], exclude: set[str]) -> list[dict]:
    """Recent stored stories (this cycle) used to top a thin video up. Flagged recap so old video links stay untouched."""
    got: dict[int, int] = defaultdict(int)
    out: list[dict] = []
    for day in reversed(store.load_days()):
        for r in day.get("records", []):
            b = bundle_item(r, recap=True)
            if not b or r["id"] in exclude or got[b["video"]] >= need.get(b["video"], 0):
                continue
            got[b["video"]] += 1
            out.append(b)
    return out


# ----------------------------------------------------------------------------- PDFs + Drive
def publish_pdfs(cyc: dict) -> dict:
    """Rebuild the 5 PDFs from stored days and upload them over the same Drive files. Never raises."""
    rep: dict = {"built": {}, "drive": {"ok": False, "skipped": ""}}
    try:
        built = pdf_builder.build_all(cyc)
        rep["built"] = {s: {k: v for k, v in b.items() if k != "path"} for s, b in built.items()}
    except Exception as e:  # noqa: BLE001
        print(f"[error] PDF build failed: {e}")
        log_event("error", where="pdf build", msg=str(e)[:300])
        rep["drive"]["skipped"] = "PDF build failed"
        return rep
    if PREVIEW:
        rep["drive"]["skipped"] = "preview mode (PDFs built locally, Drive untouched)"
    elif not drive_store.configured():
        rep["drive"]["skipped"] = "DRIVE_CLIENT_ID / DRIVE_CLIENT_SECRET / DRIVE_REFRESH_TOKEN are not set"
        log_event("error", where="drive upload", msg=rep["drive"]["skipped"])
        print(f"[warn] Drive not configured: {rep['drive']['skipped']}. PDFs are saved in the run artifacts only.")
    else:
        label = ""
        if cyc.get("reset") and env("ARCHIVE_OLD_CYCLES", "0") == "1":
            label = f"(cycle ending {cyc.get('cycle_start', '')})"
        try:
            rep["drive"] = drive_store.sync(built, pdf_builder.FILES, label)
        except Exception as e:  # noqa: BLE001
            print(f"[error] Drive upload failed: {e}")
            log_event("error", where="drive upload", msg=str(e)[:300])
            rep["drive"] = {"ok": False, "error": str(e)[:300]}
    log_event("pdf", built={s: b.get("entries") for s, b in rep["built"].items()}, drive_ok=bool(rep["drive"].get("ok")))
    return rep


# ----------------------------------------------------------------------------- main
def bootstrap() -> int:
    cyc = cycle.advance(today_ist(), dry=PREVIEW)
    rep = publish_pdfs(cyc)
    (OUT / "coverage.json").write_text(json.dumps({"cycle": cyc, "pdf": rep, "bootstrap": True}, indent=2, default=str))
    print(f"[bootstrap] Drive folder: {rep['drive'].get('folder_url') or rep['drive'].get('skipped') or rep['drive'].get('error')}")
    return 0 if rep["drive"].get("ok") else 1


def mark_featured(bundle: list[dict], iso: str) -> list[dict]:
    """Decide which stories become videos (highest priority first), flag them in the stored days so the PDFs can show
    [VIDEO FEATURE], and write the ranked list (output/priority_topics.md, output/priority.json). The video step uses the
    same store.pick_featured on the same bundle, so the videos match the tags."""
    featured: list[dict] = []
    for v in (1, 2, 3, 4):
        featured += store.pick_featured([b for b in bundle if b["video"] == v])
    ids = {b["id"] for b in featured}
    if not PREVIEW:
        for d in store.load_days():
            hit = False
            for r in d.get("records", []):
                if r["id"] in ids and not r.get("featured"):
                    r["featured"] = True
                    hit = True
            if hit:
                store.save_day(d)
    ranked = sorted(featured, key=lambda b: -b["priority"])
    (OUT / "priority.json").write_text(json.dumps([{k: b.get(k) for k in ("id", "video", "headline", "priority", "priority_why", "video_hook", "source", "recap")} for b in ranked],
                                                  ensure_ascii=False, indent=2))
    md = [f"# Priority short-video topics - {iso}", "", "## Section 1: Priority Short-Video Topics (ranked)", ""]
    for n, b in enumerate(ranked, 1):
        md += [f"{n}. **{b['headline']}** - Video {b['video']} - priority {b['priority']}/10" + (" (recap)" if b.get("recap") else ""),
               f"   - Hook: {b.get('video_hook') or '(video script writes its own hook)'}",
               f"   - Why: {b.get('priority_why') or 'ranked by importance among today\'s stories'}"]
    md += ["", "## Section 2: Master Current Affairs Notes", "",
           "The full notes are the five Drive PDFs (GS1, GS2, GS3, GS4, Newspaper Article). Stories made into videos carry the "
           "[VIDEO FEATURE] tag there."]
    (OUT / "priority_topics.md").write_text("\n".join(md) + "\n", encoding="utf-8")
    print("[info] video topics by priority: " + "; ".join(f"V{b['video']} {b['priority']}/10 {b['headline'][:40]}" for b in ranked))
    return featured


def main() -> int:
    if "--bootstrap" in sys.argv:
        return bootstrap()
    today = today_ist()
    iso = today.isoformat()
    ts = dt.datetime.now(IST).isoformat(timespec="seconds")
    cyc = cycle.advance(today, dry=PREVIEW)
    print(f"[cycle] {cyc['mode']} mode: day {cyc['day']} of {cyc['window']} (cycle started {cyc['cycle_start']})"
          + (f"; RESET - cleared {len(cyc['removed'])} stored day(s)" if cyc["reset"] else ""))
    log_event("cycle", **{k: cyc[k] for k in ("mode", "window", "cycle_start", "day", "reset")}, removed=cyc["removed"])

    seen = {} if PREVIEW else store.load_seen()
    topics = store.load_topics()
    day = store.load_day(iso) if not PREVIEW else {"date": iso, "records": [], "coverage": {}}
    if PREVIEW:
        print("[preview] PREVIEW MODE: nothing is saved and Drive is not touched; today's stories are processed again")

    fetched, cov = fetch_articles()
    new = []
    for a in fetched:
        if a["id"] in seen:
            cov[a["feed"]]["dup_seen"] += 1
        else:
            new.append(a)
    new_ids = {a["id"] for a in new}
    retry = []
    if not PREVIEW:                                   # earlier stories that only have headline + link: try to summarise again
        for d in store.load_days():
            retry += [{"id": r["id"], "source": r["source"], "title": r["title"], "link": r["link"], "published": "",
                       "snippet": "", "feed": ""} for r in d.get("records", [])
                      if r.get("status") == "needs_summary" and r["id"] not in new_ids]
    retry_ids = {r["id"] for r in retry}
    work = new + retry
    print(f"[info] {len(new)} new stories, {len(retry)} earlier 'needs summary' stories to retry")

    keep, feed_of = [], {a["id"]: a["feed"] for a in new}
    for n, a in enumerate(work):                      # page text (context only) + stale filter
        if n < TEXT_FETCH_MAX:
            a["text"], a["page_date"] = article_info(a["link"])
            d = retention.parse(a.get("page_date"))
            if d and (today - d).days > STALE_ARTICLE_DAYS and a["id"] not in retry_ids:
                print(f"[skip] page says {a['page_date']} (too old): {a['title'][:70]}")
                cov[a["feed"]]["stale"] += 1
                seen[a["id"]] = iso
                continue
        keep.append(a)

    records: list[dict] = []
    failed_batches = 0
    to_llm, overflow = keep[:MAX_ITEMS], keep[MAX_ITEMS:]
    for i in range(0, len(to_llm), ITEMS_PER_BATCH):
        batch = to_llm[i:i + ITEMS_PER_BATCH]
        try:
            res = classify_batch(batch, topics)
        except Exception as e:  # noqa: BLE001 - an overloaded batch must not lose stories: they are kept as "needs summary"
            failed_batches += 1
            print(f"[warn] batch {i // ITEMS_PER_BATCH + 1} failed after all LLM attempts: {e}")
            log_event("error", where=f"classify batch {i // ITEMS_PER_BATCH + 1}", msg=str(e)[:300])
            res = []
        answered = set()
        for it in res:
            a = it["_art"]
            if a["id"] in answered:
                continue
            answered.add(a["id"])
            if it.get("is_current") is False and it.get("exam_relevant") is not False and a["id"] not in retry_ids:
                cov[a["feed"]]["stale"] += 1
                seen[a["id"]] = iso
                continue
            if it.get("exam_relevant") is not False:
                assign_thread(it, topics)
            rec = store.make_record(a, it, iso, ts)
            records.append(rec)
            if rec["section"] != "OTHER" and rec["status"] == "ok":
                store.touch_topic(topics, rec["thread_id"], rec["thread_title"], rec["section"], rec["headline"], iso)
        records += [store.make_record(a, None, iso, ts) for a in batch if a["id"] not in answered]
    records += [store.make_record(a, None, iso, ts) for a in overflow]
    if overflow:
        print(f"[info] {len(overflow)} stories beyond MAX_ITEMS={MAX_ITEMS} stored as 'needs summary' (summarised on a later run)")

    # --- save: retries upgrade their stored record in place; new stories join today's day file (never twice)
    upgraded = 0
    fresh = []
    for r in records:
        if r["id"] in retry_ids:
            if r["status"] == "ok" and not PREVIEW:
                for d in store.load_days():
                    if any(x["id"] == r["id"] for x in d["records"]):
                        store.upgrade_record(d, r["id"], {k: v for k, v in r.items() if k not in ("id", "date", "added_at")})
                        store.save_day(d)
                        upgraded += 1
                        break
        else:
            fresh.append(r)
    before = {r["id"] for r in day["records"]}
    added, skipped = store.merge_records(day, fresh)
    filed_ids = {r["id"] for r in day["records"]} - before
    for rid in filed_ids:
        cov[feed_of[rid]]["filed"] += 1
    for r in fresh:
        seen[r["id"]] = iso
        if r["id"] not in filed_ids:                  # same title already filed today -> a duplicate, not a loss
            cov[feed_of[r["id"]]]["dup_title"] += 1
    day["coverage"] = {"feeds": cov, "added": added, "duplicates_skipped": skipped}
    if not PREVIEW:
        store.save_day(day)
        store.save_seen(seen, today)
        store.prune_topics(topics, TOPIC_KEEP_DAYS, today)
        store.save_topics(topics)

    # --- coverage check: every entry a feed returned is filed, a duplicate, or skipped as old news
    unmatched = []
    for url, c in cov.items():
        accounted = c["filed"] + c["dup_title"] + c["dup_seen"] + c["stale"]
        if c["returned"] != accounted and not c["failed"]:
            unmatched.append(f"{c['source']} {url.split('//')[1][:45]}: returned {c['returned']} but accounted for {accounted}")
    sec_count = Counter(r["section"] for r in day["records"])
    pending = sum(1 for r in day["records"] if r.get("status") == "needs_summary")
    cover = {"cycle": cyc, "feeds": cov, "added": added, "duplicates_skipped": skipped, "upgraded": upgraded,
             "sections_today": dict(sec_count), "needs_summary": pending, "failed_batches": failed_batches,
             "check_ok": not unmatched, "check_issues": unmatched}
    if unmatched:
        log_event("error", where="coverage check", msg="; ".join(unmatched)[:300])

    # --- video bundle: today's summarised stories (+ recaps from this cycle for thin videos)
    bundle = [b for r in day["records"] if r["id"] in filed_ids for b in [bundle_item(r)] if b]
    counts = Counter(b["video"] for b in bundle)
    need = {v: MIN_ITEMS_PER_VIDEO - counts[v] for v in (1, 2, 3, 4) if counts[v] < MIN_ITEMS_PER_VIDEO}
    if need:
        recaps = recap_items(need, {b["news_id"] for b in bundle})
        if recaps:
            print(f"[info] topped up with {len(recaps)} recap item(s) for video(s) {sorted({r['video'] for r in recaps})}")
        bundle += recaps
    counts = Counter(b["video"] for b in bundle)
    log_event("collected", added=added, per_section=dict(sec_count), per_video={str(v): counts.get(v, 0) for v in (1, 2, 3, 4)})
    featured = mark_featured(bundle, iso)
    cover["featured"] = len(featured)
    pdf = publish_pdfs(cyc)
    cover["pdf"] = pdf
    (OUT / "coverage.json").write_text(json.dumps(cover, ensure_ascii=False, indent=2, default=str))

    (OUT / "bundle.json").write_text(json.dumps({"date": iso, "drive_url": drive_store.folder_url(), "items": bundle},
                                                ensure_ascii=False, indent=2))
    print(f"[done] {added} stories stored today ({dict(sec_count)}), {pending} awaiting summary, {upgraded} upgraded; "
          "items per video: " + ", ".join(f"V{v}={counts.get(v, 0)}" for v in (1, 2, 3, 4)))
    if failed_batches and not added and not upgraded:
        print(f"[error] all LLM batches failed; try the run again later")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
