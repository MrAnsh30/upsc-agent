"""Professional, readable formatting for every tab of the Master Sheet, applied on every run.

For each tab: frozen + centred header row, fixed sensible column widths (auto-sizing wrapped text would make
long columns absurdly wide), text wrapping, top-aligned body, thin borders around every used cell, row heights
auto-fitted to the wrapped text, hidden columns un-hidden. Very long cells (Running_Log, URLs, IDs) are CLIPPED
instead of wrapped so one cell can never make a row thousands of pixels tall.

build_requests() and check_metadata() are pure functions so they can be tested without Google access.
Formatting is best effort: a failure is logged and the pipeline carries on.
"""
from __future__ import annotations

from common import (ARTICLE_HEADERS, DELETION_HEADERS, DELETION_SHEET, NEWS_HEADERS, NEWS_SHEET, SECTION_HEADERS,
                    SECTION_TABS, TOPIC_HEADERS, TOPIC_SHEET, log_event)

TABS: dict[str, list[str]] = {TOPIC_SHEET: TOPIC_HEADERS, NEWS_SHEET: NEWS_HEADERS, DELETION_SHEET: DELETION_HEADERS}
for _sec, _title in SECTION_TABS.items():
    TABS[_title] = ARTICLE_HEADERS if _sec == "ARTICLES" else SECTION_HEADERS

DEFAULT_WIDTH = 150
WIDTHS = {   # pixels
    "Date": 92, "Created_On": 98, "Added_On": 98, "Start_Date": 98, "Last_Update": 98, "End_Date": 98,
    "Expiry_Date": 130, "Deleted_On": 98,
    "Topic_Name": 260, "Thread_Title": 240, "Headline": 260, "Topic": 150, "Sub_Topic": 170, "Article": 105,
    "Category": 190, "Summary": 380, "Key_Points": 320, "Prelims_Facts": 280,
    "Source": 115, "GS_Paper": 80, "Syllabus_Mapping": 230, "Type": 115, "Status": 105, "Update_Count": 90,
    "Video_Number": 80, "Timestamp": 165, "Section": 160, "Reason": 170,
    "Source_URL": 230, "Related_Video_URL": 230, "Latest_Video_URL": 230, "Running_Log": 420,
    "Record_ID": 120, "News_ID": 120, "Thread_ID": 190,
}
# Never wrap these: the text is either a URL/ID (breaks mid-string when wrapped) or enormous (Running_Log).
CLIP = {"Source_URL", "Related_Video_URL", "Latest_Video_URL", "Running_Log", "Record_ID", "News_ID", "Thread_ID"}

HEADER_BG = {"red": 0.114, "green": 0.239, "blue": 0.416}      # deep blue
HEADER_FG = {"red": 1.0, "green": 1.0, "blue": 1.0}
BORDER = {"style": "SOLID", "width": 1, "color": {"red": 0.72, "green": 0.72, "blue": 0.72}}
MIN_COL_WIDTH = 60
HEADER_HEIGHT = 36


def _rng(sheet_id: int, r0: int, r1: int | None, c0: int, c1: int | None) -> dict:
    out = {"sheetId": sheet_id, "startRowIndex": r0, "startColumnIndex": c0}
    if r1 is not None:
        out["endRowIndex"] = r1
    if c1 is not None:
        out["endColumnIndex"] = c1
    return out


def build_requests(sheet_id: int, headers: list[str], used_rows: int) -> list[dict]:
    """Sheets API batchUpdate requests that (re)apply the standard layout to one tab."""
    ncols, rows = len(headers), max(1, used_rows)
    reqs: list[dict] = [{"updateSheetProperties": {                       # freeze header row
        "properties": {"sheetId": sheet_id, "gridProperties": {"frozenRowCount": 1}},
        "fields": "gridProperties.frozenRowCount"}}]
    if rows > 1:
        reqs.append({"repeatCell": {                                       # body: wrap, top-aligned
            "range": _rng(sheet_id, 1, rows, 0, ncols),
            "cell": {"userEnteredFormat": {"wrapStrategy": "WRAP", "verticalAlignment": "TOP",
                                           "horizontalAlignment": "LEFT", "textFormat": {"fontSize": 10}}},
            "fields": "userEnteredFormat(wrapStrategy,verticalAlignment,horizontalAlignment,textFormat.fontSize)"}})
        for i, h in enumerate(headers):
            if h in CLIP:
                reqs.append({"repeatCell": {"range": _rng(sheet_id, 1, rows, i, i + 1),
                                            "cell": {"userEnteredFormat": {"wrapStrategy": "CLIP"}},
                                            "fields": "userEnteredFormat.wrapStrategy"}})
    reqs.append({"repeatCell": {                                           # header: centred, bold, white on blue
        "range": _rng(sheet_id, 0, 1, 0, ncols),
        "cell": {"userEnteredFormat": {
            "backgroundColor": HEADER_BG, "horizontalAlignment": "CENTER", "verticalAlignment": "MIDDLE",
            "wrapStrategy": "WRAP", "textFormat": {"bold": True, "fontSize": 10, "foregroundColor": HEADER_FG}}},
        "fields": "userEnteredFormat(backgroundColor,horizontalAlignment,verticalAlignment,wrapStrategy,textFormat)"}})
    reqs.append({"updateBorders": {                                        # borders around every used cell
        "range": _rng(sheet_id, 0, rows, 0, ncols),
        "top": BORDER, "bottom": BORDER, "left": BORDER, "right": BORDER,
        "innerHorizontal": BORDER, "innerVertical": BORDER}})
    for i, h in enumerate(headers):                                        # column widths (and un-hide)
        reqs.append({"updateDimensionProperties": {
            "range": {"sheetId": sheet_id, "dimension": "COLUMNS", "startIndex": i, "endIndex": i + 1},
            "properties": {"pixelSize": WIDTHS.get(h, DEFAULT_WIDTH), "hiddenByUser": False},
            "fields": "pixelSize,hiddenByUser"}})
    reqs.append({"updateDimensionProperties": {                            # header row height
        "range": {"sheetId": sheet_id, "dimension": "ROWS", "startIndex": 0, "endIndex": 1},
        "properties": {"pixelSize": HEADER_HEIGHT, "hiddenByUser": False}, "fields": "pixelSize,hiddenByUser"}})
    if rows > 1:                                                           # body row heights fit their wrapped text
        reqs.append({"autoResizeDimensions": {"dimensions": {
            "sheetId": sheet_id, "dimension": "ROWS", "startIndex": 1, "endIndex": rows}}})
    return reqs


