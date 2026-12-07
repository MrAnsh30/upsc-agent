#!/usr/bin/env python3
"""Script 2 — Turn output/bundle.json into 1..N vertical (1080x1920) short videos.

Per video: LLM script -> edge-tts narration per scene -> free images -> Pillow text overlays ->
MoviePy assembly (pan effect + dip-to-black transitions). Writes output/manifest.json.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import io
import json
import re
import sys
import time
from pathlib import Path

import numpy as np
import requests
from PIL import Image, ImageDraw, ImageFont, ImageOps

from common import OUT, env, llm_json, log_event
import qa_agent

try:  # MoviePy 2.x
    from moviepy import AudioFileClip, VideoClip, concatenate_videoclips
except ImportError:  # MoviePy 1.x
    from moviepy.editor import AudioFileClip, VideoClip, concatenate_videoclips

W, H, FPS = 1080, 1920, 24
VIDEO_DATE: dt.date | None = None          # the news day (Asia/Kolkata), set from the bundle in main()


def video_date() -> dt.date:
    return VIDEO_DATE or __import__("common").today_ist()
PAN = 1.15                       # background is rendered 15% larger so it can slowly pan
NARRATION_LANG = env("NARRATION_LANG", "hi")     # "hi" = Hindi voice-over, "en" = English voice-over
VOICE = env("TTS_VOICE", "hi-IN-SwaraNeural")     # Hindi: hi-IN-SwaraNeural (female) / hi-IN-MadhurNeural (male)
FALLBACK_VOICE = "en-IN-NeerjaNeural"             # used only if the Hindi script could not be generated
RATE = env("TTS_RATE", "-4%")
ITEMS_PER_VIDEO = int(env("ITEMS_PER_VIDEO", "5"))
def _parse_videos(raw: str) -> tuple[int, set[int]]:
    """'4' = videos 1-4 | '2' = videos 1-2 | 'only2' or 'only2,3' = just those videos (to redo a video that failed)."""
    raw = (raw or "4").strip().lower().replace(" ", "")
    if raw.startswith("only"):
        wanted = {int(x) for x in raw[4:].replace(",", " ").split() if x.isdigit() and 1 <= int(x) <= 4}
        if wanted:
            return 4, wanted
    return (int(raw) if raw.isdigit() and 1 <= int(raw) <= 4 else 4), set()


MAX_VIDEOS, ONLY_VIDEOS = _parse_videos(env("MAX_VIDEOS", "4"))   # 4 themed videos a day (YouTube free quota allows ~6 uploads/day)
SCRIPT_TRIES = int(env("SCRIPT_TRIES", "3"))
MIN_SECONDS = int(env("MIN_VIDEO_SECONDS", "60"))       # every video must run between 1 and 2 minutes
MAX_SECONDS = int(env("MAX_VIDEO_SECONDS", "120"))
TARGET_SECONDS = int(env("TARGET_VIDEO_SECONDS", "88"))  # aim inside the window, not at its edges
SCENE_PAD = 0.35
WORDS_PER_SECOND = 2.2 if NARRATION_LANG == "hi" else 2.6   # typical TTS speed at the default rate

# The four fixed videos. `brief` tells the script writer what this video is about.
THEMES = {
    1: {"label": "GS1 + GS2", "chip": "GS1 • GS2", "tag": "#GS1 #GS2",
        "brief": "GS1 (society, history, culture, geography) and GS2 (polity, governance, social justice) current affairs"},
    2: {"label": "GS3 + GS4", "chip": "GS3 • GS4", "tag": "#GS3 #GS4",
        "brief": "GS3 (economy, environment, science & technology, security) and GS4 (ethics, integrity, aptitude) current affairs"},
    3: {"label": "Important Articles & Editorials", "chip": "ARTICLES • EDITORIALS", "tag": "#Editorials #UPSCMains",
        "brief": "the most important newspaper articles, editorials and explainers of the day for UPSC, each with what it argues and why it is exam-relevant"},
    4: {"label": "International Relations", "chip": "IR • WORLD", "tag": "#IR #InternationalRelations",
        "brief": "International Relations and international news: India's bilateral and multilateral ties, global groupings (UN, BRICS, QUAD, G20) and geopolitical developments relevant to UPSC"},
}
UA = {"User-Agent": "UPSC-CA-Agent/1.0 (educational project; set your contact e-mail here)"}

FONT_BOLD = ["/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
             "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf", "DejaVuSans-Bold.ttf"]
FONT_REG = ["/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf", "DejaVuSans.ttf"]


# ----------------------------------------------------------------------------- grouping & script
def balanced_cap(items: list[dict], cap: int) -> list[dict]:
    """At most `cap` items, taking turns between sections (e.g. GS1 and GS2 in Video 1) so none is crowded out.
    Items beyond the cap stay in the PDFs only."""
    by_sec: dict[str, list[dict]] = {}
    for it in items:
        by_sec.setdefault(it.get("section", ""), []).append(it)
    out: list[dict] = []
    i = 0
    while len(out) < cap and any(i < len(v) for v in by_sec.values()):
        for v in by_sec.values():
            if i < len(v) and len(out) < cap:
                out.append(v[i])
        i += 1
    return out


def group_items(items: list[dict]) -> dict[int, list[dict]]:
    """{video number: items}. The bundle already assigned every item to Video 1-4 by topic."""
    groups: dict[int, list[dict]] = {}
    for it in items:
        v = int(it.get("video") or 0)
        if v in THEMES:
            groups.setdefault(v, []).append(it)
    return {v: balanced_cap(g, ITEMS_PER_VIDEO) for v, g in sorted(groups.items()) if v <= MAX_VIDEOS and (not ONLY_VIDEOS or v in ONLY_VIDEOS)}


def word_budget(n_items: int) -> tuple[int, int, int]:
    """(hook words, words per scene, outro words) that put the narration near TARGET_SECONDS."""
    hook = outro = 14
    total = int(TARGET_SECONDS * WORDS_PER_SECOND)
    per_scene = (total - hook - outro) // max(n_items, 1)
    return hook, max(18, min(70, per_scene)), outro


def fit_rate(total: float, pad: float, cur_pct: int, target: float = TARGET_SECONDS) -> int:
    """Speech-rate % (edge-tts style) that would bring a `total`-second video near `target`, kept in a natural range."""
    speech, want = max(total - pad, 1.0), max(target - pad, 1.0)
    speed = (1 + cur_pct / 100) * speech / want
    return max(-25, min(30, round((speed - 1) * 100)))


# ----------------------------------------------------------------------------- script quality guards
_HI_NUM = {}
for _n, _words in {
    21: "इक्कीस", 22: "बाईस", 23: "तेईस", 24: "चौबीस", 25: "पच्चीस", 26: "छब्बीस", 27: "सत्ताईस", 28: "अट्ठाईस अठाईस",
    29: "उनतीस", 30: "तीस", 31: "इकतीस", 32: "बत्तीस", 33: "तैंतीस", 34: "चौंतीस", 35: "पैंतीस", 36: "छत्तीस",
    37: "सैंतीस", 38: "अड़तीस", 39: "उनतालीस", 40: "चालीस", 41: "इकतालीस", 42: "बयालीस", 43: "तैंतालीस",
    44: "चौवालीस चवालीस", 45: "पैंतालीस", 46: "छियालीस", 47: "सैंतालीस", 48: "अड़तालीस", 49: "उनचास", 50: "पचास",
    51: "इक्यावन", 52: "बावन", 53: "तिरपन तिरेपन", 54: "चौवन", 55: "पचपन", 56: "छप्पन", 57: "सत्तावन",
    58: "अट्ठावन अठावन", 59: "उनसठ", 60: "साठ", 61: "इकसठ", 62: "बासठ", 63: "तिरसठ", 64: "चौंसठ", 65: "पैंसठ",
    66: "छियासठ", 67: "सड़सठ", 68: "अड़सठ", 69: "उनहत्तर", 70: "सत्तर", 71: "इकहत्तर", 72: "बहत्तर", 73: "तिहत्तर",
    74: "चौहत्तर", 75: "पचहत्तर", 76: "छिहत्तर", 77: "सतहत्तर", 78: "अठहत्तर अठत्तर", 79: "उनासी", 80: "अस्सी",
    81: "इक्यासी", 82: "बयासी", 83: "तिरासी", 84: "चौरासी", 85: "पचासी", 86: "छियासी", 87: "सत्तासी",
    88: "अट्ठासी अठासी", 89: "नवासी", 90: "नब्बे", 91: "इक्यानवे", 92: "बानवे", 93: "तिरानवे", 94: "चौरानवे",
    95: "पंचानवे", 96: "छियानवे", 97: "सत्तानवे", 98: "अट्ठानवे अठानवे", 99: "निन्यानवे निन्यानबे",
}.items():
    for _w in _words.split():
        _HI_NUM[_w] = _n


_ACRONYMS = {  # written as one word they are mispronounced or garbled (e.g. यूपीयूएससी); spoken letter by letter they are clear
    "यूपीयूएससी": "यू पी एस सी", "यूपीएससी": "यू पी एस सी", "डीपीपीडीपी": "डी पी डी पी", "डीपीडीपी": "डी पी डी पी",
    "आईटी": "आई टी", "एससीओ": "एस सी ओ", "जीएसटी": "जी एस टी", "जीएस": "जी एस", "पीटीए": "पी टी ए",
    "आरबीआई": "आर बी आई", "सीबीआई": "सी बी आई", "ईसीआई": "ई सी आई", "एनडीए": "एन डी ए", "डब्ल्यूएचओ": "डब्ल्यू एच ओ",
    "इसरो": "इसरो", "एआई": "ए आई", "यूएन": "यू एन", "सीआरएमए": "सी आर एम ए",
}


_MISSPELLINGS = {"अट्ठाबीस": "अट्ठाईस", "अठाबीस": "अट्ठाईस", "उन्तीस": "उनतीस", "इक्कतीस": "इकतीस"}   # number words the AI sometimes mangles


for _n, _words in {3: "तीन", 4: "चार", 5: "पांच पाँच", 6: "छह छः छे", 7: "सात", 8: "आठ", 9: "नौ", 10: "दस", 11: "ग्यारह",
                   12: "बारह", 13: "तेरह", 14: "चौदह", 15: "पंद्रह पन्द्रह", 16: "सोलह", 17: "सत्रह", 18: "अठारह",
                   19: "उन्नीस", 20: "बीस"}.items():
    for _w in _words.split():
        _HI_NUM[_w] = _n
_HI_NUM["अट्ठाइस"] = 28
_EN_NUM = {"three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12,
           "thirteen": 13, "fourteen": 14, "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19,
           "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90}


def clean_hindi(text: str) -> str:
    """Fix typing glitches the voice cannot read: stray nukta after a vowel sign, and acronyms (spoken letter by letter)."""
    text = re.sub("(?<=[\u093e-\u094c])\u093c", "", text)
    for bad, good in _MISSPELLINGS.items():
        text = text.replace(bad, good)
    for word, spoken in _ACRONYMS.items():
        text = re.sub(f"(?<![\u0900-\u097F]){word}(?![\u0900-\u097F])", spoken, text)
    return text


def check_numbers(script: dict, group: list[dict]) -> list[str]:
    """Hindi number words above 20 must match a number in that item's own text (catches 62,124 -> 'इकसठ' = 61)."""
    problems = []
    for sc in script.get("scenes", []):
        i = sc.get("i")
        if not isinstance(i, int) or not 0 <= i < len(group):
            continue
        g = group[i]
        blob = " ".join([g["headline"], g["summary"], g.get("gs_paper", "")] + list(g.get("key_points", [])) + list(g.get("prelims_facts", [])))
        words_as_digits = "".join(str(v) for w, v in _EN_NUM.items() if re.search(rf"\b{w}(?:th|rd|nd)?\b", blob.lower()))
        digits = words_as_digits + "".join(re.findall(r"\d+", re.sub(r"(?<=\d),(?=\d)", "", blob)))
        for w in re.findall(r"[\u0900-\u097F]+", sc.get("narration", "")):
            v = _HI_NUM.get(w)
            if v and str(v) not in digits:
                problems.append(f"scene {i}: '{w}' means {v}, but the item text has no {v}")
    return problems


