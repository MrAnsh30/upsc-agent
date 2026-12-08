"""File-based storage (committed to the repo by the workflow): day files, seen IDs, topic index.

data/days/<date>.json   one file per day: {"date", "records": [...], "coverage": {...}}
data/seen_ids.json      {record_id: first_seen_date}, kept SEEN_DAYS days (duplicate prevention)
data/topic_index.json   {thread_id: {"title","first","last","count","section","headlines":[...]}}

Section keys: GS1, GS2, GS3, GS4, NEWSPAPER (editorials/opinion/explainers), OTHER (headline-only index).
International-relations stories keep their own flag `ir` and are filed under GS2 (or NEWSPAPER if editorial).
"""
from __future__ import annotations

import datetime as dt
import json
import re
from pathlib import Path

from common import env, sha

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
DAYS = DATA / "days"
SEEN = DATA / "seen_ids.json"
TOPICS = DATA / "topic_index.json"
SEEN_DAYS = int(env("SEEN_DAYS", "30") or 30)
ITEMS_PER_VIDEO = int(env("ITEMS_PER_VIDEO", "5") or 5)    # stories per video: the top-priority ones
SECTIONS = ("GS1", "GS2", "GS3", "GS4", "NEWSPAPER", "OTHER")
CATEGORY_TO_GS = {
    "Polity & Governance": "GS2", "Social Issues & Welfare": "GS2", "International Relations": "GS2",
    "Economy": "GS3", "Environment & Ecology": "GS3", "Science & Technology": "GS3",
    "Internal Security & Defence": "GS3", "History, Art & Culture": "GS1", "Geography": "GS1", "Ethics & Misc": "GS4",
}
VIDEO_OF = {"GS1": 1, "GS2": 1, "GS3": 2, "GS4": 2, "NEWSPAPER": 3}


