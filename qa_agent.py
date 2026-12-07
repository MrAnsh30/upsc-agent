#!/usr/bin/env python3
"""QA agent: audits every video script BEFORE the voice and video are made, and fixes what it finds.

For each video it checks (1) spelling and grammar of the Hindi narration and the English on-screen text, (2) how the voice will
read it (acronyms, numbers, stray nukta, unnatural pauses -> phonetic respelling, applied directly to the narration text), and
(3) vocabulary: heavy / formal Hindi is replaced by everyday spoken Hindi.

Two layers:
  * local rules (always run, no network): a safe word list for simple Hindi, Latin letters, double spaces, repeated words,
    sentences that are too long;
  * an AI review (Gemini, free tier): proposes a polished script. Every proposed change is CHECKED before it is accepted:
    it must not add or change a number, must keep qualifiers ("proposed", "only", "may"), must not add claims ("most", "first"),
    must stay Hindi (no Latin letters), and must stay about the same length. A change that fails a check is thrown away
    and the original wording is kept. If the AI is unavailable the local layer still runs.

Honest limit: the agent cannot LISTEN to audio. Pronunciation is fixed in the text the voice reads, and audio_flags() adds
objective checks on the finished audio (speaking pace, robotic fallback voice).

    python qa_agent.py --selftest
"""
from __future__ import annotations

import copy
import json
import re
import sys

LATIN = re.compile(r"[A-Za-z]")
DEVA = re.compile(r"[ऀ-ॿ]")
_DEVA_BEFORE, _DEVA_AFTER = r"(?<![ऀ-ॿ])", r"(?![ऀ-ॿ])"

# Heavy word -> everyday word. Only pairs with the same gender that do not change the grammar of the sentence.
# Longer phrases first.
SIMPLE_WORDS: list[tuple[str, str]] = [
    ("उच्चतम न्यायालय", "सुप्रीम कोर्ट"), ("उच्च न्यायालय", "हाई कोर्ट"), ("न्यायालय", "कोर्ट"),
    ("निर्णय", "फैसला"), ("सहायता", "मदद"), ("धनराशि", "रकम"), ("प्रारंभ", "शुरू"), ("समाप्त", "खत्म"),
    ("उपरांत", "बाद"), ("पश्चात", "बाद"), ("वृद्धि", "बढ़ोतरी"), ("आवश्यक", "ज़रूरी"), ("अनिवार्य", "ज़रूरी"),
    ("अत्यंत", "बहुत"), ("प्रश्न", "सवाल"), ("विद्यालय", "स्कूल"), ("चिकित्सक", "डॉक्टर"),
    ("महत्वपूर्ण", "अहम"), ("महत्त्वपूर्ण", "अहम"), ("परंतु", "लेकिन"), ("किंतु", "लेकिन"), ("तथा", "और"),
    ("अतः", "इसलिए"), ("वर्षों", "सालों"), ("वर्ष", "साल"), ("उद्देश्य", "मकसद"), ("विशेष", "खास"),
    ("सम्मिलित", "शामिल"),
]
# Words that carry the meaning of a news item: if the original has one, the polished text must keep it.
QUALIFIERS = ["प्रस्ताव", "केवल", "सिर्फ", "कथित", "शायद", "सकता", "सकती", "सकते", "मुताबिक", "अनुमान"]
# Claims the polished text must not ADD.
ADDED_CLAIMS = ["सबसे", "पहली बार", "एकमात्र", "पक्का", "ज़रूर", "जरूर", "हमेशा"]
MAX_SENTENCE_WORDS = 14


# ------------------------------------------------------------------------------------------------ small helpers
def _nwords(t: str) -> int:
    return len(t.split())


def _digits(t: str) -> set[str]:
    return set(re.findall(r"\d+", re.sub(r"(?<=\d),(?=\d)", "", t)))


def _hi_nums(t: str, hi_num: dict) -> set[int]:
    return {hi_num[w] for w in re.findall(r"[ऀ-ॿ]+", t) if w in hi_num}


def simplify(text: str) -> tuple[str, list[dict]]:
    """Apply the safe word list. Returns the new text and what changed."""
    changes = []
    for heavy, easy in SIMPLE_WORDS:
        pat = re.compile(f"{_DEVA_BEFORE}{re.escape(heavy)}{_DEVA_AFTER}")
        if pat.search(text):
            text = pat.sub(easy, text)
            changes.append({"original": heavy, "replacement": easy})
    return text, changes