def strip_unverified_numbers(s: dict, group: list[dict]) -> tuple[dict, list[str]]:
    """Repair instead of blocking: delete ONLY the sentences whose Hindi number word is not backed by the item text.
    Removing a sentence cannot add a wrong fact. A scene left with no sentence is dropped (at least 2 scenes stay).
    Returns the script and the problems that are still left (empty = clean)."""
    bad_scenes: list[int] = []
    for k, sc in enumerate(s.get("scenes", [])):
        if not check_numbers({"scenes": [sc]}, group):
            continue
        parts = [p for p in re.split(r"(?<=[।.!?])\s+", sc.get("narration", "").strip()) if p]
        kept = [p for p in parts if not check_numbers({"scenes": [{**sc, "narration": p}]}, group)]
        if kept:
            sc["narration"] = " ".join(kept)
            print(f"[fix] scene {sc.get('i')}: removed {len(parts) - len(kept)} sentence(s) with a number the item does not contain")
        else:
            bad_scenes.append(k)
    if bad_scenes and len(s["scenes"]) - len(bad_scenes) >= 2:
        for k in reversed(bad_scenes):
            print(f"[fix] dropped scene {s['scenes'][k].get('i')}: every sentence had an unverified number")
            del s["scenes"][k]
    return s, check_numbers(s, group)


