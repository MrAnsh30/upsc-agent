"""Builds the five PDFs from the stored day files (reportlab): GS1, GS2, GS3, GS4, Newspaper Article.

Every PDF is rebuilt in full from data/days/*.json, so a rerun can never duplicate content. Summaries are in our own words
with a link to the original; full article text is never copied.
"""
from __future__ import annotations

import datetime as dt
from pathlib import Path
from xml.sax.saxutils import escape

from common import OUT
from store import load_days

PDF_DIR = OUT / "pdf"
FILES = {"GS1": "GS1", "GS2": "GS2", "GS3": "GS3", "GS4": "GS4", "NEWSPAPER": "Newspaper Article"}   # section -> Drive/PDF name
TITLES = {"GS1": "GS1 - History, Culture, Society, Geography", "GS2": "GS2 - Polity, Governance, Social Justice, International Relations",
          "GS3": "GS3 - Economy, Environment, Science & Tech, Security", "GS4": "GS4 - Ethics, Integrity, Aptitude",
          "NEWSPAPER": "Newspaper Article - Editorials, Opinion & Explainers"}
_FONT = {"reg": "Helvetica", "bold": "Helvetica-Bold", "unicode": False}


def _fonts() -> None:
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    for reg, bold in (("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
                      ("/usr/share/fonts/dejavu/DejaVuSans.ttf", "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf")):
        if Path(reg).exists() and Path(bold).exists():
            pdfmetrics.registerFont(TTFont("UPSC", reg))
            pdfmetrics.registerFont(TTFont("UPSC-B", bold))
            _FONT.update(reg="UPSC", bold="UPSC-B", unicode=True)
            return


def _t(s: str) -> str:
    s = (s or "").replace(" ", " ")
    if not _FONT["unicode"]:
        s = s.encode("latin-1", "replace").decode("latin-1")
    return escape(s)


def _pretty(d: str) -> str:
    try:
        return dt.date.fromisoformat(d).strftime("%a, %d %b %Y")
    except ValueError:
        return d


def entries_for(section: str, day: dict) -> dict[str, list[dict]]:
    """Group one day's records for a PDF. GS2 splits International Relations under its own heading; the Newspaper PDF also
    carries the 'Other stories' headline index."""
    recs = day.get("records", [])
    if section == "GS2":
        mine = [r for r in recs if r["section"] == "GS2"]
        return {"International Relations": [r for r in mine if r.get("ir")], "Polity, Governance & Social Justice": [r for r in mine if not r.get("ir")]}
    if section == "NEWSPAPER":
        return {"Editorials, opinion & explainers": [r for r in recs if r["section"] == "NEWSPAPER"],
                "Other stories (headline index)": [r for r in recs if r["section"] == "OTHER"]}
    return {"Stories": [r for r in recs if r["section"] == section]}


def build(section: str, cycle: dict, path: Path | None = None) -> tuple[Path, dict]:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import HRFlowable, KeepTogether, PageBreak, Paragraph, SimpleDocTemplate, Spacer

    _fonts()
    PDF_DIR.mkdir(parents=True, exist_ok=True)
    path = path or PDF_DIR / f"{FILES[section]}.pdf"
    R, B = _FONT["reg"], _FONT["bold"]
    S = {
        "title": ParagraphStyle("t", fontName=B, fontSize=20, leading=25, textColor=colors.HexColor("#1d3d6a"), spaceAfter=6),
        "meta": ParagraphStyle("m", fontName=R, fontSize=9.5, leading=13, textColor=colors.HexColor("#444444")),
        "day": ParagraphStyle("d", fontName=B, fontSize=14, leading=18, textColor=colors.white, backColor=colors.HexColor("#1d3d6a"),
                              borderPadding=(4, 6, 4, 6), spaceBefore=8, spaceAfter=10),
        "grp": ParagraphStyle("g", fontName=B, fontSize=11.5, leading=15, textColor=colors.HexColor("#1d3d6a"), spaceBefore=8, spaceAfter=4),
        "head": ParagraphStyle("h", fontName=B, fontSize=11, leading=14.5, spaceBefore=6, spaceAfter=2),
        "body": ParagraphStyle("b", fontName=R, fontSize=9.5, leading=13.5, spaceAfter=2),
        "bul": ParagraphStyle("bl", fontName=R, fontSize=9.5, leading=13, leftIndent=12, bulletIndent=2),
        "small": ParagraphStyle("s", fontName=R, fontSize=8, leading=10.5, textColor=colors.HexColor("#777777"), spaceAfter=4),
        "idx": ParagraphStyle("i", fontName=R, fontSize=9, leading=12, leftIndent=10, bulletIndent=0),
    }
    days = [d for d in load_days() if d.get("date")]
    story: list = [Paragraph(_t(TITLES[section]), S["title"])]
    total = sum(len(g) for d in days for g in entries_for(section, d).values())
    story += [Paragraph(_t(f"Cycle started {_pretty(cycle.get('cycle_start', ''))} · Day {cycle.get('day', 1)} of {cycle.get('window', 5)}"
                           f" · {cycle.get('mode', 'tumbling')} mode"), S["meta"]),
              Paragraph(_t(f"Last updated {dt.datetime.now(dt.timezone(dt.timedelta(hours=5, minutes=30))).strftime('%d %b %Y, %H:%M IST')}"
                           f" · {total} entr{'y' if total == 1 else 'ies'}"), S["meta"]),
              Paragraph(_t("Summaries are written in our own words with a link to the original source."), S["meta"]), Spacer(1, 8)]
    story.append(Paragraph("Contents", S["grp"]))
    for d in reversed(days):
        n = sum(len(g) for g in entries_for(section, d).values())
        story.append(Paragraph(_t(f"{_pretty(d['date'])} - {n} entr{'y' if n == 1 else 'ies'}"), S["idx"], bulletText="•"))
    if not days:
        story.append(Paragraph("No days stored yet.", S["body"]))
    story.append(PageBreak())
    shown = pending = 0
    for d in reversed(days):                                    # newest day first
        story.append(Paragraph(_t(_pretty(d["date"])), S["day"]))
        any_day = False
        for grp, recs in entries_for(section, d).items():
            if not recs:
                continue
            any_day = True
            story.append(Paragraph(_t(f"{grp} ({len(recs)})"), S["grp"]))
            if grp != "Other stories (headline index)":          # video features and higher priority first; the rest keep their order
                recs = sorted(recs, key=lambda r: (not r.get("featured"), -(r.get("priority") or 5)))
            for r in recs:
                link = f'<link href="{escape(r["link"], {chr(34): "&quot;"})}" color="#1a5fb4">{_t(r["link"])}</link>'
                if r["section"] == "OTHER":
                    story.append(Paragraph(f'{_t(r["title"])} - {_t(r["source"])} - {link}', S["idx"], bulletText="•"))
                    shown += 1
                    continue
                tag = '<font color="#c2410c">[VIDEO FEATURE]</font> ' if r.get("featured") else ""
                block = [Paragraph(tag + _t(r.get("headline") or r["title"]), S["head"])]
                prio = f"Priority {r['priority']}/10" if r.get("priority") and r.get("status") != "needs_summary" else ""
                meta = " · ".join(x for x in (r["source"], r.get("category"), r.get("syllabus"), prio) if x)
                block.append(Paragraph(_t(meta), S["small"]))
                if r.get("status") == "needs_summary" or not r.get("summary"):
                    block.append(Paragraph(_t("Summary pending - it will be added automatically on a later run. Read the original:"), S["body"]))
                    pending += 1
                else:
                    block.append(Paragraph(_t(r["summary"]), S["body"]))
                    for kp in r.get("key_points", []):
                        block.append(Paragraph(_t(kp), S["bul"], bulletText="•"))
                    if r.get("prelims_facts"):
                        block.append(Paragraph(_t("Prelims facts: " + " | ".join(r["prelims_facts"])), S["body"]))
                block.append(Paragraph(f"Source: {link}", S["small"]))
                block.append(Paragraph(_t(f"ID {r['id']} · {r['date']}"), S["small"]))
                block.append(HRFlowable(width="100%", thickness=0.4, color=colors.HexColor("#cccccc")))
                story.append(KeepTogether(block))
                shown += 1
        if not any_day:
            story.append(Paragraph("No entries for this section on this day.", S["body"]))

    def footer(c, doc):
        c.saveState()
        c.setFont(R, 8)
        c.setFillColor(colors.HexColor("#777777"))
        c.drawString(15 * mm, 9 * mm, f"{FILES[section]} · UPSC current affairs")
        c.drawRightString(A4[0] - 15 * mm, 9 * mm, f"Page {doc.page}")
        c.restoreState()

    SimpleDocTemplate(str(path), pagesize=A4, leftMargin=15 * mm, rightMargin=15 * mm, topMargin=15 * mm, bottomMargin=16 * mm,
                      title=FILES[section], author="UPSC agent").build(story, onFirstPage=footer, onLaterPages=footer)
    return path, {"entries": total, "shown": shown, "pending": pending, "bytes": path.stat().st_size}


def build_all(cycle: dict) -> dict[str, dict]:
    return {sec: {"path": str(p), **info} for sec in FILES for p, info in [build(sec, cycle)]}


if __name__ == "__main__":      # self-test: build from synthetic days, read back with pypdf
    import tempfile
    import store
    from pypdf import PdfReader

    tmp = Path(tempfile.mkdtemp())
    store.DAYS = tmp / "days"
    import pdf_builder as me
    me.PDF_DIR = tmp / "pdf"
    mk = lambda i, sec, **k: {"id": f"id{i}", "date": "2026-11-30", "source": "The Hindu", "title": f"Title {i} – ₹1 crore",
                              "link": f"https://example.com/a{i}", "section": sec, "status": "ok", "ir": False,
                              "summary": f"Summary {i}", "key_points": ["kp one"], "prelims_facts": ["fact"], "category": "Economy",
                              "syllabus": "GS3 - Economy", **k}
    store.save_day({"date": "2026-11-29", "records": [mk(0, "GS1")], "coverage": {}})
    store.save_day({"date": "2026-11-30", "records": [mk(1, "GS2", ir=True), mk(2, "GS2"), mk(3, "NEWSPAPER"), mk(4, "OTHER"),
                                                       mk(5, "GS3", status="needs_summary", summary=""),
                                                       mk(6, "GS3", featured=True, priority=9)], "coverage": {}})
    import pdf_builder
    pdf_builder.load_days = store.load_days
    cyc = {"cycle_start": "2026-11-29", "day": 2, "window": 5, "mode": "tumbling"}
    res = pdf_builder.build_all(cyc)
    assert set(res) == set(FILES) and all(Path(v["path"]).stat().st_size > 500 for v in res.values())
    txt = {s: "\n".join(p.extract_text() for p in PdfReader(v["path"]).pages) for s, v in res.items()}
    assert "Title 0" in txt["GS1"] and "Title 1" not in txt["GS1"]
    assert "International Relations (1)" in txt["GS2"] and "Title 2" in txt["GS2"]
    assert "Title 3" in txt["NEWSPAPER"] and "Title 4" in txt["NEWSPAPER"] and "Other stories" in txt["NEWSPAPER"]
    assert "Summary pending" in txt["GS3"] and res["GS3"]["pending"] == 1
    assert "Day 2 of 5" in txt["GS4"] and "No entries" in txt["GS4"]
    assert "id1" in txt["GS2"]
    assert "[VIDEO FEATURE]" in txt["GS3"] and "[VIDEO FEATURE]" not in txt["GS1"] and "Priority 9/10" in txt["GS3"]
    print("pdf_builder self-test OK", {s: v["bytes"] for s, v in res.items()}, "unicode font:", _FONT["unicode"])