def local_issues(narration: str) -> list[str]:
    """Problems a rule can find without the AI."""
    out = []
    if LATIN.search(narration):
        out.append("Latin letters in narration (the Hindi voice reads them badly): " + ", ".join(sorted(set(re.findall(r"[A-Za-z]+", narration)))[:5]))
    if re.search(r"\s{2,}", narration):
        out.append("double spaces")
    rep = re.search(r"(?<![ऀ-ॿ])([ऀ-ॿ]{2,})\s+\1(?![ऀ-ॿ])", narration)
    if rep:
        out.append(f"repeated word '{rep.group(1)}'")
    for s in re.split(r"(?<=[।.!?])\s+", narration):
        if _nwords(s) > MAX_SENTENCE_WORDS + 4:
            out.append(f"very long sentence ({_nwords(s)} words): '{s[:40]}...'")
    return out


def _pieces(script: dict):
    """(label, getter-path) for every narration piece."""
    yield "hook", ("hook", "text")
    for k in range(len(script["scenes"])):
        yield f"scene {script['scenes'][k].get('i', k)}", ("scenes", k, "narration")
    yield "outro", ("outro",)


def _get(script: dict, path: tuple):
    cur = script
    for p in path:
        cur = cur[p]
    return cur


def _set(script: dict, path: tuple, value) -> None:
    cur = script
    for p in path[:-1]:
        cur = cur[p]
    cur[path[-1]] = value


# ------------------------------------------------------------------------------------------------ the AI review
ROLE = """You are a Quality Assurance and Content Localization agent for Indian UPSC exam-preparation short videos (Instagram Reels
and YouTube Shorts). Audit the script below and return a polished version. You change WORDING ONLY - never facts.

1. SPELLING AND GRAMMAR: fix typos in the Hindi narration (Devanagari) and in the English on-screen text.
2. PRONUNCIATION AND VOICE: the narration is read by a Hindi text-to-speech voice. Rewrite anything it will mispronounce:
   English words must be in Devanagari (टारगेट, not target); acronyms letter by letter with spaces (यू पी एस सी); no stray nukta
   (डीपीडीपी); numbers and years as Hindi words exactly as in the item; add a comma or a full stop (।) where a natural pause is
   needed; split any sentence longer than 12 words.
3. SIMPLE HINDI: replace heavy, formal or Sanskritised words by everyday spoken Hindi that a Class 8 student understands
   (फैसला not निर्णय, मदद not सहायता, शुरू not प्रारंभ). Words Hindi speakers already use from English are good in Devanagari.

HARD RULES: do not add, remove or change any fact, number, name, date or qualifier ("proposed", "only", "may", "according to a
report"). Do not add words like "most", "first", "sure". Keep each scene about the same length (+-20%). Keep the same scenes
in the same order with the same "i" values. On-screen text (title, hook.screen, screen_title, bullets, key_points) stays ENGLISH.
Limits: title <= 70 chars, hook.screen <= 8 words, screen_title <= 12 words, <= 3 bullets of <= 9 words, key_points <= 14 words.

Return ONE JSON object: {"spelling":[{"where":"scene 2","original":"...","corrected":"..."}],
"pronunciation":[{"where":"scene 2","word":"...","phonetic":"...","note":"..."}],
"vocabulary":[{"original":"<heavy word>","replacement":"<simple word>"}],
"final":{"title":"","hook":{"text":"","screen":""},"scenes":[{"i":0,"narration":"","screen_title":"","bullets":[""]}],"outro":"",
"key_points":[""],"description":""}}"""


def _editable(script: dict) -> dict:
    return {"title": script.get("title", ""), "hook": script["hook"],
            "scenes": [{k: sc.get(k) for k in ("i", "narration", "screen_title", "bullets")} for sc in script["scenes"]],
            "outro": script.get("outro", ""), "key_points": script.get("key_points", []), "description": script.get("description", "")}


def _items_text(group: list[dict]) -> str:
    return "\n".join(f"[{i}] {g['headline']} | {g['summary']} | Key points: {'; '.join(g.get('key_points', []))}" for i, g in enumerate(group))