def with_defaults(s: dict, group: list[dict], theme: dict) -> dict:
    """Guarantee the outputs every video needs: title, script, key points, description (derived if the LLM omitted them)."""
    pts = [str(p).strip() for p in (s.get("key_points") or []) if str(p).strip()]
    if len(pts) < 3:                                    # LLM gave too few: build them from the items themselves
        for g in group:
            pts += [p for p in g.get("key_points", [])[:2] if p not in pts]
        for g in group:
            if len(pts) >= 3:
                break
            if g["headline"] not in pts:
                pts.append(g["headline"])
    s["key_points"] = pts[:6]
    if not str(s.get("description") or "").strip():
        s["description"] = (f"UPSC revision - {theme['label']}: " + "; ".join(g["headline"] for g in group[:3]) + ".")[:400]
    return s


def usable_script(raw) -> dict | None:
    """Accept the model's answer if it has a hook and scenes with narration. Tolerates a list wrapper, a {"script": {...}}
    wrapper and a plain-string hook; returns None when it is not usable (then the caller asks again)."""
    if isinstance(raw, list):
        raw = next((x for x in raw if isinstance(x, dict)), None)
    if isinstance(raw, dict) and "scenes" not in raw:
        raw = next((v for v in raw.values() if isinstance(v, dict) and "scenes" in v), raw)
    if not isinstance(raw, dict) or not raw.get("hook") or not isinstance(raw.get("scenes"), list) or not raw["scenes"]:
        return None
    if isinstance(raw["hook"], str):
        raw["hook"] = {"text": raw["hook"], "screen": ""}
    if not isinstance(raw["hook"], dict) or not raw["hook"].get("text"):
        return None
    if not all(isinstance(x, dict) and x.get("narration") for x in raw["scenes"]):
        return None
    return raw


