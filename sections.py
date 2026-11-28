"""Section tabs of the Master Sheet: GS1, GS2, GS3, GS4, Important_Articles (newspaper articles & editorials),
International_Relations, plus the Deletion_Log. Handles classification, duplicate prevention, the 5-year purge of
old news records in every tab, and "recap" items used when a video would otherwise have too little content.

Everything that decides something (classification, duplicate detection, expiry) is a pure function so it can be
tested without Google access; the thin functions around them do the Sheet I/O.
"""
from __future__ import annotations

import datetime as dt
import re

import retention
from common import (DELETION_HEADERS, DELETION_SHEET, SECTION_HEADERS, SECTION_TABS,
                    SECTION_NAMES, SECTION_VIDEO, delete_rows, ensure_ws, log_event, update_purge_log)

# Used when the news writer did not give a usable GS paper (or said "Prelims").
CATEGORY_TO_GS = {
    "Polity & Governance": "GS2", "Social Issues & Welfare": "GS2", "International Relations": "GS2",
    "Economy": "GS3", "Environment & Ecology": "GS3", "Science & Technology": "GS3",
    "Internal Security & Defence": "GS3",
    "History, Art & Culture": "GS1", "Geography": "GS1",
    "Ethics & Misc": "GS4",
}


# ----------------------------------------------------------------------------- classification (pure)
def section_for(item: dict) -> str:
    """GS1 / GS2 / GS3 / GS4 / EDITORIAL / IR for a news item. International stories always go to IR (Video 4);
    editorials and analytical explainers go to EDITORIAL (Video 3, "important newspaper articles")."""
    cat = (item.get("category") or "").strip()
    if cat == "International Relations" or item.get("is_international") is True:
        return "IR"
    if item.get("is_editorial") is True:
        return "EDITORIAL"
    gs = re.sub(r"\s+", "", str(item.get("gs_paper") or "")).upper()
    if gs in ("GS1", "GS2", "GS3", "GS4"):
        return gs
    return CATEGORY_TO_GS.get(cat, "GS2")


def category_label(section: str, category: str) -> str:
    if section == "IR":
        return "International Relations & News"
    if section == "EDITORIAL":
        return "Important Articles & Editorials"
    return f"{section} - {category}" if category else section


def headers_for(section: str) -> list[str]:
    return SECTION_HEADERS


def tab_columns(section: str) -> tuple[str, str]:
    """(date column, topic column) that define a duplicate in this tab."""
    return ("Date", "Topic_Name")


def news_record(section: str, item: dict, art: dict, iso: str, ts: str) -> dict:
    return {"Date": iso, "Topic_Name": item["headline"], "Category": category_label(section, item.get("category", "")),
            "Summary": item["summary"], "Source": art["source"], "Source_URL": art["link"],
            "Video_Number": SECTION_VIDEO[section], "Status": "Collected", "Timestamp": ts, "Record_ID": art["id"]}


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (s or "").lower())


def _pad(row: list[str], n: int) -> list[str]:
    return row + [""] * (n - len(row))


# ----------------------------------------------------------------------------- duplicates (pure + I/O)
def find_duplicate_rows(vals: list[list[str]], id_col: str, date_col: str, topic_col: str) -> list[int]:
    """1-indexed sheet rows (header = row 1) that repeat an earlier row: same Record_ID, or same date + topic."""
    if not vals:
        return []
    hdr = vals[0]
    try:
        i_id, i_d, i_t = hdr.index(id_col), hdr.index(date_col), hdr.index(topic_col)
    except ValueError:
        return []
    seen_ids: set[str] = set()
    seen_keys: set[tuple[str, str]] = set()
    dups: list[int] = []
    for r, row in enumerate(vals[1:], start=2):
        row = _pad(row, len(hdr))
        rid, key = row[i_id].strip(), (row[i_d].strip(), _norm(row[i_t]))
        if not rid and not key[1]:
            continue                                   # blank row
        if (rid and rid in seen_ids) or (key[1] and key in seen_keys):
            dups.append(r)
            continue
        if rid:
            seen_ids.add(rid)
        if key[1]:
            seen_keys.add(key)
    return dups


def remove_duplicates(sh, ws, section: str) -> int:
    date_col, topic_col = tab_columns(section)
    dups = find_duplicate_rows(ws.get_all_values(), "Record_ID", date_col, topic_col)
    if dups:
        delete_rows(sh, ws, dups)
        print(f"[sheet] {ws.title}: removed {len(dups)} duplicate row(s)")
    return len(dups)


def dedupe_all(sh, tabs: dict) -> dict[str, int]:
    removed = {}
    for section in SECTION_TABS:
        try:
            removed[section] = remove_duplicates(sh, tabs[section], section)
        except Exception as e:  # noqa: BLE001 - a failed cleanup must not stop the day's run
            print(f"[warn] duplicate check failed for {section}: {e}")
            log_event("error", where=f"dedupe {section}", msg=str(e))
    log_event("dedupe", removed=removed)
    return removed