def check_metadata(meta: dict) -> list[str]:
    """Readability problems found in Sheets API metadata (frozen header, hidden or too-narrow columns)."""
    issues: list[str] = []
    for sh in meta.get("sheets", []):
        title = (sh.get("properties") or {}).get("title", "")
        if title not in TABS:
            continue
        if ((sh.get("properties") or {}).get("gridProperties") or {}).get("frozenRowCount", 0) != 1:
            issues.append(f"{title}: header row is not frozen")
        cols = ((sh.get("data") or [{}])[0].get("columnMetadata")) or []
        for i, h in enumerate(TABS[title]):
            c = cols[i] if i < len(cols) else {}
            if c.get("hiddenByUser"):
                issues.append(f"{title}: column {h} is hidden")
            elif c.get("pixelSize", MIN_COL_WIDTH) < MIN_COL_WIDTH:
                issues.append(f"{title}: column {h} is too narrow ({c.get('pixelSize')}px)")
    return issues


def format_sheet(sh, ws, headers: list[str]) -> None:
    used = len(ws.col_values(1)) or 1
    reqs = build_requests(ws.id, headers, used)
    sh.batch_update({"requests": reqs})


def validate(sh) -> list[str]:
    meta = sh.fetch_sheet_metadata({
        "includeGridData": "true",
        "fields": "sheets(properties(sheetId,title,gridProperties(frozenRowCount)),"
                  "data(columnMetadata(pixelSize,hiddenByUser)))"})
    return check_metadata(meta)


def format_all(sh) -> list[str]:
    """Format every known tab, then validate readability. Returns the list of remaining problems (empty = OK)."""
    done, problems = [], []
    try:
        existing = {w.title: w for w in sh.worksheets()}
    except Exception as e:  # noqa: BLE001
        print(f"[warn] could not list worksheets for formatting: {e}")
        log_event("format", ok=False, tabs=[], issues=[f"cannot list tabs: {e}"])
        return [str(e)]
    for title, headers in TABS.items():
        ws = existing.get(title)
        if ws is None:
            continue
        try:
            format_sheet(sh, ws, headers)
            done.append(title)
        except Exception as e:  # noqa: BLE001
            problems.append(f"{title}: formatting failed ({e})")
            print(f"[warn] formatting {title} failed: {e}")
    try:
        problems += validate(sh)
    except Exception as e:  # noqa: BLE001
        problems.append(f"validation could not run ({e})")
    print(f"[format] formatted {len(done)} tab(s); " + ("readability check passed" if not problems else f"issues: {problems}"))
    log_event("format", ok=not problems, tabs=done, issues=problems)
    return problems


if __name__ == "__main__":  # self-test (no network)
    for title, headers in TABS.items():
        reqs = build_requests(7, headers, 25)
        kinds = [next(iter(r)) for r in reqs]
        assert kinds[0] == "updateSheetProperties" and reqs[0]["updateSheetProperties"]["properties"]["gridProperties"]["frozenRowCount"] == 1
        assert "updateBorders" in kinds and kinds[-1] == "autoResizeDimensions"
        widths = [r["updateDimensionProperties"]["properties"]["pixelSize"] for r in reqs
                  if "updateDimensionProperties" in r and r["updateDimensionProperties"]["range"]["dimension"] == "COLUMNS"]
        assert len(widths) == len(headers) and min(widths) >= MIN_COL_WIDTH, (title, widths)
        hdr = next(r for r in reqs if "repeatCell" in r and r["repeatCell"]["range"].get("endRowIndex") == 1)["repeatCell"]
        assert hdr["cell"]["userEnteredFormat"]["horizontalAlignment"] == "CENTER"
        wraps = [r for r in reqs if "repeatCell" in r and r["repeatCell"]["cell"]["userEnteredFormat"].get("wrapStrategy") == "WRAP"]
        assert wraps, "text wrapping must be enabled"
    assert build_requests(7, SECTION_HEADERS, 1)[-1].get("updateDimensionProperties"), "empty tab: header only"
    assert not any("autoResizeDimensions" in r for r in build_requests(7, SECTION_HEADERS, 1))
    ok = {"sheets": [{"properties": {"title": "GS1", "gridProperties": {"frozenRowCount": 1}},
                      "data": [{"columnMetadata": [{"pixelSize": 100}] * len(SECTION_HEADERS)}]}]}
    assert check_metadata(ok) == []
    bad = {"sheets": [{"properties": {"title": "GS1", "gridProperties": {}},
                       "data": [{"columnMetadata": [{"pixelSize": 20}, {"hiddenByUser": True}] + [{"pixelSize": 100}] * 8}]}]}
    assert len(check_metadata(bad)) == 3
    print("sheet_format self-test OK")