def write_script(group: list[dict], video_no: int, extra: str = "") -> dict:
    theme = THEMES[video_no]
    hook_w, scene_w, outro_w = word_budget(len(group))
    listing = "\n".join(f"[{i}] {g['headline']} | {g['summary']} | Key points: {'; '.join(g.get('key_points', []))} | "
                        f"GS: {g['gs_paper']} | Thread: {g['thread_title']}" for i, g in enumerate(group))
    if NARRATION_LANG == "hi":
        lang_rule = ("NARRATION LANGUAGE: VERY SIMPLE, everyday spoken Hindi written in Devanagari - the Hindi people use in "
                     "daily talk, which a Class 8 student or a person from any state can understand at once. "
                     "RULES: (1) short sentences, at most 12 words each; (2) NO difficult, formal or Sanskritised words - use the "
                     "easy word (e.g. फैसला not निर्णय, सरकार not शासन, मदद not सहायता, पैसा not धनराशि, बढ़ाना not वृद्धि करना, "
                     "नियम not विधान, बताया not उद्घोषित किया); (3) words that Hindi speakers already use from English are GOOD - "
                     "keep them but write them in Devanagari (बजट, रिपोर्ट, पॉलिसी, एग्ज़ाम, कोर्ट, यूपीआई, इसरो, ब्रिक्स, जीएसटी); "
                     "(4) if a topic has a hard term, explain it in one easy line; (5) sound like a friendly teacher talking, "
                     "not like a news reader. ON-SCREEN TEXT (title, hook.screen, screen_title, bullets) MUST stay in ENGLISH, "
                     "exactly as an English video would show it.")
        budget = f"hook <= {hook_w} words, each scene narration about {scene_w} words, outro <= {outro_w} words (counted in Hindi words)"
        outro_hint = 'e.g. "पूरे नोट्स डिस्क्रिप्शन में हैं। रोज़ की रिवीज़न के लिए फ़ॉलो करें।"'
    else:
        lang_rule = "NARRATION LANGUAGE: plain spoken English. On-screen text is English too."
        budget = f"hook <= {hook_w} words, each scene narration about {scene_w} words, outro <= {outro_w} words"
        outro_hint = "telling viewers the full thread-wise notes are in the description"
    prompt = f"""Write a vertical short-video script for UPSC aspirants. It must run about {TARGET_SECONDS} seconds when spoken
(never under {MIN_SECONDS}, never over {MAX_SECONDS}), so respect the word budget. THEME OF THIS VIDEO (video {video_no} of 4):
{theme['brief']}. Stay on this theme; the items below are already sorted into it.
Structure: a curiosity-driven hook, one scene per item below (the fact PLUS why it matters for the exam),
and an outro {outro_hint}. Word budget: {budget}. No emojis or hashtags inside narration. Do not copy source sentences.
{extra}
FACT RULES (very important, this is exam revision): use ONLY facts that are written in the item text above. Do not add outside
facts, names, years or results. Keep every qualifier: if the item says "proposed", "permitted", "only for special vehicles" or
"according to a report", say that - never turn a proposal into a done decision or a limited rule into a general one. Do not say
"now", "today", "new" or "recently" unless the item itself says so. Never upgrade a claim: "among the top" must stay
"among the top" (not "the highest"), "may"/"critics say" must stay hedged, "first" and "only" only if the item says it.
Write English names the way they sound in Devanagari (e.g. Lancet = लैंसेट, WHO = डब्ल्यूएचओ).
EACH SCENE must contain at least one concrete fact from its item (a number, name, place or date) - not a vague line like
"relations are getting stronger". Do not promise or guess exam questions ("this will surely come") - the hook is just a simple
question about the news. If an item says "experimental", "promising" or "proposed", keep that word - never say a treatment or
plan "works" or "is done". Do not translate technical terms loosely: "Terms of Reference" = the framework/starting document for
negotiations (NOT "terms and conditions"); say what stage the news is at (talks start / agreement signed). On-screen titles must
not claim more than the news (write "ToR signed", not "PTA signed"). Read codes digit by digit (CRMA-1001 = एक शून्य शून्य एक). Read years in full (IT Rules 2021 = "दो हज़ार इक्कीस", never just "इक्कीस").
Do not invent cause and effect: "coincided with", "amid" and "during" are NOT "because of"; "criticised" or "questioned" is NOT
"declared wrong/illegal". Explain technical terms in easy Hindi (GLOF = "ग्लेशियर की झील फटने से आई बाढ़"), do not just read the English words.
Say acronyms letter by letter in Devanagari with spaces: यू पी एस सी, डी पी डी पी, जी एस दो.
NUMBERS: say every number exactly as in the item and DOUBLE-CHECK the Hindi number word (62,124 is बासठ हज़ार, not इकसठ; 78% is अठहत्तर).
Use "करीब" for rounded figures. Never use Latin letters in narration (write टारगेट, not target). Do not put a nukta (़) on letters that
do not need it (write डीपीडीपी). Do not stack several English jargon words in one sentence - say it in easy Hindi first.
{lang_rule}
Return JSON: {{"title":"<=70 chars, ENGLISH, specific: name the 2 biggest topics of THIS video (never a generic title like 'Daily Current Affairs Revision')","hook":{{"text":"<narration>","screen":"<=8 words ENGLISH"}},
"scenes":[{{"i":0,"narration":"<narration>","screen_title":"<=12 words ENGLISH","bullets":["<=9 words ENGLISH"]}}],
"outro":"<narration>","key_points":["<=14 words ENGLISH recap point"],"description":"2-3 plain ENGLISH sentences for the video description: what it covers and who it helps, no hashtags, no links",
"hashtags":["#UPSC"]}}  (max 3 bullets per scene, 4-6 key_points covering the whole video, max 8 hashtags)

ITEMS:
{listing}"""
    try:
        s = None
        for attempt in range(SCRIPT_TRIES):          # a slow/odd AI answer is usually fine on the next try
            raw = llm_json(prompt if attempt == 0 else prompt + "\n\nIMPORTANT: your last answer did not follow the format. Return ONLY "
                           "one JSON object with the keys title, hook{text,screen}, scenes[{i,narration,screen_title,bullets}], outro, "
                           "key_points, description, hashtags.")
            s = usable_script(raw)
            if s:
                break
            keys = list(raw)[:6] if isinstance(raw, dict) else type(raw).__name__
            print(f"[warn] script attempt {attempt + 1}/{SCRIPT_TRIES} for video {video_no}: answer had no usable hook/scenes (got {keys}); retrying")
        if not s:
            raise ValueError(f"the AI did not return a usable script after {SCRIPT_TRIES} tries (no hook/scenes)")
        if NARRATION_LANG == "hi":
            spoken = " ".join([s["hook"]["text"], s.get("outro", "")] + [x["narration"] for x in s["scenes"]])
            assert re.search(r"[\u0900-\u097F]", spoken), "narration is not Hindi"
            problems = check_numbers(s, group)
            if problems:
                print(f"[warn] number check failed, asking the writer to fix: {problems}")
                try:
                    s2 = llm_json(prompt + "\n\nYOUR PREVIOUS ANSWER HAD NUMBER ERRORS. Fix them (say each number exactly as in the item): "
                                  + "; ".join(problems))
                    if s2.get("scenes") and s2.get("hook") and len(check_numbers(s2, group)) < len(problems):
                        s = s2
                except Exception as e2:  # noqa: BLE001
                    print(f"[warn] number re-check failed: {e2}")
                left = check_numbers(s, group)
                if left:
                    s, left = strip_unverified_numbers(s, group)       # repair: cut only the unverified sentences
                if left:
                    print(f"[warn] NUMBER PROBLEMS REMAIN - check this video before publishing: {left}")
                    s["_needs_review"] = True        # the uploader will keep this video OFF Instagram
            s["hook"]["text"] = clean_hindi(s["hook"]["text"])
            s["outro"] = clean_hindi(s.get("outro", ""))
            for x in s["scenes"]:
                x["narration"] = clean_hindi(x["narration"])
            if env("QA_ENABLED", "1") != "0":      # QA agent: spelling, voice-friendly wording, simple Hindi (never stops the run)
                try:
                    s = qa_agent.review(s, group, video_no, check_numbers, _HI_NUM, clean_hindi, use_ai=env("QA_USE_AI", "1") != "0")
                except Exception as e:  # noqa: BLE001
                    print(f"[warn] QA agent failed ({e}); the script is used as written")
        return with_defaults(s, group, theme)
    except Exception as e:  # noqa: BLE001 - deterministic fallback so the pipeline never stalls
        print(f"[warn] script LLM failed ({e}); using English fallback script + English voice")
        return with_defaults({"_voice": FALLBACK_VOICE, "_needs_review": True, "_fallback": True,
                "title": f"UPSC {theme['label']}: {group[0]['headline'][:50]}",
                "hook": {"text": f"{len(group)} UPSC updates you must revise today.", "screen": "UPSC Daily Revision"},
                "scenes": [{"i": i, "narration": g["headline"] + ". " + (g["key_points"][0] if g["key_points"] else ""),
                            "screen_title": g["headline"], "bullets": g["key_points"][:3]} for i, g in enumerate(group)],
                "outro": "Full notes are in the description. Follow for daily UPSC revision.",
                "hashtags": ["#UPSC", "#CurrentAffairs", "#IAS"]}, group, theme)