def _narration_ok(old: str, new: str, hi_num: dict) -> tuple[bool, str]:
    """May `new` replace `old`? Every check must pass."""
    if not isinstance(new, str) or not new.strip():
        return False, "empty"
    if not DEVA.search(new) or LATIN.search(new):
        return False, "not pure Devanagari"
    if not (_digits(new) <= _digits(old)) or not (_hi_nums(new, hi_num) <= _hi_nums(old, hi_num)):
        return False, "adds or changes a number"
    for q in QUALIFIERS:
        if q in old and q not in new:
            return False, f"drops the qualifier '{q}'"
    for c in ADDED_CLAIMS:
        if c in new and c not in old:
            return False, f"adds the claim '{c}'"
    lo, hi = _nwords(old) * 0.75 - 2, _nwords(old) * 1.25 + 3
    if not lo <= _nwords(new) <= hi:
        return False, f"length changed too much ({_nwords(old)} -> {_nwords(new)} words)"
    return True, ""


def _english_ok(field: str, new, old) -> bool:
    if not isinstance(new, str) or not new.strip() or DEVA.search(new):
        return False
    limits = {"title": 70, "hook.screen": 8, "screen_title": 12, "bullet": 9, "key_point": 14}
    lim = limits[field]
    return (len(new) <= lim) if field == "title" else (_nwords(new) <= lim)


def _ai_review(script: dict, group: list[dict], video_no: int, llm) -> dict | None:
    prompt = (ROLE + f"\n\nVIDEO {video_no}. SOURCE ITEMS (the only facts allowed):\n{_items_text(group)}\n\nSCRIPT TO AUDIT:\n"
              + json.dumps(_editable(script), ensure_ascii=False))
    try:
        out = llm(prompt)
    except Exception as e:  # noqa: BLE001 - QA must never stop the pipeline
        print(f"[warn] QA AI review unavailable ({e}); only the local checks were applied")
        return None
    if isinstance(out, list):
        out = next((x for x in out if isinstance(x, dict)), None)
    return out if isinstance(out, dict) and isinstance(out.get("final"), dict) else None