def append_unique(ws, section: str, records: list[dict]) -> tuple[int, int]:
    """Append records that are not already in the tab (by Record_ID or date+topic). Returns (added, skipped)."""
    date_col, topic_col = tab_columns(section)
    vals = ws.get_all_values()
    hdr = vals[0] if vals else headers_for(section)
    ids: set[str] = set()
    keys: set[tuple[str, str]] = set()
    if vals:
        i_id, i_d, i_t = hdr.index("Record_ID"), hdr.index(date_col), hdr.index(topic_col)
        for row in vals[1:]:
            row = _pad(row, len(hdr))
            ids.add(row[i_id].strip())
            keys.add((row[i_d].strip(), _norm(row[i_t])))
    rows, skipped = [], 0
    for rec in records:
        rid, key = str(rec["Record_ID"]), (str(rec[date_col]), _norm(str(rec[topic_col])))
        if rid in ids or key in keys:
            skipped += 1
            continue
        ids.add(rid)
        keys.add(key)
        rows.append([str(rec.get(h, "")) for h in hdr])          # follow the live header order
    if rows:
        ws.append_rows(rows, value_input_option="RAW")
    return len(rows), skipped


def write_records(tabs: dict, by_section: dict[str, list[dict]]) -> dict[str, int]:
    added: dict[str, int] = {}
    for section, recs in by_section.items():
        if not recs:
            continue
        n, skipped = append_unique(tabs[section], section, recs)
        added[section] = n
        print(f"[sheet] {SECTION_TABS[section]}: +{n} new row(s), {skipped} duplicate(s) skipped")
    log_event("sheet_update", added=added)
    return added


# ----------------------------------------------------------------------------- tabs
def ensure_section_tabs(sh) -> dict:
    tabs = {s: ensure_ws(sh, title, headers_for(s)) for s, title in SECTION_TABS.items()}
    tabs["LOG"] = ensure_ws(sh, DELETION_SHEET, DELETION_HEADERS)
    return tabs


# ----------------------------------------------------------------------------- 5-year retention for news records
def find_expired_records(vals: list[list[str]], today: dt.date) -> list[tuple[int, dict]]:
    """(sheet row, record) of every news record older than 5 years, judged by its creation Date (Timestamp as backup)."""
    if not vals:
        return []
    hdr = vals[0]
    out = []
    for r, row in enumerate(vals[1:], start=2):
        rec = dict(zip(hdr, _pad(row, len(hdr))))
        created = retention.parse(rec.get("Date")) or retention.parse(rec.get("Timestamp"))
        if retention.record_expired(created, today):
            out.append((r, rec))
    return out


def purge_old_records(sh, tabs: dict, today: dt.date) -> list[dict]:
    """Checked on every run in EVERY section tab. Each deletion is logged (Deletion_Log tab + output/purge_log.json)
    BEFORE its rows are removed. A failure in one tab never stops the others or the run."""
    deleted_all: list[dict] = []
    for section, title in SECTION_TABS.items():
        try:
            ws = tabs[section]
            expired = find_expired_records(ws.get_all_values(), today)
            if not expired:
                continue
            deleted = [{"Section": SECTION_NAMES[section], "Record_ID": rec.get("Record_ID", ""),
                        "Topic_Name": rec.get("Topic_Name", ""), "Date": rec.get("Date", "")} for _, rec in expired]
            tabs["LOG"].append_rows(
                [[today.isoformat(), d["Section"], d["Record_ID"], d["Topic_Name"], d["Date"], "Older than 5 years"]
                 for d in deleted], value_input_option="RAW")
            deleted_all += deleted
            update_purge_log(records=deleted_all)
            delete_rows(sh, ws, [r for r, _ in expired])
            print(f"[sheet] {title}: deleted {len(deleted)} record(s) older than 5 years (logged)")
        except Exception as e:  # noqa: BLE001
            print(f"[warn] 5-year retention check failed for {title}: {e}")
            log_event("error", where=f"purge_records {title}", msg=str(e))
    if not deleted_all:
        print("[sheet] news records: nothing older than 5 years")
    log_event("purge_records", deleted=len(deleted_all))
    return deleted_all


