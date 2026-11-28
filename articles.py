"""Constitutional Articles for Video 3.

Two sources feed the video every day:
  1. Articles that today's news items were tagged with (the news writer names them while summarising).
  2. A curated pool of high-yield Articles, rotated daily, so the video is never empty and never repeats
     an Article that was covered in the last 60 days.

Only well-known Article numbers and short official-style titles live in POOL; the explanation text is written
by the LLM under strict "textbook facts only" rules and the Article numbers are validated here.
"""
from __future__ import annotations

import datetime as dt
import re

from common import SECTION_VIDEO, llm_json, sha

ARTICLES_PER_VIDEO = 4

POOL: list[tuple[str, str]] = [
    ("Article 12", "Definition of 'State'"),
    ("Article 13", "Laws inconsistent with or in derogation of Fundamental Rights"),
    ("Article 14", "Equality before law"),
    ("Article 15", "Prohibition of discrimination on grounds of religion, race, caste, sex or place of birth"),
    ("Article 16", "Equality of opportunity in matters of public employment"),
    ("Article 17", "Abolition of untouchability"),
    ("Article 19", "Protection of certain rights regarding freedom of speech, etc."),
    ("Article 20", "Protection in respect of conviction for offences"),
    ("Article 21", "Protection of life and personal liberty"),
    ("Article 21A", "Right to education"),
    ("Article 22", "Protection against arrest and detention in certain cases"),
    ("Article 25", "Freedom of conscience and free profession, practice and propagation of religion"),
    ("Article 29", "Protection of interests of minorities"),
    ("Article 30", "Right of minorities to establish and administer educational institutions"),
    ("Article 32", "Right to constitutional remedies"),
    ("Article 40", "Organisation of village panchayats"),
    ("Article 44", "Uniform civil code for citizens"),
    ("Article 48A", "Protection and improvement of environment and safeguarding of forests and wildlife"),
    ("Article 50", "Separation of judiciary from executive"),
    ("Article 51", "Promotion of international peace and security"),
    ("Article 51A", "Fundamental duties"),
    ("Article 72", "Power of the President to grant pardons, etc."),
    ("Article 74", "Council of Ministers to aid and advise the President"),
    ("Article 75", "Other provisions as to Ministers"),
    ("Article 79", "Constitution of Parliament"),
    ("Article 102", "Disqualifications for membership of Parliament"),
    ("Article 105", "Powers, privileges, etc., of the Houses of Parliament"),
    ("Article 110", "Definition of 'Money Bills'"),
    ("Article 112", "Annual Financial Statement"),
    ("Article 123", "Power of the President to promulgate Ordinances during recess of Parliament"),
    ("Article 124", "Establishment and constitution of the Supreme Court"),
    ("Article 136", "Special leave to appeal by the Supreme Court"),
    ("Article 141", "Law declared by the Supreme Court to be binding on all courts"),
    ("Article 142", "Enforcement of decrees and orders of the Supreme Court"),
    ("Article 143", "Power of the President to consult the Supreme Court"),
    ("Article 148", "Comptroller and Auditor-General of India"),
    ("Article 153", "Governors of States"),
    ("Article 163", "Council of Ministers to aid and advise the Governor"),
    ("Article 200", "Assent to Bills by the Governor"),
    ("Article 213", "Power of the Governor to promulgate Ordinances"),
    ("Article 226", "Power of High Courts to issue certain writs"),
    ("Article 243G", "Powers, authority and responsibilities of Panchayats"),
    ("Article 246", "Subject-matter of laws made by Parliament and by State Legislatures"),
    ("Article 249", "Power of Parliament to legislate on a State List matter in the national interest"),
    ("Article 262", "Adjudication of disputes relating to waters of inter-State rivers"),
    ("Article 263", "Provisions with respect to an Inter-State Council"),
    ("Article 280", "Finance Commission"),
    ("Article 300A", "Persons not to be deprived of property save by authority of law"),
    ("Article 301", "Freedom of trade, commerce and intercourse"),
    ("Article 311", "Dismissal, removal or reduction in rank of persons employed in civil capacities"),
    ("Article 312", "All-India Services"),
    ("Article 315", "Public Service Commissions for the Union and for the States"),
    ("Article 324", "Superintendence, direction and control of elections vested in an Election Commission"),
    ("Article 326", "Elections to the House of the People and State Assemblies to be on the basis of adult suffrage"),
    ("Article 329", "Bar to interference by courts in electoral matters"),
    ("Article 338", "National Commission for Scheduled Castes"),
    ("Article 340", "Appointment of a Commission to investigate the conditions of backward classes"),
    ("Article 343", "Official language of the Union"),
    ("Article 352", "Proclamation of Emergency"),
    ("Article 355", "Duty of the Union to protect States against external aggression and internal disturbance"),
    ("Article 356", "Provisions in case of failure of constitutional machinery in States"),
    ("Article 360", "Provisions as to financial emergency"),
    ("Article 368", "Power of Parliament to amend the Constitution and procedure therefor"),
    ("Article 370", "Temporary provisions with respect to the State of Jammu and Kashmir"),
    ("Article 371", "Special provisions with respect to certain States"),
]
POOL_TITLES = dict(POOL)