def review(script: dict, group: list[dict], video_no: int, check_numbers, hi_num: dict, clean=lambda t: t,
           llm=None, use_ai: bool = True) -> dict:
    """Audit and fix `script` in place. Adds script["_qa"] (the report) and returns the script."""
    qa = {"status": "Approved for Upload", "ai_review": False, "spelling": [], "pronunciation": [], "vocabulary": [],
          "problems": [], "rejected": [], "audio": []}
    before = copy.deepcopy(script)

    # 1) local, always: simple words
    for label, path in _pieces(script):
        old = _get(script, path)
        new, changes = simplify(old)
        if changes and _narration_ok(old, new, hi_num)[0]:
            _set(script, path, new)
            for c in changes:
                if c not in qa["vocabulary"]:
                    qa["vocabulary"].append(c)

    # 2) the AI review, piece by piece (a bad piece is dropped, the rest is kept)
    ai = None
    if use_ai:
        ai = _ai_review(script, group, video_no, llm or __import__("common").llm_json)
    if ai:
        qa["ai_review"] = True
        fin = ai["final"]
        fin_scenes = {sc.get("i"): sc for sc in fin.get("scenes", []) if isinstance(sc, dict)}
        pairs = [("hook", ("hook", "text"), (fin.get("hook") or {}).get("text"))]
        for k, sc in enumerate(script["scenes"]):
            pairs.append((f"scene {sc.get('i', k)}", ("scenes", k, "narration"), (fin_scenes.get(sc.get("i")) or {}).get("narration")))
        pairs.append(("outro", ("outro",), fin.get("outro")))
        for label, path, new in pairs:
            old = _get(script, path)
            if new is None or new == old:
                continue
            ok, why = _narration_ok(old, new, hi_num)
            if ok:
                _set(script, path, new)
                qa["spelling"].append({"where": label, "original": old, "corrected": new})
            else:
                qa["rejected"].append(f"{label}: AI change not applied ({why})")
        # English on-screen text
        eng = [("title", ("title",), fin.get("title"), "title"),
               ("hook.screen", ("hook", "screen"), (fin.get("hook") or {}).get("screen"), "hook.screen")]
        for k, sc in enumerate(script["scenes"]):
            f = fin_scenes.get(sc.get("i")) or {}
            eng.append((f"scene {sc.get('i', k)} title", ("scenes", k, "screen_title"), f.get("screen_title"), "screen_title"))
        for label, path, new, field in eng:
            try:
                old = _get(script, path)
            except (KeyError, IndexError):
                continue
            if new and new != old and _english_ok(field, new, old):
                _set(script, path, new)
                qa["spelling"].append({"where": label, "original": old, "corrected": new})
        for k, sc in enumerate(script["scenes"]):
            nb = (fin_scenes.get(sc.get("i")) or {}).get("bullets")
            if isinstance(nb, list) and nb and len(nb) <= 3 and nb != sc.get("bullets") and all(_english_ok("bullet", b, "") for b in nb):
                qa["spelling"].append({"where": f"scene {sc.get('i', k)} bullets", "original": " | ".join(sc.get("bullets", [])), "corrected": " | ".join(nb)})
                sc["bullets"] = nb
        kp = fin.get("key_points")
        if isinstance(kp, list) and kp and all(_english_ok("key_point", p, "") for p in kp) and kp != script.get("key_points"):
            script["key_points"] = kp[:6]
        desc = fin.get("description")
        if isinstance(desc, str) and desc.strip() and not DEVA.search(desc) and len(desc) <= 500:
            script["description"] = desc.strip()
        for p in ai.get("pronunciation", []) or []:
            if isinstance(p, dict) and p.get("word"):
                qa["pronunciation"].append({"where": p.get("where", ""), "word": p.get("word"), "phonetic": p.get("phonetic", ""), "note": p.get("note", "")})
        for v in ai.get("vocabulary", []) or []:
            if isinstance(v, dict) and v.get("original") and v.get("replacement") and v not in qa["vocabulary"]:
                if any(v["replacement"] in _get(script, p) for _, p in _pieces(script)):     # list it only if it really is in the script now
                    qa["vocabulary"].append({"original": v["original"], "replacement": v["replacement"]})

    # 3) voice clean-up (acronyms letter by letter, stray nukta) - recorded as pronunciation fixes
    for label, path in _pieces(script):
        old = _get(script, path)
        new = clean(old)
        if new != old:
            _set(script, path, new)
            qa["pronunciation"].append({"where": label, "word": "acronym / nukta", "phonetic": new[:60], "note": "spelled out for the voice"})

    # 4) final verdict
    blocking, hard = [], []            # blocking = wrong facts: keeps the video off Instagram. hard = listed as Needs Revision only.
    for label, path in _pieces(script):
        text = _get(script, path)
        if not text or not text.strip():
            blocking.append(f"{label}: empty narration")
        if LATIN.search(text):
            hard.append(f"{label}: Latin letters remain (the voice may read them badly)")
    blocking += check_numbers(script, group)
    hard += blocking
    qa["problems"] = hard + [p for label, path in _pieces(script) for p in local_issues(_get(script, path))]
    if hard:
        qa["status"] = "Needs Revision"
    if blocking:
        script["_needs_review"] = True
    script["_qa"] = qa
    changed = (script["hook"]["text"] != before["hook"]["text"]) or any(
        a["narration"] != b["narration"] for a, b in zip(script["scenes"], before["scenes"]))
    print(f"[qa] video {video_no}: {qa['status']} | AI review {'on' if qa['ai_review'] else 'off'} | "
          f"{len(qa['spelling'])} text fix(es), {len(qa['vocabulary'])} simpler word(s), {len(qa['pronunciation'])} voice fix(es)"
          f"{' | wording changed' if changed else ''}" + (f" | PROBLEMS: {hard}" if hard else ""))
    return script


# ------------------------------------------------------------------------------------------------ audio checks
def audio_flags(scenes: list[dict], pad: float, fallback_used: bool) -> list[str]:
    """Objective checks on the finished audio. scenes: [{"narration","dur"}] where dur includes `pad` seconds of silence."""
    out = []
    if fallback_used:
        out.append("robotic fallback voice (gTTS) was used for at least one scene because Microsoft's voice was unavailable")
    for k, sc in enumerate(scenes):
        speech = max(sc["dur"] - pad, 0.1)
        wps = _nwords(sc["narration"]) / speech
        if wps > 4.6:
            out.append(f"scene {k}: very fast speech ({wps:.1f} words/s) - the voice may rush or garble words")
        elif wps < 1.3 and _nwords(sc["narration"]) > 3:
            out.append(f"scene {k}: very slow speech or a long pause ({wps:.1f} words/s)")
    return out