# ----------------------------------------------------------------------------- recap items
def recap_items(ws_news, need: dict[int, int], today: dt.date, exclude: set[str], days: int = 21) -> list[dict]:
    """Recent stories from News_Log used to top a video up to the minimum content. They are NOT new Sheet rows,
    and are flagged recap=True so the uploader does not overwrite the original video links."""
    vals = ws_news.get_all_values()
    if not vals or not any(need.values()):
        return []
    hdr = vals[0]
    ix = {h: i for i, h in enumerate(hdr)}
    need_cols = ("News_ID", "Date", "Topic", "Headline", "Summary", "Key_Points", "Prelims_Facts", "GS_Paper", "Source")
    if any(c not in ix for c in need_cols):
        return []
    got = {v: 0 for v in need}
    out: list[dict] = []
    for row in reversed(vals[1:]):                              # newest first
        row = _pad(row, len(hdr))
        nid, d = row[ix["News_ID"]], retention.parse(row[ix["Date"]])
        if not nid or nid in exclude or d is None or (today - d).days > days:
            continue
        section = section_for({"category": row[ix["Topic"]], "gs_paper": row[ix["GS_Paper"]]})
        video = SECTION_VIDEO[section]
        if got.get(video, 0) >= need.get(video, 0):
            continue
        got[video] = got.get(video, 0) + 1
        out.append({
            "news_id": nid, "thread_id": row[ix["Thread_ID"]] if "Thread_ID" in ix else "",
            "thread_title": row[ix["Headline"]], "headline": row[ix["Headline"]], "summary": row[ix["Summary"]],
            "key_points": [p.strip() for p in row[ix["Key_Points"]].split("|") if p.strip()],
            "prelims_facts": [p.strip() for p in row[ix["Prelims_Facts"]].split("|") if p.strip()],
            "category": row[ix["Topic"]], "gs_paper": row[ix["GS_Paper"]], "source": row[ix["Source"]],
            "image_query": "", "ongoing": True, "recap": True, "section": section, "video": video})
    return out


def recap_editorials(ws_ed, n: int, today: dt.date, exclude: set[str], days: int = 21) -> list[dict]:
    """Video 3 top-up: recent entries of the Important_Articles tab (newest first). Not new Sheet rows (recap=True)."""
    vals = ws_ed.get_all_values()
    if n <= 0 or not vals:
        return []
    hdr = vals[0]
    ix = {h: i for i, h in enumerate(hdr)}
    if any(c not in ix for c in ("Date", "Topic_Name", "Summary", "Source", "Record_ID")):
        return []
    out: list[dict] = []
    for row in reversed(vals[1:]):
        row = _pad(row, len(hdr))
        rid, d = row[ix["Record_ID"]], retention.parse(row[ix["Date"]])
        if not rid or rid in exclude or d is None or (today - d).days > days:
            continue
        out.append({"news_id": rid, "thread_id": "important-articles", "thread_title": row[ix["Topic_Name"]],
                    "headline": row[ix["Topic_Name"]], "summary": row[ix["Summary"]], "key_points": [],
                    "prelims_facts": [], "category": "Important Articles & Editorials", "gs_paper": "",
                    "source": row[ix["Source"]], "image_query": "", "ongoing": True, "recap": True,
                    "section": "EDITORIAL", "video": SECTION_VIDEO["EDITORIAL"]})
        if len(out) >= n:
            break
    return out


