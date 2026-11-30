"""Rolling 5-day cycle (dates in Asia/Kolkata).

tumbling (default): Day 1..5 accumulate in the PDFs; on Day 6 the stored days are cleared and a new cycle starts (Day 1).
sliding           : PDFs always hold the last WINDOW_DAYS days; older day files are deleted every run.
Same-day reruns are idempotent. Every reset is logged to data/reset_log.json.
"""
from __future__ import annotations

import datetime as dt
import json
import shutil
from pathlib import Path

from common import env, today_ist

ROOT = Path(__file__).resolve().parent
STATE = ROOT / "state" / "cycle.json"
DAYS_DIR = ROOT / "data" / "days"
ARCHIVE_DIR = ROOT / "data" / "archive"
RESET_LOG = ROOT / "data" / "reset_log.json"
WINDOW = int(env("WINDOW_DAYS", "5") or 5)
MODE = (env("CYCLE_MODE", "tumbling") or "tumbling").lower()


def _read(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def _write(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def day_number(start: dt.date, today: dt.date) -> int:
    return (today - start).days + 1


def day_files() -> list[Path]:
    return sorted(DAYS_DIR.glob("*.json")) if DAYS_DIR.exists() else []


def _log_reset(entry: dict) -> None:
    log = _read(RESET_LOG, [])
    log.append(entry)
    _write(RESET_LOG, log[-100:])


def advance(today: dt.date | None = None, *, mode: str | None = None, window: int | None = None,
            dry: bool = False) -> dict:
    """Decide today's position in the cycle, clearing old data when the rules say so. Returns
    {mode, window, cycle_start, day, reset, removed: [dates], archived: bool}."""
    today = today or today_ist()
    mode, window = (mode or MODE), (window or WINDOW)
    st = _read(STATE, {})
    start = dt.date.fromisoformat(st["cycle_start"]) if st.get("cycle_start") else today
    out = {"mode": mode, "window": window, "reset": False, "removed": [], "archived": False}
    if mode == "sliding":
        cutoff = today - dt.timedelta(days=window - 1)
        for f in day_files():
            try:
                d = dt.date.fromisoformat(f.stem)
            except ValueError:
                continue
            if d < cutoff:
                out["removed"].append(f.stem)
                if not dry:
                    f.unlink()
        start = max(start, cutoff) if st.get("cycle_start") else today
        # in sliding mode "day" is simply the position in the window
        day = min(window, day_number(start, today)) if st.get("cycle_start") else 1
        out["reset"] = bool(out["removed"])
    else:
        if day_number(start, today) > window:                      # day 6: clear and start fresh
            out["reset"] = True
            out["removed"] = [f.stem for f in day_files()]
            if not dry:
                if env("ARCHIVE_OLD_CYCLES", "0") == "1" and day_files():
                    dest = ARCHIVE_DIR / f"{start.isoformat()}_to_{(start + dt.timedelta(days=window - 1)).isoformat()}"
                    dest.mkdir(parents=True, exist_ok=True)
                    for f in day_files():
                        shutil.move(str(f), dest / f.name)
                    out["archived"] = True
                else:
                    for f in day_files():
                        f.unlink()
            start = today
        day = day_number(start, today)
    out.update(cycle_start=start.isoformat(), day=day)
    if not dry:
        _write(STATE, {"cycle_start": start.isoformat(), "window_days": window, "mode": mode,
                       "last_run": today.isoformat()})
        if out["reset"]:
            _log_reset({"on": today.isoformat(), "mode": mode, "removed_days": out["removed"], "archived": out["archived"]})
    return out


if __name__ == "__main__":      # self-test in a temp dir, no network
    import tempfile

    tmp = Path(tempfile.mkdtemp())
    STATE, DAYS_DIR, RESET_LOG, ARCHIVE_DIR = tmp / "s.json", tmp / "days", tmp / "reset.json", tmp / "arch"
    d0 = dt.date(2026, 11, 1)
    for i in range(7):
        t = d0 + dt.timedelta(days=i)
        r = advance(t, mode="tumbling", window=5)
        _write(DAYS_DIR / f"{t.isoformat()}.json", {"date": t.isoformat(), "records": []})
        exp_day = i + 1 if i < 5 else i - 4
        assert r["day"] == exp_day, (i, r)
        assert r["reset"] == (i == 5), (i, r)
        if i == 5:
            assert len(r["removed"]) == 5
    assert [f.stem for f in day_files()] == ["2026-11-06", "2026-11-07"]
    r = advance(d0 + dt.timedelta(days=6), mode="tumbling", window=5)       # same-day rerun: idempotent
    assert r["day"] == 2 and not r["reset"] and len(day_files()) == 2
    assert len(_read(RESET_LOG, [])) == 1
    # IST boundary: 23:59 UTC on 30 Nov is already 1 Dec in India
    ist = dt.datetime(2026, 11, 30, 23, 59, tzinfo=dt.timezone.utc).astimezone(dt.timezone(dt.timedelta(hours=5, minutes=30))).date()
    assert ist == dt.date(2026, 12, 1)
    # sliding
    shutil.rmtree(DAYS_DIR); STATE.unlink()
    for i in range(8):
        t = d0 + dt.timedelta(days=i)
        advance(t, mode="sliding", window=5)
        _write(DAYS_DIR / f"{t.isoformat()}.json", {"date": t.isoformat(), "records": []})
    assert [f.stem for f in day_files()] == [(d0 + dt.timedelta(days=i)).isoformat() for i in range(3, 8)]
    # archive
    shutil.rmtree(DAYS_DIR); STATE.unlink()
    import os; os.environ["ARCHIVE_OLD_CYCLES"] = "1"
    for i in range(6):
        t = d0 + dt.timedelta(days=i)
        r = advance(t, mode="tumbling", window=5)
        _write(DAYS_DIR / f"{t.isoformat()}.json", {"date": t.isoformat(), "records": []})
    assert r["archived"] and any(ARCHIVE_DIR.iterdir())
    print("cycle self-test OK")