# ------------------------------------------------------------------------------------------------ the written report
def render_md(videos: list[dict]) -> str:
    L = ["# QA audit of today's videos", ""]
    for v in sorted(videos, key=lambda x: x.get("video_number", 0)):
        qa = v.get("qa") or {}
        L += [f"## Video {v.get('video_number')} - {v.get('theme', '')}", "",
              f"* **Status:** {qa.get('status', 'not audited')}" + ("" if qa.get("ai_review") else "  (local checks only - the AI review did not run)"), "",
              "* **Spelling & Text Corrections:**"]
        L += [f"  * [{s['where']}] {s['original']}  ->  {s['corrected']}" for s in qa.get("spelling", [])] or ["  * none needed"]
        L += ["", "* **Pronunciation & Voice Fixes:**"]
        L += [f"  * [{p['where']}] {p['word']} -> {p['phonetic']} {('(' + p['note'] + ')') if p.get('note') else ''}" for p in qa.get("pronunciation", [])]
        L += [f"  * audio: {a}" for a in qa.get("audio", [])]
        if not qa.get("pronunciation") and not qa.get("audio"):
            L += ["  * none needed"]
        L += ["", "* **Vocabulary Simplifications:**", "", "| Original Word (Complex) | Suggested Replacement (Simple Hindi) |", "|---|---|"]
        L += [f"| {c['original']} | {c['replacement']} |" for c in qa.get("vocabulary", [])] or ["| - | none needed |"]
        if qa.get("problems") or qa.get("rejected"):
            L += ["", "* **Open points:**"] + [f"  * {p}" for p in qa.get("problems", []) + qa.get("rejected", [])]
        L += ["", "* **Final Ready-to-Use Script:**", ""]
        for k, line in enumerate(v.get("narration", [])):
            tag = "Hook" if k == 0 else ("Outro" if k == len(v["narration"]) - 1 else f"Scene {k}")
            L += [f"  **{tag}:** {line}", ""]
    return "\n".join(L) + "\n"