_ARTICLE_RE = re.compile(r"^(?:article|art)\.?\s*(\d{1,3})\s*([A-Za-z]{0,2})$", re.I)
_BARE_RE = re.compile(r"^(\d{1,3})\s*([A-Za-z]{0,2})$")
_GS = {"GS1", "GS2", "GS3", "GS4", "Prelims"}


def normalise(label) -> str | None:
    """'art. 21a' -> 'Article 21A'; '21' -> 'Article 21'. Anything that is not an Article number (a Schedule, a Part,
    free text, a number outside 1-395) returns None, so a made-up tag can never reach the Sheet."""
    s = re.sub(r"\(.*?\)", "", str(label or "")).strip().replace("–", "-")
    m = _ARTICLE_RE.match(s) or _BARE_RE.match(s)
    if not m:
        return None
    num, suffix = int(m.group(1)), m.group(2).upper()
    if not 1 <= num <= 395:
        return None
    return f"Article {num}{suffix}"


def pick_from_pool(n: int, exclude: set[str], today: dt.date) -> list[tuple[str, str]]:
    """Deterministic daily rotation over articles not covered recently (restarts the cycle if all were used)."""
    pool = [p for p in POOL if p[0] not in exclude]
    if len(pool) < n:
        pool = POOL[:]
    start = (today.toordinal() * max(n, 1)) % len(pool)
    return [pool[(start + k) % len(pool)] for k in range(min(n, len(pool)))]


def merge_tags(tags: list[dict]) -> list[dict]:
    """Collapse the Article tags found in today's news into one entry per Article (first news item wins)."""
    seen: dict[str, dict] = {}
    for t in tags:
        art = normalise(t.get("article"))
        if not art or art in seen:
            continue
        seen[art] = {**t, "article": art}
    return list(seen.values())


def _fallback_card(entry: dict) -> dict:
    title = entry.get("title") or POOL_TITLES.get(entry["article"], "")
    return {"headline": f"{entry['article']} - {title}"[:90],
            "summary": f"{entry['article']} deals with: {title}. Revise what it provides, who it applies to and how it "
                       f"appears in current affairs.",
            "key_points": [title] if title else [], "prelims_facts": [], "gs_paper": "GS2",
            "image_query": "Parliament House New Delhi"}


def build_cards(entries: list[dict]) -> list[dict]:
    """One revision card per entry ({'article','title','news_headline','news_note'}); never raises."""
    listing = "\n".join(
        f"[{i}] {e['article']} | {e.get('title') or POOL_TITLES.get(e['article'], '(name it)')}"
        + (f" | TODAY'S NEWS: {e['news_headline']} - {e.get('news_note', '')}" if e.get("news_headline") else "")
        for i, e in enumerate(entries))
    prompt = f"""You write UPSC revision cards on Articles of the Constitution of India, in YOUR OWN WORDS.
RULES
- State only well-established textbook facts about what the Article provides. If you are not certain of an amendment
  year, case name, number or exact clause, leave it out. Never invent clauses.
- If TODAY'S NEWS is given, add ONE sentence on how that news connects to the Article, using only the news text given.
- headline: "<Article number> - <short name>", at most 90 characters.
- summary: 50-70 words: what the Article provides + why it matters for UPSC (Prelims angle and Mains angle).
- key_points: 3 short points. prelims_facts: up to 2 exam-style facts you are certain about (else []).
- gs_paper: one of GS1, GS2, GS3, GS4, Prelims (most Articles are GS2).
- image_query: 2-4 words naming a real PLACE or BUILDING that can be photographed, such as "Supreme Court of India
  building", "Parliament House New Delhi" or "Rashtrapati Bhavan". Never an abstract idea.

ARTICLES:
{listing}

Return JSON: {{"cards":[{{"i":0,"headline":"","summary":"","key_points":["","",""],"prelims_facts":[],"gs_paper":"GS2","image_query":""}}]}}"""
    cards: dict[int, dict] = {}
    try:
        res = llm_json(prompt)
        for c in (res if isinstance(res, list) else res.get("cards", [])):
            i = c.get("i")
            if isinstance(i, int) and 0 <= i < len(entries) and c.get("headline") and c.get("summary"):
                gs = c.get("gs_paper") if c.get("gs_paper") in _GS else "GS2"
                cards[i] = {"headline": str(c["headline"])[:90], "summary": str(c["summary"]),
                            "key_points": [str(x) for x in (c.get("key_points") or [])][:4],
                            "prelims_facts": [str(x) for x in (c.get("prelims_facts") or [])][:3],
                            "gs_paper": gs, "image_query": str(c.get("image_query") or "").strip()}
    except Exception as e:  # noqa: BLE001 - the video must not depend on one LLM call
        print(f"[warn] article cards LLM failed ({e}); using plain cards")
    return [cards.get(i) or _fallback_card(e) for i, e in enumerate(entries)]