if __name__ == "__main__":  # self-test (no network)
    from common import SECTION_HEADERS as SECTION_HEADERS_T
    # classification
    assert section_for({"category": "International Relations", "gs_paper": "GS2"}) == "IR"
    assert section_for({"category": "Economy", "gs_paper": "GS3", "is_international": True}) == "IR"
    assert section_for({"category": "Polity & Governance", "gs_paper": "GS 2"}) == "GS2"
    assert section_for({"category": "History, Art & Culture", "gs_paper": "GS1"}) == "GS1"
    assert section_for({"category": "Ethics & Misc", "gs_paper": "Prelims"}) == "GS4"
    assert section_for({"category": "Environment & Ecology", "gs_paper": ""}) == "GS3"
    assert section_for({"category": "???", "gs_paper": None}) == "GS2"
    assert section_for({"category": "Polity & Governance", "gs_paper": "GS2", "is_editorial": True}) == "EDITORIAL"
    assert section_for({"category": "International Relations", "is_editorial": True}) == "IR"   # IR wins
    assert [SECTION_VIDEO[s] for s in ("GS1", "GS2", "GS3", "GS4", "EDITORIAL", "IR")] == [1, 1, 2, 2, 3, 4]
    # duplicates
    hdr = ["Date", "Topic_Name", "Record_ID"]
    vals = [hdr, ["2026-11-01", "A story", "id1"], ["2026-11-01", "Other", "id2"], ["2026-11-02", "A story", "id1"],
            ["2026-11-01", "A  Story!", "id9"], ["2026-11-03", "A story", "id3"], ["", "", ""]]
    assert find_duplicate_rows(vals, "Record_ID", "Date", "Topic_Name") == [4, 5]
    assert find_duplicate_rows([], "Record_ID", "Date", "Topic_Name") == []
    # 5-year record retention (any tab: judged by Date, Timestamp as backup)
    ahdr = ["Date", "Topic_Name", "Timestamp", "Record_ID"]
    avals = [ahdr, ["2021-11-26", "t", "", "a1"], ["2021-11-25", "t", "", "a2"],
             ["", "t", "2020-01-05T10:00:00+05:30", "a3"], ["", "t", "", "a4"], ["2026-11-20", "t", "", "a5"]]
    exp = find_expired_records(avals, dt.date(2026, 11, 26))
    assert [(r, rec["Record_ID"]) for r, rec in exp] == [(3, "a2"), (4, "a3")], exp
    # append_unique with a fake worksheet
    class FakeWS:
        title = "GS2"
        def __init__(self, v): self.v, self.appended = v, []
        def get_all_values(self): return self.v
        def append_rows(self, rows, value_input_option=None): self.appended.extend(rows)
    ws = FakeWS([["Date", "Topic_Name", "Category", "Summary", "Source", "Source_URL", "Video_Number", "Status", "Timestamp", "Record_ID"],
                 ["2026-11-25", "Old story", "GS2", "s", "PIB", "u", "1", "Published", "t", "old1"]])
    recs = [{"Date": "2026-11-26", "Topic_Name": "Old story", "Record_ID": "n1"},     # same topic, other day -> kept
            {"Date": "2026-11-25", "Topic_Name": "Old story", "Record_ID": "n2"},     # same day+topic -> skipped
            {"Date": "2026-11-26", "Topic_Name": "New", "Record_ID": "old1"},          # same id -> skipped
            {"Date": "2026-11-26", "Topic_Name": "New", "Record_ID": "n3"},
            {"Date": "2026-11-26", "Topic_Name": "New", "Record_ID": "n4"}]            # duplicate inside the batch
    assert append_unique(ws, "GS2", recs) == (2, 3) and [r[9] for r in ws.appended] == ["n1", "n3"]
    # recap
    nhdr = ["News_ID", "Date", "Thread_ID", "Topic", "Sub_Topic", "Headline", "Summary", "Key_Points", "Prelims_Facts", "GS_Paper", "Syllabus_Mapping", "Source"]
    nvals = [nhdr,
             ["r1", "2026-11-20", "t1", "Economy", "", "Old econ", "sum", "a | b", "", "GS3", "", "PIB"],
             ["r2", "2026-11-24", "t2", "International Relations", "", "IR news", "sum", "x", "", "GS2", "", "The Hindu"],
             ["r3", "2026-10-01", "t3", "Economy", "", "Too old", "sum", "", "", "GS3", "", "PIB"]]
    rc = recap_items(FakeWS(nvals), {2: 2, 4: 1}, dt.date(2026, 11, 26), set())
    assert [(x["news_id"], x["video"], x["recap"]) for x in rc] == [("r2", 4, True), ("r1", 2, True)], rc
    assert rc[1]["key_points"] == ["a", "b"]
    # purge across tabs with fake worksheets: logged first, then deleted, only expired rows
    class LogWS:
        def __init__(self): self.rows = []
        def append_rows(self, rows, value_input_option=None): self.rows.extend(rows)
    class TabWS(FakeWS):
        id, title = 5, "GS1"
    calls = []
    globals()["delete_rows"] = lambda sh, ws, rows: calls.append((ws.title, rows))
    globals()["update_purge_log"] = lambda **kw: None
    tabs = {k: TabWS([SECTION_HEADERS_T]) for k in SECTION_TABS}
    tabs["GS1"] = TabWS([SECTION_HEADERS_T, ["2020-01-01", "Old", "", "", "", "", "", "", "t", "x1"], ["2026-11-01", "New", "", "", "", "", "", "", "t", "x2"]])
    tabs["LOG"] = LogWS()
    gone = purge_old_records(None, tabs, dt.date(2026, 11, 26))
    assert [g["Record_ID"] for g in gone] == ["x1"] and calls == [("GS1", [2])], (gone, calls)
    assert tabs["LOG"].rows[0][1:] == ["GS1", "x1", "Old", "2020-01-01", "Older than 5 years"], tabs["LOG"].rows
    # editorial recap
    ed = TabWS([SECTION_HEADERS_T, ["2026-11-24", "Editorial A", "", "Sum", "The Hindu", "", "3", "Published", "t", "e1"],
                ["2026-09-01", "Too old", "", "Sum", "The Hindu", "", "3", "Published", "t", "e2"]])
    rc2 = recap_editorials(ed, 2, dt.date(2026, 11, 26), set())
    assert [(x["news_id"], x["video"], x["recap"]) for x in rc2] == [("e1", 3, True)], rc2
    print("sections self-test OK")