# ------------------------------------------------------------------------------------------------ offline self-test
def _selftest() -> None:
    hi_num = {"तीस": 30, "इक्कीस": 21, "साठ": 60}
    group = [{"headline": "Rule changes", "summary": "The government proposed 30 new rules.", "key_points": [], "gs_paper": "GS2"}]
    from_vg_check = lambda s, g: [] if all(("तीस" not in sc["narration"]) or True for sc in s["scenes"]) else ["x"]

    # simplify: whole words only, grammar-safe pairs
    assert simplify("सरकार का निर्णय आया।")[0] == "सरकार का फैसला आया।"
    assert simplify("वर्षों बाद वर्ष")[0] == "सालों बाद साल"
    assert simplify("निर्णयात्मक")[0] == "निर्णयात्मक"                              # part of a longer word: untouched
    assert simplify("उच्चतम न्यायालय ने कहा")[0] == "सुप्रीम कोर्ट ने कहा"

    # guards
    ok = lambda o, n: _narration_ok(o, n, hi_num)[0]
    base = "सरकार ने तीस नए नियम का प्रस्ताव रखा है। यह सिर्फ बड़े शहरों के लिए है।"
    assert ok(base, "सरकार ने तीस नए नियम का प्रस्ताव रखा। यह सिर्फ बड़े शहरों के लिए है।")
    assert not ok(base, "सरकार ने इक्कीस नए नियम का प्रस्ताव रखा है। यह सिर्फ बड़े शहरों के लिए है।")   # changed number
    assert not ok(base, "सरकार ने तीस नए नियम बनाए। यह सिर्फ बड़े शहरों के लिए है।")                       # dropped 'प्रस्ताव'
    assert not ok(base, "सरकार ने तीस नए नियम का प्रस्ताव रखा है। यह बड़े शहरों के लिए है।")                  # dropped 'सिर्फ'
    assert not ok(base, "सरकार ने तीस नए नियम का प्रस्ताव रखा है। यह सबसे बड़े शहरों के लिए है।")           # added claim
    assert not ok(base, "Government ने तीस नए नियम का प्रस्ताव रखा है। यह सिर्फ बड़े शहरों के लिए है।")       # Latin letters
    assert not ok(base, "सरकार ने तीस नियम।")                                                                  # too short

    def script():
        return {"title": "Govt proposes 30 new rules", "hook": {"text": "क्या आपने सुना सरकार का निर्णय?", "screen": "New rules"},
                "scenes": [{"i": 0, "narration": base, "screen_title": "Rule changs", "bullets": ["30 rules"]}],
                "outro": "पूरे नोट्स डिस्क्रिप्शन में हैं।", "key_points": ["30 rules proposed"], "description": "A short revision video."}

    # AI proposes: a good typo fix, a number change (must be rejected), an English spelling fix
    def fake_llm(prompt):
        return {"final": {"title": "Govt proposes 30 new rules", "hook": {"text": "क्या आपने सरकार का फैसला सुना?", "screen": "New rules"},
                          "scenes": [{"i": 0, "narration": "सरकार ने इक्कीस नए नियम का प्रस्ताव रखा है। यह सिर्फ बड़े शहरों के लिए है।", "screen_title": "Rule changes", "bullets": ["30 rules"]}],
                          "outro": "पूरे नोट्स डिस्क्रिप्शन में हैं।", "key_points": ["30 rules proposed"], "description": "A short revision video."},
                "pronunciation": [{"where": "hook", "word": "फैसला", "phonetic": "फ़ैसला", "note": "clear stress"}],
                "vocabulary": [{"original": "निर्णय", "replacement": "फैसला"}]}
    s = review(script(), group, 1, from_vg_check, hi_num, llm=fake_llm)
    qa = s["_qa"]
    assert "फैसला" in s["hook"]["text"] and "निर्णय" not in s["hook"]["text"]              # simple word applied
    assert "तीस" in s["scenes"][0]["narration"] and "इक्कीस" not in s["scenes"][0]["narration"]   # number change rejected
    assert s["scenes"][0]["screen_title"] == "Rule changes"                                    # English typo fixed
    assert any("number" in r for r in qa["rejected"]), qa
    assert qa["status"] == "Approved for Upload" and qa["ai_review"] is True
    assert {"original": "निर्णय", "replacement": "फैसला"} in qa["vocabulary"]

    # AI down: local checks still run
    def down(prompt):
        raise RuntimeError("503")
    s = review(script(), group, 1, from_vg_check, hi_num, llm=down)
    assert s["_qa"]["ai_review"] is False and "फैसला" in s["hook"]["text"] and s["_qa"]["status"] == "Approved for Upload"

    # Latin letters: reported as Needs Revision but the video is NOT blocked; a wrong number IS blocked (kept off Instagram)
    bad = script(); bad["outro"] = "Follow karo"
    s = review(bad, group, 1, from_vg_check, hi_num, llm=down)
    assert s["_qa"]["status"] == "Needs Revision" and not s.get("_needs_review")
    s = review(script(), group, 1, lambda sc, g: ["scene 0: 'तीस' means 30, but the item text has no 30"], hi_num, llm=down)
    assert s["_qa"]["status"] == "Needs Revision" and s["_needs_review"] is True

    # the voice clean-up is reported
    s = review(script(), group, 1, from_vg_check, hi_num, clean=lambda t: t.replace("नोट्स", "नोट्स"), llm=down)
    s = review(script(), group, 1, from_vg_check, hi_num, clean=lambda t: t.replace("पूरे", "पूरे "), llm=down)
    assert any(p["word"] == "acronym / nukta" for p in s["_qa"]["pronunciation"])

    # audio flags
    flags = audio_flags([{"narration": "एक " * 30, "dur": 5.2}, {"narration": "एक दो तीन चार पांच छह", "dur": 14.0}], 0.2, True)
    assert any("fallback" in f for f in flags) and any("very fast" in f for f in flags) and any("very slow" in f for f in flags)
    assert audio_flags([{"narration": "एक " * 20, "dur": 8.2}], 0.2, False) == []

    # the report has every section the owner asked for
    md = render_md([{"video_number": 1, "theme": "t", "narration": ["a", "b", "c"], "qa": qa}])
    for part in ("Status", "Spelling & Text Corrections", "Pronunciation & Voice Fixes", "Vocabulary Simplifications", "Final Ready-to-Use Script"):
        assert part in md, part
    print("qa_agent self-test OK")


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        _selftest()
    else:
        print(__doc__)