def build_article_items(tags: list[dict], recent: set[str], today: dt.date, ts: str,
                        target: int = ARTICLES_PER_VIDEO) -> tuple[list[dict], list[dict]]:
    """Returns (bundle_items for Video 3, records for the Constitutional_Articles tab).

    tags   - Article tags the news writer attached to today's items
    recent - Articles already recorded in the last 60 days (never repeated by the pool top-up)
    """
    iso = today.isoformat()
    entries = merge_tags(tags)[:target]
    have = {e["article"] for e in entries}
    for art, title in pick_from_pool(target - len(entries), recent | have, today):
        if art not in have:
            entries.append({"article": art, "title": title, "pool": True})
            have.add(art)
    for e in entries:
        e["title"] = e.get("title") or POOL_TITLES.get(e["article"], "")
    cards = build_cards(entries)

    items, records = [], []
    for e, c in zip(entries, cards):
        rid = "art-" + sha(f"{e['article']}|{e.get('news_id') or 'pool'}|{iso}", 12)
        source = e.get("source") or "Constitution of India"
        items.append({
            "news_id": rid, "thread_id": "constitutional-articles", "thread_title": "Constitutional Articles",
            "headline": c["headline"], "summary": c["summary"], "key_points": c["key_points"],
            "prelims_facts": c["prelims_facts"], "category": "Constitutional Articles", "gs_paper": c["gs_paper"],
            "source": source, "image_query": c["image_query"], "ongoing": False, "recap": False,
            "section": "ARTICLES", "video": SECTION_VIDEO["ARTICLES"], "article": e["article"]})
        records.append({
            "Created_On": iso, "Article": e["article"], "Topic_Name": c["headline"],
            "Category": f"Constitutional Articles ({c['gs_paper']})", "Summary": c["summary"], "Source": source,
            "Source_URL": e.get("link", ""), "Video_Number": SECTION_VIDEO["ARTICLES"], "Status": "Collected",
            "Timestamp": ts, "Record_ID": rid})
    return items, records


if __name__ == "__main__":  # self-test (no network)
    assert normalise("art. 21a") == "Article 21A" and normalise("Article 21 (1)") == "Article 21"
    assert normalise("21") == "Article 21" and normalise("Article 370") == "Article 370"
    assert normalise("Seventh Schedule") is None and normalise("Article 999") is None and normalise(None) is None
    assert all(normalise(a) == a for a, _ in POOL), "pool entries must be canonical"
    assert len({a for a, _ in POOL}) == len(POOL), "pool has duplicates"
    d = dt.date(2026, 11, 26)
    a = pick_from_pool(4, set(), d)
    assert len(a) == 4 and len({x[0] for x in a}) == 4
    b = pick_from_pool(4, {x[0] for x in a}, d)
    assert not ({x[0] for x in a} & {x[0] for x in b}), "recent articles must be excluded"
    assert len(pick_from_pool(4, {x[0] for x in POOL}, d)) == 4, "cycle restarts when everything was used"
    m = merge_tags([{"article": "Article 21", "news_id": "n1"}, {"article": "art 21", "news_id": "n2"}, {"article": "Part III"}])
    assert [x["article"] for x in m] == ["Article 21"] and m[0]["news_id"] == "n1"
    print("articles self-test OK")
