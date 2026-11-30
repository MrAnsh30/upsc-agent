"""Google Drive storage via plain REST (requests). OAuth refresh token of YOUR Google account (service accounts have no
Drive storage). Scope drive.file: the app only sees the folder/files it created itself.

Folder "UPSC Current Affairs" holds five PDFs. Each PDF is uploaded OVER the same file ID, so the share link never changes.
IDs are remembered in state/drive.json (committed by the workflow).
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path

import requests

from common import clean_url, env, log_event

ROOT = Path(__file__).resolve().parent
STATE = ROOT / "state" / "drive.json"
API, UPLOAD = "https://www.googleapis.com/drive/v3", "https://www.googleapis.com/upload/drive/v3"
FOLDER_MIME = "application/vnd.google-apps.folder"
_FOLDER_URL = re.compile(r"^https://drive\.google\.com/drive/folders/([A-Za-z0-9_-]{10,})$")
_tok = {"v": "", "exp": 0.0}


def folder_link(folder_id: str) -> str:
    """Clean, validated Drive folder URL for captions; "" if the id looks wrong (never publish a broken link)."""
    fid = re.sub(r"[^A-Za-z0-9_-]", "", folder_id or "")
    url = f"https://drive.google.com/drive/folders/{fid}"
    return url if len(fid) >= 10 and _FOLDER_URL.match(clean_url(url)) else ""


def _load() -> dict:
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _save(d: dict) -> None:
    STATE.parent.mkdir(exist_ok=True)
    STATE.write_text(json.dumps(d, indent=2), encoding="utf-8")


def configured() -> bool:
    return all(env(k) for k in ("DRIVE_CLIENT_ID", "DRIVE_CLIENT_SECRET", "DRIVE_REFRESH_TOKEN"))


def token() -> str:
    if _tok["v"] and time.time() < _tok["exp"] - 60:
        return _tok["v"]
    r = requests.post("https://oauth2.googleapis.com/token", timeout=30, data={
        "client_id": env("DRIVE_CLIENT_ID", required=True), "client_secret": env("DRIVE_CLIENT_SECRET", required=True),
        "refresh_token": env("DRIVE_REFRESH_TOKEN", required=True), "grant_type": "refresh_token"})
    if r.status_code != 200:
        hint = " (invalid_grant usually means the OAuth app is still in 'Testing' - publish it - or the token was revoked)" if "invalid_grant" in r.text else ""
        raise RuntimeError(f"Drive sign-in failed: HTTP {r.status_code} {r.text[:200]}{hint}")
    j = r.json()
    _tok.update(v=j["access_token"], exp=time.time() + int(j.get("expires_in", 3600)))
    return _tok["v"]


def _call(method: str, url: str, tries: int = 4, **kw) -> requests.Response:
    last = None
    for i in range(tries):
        hdrs = {"Authorization": f"Bearer {token()}", **(kw.get("headers") or {})}
        r = requests.request(method, url, timeout=120, **{**kw, "headers": hdrs})
        if r.status_code < 400:
            return r
        last = r
        if r.status_code in (429, 500, 502, 503, 504):
            time.sleep(2 ** (i + 1))
            continue
        break
    raise RuntimeError(f"Drive {method} {url.split('?')[0]} -> HTTP {last.status_code}: {last.text[:300]}")


def _q(s: str) -> str:
    return s.replace("\\", "\\\\").replace("'", "\\'")


def ensure_folder(name: str, state: dict) -> str:
    fid = state.get("folder_id")
    if fid:
        try:
            m = _call("GET", f"{API}/files/{fid}", params={"fields": "id,trashed"}).json()
            if not m.get("trashed"):
                return fid
        except RuntimeError:
            pass
    q = f"name='{_q(name)}' and mimeType='{FOLDER_MIME}' and trashed=false"
    hits = _call("GET", f"{API}/files", params={"q": q, "fields": "files(id)", "spaces": "drive"}).json().get("files", [])
    if hits:
        return hits[0]["id"]
    return _call("POST", f"{API}/files", params={"fields": "id"}, json={"name": name, "mimeType": FOLDER_MIME}).json()["id"]


def _multipart(meta: dict, data: bytes, mime: str) -> tuple[bytes, str]:
    b = "upscboundary7MA4YWxk"
    body = (f"--{b}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n{json.dumps(meta)}\r\n--{b}\r\nContent-Type: {mime}\r\n\r\n").encode() \
        + data + f"\r\n--{b}--".encode()
    return body, f"multipart/related; boundary={b}"


def upload_pdf(name: str, path: Path, folder_id: str, file_id: str = "") -> str:
    """Create or REPLACE (same file id) a PDF. Returns the file id."""
    data = Path(path).read_bytes()
    if file_id:
        try:
            _call("PATCH", f"{UPLOAD}/files/{file_id}", params={"uploadType": "media", "fields": "id"},
                  headers={"Content-Type": "application/pdf"}, data=data)
            return file_id
        except RuntimeError as e:
            if "HTTP 404" not in str(e):
                raise
            print(f"[drive] {name}: stored file id no longer exists, creating a new file")
    q = f"name='{_q(name)}.pdf' and '{folder_id}' in parents and trashed=false"
    hits = _call("GET", f"{API}/files", params={"q": q, "fields": "files(id)"}).json().get("files", [])
    if hits:
        fid = hits[0]["id"]
        _call("PATCH", f"{UPLOAD}/files/{fid}", params={"uploadType": "media", "fields": "id"},
              headers={"Content-Type": "application/pdf"}, data=data)
        return fid
    body, ctype = _multipart({"name": f"{name}.pdf", "parents": [folder_id], "mimeType": "application/pdf"}, data, "application/pdf")
    return _call("POST", f"{UPLOAD}/files", params={"uploadType": "multipart", "fields": "id"}, headers={"Content-Type": ctype}, data=body).json()["id"]


def verify(file_id: str, expect_bytes: int) -> dict:
    m = _call("GET", f"{API}/files/{file_id}", params={"fields": "id,name,size,modifiedTime,trashed,parents"}).json()
    ok = not m.get("trashed") and int(m.get("size", -1)) == expect_bytes
    return {"id": file_id, "name": m.get("name"), "size": int(m.get("size", -1)), "modified": m.get("modifiedTime"), "ok": ok}


def make_public(file_id: str) -> None:
    _call("POST", f"{API}/files/{file_id}/permissions", json={"type": "anyone", "role": "reader"})


def archive_copy(file_id: str, name: str, folder_id: str, state: dict, label: str) -> None:
    aid = state.get("archive_id")
    if not aid:
        q = f"name='Archive' and '{folder_id}' in parents and mimeType='{FOLDER_MIME}' and trashed=false"
        hits = _call("GET", f"{API}/files", params={"q": q, "fields": "files(id)"}).json().get("files", [])
        aid = hits[0]["id"] if hits else _call("POST", f"{API}/files", params={"fields": "id"},
                                               json={"name": "Archive", "mimeType": FOLDER_MIME, "parents": [folder_id]}).json()["id"]
        state["archive_id"] = aid
    _call("POST", f"{API}/files/{file_id}/copy", params={"fields": "id"}, json={"name": f"{name} {label}.pdf", "parents": [aid]})


def sync(pdfs: dict[str, dict], names: dict[str, str], archive_label: str = "") -> dict:
    """Upload every PDF (section -> {'path','bytes'}), verify each, return a report. Raises on sign-in failure only."""
    state = _load()
    folder = ensure_folder(env("DRIVE_FOLDER_NAME", "UPSC Current Affairs") or "UPSC Current Affairs", state)
    state["folder_id"] = folder
    files = state.setdefault("files", {})
    report = {"folder_id": folder, "folder_url": folder_link(folder), "files": {}, "ok": True}
    for sec, info in pdfs.items():
        name = names[sec]
        try:
            if archive_label and files.get(sec):
                archive_copy(files[sec], name, folder, state, archive_label)
            fid = upload_pdf(name, info["path"], folder, files.get(sec, ""))
            files[sec] = fid
            v = verify(fid, info["bytes"])
            if env("DRIVE_PUBLIC_LINK", "1") == "1" and not state.setdefault("public", {}).get(sec):
                try:
                    make_public(fid)
                    state["public"][sec] = True
                except RuntimeError as e:
                    print(f"[drive] could not share {name}: {e}")
            report["files"][sec] = v
            report["ok"] &= v["ok"]
            print(f"[drive] {name}.pdf -> {fid} ({v['size']} bytes, modified {v['modified']}) {'OK' if v['ok'] else 'SIZE MISMATCH'}")
        except Exception as e:  # noqa: BLE001 - one failed file must not stop the other four
            report["files"][sec] = {"ok": False, "error": str(e)[:300]}
            report["ok"] = False
            print(f"[drive] {name}.pdf FAILED: {e}")
            log_event("error", where=f"drive upload {name}", msg=str(e)[:300])
        _save(state)
    if env("DRIVE_PUBLIC_LINK", "1") == "1" and not state.get("folder_public"):
        try:
            make_public(folder)
            state["folder_public"] = True
        except RuntimeError as e:
            print(f"[drive] could not share the folder: {e}")
    _save(state)
    return report


def folder_url() -> str:
    """The folder link for captions, from state/drive.json (DRIVE_FOLDER_URL overrides). "" = leave the link out."""
    return folder_link((_load().get("folder_id") or "")) if not env("DRIVE_FOLDER_URL") else _clean_custom(env("DRIVE_FOLDER_URL"))


def _clean_custom(raw: str) -> str:
    u = clean_url(raw)
    m = re.match(r"^https://drive\.google\.com/drive/(?:u/\d+/)?folders/([A-Za-z0-9_-]{10,})", u)
    return folder_link(m.group(1)) if m else ""


if __name__ == "__main__":      # self-test with a fake Drive (no network)
    import tempfile

    tmp = Path(tempfile.mkdtemp())
    STATE = tmp / "drive.json"
    store: dict = {"folders": {}, "files": {}, "n": 0}
    calls: list = []

    class R:
        def __init__(s, code, js): s.status_code, s._j, s.text = code, js, json.dumps(js)
        def json(s): return s._j

    def fake(method, url, **kw):
        calls.append((method, url.split("?")[0].replace(API, "").replace(UPLOAD, "U")))
        p = kw.get("params") or {}
        if method == "GET" and url == f"{API}/files":
            q = p.get("q", "")
            hit = [{"id": i} for i, n in store["folders"].items() if f"name='{n}'" in q] + [{"id": i} for i, n in store["files"].items() if f"name='{n}'" in q]
            return R(200, {"files": hit})
        if method == "GET":
            fid = url.rsplit("/", 1)[1]
            if fid in store["files"] or fid in store["folders"]:
                return R(200, {"id": fid, "name": store["files"].get(fid, ""), "size": str(store.get("size", {}).get(fid, 0)), "modifiedTime": "t", "trashed": False})
            return R(404, {})
        if method == "POST" and url == f"{API}/files":
            store["n"] += 1; i = f"folder{store['n']:010d}"; store["folders"][i] = kw["json"]["name"]; return R(200, {"id": i})
        if method == "POST" and url == f"{UPLOAD}/files":
            store["n"] += 1; i = f"file{store['n']:012d}"
            name = re.search(rb'"name": "([^"]+)"', kw["data"]).group(1).decode()
            store["files"][i] = name; store.setdefault("size", {})[i] = len(kw["data"].split(b"application/pdf\r\n\r\n", 1)[1].rsplit(b"\r\n--", 1)[0]); return R(200, {"id": i})
        if method == "PATCH":
            fid = url.rsplit("/", 1)[1]
            if fid not in store["files"]: return R(404, {})
            store.setdefault("size", {})[fid] = len(kw["data"]); return R(200, {"id": fid})
        if "permissions" in url or url.endswith("/copy"):
            return R(200, {"id": "x"})
        return R(500, {})

    requests.request = fake
    _tok.update(v="t", exp=time.time() + 9999)
    pdfs = {}
    for sec, nm in (("GS1", "GS1"), ("NEWSPAPER", "Newspaper Article")):
        p = tmp / f"{nm}.pdf"; p.write_bytes(b"%PDF-" + b"x" * 100); pdfs[sec] = {"path": str(p), "bytes": p.stat().st_size}
    names = {"GS1": "GS1", "NEWSPAPER": "Newspaper Article"}
    rep = sync(pdfs, names)
    assert rep["ok"] and rep["folder_url"].startswith("https://drive.google.com/drive/folders/folder")
    ids1 = dict(_load()["files"]); folder1 = _load()["folder_id"]
    pdfs["GS1"]["bytes"] = 205; Path(pdfs["GS1"]["path"]).write_bytes(b"%PDF-" + b"y" * 200)
    rep2 = sync(pdfs, names)                       # second run: same ids (stable link), replaced content
    assert rep2["ok"] and _load()["files"] == ids1 and _load()["folder_id"] == folder1 and rep2["files"]["GS1"]["size"] == 205
    assert len([f for f in store["files"].values()]) == 2 and len(store["folders"]) == 1
    assert folder_link("abc") == "" and folder_link(folder1).endswith(folder1)
    assert _clean_custom("https://drive.google.com/drive/folders/1AbCdEfGhIjK?usp=sharing​") == "https://drive.google.com/drive/folders/1AbCdEfGhIjK"
    print("drive_store self-test OK;", len(calls), "fake API calls")