def _read(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def _write(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def file_section(it: dict) -> str:
    """Exactly one of GS1/GS2/GS3/GS4/NEWSPAPER/OTHER. Editorials/opinion/explainers -> NEWSPAPER; stories the model marked
    not exam-relevant -> OTHER; everything else by GS paper (international relations -> GS2)."""
    f = str(it.get("file") or "").upper().strip()
    if f == "OTHER" or it.get("exam_relevant") is False:
        return "OTHER"
    if f == "NEWSPAPER" or it.get("is_editorial") is True:
        return "NEWSPAPER"
    if f in ("GS1", "GS2", "GS3", "GS4"):
        return f
    gs = re.sub(r"\s+", "", str(it.get("gs_paper") or "")).upper()
    if gs in ("GS1", "GS2", "GS3", "GS4"):
        return gs
    cat = (it.get("category") or "").strip()
    if cat == "International Relations" or it.get("is_international") is True:
        return "GS2"
    return CATEGORY_TO_GS.get(cat, "GS2")


def video_for(rec: dict) -> int | None:
    """V1 GS1+GS2 (no IR), V2 GS3+GS4, V3 NEWSPAPER (incl. editorial IR), V4 international non-editorial. OTHER: none."""
    sec = rec.get("section")
    if sec == "OTHER":
        return None
    if sec == "NEWSPAPER":
        return 3
    if rec.get("ir"):
        return 4
    return VIDEO_OF.get(sec)


# ----------------------------------------------------------------------------- seen ids
def load_seen() -> dict[str, str]:
    return _read(SEEN, {})


def save_seen(seen: dict[str, str], today: dt.date) -> None:
    cutoff = (today - dt.timedelta(days=SEEN_DAYS)).isoformat()
    _write(SEEN, {k: v for k, v in sorted(seen.items()) if v >= cutoff})


# ----------------------------------------------------------------------------- day files
def day_path(date: str) -> Path:
    return DAYS / f"{date}.json"


def load_day(date: str) -> dict:
    return _read(day_path(date), {"date": date, "records": [], "coverage": {}})


def save_day(day: dict) -> None:
    _write(day_path(day["date"]), day)


def load_days() -> list[dict]:
    """All stored days, oldest first."""
    return [_read(p, {}) for p in sorted(DAYS.glob("*.json"))] if DAYS.exists() else []


def merge_records(day: dict, new: list[dict]) -> tuple[int, int]:
    """Add records to a day, never twice (same id, or same normalised title+section). Returns (added, skipped)."""
    have = {r["id"] for r in day["records"]}
    titles = {(re.sub(r"[^a-z0-9]", "", r["title"].lower()), r["section"]) for r in day["records"]}
    added = skipped = 0
    for r in new:
        key = (re.sub(r"[^a-z0-9]", "", r["title"].lower()), r["section"])
        if r["id"] in have or key in titles:
            skipped += 1
            continue
        day["records"].append(r)
        have.add(r["id"])
        titles.add(key)
        added += 1
    return added, skipped


def upgrade_record(day: dict, rec_id: str, fields: dict) -> bool:
    """Replace a 'needs summary' record in place (same id) once a summary exists."""
    for i, r in enumerate(day["records"]):
        if r["id"] == rec_id:
            day["records"][i] = {**r, **fields, "status": "ok"}
            return True
    return False


# ----------------------------------------------------------------------------- topic index
def load_topics() -> dict[str, dict]:
    return _read(TOPICS, {})


def save_topics(t: dict[str, dict]) -> None:
    _write(TOPICS, t)


def touch_topic(topics: dict, thread_id: str, title: str, section: str, headline: str, date: str) -> None:
    t = topics.setdefault(thread_id, {"title": title, "first": date, "last": date, "count": 0, "section": section, "headlines": []})
    t.update(last=date, section=section, count=t["count"] + 1)
    t["headlines"] = (t["headlines"] + [f"[{date}] {headline}"])[-15:]


def prune_topics(topics: dict, keep_days: int, today: dt.date) -> int:
    cutoff = (today - dt.timedelta(days=keep_days)).isoformat()
    old = [k for k, v in topics.items() if v["last"] < cutoff]
    for k in old:
        del topics[k]
    return len(old)


def make_record(art: dict, it: dict | None, date: str, ts: str) -> dict:
    """Build a stored record from a feed article and (optionally) the model's notes for it."""
    it = it or {}
    sec = file_section(it) if it else "OTHER"
    base = {"id": art["id"], "date": date, "added_at": ts, "source": art["source"], "title": art["title"],
            "link": art["link"], "section": sec}
    if not it or not it.get("summary"):
        return {**base, "status": "needs_summary", "ir": False, "summary": "", "key_points": [], "prelims_facts": [],
                "category": "", "syllabus": "", "thread_id": "", "thread_title": "", "image_query": ""}
    if sec == "OTHER":
        return {**base, "status": "ok", "ir": False, "summary": "", "key_points": [], "prelims_facts": [], "category": "",
                "syllabus": "", "thread_id": "", "thread_title": "", "image_query": ""}
    rec = {**base, "status": "ok", "headline": it.get("headline") or art["title"],
           "ir": bool(it.get("is_international")) or it.get("category") == "International Relations",
           "summary": it["summary"], "key_points": it.get("key_points") or [], "prelims_facts": it.get("prelims_facts") or [],
           "category": it.get("category", ""), "syllabus": it.get("syllabus_mapping", ""),
           "thread_id": it.get("_thread_id", ""), "thread_title": it.get("_thread_title", ""),
           "image_query": (it.get("image_query") or "").strip(),
           "priority": clamp_priority(it.get("priority")), "priority_why": str(it.get("priority_why") or "")[:140],
           "video_hook": str(it.get("video_hook") or "")[:160]}
    return rec


def clamp_priority(v) -> int:
    """Importance 1-10 (10 = most important). Missing or unreadable -> 5 (middle), so old records are never favoured or buried."""
    try:
        return max(1, min(10, int(round(float(v)))))
    except (TypeError, ValueError):
        return 5


def pick_featured(items: list[dict], cap: int | None = None) -> list[dict]:
    """The stories that make a video: the highest priority first. Not random: ties go to the story that is not a recap,
    then to the earlier one in the list. One story per thread is taken first so a video does not repeat the same issue;
    leftover places are filled with the next best stories (including a second one on a thread). Works on bundle items or records."""
    cap = cap or ITEMS_PER_VIDEO
    ranked = sorted(enumerate(items), key=lambda p: (-clamp_priority(p[1].get("priority")), bool(p[1].get("recap")), p[0]))
    chosen, threads = [], set()
    for _, it in ranked:
        t = it.get("thread_id") or it.get("news_id") or it.get("id")
        if t not in threads and len(chosen) < cap:
            chosen.append(it)
            threads.add(t)
    for _, it in ranked:
        if len(chosen) < cap and not any(it is c for c in chosen):
            chosen.append(it)
    return sorted(chosen, key=lambda it: (-clamp_priority(it.get("priority")), bool(it.get("recap"))))


if __name__ == "__main__":
    assert file_section({"file": "GS3"}) == "GS3"
    assert file_section({"file": "GS1", "is_editorial": True}) == "NEWSPAPER"
    assert file_section({"gs_paper": "GS1", "category": "Geography"}) == "GS1"
    assert file_section({"category": "International Relations"}) == "GS2"
    assert file_section({"file": "GS2", "exam_relevant": False}) == "OTHER"
    assert file_section({"category": "Economy"}) == "GS3"
    ir = {"section": "GS2", "ir": True}
    assert video_for(ir) == 4 and video_for({"section": "GS2", "ir": False}) == 1
    assert video_for({"section": "NEWSPAPER", "ir": True}) == 3 and video_for({"section": "OTHER"}) is None
    assert video_for({"section": "GS4"}) == 2
    pool = [{"news_id": "a", "thread_id": "t1", "priority": 6}, {"news_id": "b", "thread_id": "t1", "priority": 9},
            {"news_id": "c", "thread_id": "t2", "priority": 8}, {"news_id": "d", "thread_id": "t3", "priority": 3},
            {"news_id": "e", "thread_id": "t4", "priority": None}, {"news_id": "f", "thread_id": "t5", "priority": 8, "recap": True}]
    top = [x["news_id"] for x in pick_featured(pool, 3)]
    assert top == ["b", "c", "f"], top                       # highest first; one per thread; a recap loses a tie
    assert [x["news_id"] for x in pick_featured(pool, 6)][:2] == ["b", "c"] and len(pick_featured(pool, 6)) == 6
    assert len(pick_featured(pool[:2], 5)) == 2              # fewer stories than places: all of them
    assert clamp_priority("11") == 10 and clamp_priority(0) == 1 and clamp_priority(None) == 5 and clamp_priority("x") == 5
    assert pick_featured(pool, 3) == pick_featured(list(pool), 3)    # the same input always gives the same videos
    r = make_record({"id": "i", "source": "s", "title": "t", "link": "l"},
                    {"summary": "x", "file": "GS2", "priority": 9, "priority_why": "why", "video_hook": "hook"}, "2026-12-08", "ts")
    assert r["priority"] == 9 and r["priority_why"] == "why" and r["video_hook"] == "hook"
    assert make_record({"id": "i", "source": "s", "title": "t", "link": "l"}, {"summary": "x", "file": "GS2"}, "d", "ts")["priority"] == 5
    day = {"date": "2026-11-30", "records": []}
    a = lambda i, t, s="GS1": {"id": i, "title": t, "section": s}
    assert merge_records(day, [a("1", "Hello World"), a("2", "Hello  world!"), a("1", "x"), a("3", "Hello World", "GS2")]) == (2, 2)
    day["records"][0]["status"] = "needs_summary"
    assert upgrade_record(day, "1", {"summary": "s"}) and day["records"][0]["status"] == "ok"
    t = {}
    touch_topic(t, "x", "X", "GS2", "h", "2026-11-01"); touch_topic(t, "x", "X", "GS2", "h2", "2026-11-02")
    assert t["x"]["count"] == 2 and prune_topics(t, 5, dt.date(2026, 12, 1)) == 1
    r = make_record({"id": "z", "source": "S", "title": "T", "link": "https://a.b/c"}, None, "2026-11-30", "ts")
    assert r["status"] == "needs_summary"
    print("store self-test OK")