# ----------------------------------------------------------------------------- TTS
async def _edge(text: str, path: str, rate: str, voice: str) -> None:
    import edge_tts
    await edge_tts.Communicate(text, voice, rate=rate).save(path)


FALLBACK_HITS = 0                      # how many clips had to use the robotic gTTS voice (read by the QA audio check)


def synth(text: str, path: Path, rate: str, voice: str = VOICE) -> None:
    global FALLBACK_HITS
    for attempt in range(3):
        try:
            asyncio.run(_edge(text, str(path), rate, voice))
            if path.exists() and path.stat().st_size > 1000:
                return
        except Exception as e:  # noqa: BLE001
            print(f"[warn] edge-tts attempt {attempt + 1} failed: {e}")
            time.sleep(3)
    from gtts import gTTS  # free fallback if Microsoft's endpoint blocks the runner IP
    FALLBACK_HITS += 1
    gTTS(text, lang="hi" if voice.startswith("hi-") else "en", tld="co.in").save(str(path))


def audio_len(path: Path) -> float:
    a = AudioFileClip(str(path))
    d = float(a.duration)
    a.close()
    return d


# ----------------------------------------------------------------------------- images (all free)
def _strip(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", s or "")).strip()


_URLISH = re.compile(r"(?:https?://|www\.)\S+|\b[\w-]+(?:\.[\w-]+)*\.(?:com|org|net|in|au|uk|edu|gov|io|co|info)\b(?:/\S*)?", re.I)


def _plain_name(s: str) -> str:
    """Photographer names sometimes hold a website. Keep only the name: a URL in a caption can break the Drive-link check."""
    s = _URLISH.sub("", s)
    return re.sub(r"\s{2,}", " ", s).strip(" -|/,;:()")


_STOP = {"the", "and", "for", "with", "from", "photo", "image", "picture", "view", "new", "old",
         # abstract / generic words that match unrelated photos (e.g. "summit" -> a mountain peak)
         "india", "indian", "summit", "climate", "change", "international", "meeting", "diplomatic", "diplomacy",
         "political", "economic", "government", "policy", "relations", "global", "world", "national", "people",
         "vulnerable", "elderly", "elder", "social", "public", "crisis", "risk", "impact", "stance"}


def _relevant(query: str, text: str) -> bool:
    """A Commons photo is used only if its title/description share enough keywords with the query,
    and it is not an old (pre-2005) archive photo. Otherwise we prefer a plain background to a wrong photo."""
    text = text.lower()
    words = [w for w in re.findall(r"[a-z]{3,}", query.lower()) if w not in _STOP]
    if not words:
        return False
    need = 2 if len(words) >= 2 else 1
    if sum(1 for w in words if w in text) < need:
        return False
    return not re.search(r"\b(1[89]\d{2}|200[0-4])\b", text)


def img_wikimedia(q: str):
    r = requests.get("https://commons.wikimedia.org/w/api.php", headers=UA, timeout=25, params={
        "action": "query", "generator": "search", "gsrsearch": f"{q} filetype:bitmap", "gsrnamespace": 6,
        "gsrlimit": 12, "prop": "imageinfo", "iiprop": "url|extmetadata|size|mime", "iiurlwidth": 1400,
        "format": "json"})
    for p in (r.json().get("query", {}).get("pages", {}) or {}).values():
        ii = (p.get("imageinfo") or [{}])[0]
        meta = ii.get("extmetadata", {})
        lic = _strip(meta.get("LicenseShortName", {}).get("value", ""))
        if ii.get("mime") != "image/jpeg" or ii.get("width", 0) < 900:
            continue
        if not re.match(r"(CC0|CC BY|Public domain|PD)", lic, re.I) or re.search(r"\b(NC|ND)\b", lic):
            continue
        about = " ".join([p.get("title", ""), _strip(meta.get("ObjectName", {}).get("value", "")),
                          _strip(meta.get("ImageDescription", {}).get("value", "")),
                          _strip(meta.get("Categories", {}).get("value", "")),
                          _strip(meta.get("DateTimeOriginal", {}).get("value", ""))])
        if not _relevant(q, about):
            continue
        artist = _plain_name(_strip(meta.get("Artist", {}).get("value", ""))) or "Unknown"
        return ii["thumburl"], f"{artist[:60]} ({lic}), Wikimedia Commons"
    return None


def img_pexels(q: str):
    key = env("PEXELS_API_KEY")
    if not key:
        return None
    r = requests.get("https://api.pexels.com/v1/search", headers={"Authorization": key}, timeout=25,
                     params={"query": q, "orientation": "portrait", "per_page": 5})
    ph = (r.json().get("photos") or [None])[0]
    return (ph["src"]["large2x"], f"Photo by {ph['photographer']} on Pexels") if ph else None


def img_pixabay(q: str):
    """Pixabay API (free key, automated use allowed). We download the file; hits must match the topic."""
    key = env("PIXABAY_API_KEY")
    if not key:
        return None
    r = requests.get("https://pixabay.com/api/", headers=UA, timeout=25, params={
        "key": key, "q": q, "image_type": "photo", "orientation": "vertical", "min_width": 700,
        "safesearch": "true", "per_page": 8})
    for h in (r.json().get("hits") or []):
        if _relevant(q, h.get("tags", "")):
            return h["largeImageURL"], f"Image by {h.get('user', 'Unknown')} from Pixabay"
    return None


def img_unsplash(q: str):
    key = env("UNSPLASH_ACCESS_KEY")
    if not key:
        return None
    h = {"Authorization": f"Client-ID {key}"}
    r = requests.get("https://api.unsplash.com/search/photos", headers=h, timeout=25,
                     params={"query": q, "orientation": "portrait", "per_page": 3})
    res = (r.json().get("results") or [None])[0]
    if not res:
        return None
    requests.get(res["links"]["download_location"], headers=h, timeout=15)  # required by Unsplash API terms
    return res["urls"]["regular"], f"Photo by {res['user']['name']} on Unsplash"


def gradient_bg(seed: str) -> Image.Image:
    rng = np.random.default_rng(abs(hash(seed)) % (2**32))
    c1, c2 = rng.integers(20, 90, 3), rng.integers(60, 160, 3)
    t = np.linspace(0, 1, int(H * PAN))[:, None, None]
    arr = (c1 * (1 - t) + c2 * t) * np.ones((1, int(W * PAN), 1))
    return Image.fromarray(arr.astype(np.uint8))


def get_background(query: str, used: set[str]) -> tuple[Image.Image, str]:
    if not query.strip():                       # the news writer found nothing concrete to photograph
        return gradient_bg("plain"), ""
    for fn in (img_wikimedia, img_pexels, img_pixabay):   # Unsplash is not used: its API terms forbid automated use
        try:
            hit = fn(query)
            if not hit or hit[0] in used:
                continue
            raw = requests.get(hit[0], headers=UA, timeout=40)
            raw.raise_for_status()
            im = Image.open(io.BytesIO(raw.content)).convert("RGB")
            used.add(hit[0])
            return ImageOps.fit(im, (int(W * PAN), int(H * PAN)), Image.LANCZOS), hit[1]
        except Exception as e:  # noqa: BLE001
            print(f"[warn] image source {fn.__name__} failed for '{query}': {e}")
    return gradient_bg(query), ""


# ----------------------------------------------------------------------------- overlay rendering
def font(size: int, bold: bool = True):
    for p in (FONT_BOLD if bold else FONT_REG):
        try:
            return ImageFont.truetype(p, size)
        except OSError:
            continue
    return ImageFont.load_default()


def wrap(draw, text: str, fnt, max_w: int, max_lines: int) -> list[str]:
    words, lines, cur = text.split(), [], ""
    for w in words:
        trial = f"{cur} {w}".strip()
        if draw.textlength(trial, font=fnt) <= max_w:
            cur = trial
        else:
            lines.append(cur)
            cur = w
    lines.append(cur)
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        lines[-1] = lines[-1].rstrip(".,; ") + "…"
    return [l for l in lines if l]


def text_with_shadow(d, xy, text, fnt, fill):
    d.text((xy[0] + 3, xy[1] + 3), text, font=fnt, fill=(0, 0, 0, 200))
    d.text(xy, text, font=fnt, fill=fill)


def build_layer(scene: dict) -> Image.Image:
    layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    mx, maxw = 70, W - 140
    chip = scene.get("chip", "UPSC DAILY REVISION")
    cf = font(34)
    cw = int(d.textlength(chip, font=cf)) + 50
    d.rounded_rectangle((mx, 210, mx + cw, 270), 30, fill=(255, 153, 51, 235))
    d.text((mx + 25, 220), chip, font=cf, fill=(20, 20, 20, 255))
    day = scene.get("date")
    if day:                                           # the date is on screen in every scene of every video
        dw = int(d.textlength(day, font=cf)) + 50
        d.rounded_rectangle((mx, 286, mx + dw, 346), 30, fill=(255, 255, 255, 235))
        d.text((mx + 25, 296), day, font=cf, fill=(20, 20, 20, 255))

    if scene["kind"] in ("hook", "outro"):
        big = font(86)
        lines = wrap(d, scene["screen_title"], big, maxw, 5)
        y = 820
        for l in lines:
            text_with_shadow(d, (mx, y), l, big, (255, 255, 255, 255))
            y += 108
        if scene["kind"] == "outro":
            sf = font(44, False)
            for l in wrap(d, "Free GS1-GS4 + newspaper PDFs: Drive link in the description", sf, maxw, 3):
                text_with_shadow(d, (mx, y + 30), l, sf, (255, 214, 153, 255))
                y += 58
        return layer

    hf, bf = font(64), font(42, False)
    y = 880
    for l in wrap(d, scene["screen_title"], hf, maxw, 4):
        text_with_shadow(d, (mx, y), l, hf, (255, 255, 255, 255))
        y += 80
    y += 24
    for b in scene.get("bullets", [])[:3]:
        for j, l in enumerate(wrap(d, b, bf, maxw - 50, 2)):
            if y > 1480:
                break
            if j == 0:
                text_with_shadow(d, (mx, y), "•", bf, (255, 153, 51, 255))
            text_with_shadow(d, (mx + 50, y), l, bf, (235, 235, 235, 255))
            y += 56
        y += 14
    sf = font(30, False)
    text_with_shadow(d, (mx, 1500), f"Source: {scene.get('source', '')}  |  {scene.get('gs', '')}", sf, (200, 200, 200, 255))
    return layer


_GRAD = None


def grad() -> np.ndarray:
    global _GRAD
    if _GRAD is None:
        ys = np.linspace(0, 1, H, dtype=np.float32)
        _GRAD = (np.clip((ys - 0.30) / 0.40, 0, 1) * 0.80 + 0.12)[:, None, None]
    return _GRAD


def scene_clip(bg: Image.Image, layer: Image.Image, dur: float, flip: bool):
    bgarr = np.asarray(bg)
    BH, BW = bgarr.shape[:2]
    lay = np.asarray(layer)
    t_rgb = lay[..., :3].astype(np.float32)
    t_a = lay[..., 3:4].astype(np.float32) / 255.0
    g = grad()
    mx, my = BW - W, BH - H

    def frame(t: float):
        p = min(max(t / dur, 0.0), 1.0)
        x = int(mx * ((1 - p) if flip else p))
        y = int(my * (0.3 + 0.4 * p))
        out = bgarr[y:y + H, x:x + W].astype(np.float32) * (1 - g)
        k = t_a * min(1.0, t / 0.5)                       # text fades in
        out = out * (1 - k) + t_rgb * k
        fade = min(1.0, t / 0.25, max(0.0, (dur - t) / 0.25))  # dip-to-black transition
        return np.clip(out * fade, 0, 255).astype(np.uint8)

    return VideoClip(frame, duration=dur)


def with_audio(clip, audio):
    return clip.with_audio(audio) if hasattr(clip, "with_audio") else clip.set_audio(audio)


# ----------------------------------------------------------------------------- build one video
_USED_TITLES: set[str] = set()


def unique_title(script: dict, group: list[dict], video_no: int) -> str:
    """Specific, never repeated, never the generic placeholder."""
    title = (script.get("title") or "").strip()
    generic = ("revision in hindi" in title.lower() or "daily current affairs revision" in title.lower() or len(title) < 12)
    if generic or title.lower() in _USED_TITLES:
        head = group[0]["headline"]
        head = head if len(head) <= 45 else head[:45].rsplit(" ", 1)[0]   # cut at a word, not mid-word
        title = f"UPSC {THEMES[video_no]['label']}: {head}"
        if len(group) > 1:
            title += f" + {len(group) - 1} more"
    stamp = f" | {video_date():%d %b %Y}"
    if stamp.strip(" |").lower() not in title.lower():
        room = 90 - len(stamp)
        if len(title) > room:
            title = title[:room].rsplit(" ", 1)[0]                          # cut at a word, never mid-word
        title = title.rstrip(" |:-,") + stamp                                # the date stays even when the title is long
    _USED_TITLES.add(title.lower())
    return title[:90]


def make_scenes(script: dict, group: list[dict], theme: dict) -> list[dict]:
    first_q, last_q = group[0]["image_query"], group[-1]["image_query"]
    chip = "UPSC DAILY • " + theme["chip"]
    day = f"{video_date():%d %b %Y}".upper()
    scenes = [{"kind": "hook", "date": day, "narration": script["hook"]["text"], "screen_title": script["hook"].get("screen", "UPSC Daily Revision"),
               "image_query": first_q, "chip": chip}]
    for sc in script["scenes"]:
        g = group[sc["i"]] if isinstance(sc.get("i"), int) and 0 <= sc["i"] < len(group) else group[len(scenes) - 1]
        scenes.append({"kind": "item", "narration": sc["narration"], "screen_title": sc["screen_title"],
                       "bullets": sc.get("bullets", []), "image_query": g["image_query"], "source": g["source"],
                       "gs": g["gs_paper"], "chip": chip, "date": day})
    scenes.append({"kind": "outro", "narration": script["outro"], "screen_title": "Revise the full notes",
                   "image_query": last_q, "chip": chip, "date": day})
    return scenes


def build_video(video_no: int, group: list[dict]) -> dict:
    theme = THEMES[video_no]
    script = write_script(group, video_no)
    voice = script.get("_voice", VOICE)
    tmp = OUT / "tmp" / f"v{video_no}"
    tmp.mkdir(parents=True, exist_ok=True)
    scenes = make_scenes(script, group, theme)

    def synth_all(pct: int) -> float:
        total = 0.0
        for k, sc in enumerate(scenes):
            p = tmp / f"s{k}.mp3"
            synth(sc["narration"], p, f"{pct:+d}%", voice)
            sc["audio"], sc["dur"] = p, audio_len(p) + SCENE_PAD
            total += sc["dur"]
        return total

    base_pct = int(re.sub(r"[^0-9+-]", "", RATE) or 0)
    pct = base_pct
    hits0 = FALLBACK_HITS
    total = synth_all(pct)
    if total < MIN_SECONDS * 0.8 and not script.get("_fallback"):      # far too short: ask for a fuller script once
        print(f"[warn] video {video_no} script runs only {total:.0f}s; asking for a longer one")
        script2 = write_script(group, video_no, extra=(
            f"LENGTH PROBLEM: the previous version spoke for only about {total:.0f} seconds. Make EVERY scene narration longer "
            f"(one more concrete fact from its item plus one 'why it matters' line) so the video reaches about {TARGET_SECONDS} "
            "seconds. Facts must still come only from the item text."))
        if not script2.get("_fallback"):
            script, voice = script2, script2.get("_voice", VOICE)
            scenes = make_scenes(script, group, theme)
            total = synth_all(pct)
    pad = SCENE_PAD * len(scenes)
    for _ in range(2):                                                   # nudge the speaking speed into the 1-2 minute window
        if MIN_SECONDS + 3 <= total <= MAX_SECONDS - 3:
            break
        new_pct = fit_rate(total, pad, pct)
        if new_pct == pct:
            break
        print(f"[info] video {video_no} is {total:.0f}s (allowed {MIN_SECONDS}-{MAX_SECONDS}s); re-voicing at {new_pct:+d}%")
        pct = new_pct
        total = synth_all(pct)
    qa = script.get("_qa") or {}
    qa["audio"] = qa_agent.audio_flags([{"narration": sc["narration"], "dur": sc["dur"]} for sc in scenes], SCENE_PAD, FALLBACK_HITS > hits0)
    for a in qa["audio"]:
        print(f"[qa] video {video_no} audio: {a}")
    duration_ok = MIN_SECONDS <= total <= MAX_SECONDS
    if duration_ok:
        if pct != base_pct:
            log_event("fix", what=f"video {video_no} speed adjusted to {pct:+d}% to fit {MIN_SECONDS}-{MAX_SECONDS}s", seconds=round(total, 1))
    else:
        print(f"[warn] video {video_no} is {total:.0f}s, outside {MIN_SECONDS}-{MAX_SECONDS}s even after adjusting")
        log_event("error", where=f"video {video_no} duration", msg=f"{total:.0f}s is outside {MIN_SECONDS}-{MAX_SECONDS}s")

    used: set[str] = set()
    credits: list[str] = []
    cache: dict[str, tuple[Image.Image, str]] = {}
    clips, audios = [], []
    for k, sc in enumerate(scenes):
        q = sc["image_query"]
        if q not in cache:
            cache[q] = get_background(q, used)
            if cache[q][1]:
                credits.append(cache[q][1])
        bg, _ = cache[q]
        clip = scene_clip(bg, build_layer(sc), sc["dur"], flip=bool(k % 2))
        a = AudioFileClip(str(sc["audio"]))
        audios.append(a)
        clips.append(with_audio(clip, a))

    final = concatenate_videoclips(clips, method="chain")
    path = OUT / "videos" / f"video_{video_no:02d}.mp4"
    final.write_videofile(str(path), fps=FPS, codec="libx264", audio_codec="aac", preset="veryfast",
                          threads=2, logger=None, ffmpeg_params=["-pix_fmt", "yuv420p", "-movflags", "+faststart"])
    final.close()
    for a in audios:
        a.close()
    narration = [sc["narration"] for sc in scenes]
    tags = list(dict.fromkeys(list(script.get("hashtags", ["#UPSC"])) + theme["tag"].split()))[:9]
    return {"video_number": video_no, "theme": theme["label"], "file": str(path),
            "title": unique_title(script, group, video_no), "hashtags": tags,
            "description": f"UPSC current affairs revision - {video_date():%d %B %Y}. " + script["description"], "key_points": script["key_points"],
            "script": " ".join(narration), "narration": narration,
            "duration": round(total, 1), "duration_ok": duration_ok, "voice": voice,
            "needs_review": bool(script.get("_needs_review")), "qa": qa, "credits": sorted(set(credits)),
            "items": [{"news_id": g["news_id"], "thread_id": g["thread_id"], "headline": g["headline"],
                       "gs_paper": g["gs_paper"], "section": g.get("section", ""), "recap": bool(g.get("recap"))}
                      for g in group]}


def write_scripts_md(videos: list[dict]) -> None:
    """output/video_scripts.md: title, script, key points and description of every video in one readable file."""
    lines = ["# Today's videos", ""]
    for v in videos:
        lines += [f"## Video {v['video_number']} - {v['theme']}  ({v['duration']}s)", "", f"**Title:** {v['title']}", "",
                  "**Script:**", "", v["script"], "", "**Key points:**", ""]
        lines += [f"- {p}" for p in v["key_points"]]
        lines += ["", "**Description:**", "", v["description"], ""]
    (OUT / "video_scripts.md").write_text("\n".join(lines), encoding="utf-8")


def main() -> int:
    bundle = json.loads((OUT / "bundle.json").read_text())
    if not bundle["items"]:
        print("[info] empty bundle; no videos today")
        (OUT / "manifest.json").write_text(json.dumps({"drive_url": bundle.get("drive_url", ""), "videos": []}))
        return 0
    global VIDEO_DATE
    try:
        VIDEO_DATE = dt.date.fromisoformat(str(bundle.get("date", ""))[:10])
    except ValueError:
        VIDEO_DATE = None
    groups = group_items(bundle["items"])
    missing = [v for v in THEMES if v <= MAX_VIDEOS and (not ONLY_VIDEOS or v in ONLY_VIDEOS) and v not in groups]
    if missing:
        print(f"[warn] no content for video(s) {missing}; they will not be made today")
        log_event("error", where="video content", msg=f"no items for video(s) {missing}")
    videos, failed = [], []
    for n, grp in groups.items():
        print(f"[info] building video {n} - {THEMES[n]['label']} ({len(grp)} items)")
        try:
            videos.append(build_video(n, grp))
        except Exception as e:  # noqa: BLE001 - one broken video must not cost the other three
            failed.append(n)
            print(f"[error] video {n} failed: {e}")
            log_event("error", where=f"video {n} build", msg=str(e))
    (OUT / "manifest.json").write_text(json.dumps(
        {"date": bundle["date"], "drive_url": bundle.get("drive_url", ""), "videos": videos}, ensure_ascii=False, indent=2))
    if videos:
        write_scripts_md(videos)
        (OUT / "qa_report.md").write_text(qa_agent.render_md(videos), encoding="utf-8")
    log_event("videos", built=[v["video_number"] for v in videos], failed=failed, missing=missing,
              durations={str(v["video_number"]): v["duration"] for v in videos})
    return 0 if videos else 1


if __name__ == "__main__":
    sys.exit(main())
