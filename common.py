"""Shared helpers: env config, link cleaning, run log, free-tier Gemini JSON calls."""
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


# ----------------------------------------------------------------------------- links
_INVISIBLE = re.compile(r"[​-‏‪-‮⁠-⁤﻿­]")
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
