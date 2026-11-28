"""Shared helpers: env config, Google Sheets access, free-tier Gemini JSON calls, sheet schema."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import time
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

ROOT = Path(__file__).resolve().parent
OUT = ROOT / "output"
(OUT / "videos").mkdir(parents=True, exist_ok=True)
IST = ZoneInfo("Asia/Kolkata")

TOPIC_SHEET = "Topic_Index"   # one row per topic thread (e.g. "Russia-Ukraine War")
NEWS_SHEET = "News_Log"       # one row per news item, linked to a thread

TOPIC_HEADERS = [
    "Thread_ID", "Thread_Title", "Category", "GS_Paper", "Syllabus_Mapping", "Type",
    "Status", "Start_Date", "Last_Update", "End_Date", "Expiry_Date", "Update_Count",
    "Running_Log", "Latest_Video_URL",
]
NEWS_HEADERS = [
    "News_ID", "Date", "Thread_ID", "Topic", "Sub_Topic", "Headline", "Summary",
    "Key_Points", "Prelims_Facts", "GS_Paper", "Syllabus_Mapping", "Source",
    "Source_URL", "Related_Video_URL", "Added_On",
]

# ---- per-section tabs (one tab each for GS1, GS2, GS3, GS4, Important Articles & Editorials, IR) ----
SECTION_TABS = {          # section key -> worksheet title
    "GS1": "GS1", "GS2": "GS2", "GS3": "GS3", "GS4": "GS4",
    "EDITORIAL": "Important_Articles", "IR": "International_Relations",
}
SECTION_NAMES = {         # human label used in captions / reports
    "GS1": "GS1", "GS2": "GS2", "GS3": "GS3", "GS4": "GS4",
    "EDITORIAL": "Important Articles & Editorials", "IR": "International Relations & News",
}
SECTION_VIDEO = {"GS1": 1, "GS2": 1, "GS3": 2, "GS4": 2, "EDITORIAL": 3, "IR": 4}   # which video covers a section
SECTION_HEADERS = [
    "Date", "Topic_Name", "Category", "Summary", "Source", "Source_URL",
    "Video_Number", "Status", "Timestamp", "Record_ID",
]
DELETION_SHEET = "Deletion_Log"
DELETION_HEADERS = ["Deleted_On", "Section", "Record_ID", "Topic_Name", "Date", "Reason"]   # Date = the record's creation date


def env(name: str, default: str | None = None, required: bool = False) -> str:
    val = os.environ.get(name, default)
    if required and not val:
        raise SystemExit(f"Missing required environment variable: {name}")
    return val or ""


def today_ist() -> dt.date:
    return dt.datetime.now(IST).date()


def sha(s: str, n: int = 12) -> str:
    return hashlib.sha1(s.encode("utf-8")).hexdigest()[:n]


def slugify(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")


# ----------------------------------------------------------------------------- Sheets
def open_spreadsheet():
    import gspread
    from google.oauth2.service_account import Credentials

    info = json.loads(env("GOOGLE_SERVICE_ACCOUNT_JSON", required=True))
    creds = Credentials.from_service_account_info(
        info,
        scopes=["https://www.googleapis.com/auth/spreadsheets",
                "https://www.googleapis.com/auth/drive"],
    )
    return gspread.authorize(creds).open_by_key(env("SHEET_ID", required=True))


# ----------------------------------------------------------------------------- links
_INVISIBLE = re.compile(r"[​-‏‪-‮⁠-⁤﻿­]")
_SHEET_URL = re.compile(r"https://docs\.google\.com/spreadsheets/d/([A-Za-z0-9_-]{20,})")
_ANY_URL = re.compile(r"^https://[A-Za-z0-9.-]+\.[A-Za-z]{2,}(?:/[^\s<>\"'`]*)?$")


def strip_invisible(text: str) -> str:
    """Zero-width / soft-hyphen characters vanish on screen but break links and hashtags; non-breaking spaces become spaces."""
    return _INVISIBLE.sub("", (text or "").replace("\u00a0", " "))


def clean_url(raw: str) -> str:
    """Remove invisible characters, spaces/newlines and trailing punctuation that break a pasted link."""
    u = (raw or "").replace(" ", "")
    u = _INVISIBLE.sub("", u)
    u = re.sub(r"\s+", "", u)
    return u.strip(".,;:!?)]}>\"'")


def canonical_sheet_url(sheet_id: str) -> str:
    return f"https://docs.google.com/spreadsheets/d/{sheet_id}/edit"


def sheet_link(sheet_id: str = "", raw: str = "") -> str:
    """The one clean, validated link to the Master Sheet (no ?usp=..., no stray characters).

    Order: optional SHEET_PUBLIC_URL (e.g. your own short link) -> `raw` -> the sheet id.
    Returns "" when nothing valid can be built, so callers can leave the link out instead of publishing a broken one.
    """
    custom = clean_url(env("SHEET_PUBLIC_URL"))
    if custom:
        m = _SHEET_URL.match(custom)
        if m:
            return canonical_sheet_url(m.group(1))
        if _ANY_URL.match(custom):
            return custom
        print(f"[warn] SHEET_PUBLIC_URL is not a valid https link, ignoring it: {custom[:80]!r}")
    m = _SHEET_URL.match(clean_url(raw))
    if m:
        return canonical_sheet_url(m.group(1))
    sid = re.sub(r"[^A-Za-z0-9_-]", "", sheet_id or "")
    return canonical_sheet_url(sid) if len(sid) >= 20 else ""


def sheet_url(sh) -> str:
    return sheet_link(sh.id)


# ----------------------------------------------------------------------------- run log (feeds final_report.py)
def log_event(kind: str, **data) -> None:
    """Append one line to output/events.jsonl. Best effort: logging must never break the pipeline."""
    try:
        with open(OUT / "events.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps({"kind": kind, "at": dt.datetime.now(IST).isoformat(timespec="seconds"), **data},
                               ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        pass


def read_events() -> list[dict]:
    try:
        return [json.loads(l) for l in (OUT / "events.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    except (FileNotFoundError, json.JSONDecodeError):
        return []


def update_purge_log(**parts) -> None:
    """Merge into output/purge_log.json (kept as a workflow artifact) so thread and article purges share one file."""
    path = OUT / "purge_log.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        data = {}
    data.update(parts)
    data["date"] = today_ist().isoformat()
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


def ensure_ws(sh, title: str, headers: list[str]):
    import gspread

    try:
        ws = sh.worksheet(title)
    except gspread.WorksheetNotFound:
        ws = sh.add_worksheet(title=title, rows=2000, cols=len(headers))
    if ws.row_values(1) != headers:
        ws.update(values=[headers], range_name="A1")
        ws.freeze(rows=1)
    return ws


def delete_rows(sh, ws, row_numbers: list[int]) -> None:
    """Delete many 1-indexed rows with as few API calls as possible (contiguous ranges, bottom-up)."""
    rows = sorted(set(row_numbers), reverse=True)
    ranges: list[list[int]] = []
    for r in rows:
        if ranges and r == ranges[-1][0] - 1:
            ranges[-1][0] = r
        else:
            ranges.append([r, r])
    reqs = [{"deleteDimension": {"range": {
        "sheetId": ws.id, "dimension": "ROWS", "startIndex": a - 1, "endIndex": b}}}
        for a, b in ranges]
    for i in range(0, len(reqs), 200):
        sh.batch_update({"requests": reqs[i:i + 200]})


# ----------------------------------------------------------------------------- LLM (Gemini free tier)
def parse_llm_json(text: str):
    """Parse the model's reply. Tolerates ``` fences and extra text/objects after the first JSON value
    (the "Extra data" error): the first complete JSON value wins."""
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", (text or "").strip())
    try:
        return json.loads(text)
    except json.JSONDecodeError as first:
        dec = json.JSONDecoder()
        for m in re.finditer(r"[\[{]", text):
            try:
                return dec.raw_decode(text[m.start():])[0]
            except json.JSONDecodeError:
                continue
        raise first


def llm_json(prompt: str, retries: int = 3):
    """Call Gemini (free tier) over REST and return parsed JSON. Logs every failure.

    Resilience: on 429/5xx ("high demand") it waits and retries with growing pauses, then falls back to the next model in
    GEMINI_FALLBACK_MODELS (comma list, default gemini-2.5-flash,gemini-2.5-flash-lite). A bad reply (invalid JSON) is retried.
    """
    key = env("GEMINI_API_KEY", required=True)
    primary = env("GEMINI_MODEL", "gemini-2.5-flash")
    fallbacks = [m.strip() for m in env("GEMINI_FALLBACK_MODELS", "gemini-2.5-flash,gemini-2.5-flash-lite").split(",") if m.strip()]
    models = list(dict.fromkeys([primary, *fallbacks]))
    body = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.3, "responseMimeType": "application/json"},
    }
    last: Exception | None = None
    for model in models:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        for attempt in range(retries):
            try:
                print(f"[llm] calling {model} (attempt {attempt + 1}/{retries})", flush=True)
                r = requests.post(url, headers={"x-goog-api-key": key}, json=body, timeout=90)
                if r.status_code != 200:
                    print(f"[llm] HTTP {r.status_code}: {r.text[:200]}", flush=True)
                    last = RuntimeError(f"{model} HTTP {r.status_code}")
                    if r.status_code in (400, 401, 403, 404):
                        break  # this model/key will not fix itself: try the next model
                    if attempt < retries - 1:
                        time.sleep(min(15 * 2 ** attempt, 90))   # 15 s, 30 s ... overload spikes are temporary
                    continue
                text = r.json()["candidates"][0]["content"]["parts"][0]["text"]
                data = parse_llm_json(text)
                time.sleep(float(env("LLM_PACE_SECONDS", "7")))
                if model != primary:
                    print(f"[llm] answered by fallback model {model}", flush=True)
                return data
            except Exception as e:  # noqa: BLE001
                print(f"[llm] error: {e}", flush=True)
                last = e
                time.sleep(5)
        print(f"[llm] {model} gave no usable answer; trying the next model" if model != models[-1] else "[llm] all models failed", flush=True)
    raise RuntimeError(f"LLM call failed on {models}: {last}")
