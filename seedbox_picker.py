"""
Plex Library Builder
--------------
A small web app that runs on the Plex PC. Open it from any browser on your home
network to download videos into your Plex library folders: Internet Archive,
YouTube, web pages, and magnet links or torrents (handed to qBittorrent).

It never deletes or overwrites files in your library.

(The file is still called seedbox_picker.py so installed copies can update themselves.)
"""

import base64
import calendar
import json
import os
import shutil
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

from flask import Flask, jsonify, request, Response, abort

APP_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(APP_DIR, "config.json")
DEFAULT_UPDATE_SOURCE = "github:JMSToo/Plex-Library-Builder"
KEYRING_SERVICE = "seedbox-picker"
DEFAULT_QBIT_URL = "http://127.0.0.1:8080"

CFG = None


# --------------------------------------------------------------------------
# Config and passwords
# --------------------------------------------------------------------------

def load_config():
    if not os.path.exists(CONFIG_PATH):
        sys.exit(f"config.json not found next to this script ({CONFIG_PATH}). Run start.bat to set things up.")
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    cfg.setdefault("listen_host", "0.0.0.0")
    cfg.setdefault("listen_port", 8765)
    cfg.setdefault("access_pin", "")
    cfg.setdefault("plex", {})
    cfg.setdefault("prowlarr", {})
    cfg.setdefault("tmdb", {})
    cfg.setdefault("qbittorrent", {})
    cfg["qbittorrent"].setdefault("url", DEFAULT_QBIT_URL)
    cfg["qbittorrent"].setdefault("username", "")
    cfg.setdefault("update_source", DEFAULT_UPDATE_SOURCE)
    if not cfg.get("libraries"):
        sys.exit("config.json needs at least one entry under \"libraries\".")
    for name, lib in cfg["libraries"].items():
        if "path" in lib and "paths" not in lib:
            lib["paths"] = [lib["path"]]
        if not lib.get("paths"):
            sys.exit(f"Library {name!r} in config.json has no folders listed under \"paths\".")
        for p in lib["paths"]:
            if not os.path.isdir(p):
                print(f"WARNING: {name} folder not found right now (drive missing?): {p}")
    return cfg


def qbit_password(url, username):
    """qBittorrent's password is kept in Windows Credential Manager, never in config."""
    if not username:
        return ""
    try:
        import keyring
        return keyring.get_password(KEYRING_SERVICE, f"qbittorrent {username}@{url}") or ""
    except Exception:
        return ""


def save_qbit_password(url, username, password):
    import keyring
    keyring.set_password(KEYRING_SERVICE, f"qbittorrent {username}@{url}", password)


# --------------------------------------------------------------------------
# Download jobs and folders
# --------------------------------------------------------------------------

JOBS = {}
JOBS_LOCK = threading.Lock()
COPY_LOCK = threading.Lock()  # one direct download at a time
UPDATE_PENDING = {"version": None}


def safe_local_name(name):
    bad = '<>:"/\\|?*'
    cleaned = "".join("_" if c in bad or ord(c) < 32 else c for c in name).strip().rstrip(".")
    if cleaned in ("", ".", ".."):
        abort(400, f"Unsafe name: {name!r}")
    return cleaned


def new_job(items, library, dest):
    job = {
        "id": uuid.uuid4().hex[:8],
        "library": library,
        "dest": dest,
        "items": items,
        "status": "queued",
        "current": "",
        "bytes_done": 0,
        "bytes_total": 0,
        "log": [],
        "started": time.time(),
        "finished": None,
    }
    with JOBS_LOCK:
        JOBS[job["id"]] = job
    return job


def log(job, msg):
    job["log"].append(time.strftime("%H:%M:%S ") + msg)
    print(f"[job {job['id']}] {msg}")


def human(n):
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{n} B"
        n /= 1024


def real_path(p):
    """A mapped network drive (e.g. Z:) can look missing to a program started in the
    background until Explorer reconnects it. Fall back to the share's own address
    (\\\\server\\share), which Windows stores under HKCU\\Network\\<letter>."""
    if not p or os.path.isdir(p) or os.name != "nt" or len(p) < 2 or p[1] != ":":
        return p
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Network\\" + p[0].upper()) as k:
            unc = winreg.QueryValueEx(k, "RemotePath")[0]
        alt = unc.rstrip("\\") + p[2:]
        if os.path.isdir(alt) or os.path.isdir(unc):
            return alt
    except OSError:
        pass
    return p


def folder_info(p):
    try:
        u = shutil.disk_usage(real_path(p))
        return {"path": p, "ok": True, "free": u.free, "total": u.total}
    except OSError:
        return {"path": p, "ok": False, "free": 0, "total": 0}


def resolve_dest(library, folder, subfolder):
    """Destination must be one of the library's configured folders, optionally
    plus a subfolder (e.g. a show name) made only of safe names."""
    if library not in CFG["libraries"]:
        abort(400, "Unknown library")
    if folder not in CFG["libraries"][library]["paths"]:
        abort(400, "That folder is not part of this library in config.json")
    if not os.path.isdir(real_path(folder)):
        abort(400, f"Folder not available right now: {folder}")
    parts = [p for p in (subfolder or "").replace("\\", "/").split("/") if p.strip()]
    return os.path.join(folder, *[safe_local_name(p) for p in parts])


LIB_KEYWORDS = {"movie": ["movie", "film"], "tv": ["tv", "show", "series"], "anime": ["anime"],
                "audio": ["audiobook", "audio", "book"], "music": ["music"]}


def library_kind(name):
    n = name.lower()
    for kind in ("anime", "audio", "music", "tv", "movie"):
        if any(k in n for k in LIB_KEYWORDS[kind]):
            return kind
    return None


# --------------------------------------------------------------------------
# Torrent files and Prowlarr
# --------------------------------------------------------------------------

MAX_TORRENT_BYTES = 10 * 1024 * 1024


def bdecode(data, i=0):
    """Minimal bencode decoder (enough to read a .torrent's name)."""
    c = data[i:i + 1]
    if c == b"i":
        e = data.index(b"e", i)
        return int(data[i + 1:e]), e + 1
    if c == b"l":
        i += 1
        out = []
        while data[i:i + 1] != b"e":
            v, i = bdecode(data, i)
            out.append(v)
        return out, i + 1
    if c == b"d":
        i += 1
        out = {}
        while data[i:i + 1] != b"e":
            k, i = bdecode(data, i)
            v, i = bdecode(data, i)
            out[k] = v
        return out, i + 1
    colon = data.index(b":", i)
    n = int(data[i:colon])
    return data[colon + 1:colon + 1 + n], colon + 1 + n


def torrent_name(data):
    try:
        meta, _ = bdecode(data)
        info = meta[b"info"]
        return (info.get(b"name.utf-8") or info[b"name"]).decode("utf-8", "replace")
    except Exception:
        return None


def looks_like_torrent(data):
    return data.startswith(b"d") and b"4:info" in data and len(data) <= MAX_TORRENT_BYTES


def prowlarr_cfg():
    p = CFG.get("prowlarr") or {}
    if not (p.get("url") and p.get("api_key")):
        abort(400, "Search isn't set up yet: add it in Settings (see README).")
    return p["url"].rstrip("/"), p["api_key"]


def prowlarr_get(url, key, timeout=60):
    req = urllib.request.Request(url, headers={"X-Api-Key": key, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read(), r.headers


# --------------------------------------------------------------------------
# Web app
# --------------------------------------------------------------------------

app = Flask(__name__)


@app.before_request
def check_pin():
    pin = CFG.get("access_pin")
    if not pin:
        return
    if request.cookies.get("pin") == pin or request.headers.get("X-Pin") == pin:
        return
    if request.path == "/" or request.path.startswith("/api/"):
        if request.path == "/api/login":
            return
        if request.path.startswith("/api/"):
            abort(401)


@app.post("/api/login")
def login():
    pin = (request.get_json(silent=True) or {}).get("pin", "")
    if not CFG.get("access_pin") or pin == CFG["access_pin"]:
        resp = jsonify(ok=True)
        resp.set_cookie("pin", pin, httponly=True, samesite="Strict", max_age=60 * 60 * 24 * 30)
        return resp
    return jsonify(ok=False), 401


@app.get("/api/config")
def api_config():
    return jsonify(
        libraries=[{"name": n, "folders": [folder_info(p) for p in lib["paths"]]}
                   for n, lib in CFG["libraries"].items()],
        pin_required=bool(CFG.get("access_pin")),
        version=current_version(),
    )


@app.get("/api/subfolders")
def api_subfolders():
    library, folder = request.args.get("library"), request.args.get("folder")
    base = real_path(resolve_dest(library, folder, request.args.get("in", "")))
    if not os.path.isdir(base):
        return jsonify(folders=[], exists=False)
    names = sorted((e.name for e in os.scandir(base) if e.is_dir()), key=str.lower)
    return jsonify(folders=names, exists=True)


ICON_SVG = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512"><defs><linearGradient id="bg" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#1d1640"/><stop offset=".55" stop-color="#0d1019"/><stop offset="1" stop-color="#3a2a08"/></linearGradient><linearGradient id="cl" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#4cc9f0"/><stop offset="1" stop-color="#7c5cff"/></linearGradient><linearGradient id="tv" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#ffcd57"/><stop offset="1" stop-color="#e5a00d"/></linearGradient><linearGradient id="ar" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#4cc9f0"/><stop offset="1" stop-color="#ffcd57"/></linearGradient><filter id="gl" x="-30%" y="-30%" width="160%" height="160%"><feGaussianBlur stdDeviation="14" result="b"/><feMerge><feMergeNode in="b"/><feMergeNode in="SourceGraphic"/></feMerge></filter></defs><rect width="512" height="512" rx="112" fill="url(#bg)"/><g filter="url(#gl)"><path d="M150 232a62 62 0 0 1 8-123 86 86 0 0 1 164-14 66 66 0 0 1 40 137z" fill="url(#cl)"/><rect x="112" y="300" width="288" height="150" rx="26" fill="url(#tv)"/></g><rect x="132" y="318" width="248" height="112" rx="14" fill="#0d1019"/><path d="M226 352v50l46-25z" fill="#ffcd57"/><path d="M256 176v104" stroke="url(#ar)" stroke-width="34" stroke-linecap="round"/><path d="M214 248l42 44 42-44" stroke="#ffcd57" stroke-width="34" fill="none" stroke-linecap="round" stroke-linejoin="round"/></svg>'


ICON_PNG = base64.b64decode(
    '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')


@app.get("/icon.svg")
def icon_svg():
    return Response(ICON_SVG, mimetype="image/svg+xml")


@app.get("/icon.png")
@app.get("/apple-touch-icon.png")
def icon_png():
    return Response(ICON_PNG, mimetype="image/png", headers={"Cache-Control": "max-age=86400"})


@app.get("/favicon.ico")
def favicon():
    return Response(ICON_SVG, mimetype="image/svg+xml")


@app.get("/manifest.json")
def manifest():
    return jsonify(name="Plex Library Builder", short_name="Plex Builder", start_url="/", display="standalone",
                   background_color="#0b0e14", theme_color="#0b0e14",
                   icons=[{"src": "/icon.png", "sizes": "192x192", "type": "image/png"},
                          {"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml"}])


# --------------------------------------------------------------------------
# Want list: compare a Letterboxd / IMDb list (or a pasted list or CSV export)
# against what's already in your Plex folders. Read-only.
# --------------------------------------------------------------------------

import re as _re
import html as _html
import csv as _csv
import difflib

_YEAR_RE = _re.compile(r"^(.*?)[\s._(\[-]+((?:19|20)\d{2})(?:[\s._)\]-]|$)")
_JUNK_RE = _re.compile(r"\b(2160p|1080p|720p|480p|bluray|blu-ray|web-?dl|webrip|remux|x26[45]|h\.?26[45]|hdr|uhd)\b", _re.I)


def _title_year(name):
    """'Dune Part Two (2024)' or 'Dune.Part.Two.2024.2160p...' -> ('dune part two', 2024)."""
    n = _re.sub(r"\.(mkv|mp4|avi|m4v|ts)$", "", name, flags=_re.I)
    m = _YEAR_RE.match(n)
    if m and m.group(1).strip():
        return m.group(1), int(m.group(2))
    j = _JUNK_RE.search(n)
    return (n[:j.start()] if j else n), None


def _key(title):
    import unicodedata
    t = unicodedata.normalize("NFKD", _html.unescape(title)).encode("ascii", "ignore").decode().lower().replace("&", "and")
    t = _re.sub(r"^(the|a|an)\s+", "", t.strip())
    t = t.replace("’", "'")
    return _re.sub(r"[^a-z0-9]+", "", t)


_LAST_HTTP = {}


def _http_text(url, timeout=30):
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9", "Upgrade-Insecure-Requests": "1",
        "Sec-Fetch-Dest": "document", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Site": "none", "Sec-Fetch-User": "?1"})
    with urllib.request.urlopen(req, timeout=timeout, context=_ssl_context()) as r:
        body = r.read().decode("utf-8", "replace")
        _LAST_HTTP.update(url=url, status=r.status, size=len(body))
        print(f"[want list] GET {url} -> {r.status}, {len(body)} bytes")
        return body


def _letterboxd_items(url):
    m = _re.match(r"https?://(?:www\.)?letterboxd\.com/([^/]+)/(list|watchlist)(?:/([^/]+))?", url)
    if not m:
        abort(400, "That doesn't look like a Letterboxd list address.")
    base = f"https://letterboxd.com/{m.group(1)}/{m.group(2)}/" + (f"{m.group(3)}/" if m.group(2) == "list" and m.group(3) else "")
    items, seen = [], set()
    for page in range(1, 61):
        try:
            html_ = _http_text(base + (f"page/{page}/" if page > 1 else ""))
        except urllib.error.HTTPError as ex:
            if page > 1 and ex.code == 404:
                break
            abort(502, f"Letterboxd said {ex.code}. If the list is private or Letterboxd blocks the request, "
                       "export it as CSV (list page → Export) and paste or upload that instead.")
        found = []
        for pat in (r'data-item-full-display-name="([^"]+)"', r'data-item-name="([^"]+)"',
                    r'alt="Poster for ([^"]+)"', r'data-film-name="([^"]+)"'):
            found = _re.findall(pat, html_)
            if found:
                break
        new = 0
        for raw in found:
            name = _html.unescape(raw)
            ym = _re.match(r"^(.*)\s\(((?:19|20)\d{2})\)$", name)
            t, y = (ym.group(1), int(ym.group(2))) if ym else (name, None)
            if (t, y) in seen:
                continue
            seen.add((t, y))
            items.append({"title": t, "year": y})
            new += 1
        if not new or f"/page/{page + 1}/" not in html_:
            break
    if not items:
        abort(502, "Couldn't read any films from that Letterboxd page (it may have changed, or blocked the request). "
                   "Export the list as CSV and paste it instead.")
    return items


IMDB_PASTE_TIP = ("IMDb blocks apps from reading lists directly. Easy workaround: open the list in your browser, "
                  "press Ctrl+A then Ctrl+C, click \"or paste a list\" below and paste it with Ctrl+V.")


def _imdb_items(url):
    m = _re.search(r"imdb\.com/(?:[a-z]{2}/)?list/(ls\d+)", url)
    if not m:
        abort(400, "For IMDb, use a list address like https://www.imdb.com/list/ls012345678/ (or paste its CSV export).")
    items, seen = [], set()

    def walk(o, found):
        """Find title entries anywhere in IMDb's page data: {id: tt..., titleText: {text}, releaseYear: {year}}."""
        if isinstance(o, dict):
            tid, tt = o.get("id"), o.get("titleText")
            if isinstance(tid, str) and tid.startswith("tt") and isinstance(tt, dict) and tt.get("text"):
                ry = o.get("releaseYear") or {}
                found.append((tid, tt["text"], ry.get("year") if isinstance(ry, dict) else None))
            for v in o.values():
                walk(v, found)
        elif isinstance(o, list):
            for v in o:
                walk(v, found)

    host = "https://www.imdb.com"
    for page in range(1, 41):
        try:
            html_ = _http_text(f"{host}/list/{m.group(1)}/" + (f"?page={page}" if page > 1 else ""))
            if page == 1 and "__NEXT_DATA__" not in html_ and "ld+json" not in html_:
                host = "https://m.imdb.com"  # the phone site sometimes answers when the main one won't
                html_ = _http_text(f"{host}/list/{m.group(1)}/")
        except urllib.error.HTTPError as ex:
            print(f"[want list] IMDb answered {ex.code} for {ex.url}")
            if items:
                break
            abort(502, f"IMDb refused the request ({ex.code}). {IMDB_PASTE_TIP}")
        found = []
        nd = _re.search(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', html_, _re.S)
        if nd:
            try:
                walk(json.loads(nd.group(1)), found)
            except ValueError:
                pass
        if not found:  # older layout: schema.org list (titles only)
            for block in _re.findall(r'<script type="application/ld\+json">(.*?)</script>', html_, _re.S):
                try:
                    data = json.loads(block)
                except ValueError:
                    continue
                for el in (data.get("itemListElement") or []) if isinstance(data, dict) else []:
                    it = el.get("item") or {}
                    tid = _re.search(r"tt\d+", it.get("url") or "")
                    if it.get("name"):
                        found.append((tid.group(0) if tid else it["name"], _html.unescape(it["name"]), None))
        new = 0
        for tid, title, year in found:
            if tid in seen:
                continue
            seen.add(tid)
            items.append({"title": _html.unescape(title), "year": year if isinstance(year, int) else None})
            new += 1
        if not new:
            break
    if not items:
        st = _LAST_HTTP.get("status")
        why = "IMDb sent a robot check instead of the list" if st == 202 else f"IMDb's page had no list in it (status {st})"
        print(f"[want list] IMDb: {why}; {_LAST_HTTP}")
        abort(502, f"{why}. {IMDB_PASTE_TIP}")
    return items


def _text_items(text):
    """A pasted list: Letterboxd/IMDb CSV exports, or one 'Title (Year)' per line."""
    lines = [l for l in text.replace("\r", "").split("\n")]
    for i, l in enumerate(lines[:20]):
        cols = [c.strip().lower() for c in next(_csv.reader([l]), [])]
        tcol = next((cols.index(c) for c in ("title", "name") if c in cols), None)
        if tcol is not None and "year" in cols:
            ycol, items = cols.index("year"), []
            for row in _csv.reader(lines[i + 1:]):
                if len(row) > max(tcol, ycol) and row[tcol].strip():
                    y = row[ycol].strip()
                    items.append({"title": row[tcol].strip(), "year": int(y) if y.isdigit() else None})
            return items
    # a whole IMDb list page copied from the browser: numbered titles "12. Title", with the year
    # on the same line or one of the next few lines (layout differs between IMDb's list views)
    clean = [l.strip().replace("\t", " ") for l in lines if l.strip()]
    imdb, expect = [], 1
    for i, l in enumerate(clean):
        m = _re.match(r"^(\d{1,4})\.\s*(.+)$", l)
        if not m or int(m.group(1)) != expect:
            continue
        title, year = m.group(2).strip(), None
        inline = _re.match(r"^(.*?)\s*((?:19|20)\d{2})(?:[–-](?:(?:19|20)\d{2})?)?\s+\d+h", title)
        if inline:
            title, year = inline.group(1).strip(), int(inline.group(2))
        else:
            for nxt in clean[i + 1:i + 4]:
                y = _re.match(r"^((?:19|20)\d{2})(?:[–-]|\b)", nxt)
                if y:
                    year = int(y.group(1))
                    break
                if _re.match(r"^\d{1,4}\.\s", nxt):
                    break
        imdb.append({"title": title, "year": year})
        expect += 1
    if len(imdb) >= 3:
        return imdb
    items = []
    for l in lines:
        l = _re.sub(r"^\s*\d+[.)]\s+", "", l).strip()
        if not l:
            continue
        ym = _re.match(r"^(.*?)\s*[(\[]?((?:19|20)\d{2})[)\]]?$", l)
        items.append({"title": ym.group(1).strip(" -–,"), "year": int(ym.group(2))} if ym and ym.group(1).strip()
                     else {"title": l, "year": None})
    return items


_WANT_DISP = {}  # library key -> a readable name, for "closest match" hints
_WANT_WHERE = {}  # library key -> where it lives when it isn't a normal movie (e.g. "Anime · Specials")
WANTHAVE_PATH = os.path.join(APP_DIR, "wanthave.json")


def _load_marks():
    try:
        with open(WANTHAVE_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _mark_key(title, year):
    return f"{_key(title)}|{year or ''}"


def _library_index(kinds):
    """Everything in the Plex folders of the given library kinds: {key: [years]}."""
    idx = {}
    count = 0
    for name, lib in CFG["libraries"].items():
        if library_kind(name) not in kinds:
            continue
        for folder in lib["paths"]:
            base = real_path(folder)
            try:
                entries = list(os.scandir(base))
            except OSError:
                continue
            todo = [(e, 0) for e in entries]
            while todo:
                e, depth = todo.pop()
                t, y = _title_year(e.name)
                k = _key(t.replace(".", " ").replace("_", " "))
                if k:
                    idx.setdefault(k, set()).add(y)
                    _WANT_DISP.setdefault(k, e.name)
                    count += 1
                # a plain folder without a year (e.g. "A-C" or "Collections") may hold movies inside
                if depth < 2 and y is None and e.is_dir() and not e.name.lower().startswith("season"):
                    try:
                        todo += [(c, depth + 1) for c in os.scandir(e.path) if c.is_dir() or c.name.lower().endswith((".mkv", ".mp4", ".avi", ".m4v"))]
                    except OSError:
                        pass
    return idx, count


def _plex_token():
    tok = (CFG.get("plex") or {}).get("token") or ""
    if tok or not IS_WINDOWS:
        return tok
    try:  # Plex Media Server on this PC keeps its own sign-in token here
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Plex, Inc.\Plex Media Server") as k:
            return winreg.QueryValueEx(k, "PlexOnlineToken")[0] or ""
    except OSError:
        return ""


def _plex_index(kind):
    """Titles and years straight from Plex Media Server on this PC (what Plex itself shows)."""
    base = ((CFG.get("plex") or {}).get("url") or "http://127.0.0.1:32400").rstrip("/")
    tok = _plex_token()

    def get(path):
        req = urllib.request.Request(base + path, headers={"Accept": "application/json", **({"X-Plex-Token": tok} if tok else {})})
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read().decode("utf-8", "replace"))

    try:
        secs = get("/library/sections").get("MediaContainer", {}).get("Directory", [])
    except Exception as ex:
        print(f"[want list] Plex not reachable ({ex}); using folder scan only")
        return None, 0
    want_type = "movie" if kind == "movie" else "show"
    idx, count = {}, 0
    for sec in secs:
        if sec.get("type") != want_type:
            continue
        try:
            items = get(f"/library/sections/{sec['key']}/all?includeGuids=1").get("MediaContainer", {}).get("Metadata", [])
        except Exception as ex:
            print(f"[want list] Plex section {sec.get('title')}: {ex}")
            continue
        for it in items:
            for t in {it.get("title"), it.get("originalTitle"), it.get("titleSort")} - {None, ""}:
                k = _key(t)
                idx.setdefault(k, set()).add(it.get("year"))
                _WANT_DISP.setdefault(k, f"{it.get('title')} ({it.get('year')})")
            # also the file and folder names, in case Plex matched a file to the wrong movie
            for m in it.get("Media") or []:
                for part in m.get("Part") or []:
                    f = (part.get("file") or "").replace("\\", "/")
                    for nm in f.split("/")[-2:]:
                        t, y = _title_year(nm)
                        k = _key(t.replace(".", " ").replace("_", " "))
                        if len(k) >= 3:
                            idx.setdefault(k, set()).add(y)
                            _WANT_DISP.setdefault(k, nm)
            count += 1
    if kind == "movie":  # films kept as a special of a show (e.g. The End of Evangelion under the anime series)
        for sec in secs:
            if sec.get("type") != "show":
                continue
            try:
                eps = get(f"/library/sections/{sec['key']}/all?type=4").get("MediaContainer", {}).get("Metadata", [])
            except Exception as ex:
                print(f"[want list] Plex specials in {sec.get('title')}: {ex}")
                continue
            for ep in eps:
                if ep.get("parentIndex") not in (0, "0"):
                    continue
                y = ep.get("year") or (int(ep["originallyAvailableAt"][:4]) if (ep.get("originallyAvailableAt") or "")[:4].isdigit() else None)
                where = f"{sec.get('title')} · {ep.get('grandparentTitle') or ''} specials".replace(" ·  specials", " · specials")
                names = [ep.get("title")]
                for m in ep.get("Media") or []:
                    for part in m.get("Part") or []:
                        names.append(_title_year((part.get("file") or "").replace("\\", "/").split("/")[-1])[0].replace(".", " ").replace("_", " "))
                for t in names:
                    k = _key(t or "")
                    if len(k) >= 4:
                        idx.setdefault(k, set()).add(y)
                        _WANT_DISP.setdefault(k, f"{t} ({where})")
                        _WANT_WHERE.setdefault(k, where)
                count += 1
    return idx, count


@app.post("/api/wantlist")
def api_wantlist():
    b = request.get_json(force=True) or {}
    url, text = (b.get("url") or "").strip(), b.get("text") or ""
    kind = b.get("kind") or "movie"
    if url:
        items = _letterboxd_items(url) if "letterboxd.com" in url else _imdb_items(url) if "imdb.com" in url else None
        if items is None:
            abort(400, "Paste a Letterboxd or IMDb list address, or the list itself.")
    elif text.strip():
        items = _text_items(text)
    else:
        abort(400, "Paste a list address or a list first.")
    idx, scanned = _library_index({"movie"} if kind == "movie" else {"tv", "anime"})
    pidx, pcount = _plex_index(kind)
    for k, ys in (pidx or {}).items():
        idx.setdefault(k, set()).update(ys)
    marks = _load_marks()
    keys = list(idx)
    by_len = sorted(keys)

    def year_ok(y, years):
        return y is None or None in years or any(abs(y - x) <= 1 for x in years if x)

    have = 0
    for it in items:
        k = _key(it["title"])
        years = idx.get(k)
        ok = bool(years) and year_ok(it["year"], years)
        if ok and k in _WANT_WHERE:
            it["where"] = _WANT_WHERE[k]
        if not ok and len(k) >= 6:  # "Hundreds of Beavers Extended Cut", "Title 2022 1080p ..." and the like
            for lk in keys:
                if lk != k and (lk.startswith(k) or (len(lk) >= 6 and k.startswith(lk))) and year_ok(it["year"], idx[lk]):
                    ok = True
                    break
        mk = marks.get(_mark_key(it["title"], it["year"]))
        if mk is not None:
            it["manual"] = True
            ok = bool(mk)
        it["have"] = ok
        have += ok
        if not ok and k:
            close = difflib.get_close_matches(k, by_len, n=1, cutoff=0.82)
            if close:
                it["close"] = _WANT_DISP.get(close[0], close[0])
    return jsonify(items=items, have=have, total=len(items), scanned=scanned, plex=pcount if pidx is not None else None)


@app.post("/api/wantlist/mark")
def api_wantlist_mark():
    """Remember "I have this" (or "I don't") for a list title the automatic check got wrong."""
    b = request.get_json(force=True) or {}
    title = (b.get("title") or "").strip()
    if not title:
        abort(400, "No title")
    year = b.get("year")
    marks = _load_marks()
    k = _mark_key(title, year)
    if b.get("have") is None:
        marks.pop(k, None)
    else:
        marks[k] = bool(b.get("have"))
    tmp = WANTHAVE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(marks, f, indent=1)
    os.replace(tmp, WANTHAVE_PATH)
    return jsonify(ok=True)


# --------------------------------------------------------------------------
# What's missing: episodes of the shows you have, the rest of your movie
# franchises (both checked against TMDB), and your Plex Watchlist. Read-only.
# --------------------------------------------------------------------------

import concurrent.futures as _cf
import datetime as _dt

TMDB_BASE = "https://api.themoviedb.org/3"
PLEX_DISCOVER = "https://discover.provider.plex.tv"
TMDB_CACHE_PATH = os.path.join(APP_DIR, "tmdb_cache.json")
SCAN_IGNORE_PATH = os.path.join(APP_DIR, "scan_ignore.json")
_TMDB = {"data": None, "dirty": False, "lock": threading.Lock()}
SCAN = {"state": "idle", "what": "", "done": 0, "total": 0, "msg": "", "raw": None, "error": "", "fatal": ""}
SCAN_LOCK = threading.Lock()


class TmdbFatal(RuntimeError):
    """A problem that affects every lookup (bad key, no internet): stop the scan."""


def tmdb_key():
    return (((CFG.get("tmdb") or {}).get("api_key")) or "").strip()


def tmdb_request(path, params=None, key=None):
    """One call to TMDB. Returns the JSON, or None if TMDB doesn't know it (404)."""
    key = key or tmdb_key()
    if not key:
        raise TmdbFatal("Add your free TMDB key in Settings first.")
    q = dict(params or {})
    headers = {"Accept": "application/json", "User-Agent": "plex-library-builder"}
    if key.startswith("eyJ"):  # the long "API Read Access Token" works as a bearer token
        headers["Authorization"] = "Bearer " + key
    else:
        q["api_key"] = key
    url = f"{TMDB_BASE}/{path.lstrip('/')}?" + urllib.parse.urlencode(q)
    for attempt in range(3):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=30,
                                        context=_ssl_context()) as r:
                return json.loads(r.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as ex:
            if ex.code == 404:
                return None
            if ex.code == 401:
                raise TmdbFatal("TMDB didn't accept that key. Copy the \"API Key\" from your TMDB account's API settings.")
            if ex.code == 429 and attempt < 2:
                try:
                    wait = int(ex.headers.get("Retry-After") or 2)
                except ValueError:
                    wait = 2
                time.sleep(min(wait, 10))
                continue
            raise RuntimeError(f"TMDB said {ex.code}.")
        except OSError as ex:
            if attempt < 2:
                time.sleep(1)
                continue
            raise TmdbFatal(f"Couldn't reach TMDB ({ex}).")


def _tmdb_cache():
    with _TMDB["lock"]:
        if _TMDB["data"] is None:
            try:
                with open(TMDB_CACHE_PATH, "r", encoding="utf-8") as f:
                    _TMDB["data"] = json.load(f)
            except Exception:
                _TMDB["data"] = {}
        return _TMDB["data"]


def _tmdb_save():
    with _TMDB["lock"]:
        if not _TMDB["dirty"] or _TMDB["data"] is None:
            return
        cutoff = time.time() - 45 * 86400  # forget old entries so the file stays small
        _TMDB["data"] = {k: v for k, v in _TMDB["data"].items() if v[0] > cutoff}
        try:
            with open(TMDB_CACHE_PATH + ".tmp", "w", encoding="utf-8") as f:
                json.dump(_TMDB["data"], f)
            os.replace(TMDB_CACHE_PATH + ".tmp", TMDB_CACHE_PATH)
            _TMDB["dirty"] = False
        except OSError as ex:
            print(f"[scan] couldn't save the TMDB cache: {ex}")


def _tmdb_cached(ck, ttl, fetch):
    data = _tmdb_cache()
    with _TMDB["lock"]:
        hit = data.get(ck)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    val = fetch()
    with _TMDB["lock"]:
        data[ck] = [time.time(), val]
        _TMDB["dirty"] = True
    return val


def tmdb_tv(tid, ttl=86400):
    def fetch():
        d = tmdb_request(f"tv/{tid}")
        if not d:
            return None
        nxt = d.get("next_episode_to_air") or {}
        return {"seasons": [[s.get("season_number"), s.get("episode_count") or 0] for s in d.get("seasons") or []],
                "status": d.get("status") or "",
                "next": [nxt.get("season_number"), nxt.get("episode_number"), nxt["air_date"]] if nxt.get("air_date") else None}
    return _tmdb_cached(f"tv2/{tid}", ttl, fetch)


def tmdb_season(tid, n, ttl=86400):
    def fetch():
        d = tmdb_request(f"tv/{tid}/season/{n}")
        return None if not d else [[e.get("episode_number"), e.get("air_date") or ""] for e in d.get("episodes") or []]
    return _tmdb_cached(f"tv/{tid}/season/{n}", ttl, fetch)


def tmdb_movie(mid):
    def fetch():
        d = tmdb_request(f"movie/{mid}")
        if not d:
            return None
        c = d.get("belongs_to_collection") or {}
        return {"collection": [c["id"], c.get("name") or ""] if c.get("id") else None}
    return _tmdb_cached(f"movie/{mid}", 7 * 86400, fetch)


def tmdb_collection(cid):
    def fetch():
        d = tmdb_request(f"collection/{cid}")
        return None if not d else {"name": d.get("name") or "", "parts": [
            [p.get("id"), p.get("title") or "", p.get("release_date") or ""] for p in d.get("parts") or []]}
    return _tmdb_cached(f"collection/{cid}", 7 * 86400, fetch)


def tmdb_search(kind, title, year):
    """The TMDB id for a title Plex couldn't give us one for. Only a clear match counts."""
    def fetch():
        params = {"query": title}
        if year:
            params["year" if kind == "movie" else "first_air_date_year"] = year
        d = tmdb_request(f"search/{kind}", params) or {}
        for r in (d.get("results") or [])[:5]:
            name = r.get("title") or r.get("name") or ""
            date = r.get("release_date") or r.get("first_air_date") or ""
            if _key(name) == _key(title) and (not year or not date[:4].isdigit() or abs(int(date[:4]) - year) <= 1):
                return r.get("id")
        return None
    return _tmdb_cached(f"search/{kind}/{_key(title)}/{year or ''}", 7 * 86400, fetch)


def _plex_get(path, params=None):
    base = ((CFG.get("plex") or {}).get("url") or "http://127.0.0.1:32400").rstrip("/")
    tok = _plex_token()
    url = base + path + ("?" + urllib.parse.urlencode(params) if params else "")
    req = urllib.request.Request(url, headers={"Accept": "application/json", **({"X-Plex-Token": tok} if tok else {})})
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def _plex_all(path, params=None, page=500):
    out, start = [], 0
    while True:
        mc = _plex_get(path, {**(params or {}), "X-Plex-Container-Start": start,
                              "X-Plex-Container-Size": page}).get("MediaContainer", {})
        batch = mc.get("Metadata") or []
        out += batch
        start += len(batch)
        total = mc.get("totalSize")
        if not batch or (total is not None and start >= int(total)) or (total is None and len(batch) < page):
            return out


def _plex_ids(item):
    """TMDB id Plex has matched this movie or show to, if any."""
    for g in item.get("Guid") or []:
        kind, _, val = (g.get("id") or "").partition("://")
        if kind == "tmdb" and val.isdigit():
            return int(val)
    m = _re.search(r"themoviedb://(\d+)", item.get("guid") or "")
    return int(m.group(1)) if m else None


def _plex_snapshot(episodes, want_shows=False):
    """Movies and shows (with the episodes you have) from Plex Media Server on this PC."""
    try:
        secs = _plex_get("/library/sections").get("MediaContainer", {}).get("Directory", [])
        movies, shows = [], {}
        for sec in secs:
            path = f"/library/sections/{sec['key']}/all"
            if sec.get("type") == "movie":
                for it in _plex_all(path, {"includeGuids": 1}):
                    movies.append({"title": it.get("title") or "", "year": it.get("year"), "tmdb": _plex_ids(it)})
            elif sec.get("type") == "show" and (episodes or want_shows):
                local = {}
                for it in _plex_all(path, {"includeGuids": 1}):
                    local[it.get("ratingKey")] = {"title": it.get("title") or "", "year": it.get("year"),
                                                  "tmdb": _plex_ids(it), "eps": set()}
                for ep in (_plex_all(path, {"type": 4}) if episodes else []):
                    s = local.get(ep.get("grandparentRatingKey"))
                    if s is not None and ep.get("parentIndex") is not None and ep.get("index") is not None:
                        s["eps"].add((int(ep["parentIndex"]), int(ep["index"])))
                for s in local.values():  # the same show in two libraries counts once
                    k = s["tmdb"] or _key(s["title"])
                    if k in shows:
                        shows[k]["eps"] |= s["eps"]
                    else:
                        shows[k] = s
        return movies, list(shows.values())
    except (urllib.error.URLError, OSError, ValueError) as ex:
        raise RuntimeError(f"Couldn't read your Plex libraries ({ex}). Is Plex Media Server running on this PC?")


def _load_ignore():
    try:
        with open(SCAN_IGNORE_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _each(items, work, label):
    """Run work(item) for every item, a few at a time, keeping the progress count up to date."""
    with SCAN_LOCK:
        SCAN.update(done=0, total=len(items), msg=label)

    def step(it):
        if SCAN["fatal"]:
            return None
        try:
            return work(it)
        except TmdbFatal as ex:
            SCAN["fatal"] = str(ex)
        except Exception as ex:
            print(f"[scan] {label}: {ex}")
        finally:
            with SCAN_LOCK:
                SCAN["done"] += 1
        return None

    with _cf.ThreadPoolExecutor(max_workers=6) as pool:
        out = list(pool.map(step, items))
    if SCAN["fatal"]:
        raise RuntimeError(SCAN["fatal"])
    return out


def _show_status(s, today, ttl=86400):
    """One show: which aired episodes are missing, whether it's still airing, and every season's episodes."""
    tid = s["tmdb"] or tmdb_search("tv", s["title"], s["year"])
    info = tid and tmdb_tv(tid, ttl)
    if not info:
        return {"unchecked": s["title"]}
    seasons, every = [], []
    for n, count in info["seasons"]:
        if not n or not count:  # season 0 is specials; skipped
            continue
        got = {e for sn, e in s["eps"] if sn == n}
        if all(e in got for e in range(1, count + 1)):
            every.append({"season": n, "count": count, "complete": True})
            continue
        detail = tmdb_season(tid, n, ttl) or []
        aired = [e for e, d in detail if e and d and d <= today]
        miss = sorted(e for e in aired if e not in got)
        total = max([count] + [e for e, _ in detail if e])
        every.append({"season": n, "count": total, "have": sorted(e for e in got if e <= total), "missing": miss,
                      "unaired": [e for e in range(1, total + 1) if e not in got and e not in miss]})
        if miss:
            seasons.append({"season": n, "missing": miss, "whole": not got})
    return {"key": f"tv:{tid}", "title": s["title"], "year": s["year"], "seasons": seasons, "all": every,
            "airing": info["status"] == "Returning Series" or bool(info["next"]), "next": info["next"]}


def _scan_episodes():
    _, shows = _plex_snapshot(True)
    today = _dt.date.today().isoformat()
    done = _each(shows, lambda s: _show_status(s, today), "Checking shows")
    found = [d for d in done if d and d.get("key") and d["seasons"]]
    return {"kind": "episodes", "checked": len(shows), "items": sorted(found, key=lambda d: _key(d["title"])),
            "unchecked": sorted(d["unchecked"] for d in done if d and d.get("unchecked"))}


def _scan_collections():
    movies, _ = _plex_snapshot(False)
    today = _dt.date.today().isoformat()

    def look(m):
        mid = m["tmdb"] or tmdb_search("movie", m["title"], m["year"])
        info = mid and tmdb_movie(mid)
        if not info:
            return {"unchecked": m["title"]}
        return {"mid": mid, "col": info["collection"]}

    looked = _each(movies, look, "Checking movies")
    have = {d["mid"] for d in looked if d and d.get("mid")}
    cols = {}
    for d in looked:
        if d and d.get("col"):
            cols[d["col"][0]] = d["col"][1]

    def parts(cid):
        info = tmdb_collection(cid)
        if not info:
            return None
        mine = [p for p in info["parts"] if p[0] in have]
        gone = [p for p in info["parts"] if p[0] not in have and p[1]]
        out = {"key": f"col:{cid}", "title": info["name"] or cols[cid], "have": sorted(p[1] for p in mine),
               "missing": [{"title": p[1], "year": int(p[2][:4])} for p in sorted(gone, key=lambda p: p[2])
                           if p[2] and p[2] <= today and p[2][:4].isdigit()],
               "upcoming": sorted(p[1] for p in gone if not p[2] or p[2] > today)}
        return out if out["missing"] else None

    found = _each(list(cols), parts, "Checking franchises")
    return {"kind": "collections", "checked": len(movies),
            "items": sorted([d for d in found if d], key=lambda d: _key(d["title"])),
            "unchecked": sorted(d["unchecked"] for d in looked if d and d.get("unchecked"))}


def _scan_view(raw):
    """The saved results minus anything you chose to ignore."""
    if not raw:
        return None
    ign, pins = _load_ignore(), _load_pins()
    return dict(raw, items=[dict(i, pinned=i["key"] in pins) for i in raw["items"] if i["key"] not in ign],
                ignored=[{"key": i["key"], "title": i["title"]} for i in raw["items"] if i["key"] in ign])


def _scan_thread(what):
    try:
        raw = _scan_episodes() if what == "episodes" else _scan_collections()
        with SCAN_LOCK:
            SCAN.update(state="done", raw=raw, error="", msg="")
    except Exception as ex:
        print(f"[scan] failed: {ex}")
        with SCAN_LOCK:
            SCAN.update(state="error", error=str(ex), raw=None, msg="")
    finally:
        _tmdb_save()


@app.post("/api/scan/start")
def api_scan_start():
    what = (request.get_json(force=True) or {}).get("what")
    if what not in ("episodes", "collections"):
        abort(400, "Unknown scan.")
    if not tmdb_key():
        abort(400, "Add your free TMDB key in ⚙ Settings first (themoviedb.org → Settings → API).")
    with SCAN_LOCK:
        if SCAN["state"] == "running":
            abort(409, "A scan is already running.")
        SCAN.update(state="running", what=what, done=0, total=0, msg="Reading your Plex libraries", raw=None,
                    error="", fatal="")
    threading.Thread(target=_scan_thread, args=(what,), daemon=True).start()
    return jsonify(ok=True)


@app.get("/api/scan/status")
def api_scan_status():
    with SCAN_LOCK:
        s = {k: SCAN[k] for k in ("state", "what", "done", "total", "msg", "error")}
        raw = SCAN["raw"]
    return jsonify(dict(s, results=_scan_view(raw)))


@app.post("/api/scan/ignore")
def api_scan_ignore():
    b = request.get_json(force=True) or {}
    key, title = str(b.get("key") or ""), str(b.get("title") or "")
    if not key.startswith(("tv:", "col:")):
        abort(400, "Bad request.")
    ign = _load_ignore()
    if b.get("ignore"):
        ign[key] = title
    else:
        ign.pop(key, None)
    with open(SCAN_IGNORE_PATH + ".tmp", "w", encoding="utf-8") as f:
        json.dump(ign, f, indent=1)
    os.replace(SCAN_IGNORE_PATH + ".tmp", SCAN_IGNORE_PATH)
    return jsonify(ok=True)


# --------------------------------------------------------------------------
# Search by person: everything an actor or director has made that you don't have.
# --------------------------------------------------------------------------

_NOISE_GENRES = {10767, 10763, 10764}  # talk shows, news, reality: mostly "appeared as themselves"
_SELF_RE = _re.compile(r"\b(self|himself|herself|themselves|archive|uncredited|voice \(uncredited\))\b", _re.I)


@app.get("/api/person/search")
def api_person_search():
    q = (request.args.get("q") or "").strip()
    if not q:
        abort(400, "Type a name first.")
    try:
        data = tmdb_request("search/person", {"query": q}) or {}
    except TmdbFatal as ex:
        abort(400, str(ex))
    except RuntimeError as ex:
        abort(502, str(ex))
    people = [{"id": p["id"], "name": p.get("name") or "", "dept": p.get("known_for_department") or "",
               "known": [k.get("title") or k.get("name") or "" for k in (p.get("known_for") or [])][:3]}
              for p in (data.get("results") or [])[:6] if p.get("id")]
    return jsonify(people=people)


def _person_credits(pid, role):
    """Their movies and shows as [{kind, id, title, year, votes}], most-seen first."""
    data = _tmdb_cached(f"person/{pid}/credits", 86400, lambda: tmdb_request(f"person/{pid}/combined_credits"))
    if not data:
        return None
    today = _dt.date.today().isoformat()
    found = {}
    if role == "directing":
        rows = [c for c in data.get("crew") or [] if c.get("job") == "Director"]
        min_eps = 2
    else:
        rows = [c for c in data.get("cast") or []
                if not _SELF_RE.search(c.get("character") or "") and not (_NOISE_GENRES & set(c.get("genre_ids") or []))]
        min_eps = 3
    for c in rows:
        kind = "tv" if c.get("media_type") == "tv" else "movie"
        title = c.get("title") or c.get("name") or ""
        date = c.get("release_date") or c.get("first_air_date") or ""
        if not c.get("id") or not title or not date or date > today:
            continue  # unreleased or no date yet
        if kind == "tv" and (c.get("episode_count") or 0) < min_eps:
            continue
        found[(kind, c["id"])] = {"kind": kind, "id": c["id"], "title": title,
                                  "year": int(date[:4]) if date[:4].isdigit() else None,
                                  "votes": c.get("vote_count") or 0, "eps": c.get("episode_count") or 0}
    return sorted(found.values(), key=lambda x: -x["votes"])


@app.get("/api/person/credits")
def api_person_credits():
    try:
        pid = int(request.args.get("id", ""))
    except ValueError:
        abort(400, "Bad request.")
    role = "directing" if request.args.get("role") == "directing" else "acting"
    try:
        credits = _person_credits(pid, role)
    except TmdbFatal as ex:
        abort(400, str(ex))
    except RuntimeError as ex:
        abort(502, str(ex))
    if credits is None:
        abort(404, "TMDB doesn't have that person.")
    try:
        movies, shows = _plex_snapshot(False, True)
    except RuntimeError as ex:
        abort(502, str(ex))
    owned = _owner(movies, shows)

    have = [c for c in credits if owned(c)]
    missing = [c for c in credits if not owned(c)]
    return jsonify(have=have, missing=missing)


# --------------------------------------------------------------------------
# Guess whether a download is a movie, TV show or anime, to pre-pick the library.
# --------------------------------------------------------------------------

_TV_SIG = _re.compile(r"\bS\d{1,2}\s?E\d{1,3}\b|\b\d{1,2}x\d{2,3}\b|\bseasons?\s*\d+|\bS\d{1,2}\b|"
                      r"\bcomplete (series|season)", _re.I)
_EP_SIG = _re.compile(r"\s-\s\d{1,3}(v\d)?(\s|$|\[|\()")
_MUSIC_SIG = _re.compile(r"\b(flac|mp3|320 ?kbps|discography|ost|soundtrack)\b|\balbum\b", _re.I)
_AUDIO_SIG = _re.compile(r"\b(audiobook|epub|mobi|azw3|unabridged)\b", _re.I)
_YEAR = _re.compile(r"(?<!\d)((?:19|20)\d\d)(?!\d)")
_CUT = _re.compile(r"\b(?:(?:19|20)\d\d|S\d{1,2}(?:\s?E\d+)?|seasons?|\d{3,4}p|blu-?ray|bdrip|brrip|web-?rip|web-?dl|hdtv|"
                   r"dvdrip|x26[45]|h\.?26[45]|hevc|remux|complete|batch|dual audio|multi|uncut|extended|proper|repack|"
                   r"\d{1,2}x\d{2})\b", _re.I)


def _name_from(title, url):
    """The best name we have: the title if given, else a magnet's name or the link's file name."""
    if (title or "").strip():
        return title.strip()
    url = (url or "").strip()
    if url.lower().startswith("magnet:"):
        q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        return (q.get("dn") or [""])[0]
    path = urllib.parse.unquote(urllib.parse.urlparse(url).path).rstrip("/").rsplit("/", 1)[-1]
    return _re.sub(r"\.(torrent|mkv|mp4|avi|m4v|mov)$", "", path, flags=_re.I)


def _search_title(text):
    """(title, year) with release-group tags, quality words and episode numbers stripped."""
    t = _re.sub(r"\.(mkv|mp4|avi|m4v|mov|torrent|zip|rar|iso)$", "", text.strip(), flags=_re.I)
    t = _re.sub(r"[._]+", " ", t)
    years = [m for m in _YEAR.finditer(t) if m.start() > 0]
    year = int(years[0].group(1)) if years else None
    t = _re.sub(r"\[[^\]]*\]|\{[^}]*\}|\([^)]*\)", " ", t)
    for m in _CUT.finditer(t):
        if m.start() > 0:
            t = t[:m.start()]
            break
    t = _re.sub(r"\s-\s\d{1,3}(v\d)?\s*$", "", t)
    return _re.sub(r"\s+", " ", t).strip(" -"), year


def _tmdb_identify(title, year, hint):
    """What TMDB says this is: {"media": "movie"|"tv", "anime": bool, "name": str}, or None if unsure."""
    def fetch():
        path = {"movie": "search/movie", "tv": "search/tv"}.get(hint, "search/multi")
        params = {"query": title}
        if year and hint == "movie":
            params["year"] = year
        elif year and hint == "tv":
            params["first_air_date_year"] = year
        results = [r for r in ((tmdb_request(path, params) or {}).get("results") or [])[:5]
                   if (r.get("media_type") or hint) in ("movie", "tv")]
        want = _key(title)
        for r in results:
            names = {_key(r.get("title") or r.get("name") or ""), _key(r.get("original_title") or r.get("original_name") or "")}
            if want in names or (len(results) == 1 and len(want) > 3):
                japanese = r.get("original_language") == "ja" or "JP" in (r.get("origin_country") or [])
                return {"media": r.get("media_type") or hint, "name": r.get("title") or r.get("name") or "",
                        "anime": 16 in (r.get("genre_ids") or []) and japanese}
        return None
    return _tmdb_cached(f"guess/{hint}/{_key(title)}/{year or ''}", 7 * 86400, fetch)


def _library_for(kind, media):
    """Name of your library for this kind of thing. An anime movie falls back to Movies if there's no Anime library."""
    for want in ((kind, media) if kind == "anime" else (kind,)):
        for name in CFG.get("libraries") or {}:
            if library_kind(name) == want:
                return name
    return None


def guess_kind(title="", url=""):
    text = _name_from(title, url)
    out = {"kind": None, "media": None, "library": None, "why": ""}
    if not text:
        return out
    t = _re.sub(r"[._]+", " ", text)
    if _MUSIC_SIG.search(t) or _AUDIO_SIG.search(t):
        kind = "audio" if _AUDIO_SIG.search(t) else "music"
        return dict(out, kind=kind, library=_library_for(kind, None), why=f"it looks like {kind} from the name")
    fansub = bool(_re.match(r"\s*\[[^\]]+\]", text))
    tv_sig, ep_sig = bool(_TV_SIG.search(t)), bool(_EP_SIG.search(t))
    clean, year = _search_title(text)
    name_kind = "anime" if fansub and (tv_sig or ep_sig) else "tv" if tv_sig else "movie" if year else None
    kind, media, why = name_kind, "tv" if name_kind in ("tv", "anime") else "movie" if name_kind else None, "from the name"
    if tmdb_key() and len(clean) > 1:
        try:
            info = _tmdb_identify(clean, year, "tv" if name_kind in ("tv", "anime") else "movie" if name_kind else None)
        except Exception as ex:
            print(f"[guess] TMDB lookup failed: {ex}")
            info = None
        if info:
            kind, media, why = "anime" if info["anime"] else info["media"], info["media"], f"TMDB says {info['name']} is {'anime' if info['anime'] else 'a ' + ('TV show' if info['media'] == 'tv' else 'movie')}"
    if not kind:
        return out
    if why == "from the name":
        why = {"anime": "the name looks like an anime release", "tv": "the name has a season or episode number",
               "movie": "the name has a year and no episode number"}[kind]
    return dict(out, kind=kind, media=media, library=_library_for(kind, media), why=why)


@app.get("/api/get/guess")
def api_get_guess():
    return jsonify(guess_kind(request.args.get("title") or "", request.args.get("url") or ""))


# --------------------------------------------------------------------------
# What's popular: trending and new movies, shows and anime from TMDB, with the ones you have marked.
# --------------------------------------------------------------------------

_PLEX_CACHE = {"at": 0, "data": None}


def _plex_have(max_age=300):
    """Your Plex movies and shows (no episodes), remembered for a few minutes."""
    if _PLEX_CACHE["data"] is None or time.time() - _PLEX_CACHE["at"] > max_age:
        _PLEX_CACHE.update(data=_plex_snapshot(False, True), at=time.time())
    return _PLEX_CACHE["data"]


def _owner(movies, shows):
    """owned({"kind", "id", "title", "year"}) -> True if that movie or show is in your Plex."""
    own = {"movie": movies, "tv": shows}
    ids = {k: {i["tmdb"] for i in v if i["tmdb"]} for k, v in own.items()}
    names = {k: {(_key(i["title"]), i["year"]) for i in v} for k, v in own.items()}

    def owned(c):
        if c["id"] and c["id"] in ids[c["kind"]]:
            return True
        # Plex items it couldn't match to TMDB: fall back on the same title in the same year (give or take one)
        return any((_key(t), y) in names[c["kind"]] for t in [c["title"]] + list(c.get("alt") or [])
                   for y in (c["year"], (c["year"] or 0) - 1, (c["year"] or 0) + 1))
    return owned


def _discover_page(kind, which, page):
    today = _dt.date.today()
    ago = lambda days: (today - _dt.timedelta(days=days)).isoformat()
    if kind == "movie":
        path, params = {
            "trending": ("trending/movie/week", {}),
            "popular": ("movie/popular", {}),
            "new": ("discover/movie", {"sort_by": "popularity.desc", "primary_release_date.gte": ago(90),
                                       "primary_release_date.lte": today.isoformat(), "vote_count.gte": 10}),
            "top": ("movie/top_rated", {})}[which]
    else:
        path, params = {
            "trending": ("trending/tv/week", {}),
            "popular": ("tv/popular", {}),
            "new": ("discover/tv", {"sort_by": "popularity.desc", "first_air_date.gte": ago(180),
                                    "first_air_date.lte": today.isoformat()}),
            "top": ("tv/top_rated", {})}[which]
    key = kind

    def fetch():
        d = tmdb_request(path, dict(params, page=page)) or {}
        items = []
        for r in d.get("results") or []:
            title = r.get("title") or r.get("name") or ""
            date = r.get("release_date") or r.get("first_air_date") or ""
            if r.get("id") and title:
                items.append({"id": r["id"], "kind": key, "title": title, "year": int(date[:4]) if date[:4].isdigit() else None,
                              "rating": round(r.get("vote_average") or 0, 1), "votes": r.get("vote_count") or 0,
                              "overview": (r.get("overview") or "")[:240]})
        return {"items": items, "pages": min(int(d.get("total_pages") or 1), 20)}
    return _tmdb_cached(f"disc/{kind}/{which}/{page}/{today}", 3600, fetch)


ANILIST_URL = "https://graphql.anilist.co"  # free, keyless, and it has a real "trending this week" ranking
ANIME_LISTS = ("trending", "new", "upcoming", "popular", "top")
_ANILIST_QUERY = """query ($page: Int, $perPage: Int, $sort: [MediaSort], $season: MediaSeason, $seasonYear: Int,
  $status: MediaStatus, $minPop: Int) {
  Page(page: $page, perPage: $perPage) {
    pageInfo { lastPage hasNextPage }
    media(type: ANIME, isAdult: false, format_in: [TV, TV_SHORT, MOVIE, OVA, ONA], sort: $sort, season: $season,
          seasonYear: $seasonYear, status: $status, popularity_greater: $minPop) {
      id idMal title { romaji english } synonyms format status episodes nextAiringEpisode { episode } seasonYear startDate { year }
      averageScore popularity description(asHtml: false)
    }
  }
}"""


def anilist_get(variables):
    body = json.dumps({"query": _ANILIST_QUERY, "variables": variables}).encode()
    for attempt in range(2):
        try:
            req = urllib.request.Request(ANILIST_URL, data=body, headers={
                "Content-Type": "application/json", "Accept": "application/json", "User-Agent": "plex-library-builder"})
            with urllib.request.urlopen(req, timeout=12, context=_ssl_context()) as r:
                return json.loads(r.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as ex:
            if ex.code == 429 and attempt == 0:
                try:
                    wait = int(ex.headers.get("Retry-After") or 3)
                except ValueError:
                    wait = 3
                time.sleep(min(wait, 8))
                continue
            raise RuntimeError(f"AniList said {ex.code}. Try again in a minute.")
        except OSError as ex:
            if attempt == 0:
                time.sleep(1)
                continue
            raise RuntimeError(f"Couldn't reach AniList ({ex}).")


def _anilist_item(m):
    title = (m.get("title") or {}).get("romaji") or (m.get("title") or {}).get("english") or ""
    if not m.get("id") or not title:
        return None
    alt = []
    for t in [(m.get("title") or {}).get("english")] + list(m.get("synonyms") or []):
        if t and t != title and t not in alt:
            alt.append(t)
    text = _re.sub(r"<[^>]+>", " ", (m.get("description") or "").replace("<br>", " "))
    nxt = (m.get("nextAiringEpisode") or {}).get("episode")
    aired = nxt - 1 if nxt else (m.get("episodes") or 0) if m.get("status") == "FINISHED" else 0
    return {"id": 0, "kind": "movie" if m.get("format") == "MOVIE" else "tv", "title": title, "alt": alt[:6],
            "eps": 0 if m.get("format") == "MOVIE" else m.get("episodes") or aired, "aired": aired,
            "year": m.get("seasonYear") or (m.get("startDate") or {}).get("year"),
            "rating": round((m.get("averageScore") or 0) / 10, 1), "votes": m.get("popularity") or 0,
            "overview": _re.sub(r"\s+", " ", text).strip()[:240]}


def _discover_anime(which, page):
    """Anime lists from AniList, which ranks 'trending' by what people are tracking this week."""
    today = _dt.date.today()
    season = ("WINTER", "SPRING", "SUMMER", "FALL")[(today.month - 1) // 3]
    variables = {"page": page, "perPage": 20, **{
        "trending": {"sort": ["TRENDING_DESC"]},
        "new": {"sort": ["POPULARITY_DESC"], "season": season, "seasonYear": today.year},
        "upcoming": {"sort": ["POPULARITY_DESC"], "status": "NOT_YET_RELEASED"},
        "popular": {"sort": ["POPULARITY_DESC"]},
        "top": {"sort": ["SCORE_DESC"], "minPop": 20000}}[which]}

    def fetch():
        d = anilist_get(variables)
        if d.get("errors"):
            raise RuntimeError("AniList said: " + str((d["errors"][0] or {}).get("message") or "error"))
        pg = (d.get("data") or {}).get("Page") or {}
        return {"items": [i for i in map(_anilist_item, pg.get("media") or []) if i],
                "pages": min(int((pg.get("pageInfo") or {}).get("lastPage") or 1), 20)}
    return _tmdb_cached(f"anilist/{which}/{page}/{today}", 3600, fetch)


@app.get("/api/discover/seasons")
def api_discover_seasons():
    """Every season of a TMDB show, with which of its episodes haven't aired yet."""
    try:
        tid = int(request.args.get("id", ""))
        info = tmdb_tv(tid)
        if not info:
            abort(404, "TMDB doesn't have that show.")
        today = _dt.date.today().isoformat()
        rows = [(n, c) for n, c in info["seasons"] if n and c][:30]

        def one(row):
            n, count = row
            detail = tmdb_season(tid, n) or []
            aired = {e for e, d in detail if e and d and d <= today}
            total = max([count] + [e for e, _ in detail if e])
            return {"season": n, "count": total, "unaired": [e for e in range(1, total + 1) if e not in aired]}
        with _cf.ThreadPoolExecutor(max_workers=6) as pool:
            return jsonify(seasons=list(pool.map(one, rows)))
    except ValueError:
        abort(400, "Bad request.")
    except TmdbFatal as ex:
        abort(400, str(ex))
    except RuntimeError as ex:
        abort(502, str(ex))


@app.get("/api/discover")
def api_discover():
    kind, which = request.args.get("kind", "movie"), request.args.get("list", "trending")
    try:
        page = max(1, min(int(request.args.get("page", 1)), 20))
    except ValueError:
        page = 1
    if which not in (ANIME_LISTS if kind == "anime" else ("trending", "popular", "new", "top")) or kind not in ("movie", "tv", "anime"):
        abort(400, "Bad request.")
    try:
        got = _discover_anime(which, page) if kind == "anime" else _discover_page(kind, which, page)
    except TmdbFatal as ex:
        abort(400, str(ex))
    except RuntimeError as ex:
        abort(502, str(ex))
    items, plex = [dict(i) for i in got["items"]], True
    try:
        owned = _owner(*_plex_have())
        for i in items:
            i["owned"] = owned(i)
    except RuntimeError:
        plex = False
    return jsonify(items=items, pages=got["pages"], page=page, plex=plex)


# ---- pinned shows: shows you're following, re-checked fresh every few hours ----

SCAN_PINS_PATH = os.path.join(APP_DIR, "scan_pins.json")
PINNED = {"state": "idle", "at": 0, "items": [], "error": ""}
PIN_LOCK = threading.Lock()


def _load_pins():
    try:
        with open(SCAN_PINS_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _pinned_run():
    """Check just the pinned shows against Plex, skipping the day-long TMDB cache."""
    with PIN_LOCK:
        if PINNED["state"] == "running":
            return
        PINNED["state"] = "running"
    try:
        pins = _load_pins()
        items = []
        if pins:
            ids = {int(k[3:]) for k in pins}
            _, shows = _plex_snapshot(True)
            today = _dt.date.today().isoformat()

            def one(s):
                if s["tmdb"] and s["tmdb"] not in ids:
                    return None
                try:
                    return _show_status(s, today, 0)
                except TmdbFatal:
                    raise
                except Exception as ex:
                    print(f"[pinned] {s['title']}: {ex}")
                    return None

            with _cf.ThreadPoolExecutor(max_workers=4) as pool:
                got = {d["key"]: d for d in pool.map(one, shows) if d and d.get("key") in pins}
            for k, title in pins.items():
                items.append(got.get(k) or {"key": k, "title": title, "gone": True, "seasons": []})
            items.sort(key=lambda d: _key(d["title"]))
        with PIN_LOCK:
            PINNED.update(state="done", at=time.time(), items=items, error="")
    except Exception as ex:
        print(f"[pinned] failed: {ex}")
        with PIN_LOCK:
            PINNED.update(state="error", error=str(ex))
    finally:
        _tmdb_save()


def _pinned_loop():
    time.sleep(60)
    while True:
        try:
            if _load_pins() and tmdb_key():
                _pinned_run()
        except Exception as ex:
            print(f"[pinned] {ex}")
        time.sleep(6 * 3600)


def _start_pinned():
    if tmdb_key() and PINNED["state"] != "running":
        threading.Thread(target=_pinned_run, daemon=True).start()


@app.get("/api/pinned")
def api_pinned():
    with PIN_LOCK:
        out = {k: PINNED[k] for k in ("state", "at", "items", "error")}
    out["pins"] = [{"key": k, "title": t} for k, t in _load_pins().items()]
    return jsonify(out)


@app.post("/api/pinned/refresh")
def api_pinned_refresh():
    if not tmdb_key():
        abort(400, "Add your free TMDB key in ⚙ Settings first.")
    _start_pinned()
    return jsonify(ok=True)


@app.post("/api/scan/pin")
def api_scan_pin():
    b = request.get_json(force=True) or {}
    key, title = str(b.get("key") or ""), str(b.get("title") or "")
    if not _re.fullmatch(r"tv:\d+", key):
        abort(400, "Bad request.")
    pins = _load_pins()
    if b.get("pin"):
        pins[key] = title
    else:
        pins.pop(key, None)
    with open(SCAN_PINS_PATH + ".tmp", "w", encoding="utf-8") as f:
        json.dump(pins, f, indent=1)
    os.replace(SCAN_PINS_PATH + ".tmp", SCAN_PINS_PATH)
    if b.get("pin"):
        _start_pinned()
    else:
        with PIN_LOCK:
            PINNED["items"] = [i for i in PINNED["items"] if i["key"] != key]
    return jsonify(ok=True)


@app.get("/api/plex/watchlist")
def api_plex_watchlist():
    kind = "tv" if request.args.get("kind") == "tv" else "movie"
    tok = _plex_token()
    if not tok:
        abort(400, "Couldn't find your Plex sign-in on this PC. Put your Plex token in config.json under plex.token.")
    items, start = [], 0
    for _ in range(60):
        url = PLEX_DISCOVER + "/library/sections/watchlist/all?" + urllib.parse.urlencode({
            "includeCollections": 1, "includeExternalMedia": 1, "type": 2 if kind == "tv" else 1,
            "X-Plex-Container-Start": start, "X-Plex-Container-Size": 100})
        try:
            req = urllib.request.Request(url, headers={"Accept": "application/json", "X-Plex-Token": tok})
            with urllib.request.urlopen(req, timeout=30, context=_ssl_context()) as r:
                mc = json.loads(r.read().decode("utf-8", "replace")).get("MediaContainer", {})
        except Exception as ex:
            abort(502, f"Couldn't read your Plex Watchlist ({ex}).")
        batch = mc.get("Metadata") or []
        items += [{"title": m["title"], "year": m.get("year")} for m in batch if m.get("title")]
        start += len(batch)
        if not batch or (mc.get("totalSize") and start >= int(mc["totalSize"])):
            break
    return jsonify(items=items)



# --------------------------------------------------------------------------
# Self-update. Only replaces the app's own files; never config.json,
# start.bat or the saved password.
# update_source in config.json is either "github:owner/repo" or a folder path
# (e.g. a shared folder like \\MAINPC\seedbox-picker).
# --------------------------------------------------------------------------

UPDATE_FILES = ["seedbox_picker.py", "webget.py", "requirements.txt", "README.md", "config.example.json", "VERSION",
                "update.bat", "stop.bat"]
VERSION_PATH = os.path.join(APP_DIR, "VERSION")
RESTART_CODE = 3


def current_version():
    try:
        with open(VERSION_PATH, "r", encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return "unknown"


def _ssl_context():
    """Verify HTTPS with Windows' own certificate store (truststore), which knows
    roots Python's bundled list misses; fall back to certifi, then the default."""
    try:
        import truststore
        return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    except Exception:
        pass
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


def _http_get(url, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": "seedbox-picker-updater"})
    with urllib.request.urlopen(req, timeout=timeout, context=_ssl_context()) as r:
        return r.read()


def update_latest():
    """Returns (latest_version, fetch_files) where fetch_files() -> {name: bytes}."""
    src = (CFG.get("update_source") or "").strip()
    if not src:
        return None, None
    if src.startswith("github:"):
        repo = src.split(":", 1)[1].strip("/")
        branch = CFG.get("update_branch") or "main"
        # GitHub keeps raw files cached for about 5 minutes; a changing ?t= makes it hand over the newest one
        vtxt = _http_get(f"https://raw.githubusercontent.com/{repo}/{branch}/VERSION?t={int(time.time())}").decode().strip()

        def fetch():
            # One file at a time from raw.githubusercontent.com (same host as the version check)
            files = {}
            for n in UPDATE_FILES:
                try:
                    files[n] = _http_get(f"https://raw.githubusercontent.com/{repo}/{branch}/{n}?v={vtxt}", 120)
                except urllib.error.HTTPError as ex:
                    if ex.code != 404:
                        raise
            return files
        return vtxt, fetch
    folder = src

    def fetch_dir():
        return {n: open(os.path.join(folder, n), "rb").read()
                for n in UPDATE_FILES if os.path.isfile(os.path.join(folder, n))}
    with open(os.path.join(folder, "VERSION"), "r", encoding="utf-8") as f:
        return f.read().strip(), fetch_dir


def apply_update(files):
    if "seedbox_picker.py" not in files or "VERSION" not in files:
        raise RuntimeError("Update package is incomplete; nothing was changed.")
    compile(files["seedbox_picker.py"], "seedbox_picker.py", "exec")  # refuse a broken download
    backup = os.path.join(APP_DIR, "previous_version")
    os.makedirs(backup, exist_ok=True)
    for name, data in files.items():
        target = os.path.join(APP_DIR, name)
        if os.path.exists(target):
            shutil.copy2(target, os.path.join(backup, name))
        with open(target + ".new", "wb") as f:
            f.write(data)
        os.replace(target + ".new", target)


def check_update():
    try:
        latest, fetch = update_latest()
    except Exception as ex:
        return {"configured": True, "error": str(ex), "current": current_version()}
    if latest is None:
        return {"configured": False, "current": current_version()}
    return {"configured": True, "current": current_version(), "latest": latest,
            "available": latest != current_version()}


@app.get("/api/update/check")
def api_update_check():
    return jsonify(dict(check_update(), pending=UPDATE_PENDING["version"]))


def copies_running():
    with JOBS_LOCK:
        # torrents carry on inside qBittorrent, so they don't need to hold up an update
        return any(j["status"] in ("queued", "running") and not j.get("torrent") for j in JOBS.values())


def _install_when_idle():
    """Wait for running copies to finish (new auto-copies hold off meanwhile), then update and restart."""
    while copies_running():
        time.sleep(5)
    try:
        latest, fetch = update_latest()
        apply_update(fetch())
    except Exception as ex:
        print(f"Waiting update failed, nothing was changed: {ex}")
        UPDATE_PENDING["version"] = None
        return
    print(f"Copies finished. Updated to {latest}. Restarting...")
    time.sleep(1.5)
    restart_self()


@app.post("/api/update/apply")
def api_update_apply():
    latest, fetch = update_latest()
    if latest is None:
        abort(400, "No update_source in config.json")
    if copies_running():
        if not UPDATE_PENDING["version"]:
            UPDATE_PENDING["version"] = latest
            threading.Thread(target=_install_when_idle, daemon=True).start()
            print(f"Update {latest} will install when the current copy finishes.")
        return jsonify(ok=True, deferred=True, version=latest)
    try:
        apply_update(fetch())
    except Exception as ex:
        abort(500, f"Update failed, nothing was changed: {ex}")
    print(f"Updated to {latest}. Restarting...")
    threading.Timer(1.5, restart_self).start()
    return jsonify(ok=True, version=latest)


# --------------------------------------------------------------------------
# Running in the background (Windows): hidden, starts with Windows, restarts itself
# --------------------------------------------------------------------------

LOG_PATH = os.path.join(APP_DIR, "app.log")
IS_WINDOWS = os.name == "nt"


def is_hidden():
    return "--background" in sys.argv


def pythonw_path():
    exe = sys.executable
    cand = os.path.join(os.path.dirname(exe), "pythonw.exe")
    return cand if os.path.exists(cand) else exe


def startup_vbs_path():
    return os.path.join(os.environ.get("APPDATA", ""), r"Microsoft\Windows\Start Menu\Programs\Startup",
                        "Plex Library Builder.vbs")


def install_autostart():
    """Start hidden with Windows (a small script in your Startup folder)."""
    vbs = ('Set sh = CreateObject("WScript.Shell")\r\n'
           f'sh.CurrentDirectory = "{APP_DIR}"\r\n'
           f'sh.Run """{pythonw_path()}"" ""{os.path.join(APP_DIR, "seedbox_picker.py")}"" --background", 0, False\r\n')
    path = startup_vbs_path()
    # remove the startup entry left over from the old app name
    old_path = os.path.join(os.path.dirname(path), "Seedbox Picker.vbs")
    if os.path.exists(old_path):
        os.remove(old_path)
    old = open(path, encoding="utf-8").read() if os.path.exists(path) else None
    if old != vbs:
        with open(path, "w", encoding="utf-8") as f:
            f.write(vbs)
    return path


def launch_background():
    import subprocess
    flags = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    subprocess.Popen([pythonw_path(), os.path.join(APP_DIR, "seedbox_picker.py"), "--background"],
                     cwd=APP_DIR, creationflags=flags, close_fds=True)


def port_in_use(port):
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(1)
        return s.connect_ex(("127.0.0.1", port)) == 0


def install_requirements():
    import subprocess
    try:
        subprocess.run([sys.executable if not sys.executable.lower().endswith("pythonw.exe")
                        else os.path.join(os.path.dirname(sys.executable), "python.exe"),
                        "-m", "pip", "install", "--quiet", "--disable-pip-version-check", "-r",
                        os.path.join(APP_DIR, "requirements.txt")],
                       cwd=APP_DIR, timeout=600, creationflags=0x08000000 if IS_WINDOWS else 0)
    except Exception as ex:
        print(f"pip install failed: {ex}")


def restart_self():
    """After an update: install any new requirements, then start the new version."""
    if is_hidden():
        install_requirements()
        launch_background()
        os._exit(0)
    os._exit(RESTART_CODE)  # start.bat's loop restarts the console version


def startup_update():
    info_ = check_update()
    if info_.get("available"):
        print(f"Update found ({info_['current']} -> {info_['latest']}). Installing...")
        try:
            _, fetch = update_latest()
            apply_update(fetch())
            print("Updated. Restarting...")
            restart_self()
        except SystemExit:
            raise
        except Exception as ex:
            print(f"Update failed, carrying on with the current version: {ex}")
    elif info_.get("error"):
        print(f"Couldn't check for updates ({info_['error']}). Carrying on.")


# --------------------------------------------------------------------------
# Settings editable from the page, saved into config.json
# --------------------------------------------------------------------------

def save_config(raw):
    shutil.copy2(CONFIG_PATH, CONFIG_PATH + ".bak")
    with open(CONFIG_PATH + ".tmp", "w", encoding="utf-8") as f:
        json.dump(raw, f, indent=2)
    os.replace(CONFIG_PATH + ".tmp", CONFIG_PATH)


def _clean_url(value, what):
    url = (value or "").strip().rstrip("/")
    if url and not url.startswith(("http://", "https://")):
        abort(400, f"{what} address must start with http://")
    return url


@app.get("/api/search_enabled")
def api_search_enabled():
    p = CFG.get("prowlarr") or {}
    return jsonify(enabled=bool(p.get("url") and p.get("api_key")))


@app.get("/api/settings")
def api_settings_get():
    p, q = CFG.get("prowlarr") or {}, CFG.get("qbittorrent") or {}
    return jsonify(qbit_url=q.get("url") or DEFAULT_QBIT_URL, qbit_user=q.get("username") or "",
                   prowlarr_url=p.get("url") or "", has_key=bool(p.get("api_key")), has_tmdb=bool(tmdb_key()),
                   update_source=CFG.get("update_source") or "")


@app.post("/api/settings")
def api_settings_set():
    body = request.get_json() or {}
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        raw = json.load(f)
    qurl = _clean_url(body.get("qbit_url"), "qBittorrent") or DEFAULT_QBIT_URL
    user = (body.get("qbit_user") or "").strip()
    raw["qbittorrent"] = {"url": qurl, "username": user}
    if user and body.get("qbit_password"):
        try:
            save_qbit_password(qurl, user, body["qbit_password"])
        except Exception as ex:
            abort(500, f"Couldn't save the password in Windows Credential Manager: {ex}")
    raw.setdefault("prowlarr", {})
    raw["prowlarr"]["url"] = _clean_url(body.get("prowlarr_url"), "Prowlarr")
    if body.get("prowlarr_api_key"):
        raw["prowlarr"]["api_key"] = body["prowlarr_api_key"].strip()
    if body.get("tmdb_key"):
        raw.setdefault("tmdb", {})["api_key"] = body["tmdb_key"].strip()
    if "update_source" in body:
        raw["update_source"] = (body.get("update_source") or "").strip()
    save_config(raw)
    for k in ("qbittorrent", "prowlarr", "tmdb", "update_source"):
        CFG[k] = raw.get(k, "")
    result = {"ok": True}
    if tmdb_key():
        try:
            tmdb_request("configuration")
            result["tmdb"] = "TMDB key works ✓"
        except Exception as ex:
            result["tmdb"] = f"TMDB: {ex}"
    try:
        result["qbit"] = f"qBittorrent {webget.QBit().version()} connected ✓"
    except Exception as ex:
        result["qbit"] = f"Saved, but couldn't connect to qBittorrent: {ex}"
    return jsonify(result)


# --------------------------------------------------------------------------
# First-run setup: when there's no config.json yet, serve a setup page on this
# PC only (127.0.0.1), test each connection, then write config.json and the
# saved passwords. An existing config.json is never touched by this.
# --------------------------------------------------------------------------

setup_app = Flask("seedbox_picker_setup")


@setup_app.get("/icon.svg")
def setup_icon():
    return Response(ICON_SVG, mimetype="image/svg+xml")


@setup_app.get("/")
def setup_page():
    return Response(SETUP_PAGE, mimetype="text/html")


@setup_app.post("/api/setup/qbittorrent")
def setup_qbittorrent():
    b = request.get_json() or {}
    url = _clean_url(b.get("qbit_url"), "qBittorrent") or DEFAULT_QBIT_URL
    try:
        version = webget.QBit(url, (b.get("qbit_user") or "").strip(), b.get("qbit_password") or "").version()
    except Exception as ex:
        abort(400, str(ex))
    return jsonify(ok=True, msg=f"qBittorrent {version} connected ✓")


@setup_app.get("/api/setup/browse")
def setup_browse():
    """Folders on this PC, for picking Plex library folders."""
    path = request.args.get("path") or ""
    if not path:
        if IS_WINDOWS:
            roots = [f"{c}:\\" for c in "CDEFGHIJKLMNOPQRSTUVWXYZ" if os.path.isdir(f"{c}:\\")]
        else:
            roots = ["/"]
        return jsonify(path="", parent=None, folders=roots)
    if not os.path.isdir(path):
        abort(400, f"Folder not found: {path}")
    try:
        names = sorted((e.name for e in os.scandir(path) if e.is_dir() and not e.name.startswith(("$", "."))),
                       key=str.lower)
    except OSError as ex:
        abort(400, f"Can't open {path}: {ex}")
    parent = os.path.dirname(path.rstrip("\\/")) if path.rstrip("\\/") not in ("", "/") and not (
        IS_WINDOWS and len(path.rstrip("\\")) == 2) else ""
    if parent and IS_WINDOWS and len(parent) == 2:
        parent += "\\"
    return jsonify(path=path, parent=parent, folders=[os.path.join(path, n) for n in names])


@setup_app.post("/api/setup/save")
def setup_save():
    b = request.get_json() or {}
    libs = {}
    for lib in b.get("libraries") or []:
        name = (lib.get("name") or "").strip()
        paths = [p.strip() for p in lib.get("paths") or [] if p.strip()]
        if not name or not paths:
            continue
        for p in paths:
            if not os.path.isdir(real_path(p)):
                abort(400, f"{name}: folder not found on this PC: {p}")
        libs[name] = {"paths": paths, "plex_section_id": ""}
    if not libs:
        abort(400, "Add at least one Plex library with a folder.")
    qurl = _clean_url(b.get("qbit_url"), "qBittorrent") or DEFAULT_QBIT_URL
    user = (b.get("qbit_user") or "").strip()
    purl = _clean_url(b.get("prowlarr_url"), "Prowlarr")
    cfg = {"libraries": libs, "qbittorrent": {"url": qurl, "username": user},
           "prowlarr": {"url": purl, "api_key": (b.get("prowlarr_key") or "").strip() if purl else ""},
           "plex": {"url": "http://127.0.0.1:32400", "token": ""},
           "listen_host": "0.0.0.0", "listen_port": 8765, "access_pin": "",
           "update_source": DEFAULT_UPDATE_SOURCE if b.get("auto_update", True) else ""}
    if os.path.exists(CONFIG_PATH):
        abort(409, "config.json already exists; not overwriting it.")
    if user and b.get("qbit_password"):
        try:
            save_qbit_password(qurl, user, b["qbit_password"])
        except Exception as ex:
            abort(500, f"Couldn't save the password in Windows Credential Manager: {ex}")
    with open(CONFIG_PATH + ".tmp", "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)
    os.replace(CONFIG_PATH + ".tmp", CONFIG_PATH)
    print("Setup saved. Starting Plex Library Builder...")
    threading.Timer(1.0, lambda: os._exit(RESTART_CODE)).start()
    return jsonify(ok=True)


def run_setup():
    if is_hidden():
        print("No config.json yet: run start.bat to set things up.")
        return
    port = 8765
    if port_in_use(port):
        sys.exit(f"Something else is using port {port}. Run stop.bat, then start.bat again.")
    url = f"http://localhost:{port}/"
    print("\n=== First-time setup ===")
    print(f"Your browser should open the setup page. If not, open {url}")
    print("Keep this window open until setup says it's done.\n")
    try:
        import webbrowser
        threading.Timer(1.5, lambda: webbrowser.open(url)).start()
    except Exception:
        pass
    from waitress import serve
    serve(setup_app, host="127.0.0.1", port=port, threads=4)


SETUP_PAGE = r"""<!doctype html><html><head><meta charset="utf-8"><title>Plex Library Builder setup</title><link rel="icon" href="/icon.svg" type="image/svg+xml">
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
:root{--bg:#0b0e14;--panel:#131826;--line:#232b3d;--txt:#e8ecf4;--mut:#8b95a9;--seed:#7c5cff;--seed2:#4cc9f0;--plex:#e5a00d;--plex2:#ffcd57;--ok:#3ddc97;--warn:#ff9f43}
*{box-sizing:border-box}body{margin:0;font-family:"Segoe UI",system-ui,sans-serif;color:var(--txt);min-height:100vh;
background:radial-gradient(1200px 600px at 0% 0%,#1d1640 0%,transparent 60%),radial-gradient(1000px 600px at 100% 0%,#3a2a08 0%,transparent 55%),var(--bg)}
.w{max-width:780px;margin:0 auto;padding:28px 18px 60px}
h1{margin:0 0 4px;font-size:26px}h1 .s{background:linear-gradient(90deg,var(--seed),var(--seed2));-webkit-background-clip:text;color:transparent}
h1 .p{background:linear-gradient(90deg,var(--plex),var(--plex2));-webkit-background-clip:text;color:transparent}
.sub{color:var(--mut);margin-bottom:20px}
.st{background:var(--panel);border:1px solid var(--line);border-radius:18px;padding:18px 20px;margin:14px 0;opacity:.45;pointer-events:none;transition:.3s}
.st.on,.st.done{opacity:1;pointer-events:auto}.st.on{border-color:var(--seed);box-shadow:0 0 30px rgba(124,92,255,.15)}
.st h2{margin:0 0 4px;font-size:18px}.st h2 .n{display:inline-grid;place-items:center;width:28px;height:28px;border-radius:50%;background:#253047;margin-right:8px;font-size:14px}
.st.done h2 .n{background:var(--ok);color:#0b0e14}
.help{color:var(--mut);font-size:13px;margin:0 0 12px}
label{display:block;font-size:13px;color:var(--mut);margin:10px 0 4px}
input,select{width:100%;padding:10px 12px;border-radius:10px;border:1px solid var(--line);background:#0f131c;color:var(--txt);font-size:14px}
input:focus{outline:none;border-color:var(--seed)}
.g2{display:grid;grid-template-columns:1fr 1fr;gap:12px}.g3{display:grid;grid-template-columns:2fr 1fr 1fr;gap:12px}
.chk{display:flex;gap:8px;align-items:center;color:var(--txt);font-size:14px;margin-top:12px}.chk input{width:auto}
button{border:0;border-radius:12px;padding:10px 16px;font-weight:700;cursor:pointer;font-size:14px}
.go{background:linear-gradient(90deg,var(--seed),var(--seed2));color:#0b0e14;margin-top:14px}
.go2{background:linear-gradient(90deg,var(--plex),var(--plex2));color:#1a1203}
.sec{background:#253047;color:var(--txt);font-weight:500}
.msg{margin-top:10px;font-size:14px}.ok{color:var(--ok)}.bad{color:var(--warn)}
.lib{background:#1a2030;border-radius:12px;padding:12px;margin:10px 0}
.lib .top{display:flex;gap:8px;align-items:center}.lib .top input{flex:1}
.path{display:flex;gap:8px;margin-top:6px;align-items:center;font-family:Consolas,monospace;font-size:13px}
.path span{flex:1;background:#0f131c;border-radius:8px;padding:7px 10px;word-break:break-all}
.x{background:none;color:var(--mut);padding:4px 8px}.x:hover{color:var(--warn)}
.presets button{margin:4px 6px 0 0}
.modal{position:fixed;inset:0;background:rgba(5,7,12,.8);display:none;align-items:center;justify-content:center}
.modal.show{display:flex}.card{background:var(--panel);border:1px solid var(--line);border-radius:16px;width:min(620px,94vw);padding:18px}
.fl{max-height:50vh;overflow:auto;border:1px solid var(--line);border-radius:10px;margin:10px 0}
.fl div{padding:8px 12px;border-bottom:1px solid #1b2232;cursor:pointer;font-size:14px}.fl div:hover{background:#1a2030}
.cur{font-family:Consolas,monospace;font-size:13px;color:var(--plex2);word-break:break-all}
</style></head><body><div class="w">
<h1><span class="p">🖥 Plex Library Builder</span> setup</h1>
<div class="sub">Three quick steps. Your password is saved in Windows Credential Manager on this PC, never in a file.</div>

<div class="st on" id="st1"><h2><span class="n">1</span>qBittorrent (for magnet links and torrents)</h2>
<p class="help">In qBittorrent on this PC: Tools → Options → <b>Web UI</b>. Tick it, set a username and password, click Apply. Then enter them here.</p>
<label>Web UI address</label><input id="qbit_url" value="http://127.0.0.1:8080">
<div class="g2"><div><label>Username</label><input id="qbit_user" autocomplete="off"></div>
<div><label>Password</label><input id="qbit_password" type="password" autocomplete="new-password"></div></div>
<button class="go" onclick="step1()">Test connection</button> <button class="sec" onclick="next()">Skip for now</button><div class="msg" id="m1"></div></div>

<div class="st" id="st2"><h2><span class="n">2</span>Your Plex libraries</h2>
<p class="help">Add each Plex library and the folder(s) on this PC where its files live. Downloads only ever go into these folders.</p>
<div class="presets"><button class="sec" onclick="addLib('Movies')">+ Movies</button><button class="sec" onclick="addLib('TV Shows')">+ TV Shows</button><button class="sec" onclick="addLib('Anime')">+ Anime</button><button class="sec" onclick="addLib('Music')">+ Music</button><button class="sec" onclick="addLib('AudioBooks')">+ AudioBooks</button><button class="sec" onclick="addLib('')">+ Other</button></div>
<div id="libs"></div>
<button class="go" onclick="step2()">Continue</button><div class="msg" id="m3"></div></div>

<div class="st" id="st3"><h2><span class="n">3</span>Finish</h2>
<div id="prow">
<p class="help">If you use <b>Prowlarr</b> (free, from prowlarr.com) to search your indexers, enter its address and API key (Prowlarr → Settings → General). You can also do this later in ⚙ Settings.</p>
<div class="g2"><div><label>Prowlarr address</label><input id="prowlarr_url" placeholder="http://192.168.1.20:9696"></div><div><label>Prowlarr API key</label><input id="prowlarr_key" type="password" autocomplete="off"></div></div>
</div>
<div class="chk"><input type="checkbox" id="auto_update" checked><span>Get automatic updates from the Plex Library Builder project on GitHub</span></div>
<button class="go go2" onclick="save()">✨ Finish setup</button><div class="msg" id="m4"></div></div>
</div>
<div class="modal" id="pick"><div class="card"><b>Choose a folder on this PC</b><div class="cur" id="cur"></div><div class="fl" id="fl"></div>
<div style="display:flex;gap:8px;justify-content:flex-end"><button class="sec" onclick="$('pick').classList.remove('show')">Cancel</button><button class="go2" id="usebtn" onclick="useFolder()">Use this folder</button></div></div></div>
<script>
const $=id=>document.getElementById(id);
const esc=s=>String(s).replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
let libs=[],pickFor=null,curPath="";
function body(){const o={};for(const k of["qbit_url","qbit_user","qbit_password","prowlarr_url","prowlarr_key"])o[k]=$(k).value;
 o.auto_update=$("auto_update").checked;o.libraries=libs;return o}
async function post(url){const r=await fetch(url,{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(body())});
 const t=await r.text();let d;try{d=JSON.parse(t)}catch(e){const m=t.match(/<p>([\s\S]*?)<\/p>/);throw new Error(m?m[1].replace(/&#39;/g,"'").replace(/&quot;/g,'"').replace(/&amp;/g,"&"):t)}
 if(!r.ok)throw new Error(d.error||t);return d}
function stepOn(n){for(let i=1;i<=3;i++){const e=$("st"+i);e.classList.toggle("on",i==n);if(i<n)e.classList.add("done")}$("st"+n).scrollIntoView({behavior:"smooth",block:"center"})}
function next(){if(!libs.length){addLib("Movies");addLib("TV Shows")}stepOn(2)}
async function step1(){$("m1").innerHTML="Connecting...";try{const d=await post("/api/setup/qbittorrent");$("m1").innerHTML=`<span class="ok">${esc(d.msg)}</span>`;next()}
 catch(e){$("m1").innerHTML=`<span class="bad">${esc(e.message)}</span>`}}
function addLib(name){libs.push({name,paths:[]});renderLibs()}
function renderLibs(){$("libs").innerHTML=libs.map((l,i)=>`<div class="lib"><div class="top"><input value="${esc(l.name)}" placeholder="Library name" oninput="libs[${i}].name=this.value"><button class="x" onclick="libs.splice(${i},1);renderLibs()" title="Remove">✕</button></div>
 ${l.paths.map((p,j)=>`<div class="path"><span>💾 ${esc(p)}</span><button class="x" onclick="libs[${i}].paths.splice(${j},1);renderLibs()">✕</button></div>`).join("")}
 <button class="sec" style="margin-top:8px" onclick="browse(${i})">📁 Add folder</button></div>`).join("")}
async function browse(i,path){pickFor=i;$("pick").classList.add("show");await nav(path||"")}
async function nav(path){const r=await fetch("/api/setup/browse?"+new URLSearchParams({path}));if(!r.ok){alert("Can't open that folder");return}const d=await r.json();curPath=d.path;
 $("cur").textContent=d.path||"Pick a drive";$("usebtn").disabled=!d.path;
 $("fl").innerHTML=(d.path?`<div onclick='nav(${JSON.stringify(d.parent||"")})'>⬆ Up</div>`:"")+d.folders.map(f=>`<div onclick='nav(${esc(JSON.stringify(f))})'>📁 ${esc(f)}</div>`).join("")}
function useFolder(){if(!curPath)return;libs[pickFor].paths.push(curPath);$("pick").classList.remove("show");renderLibs()}
function step2(){const ok=libs.filter(l=>l.name.trim()&&l.paths.length);if(!ok.length){$("m3").innerHTML='<span class="bad">Add at least one library with a folder.</span>';return}$("m3").innerHTML="";stepOn(3)}
async function save(){$("m4").innerHTML="Saving...";try{await post("/api/setup/save");
 $("m4").innerHTML='<span class="ok">All set! Starting Plex Library Builder... (about 20 seconds)</span>';
 setTimeout(()=>{const t=setInterval(async()=>{try{const r=await fetch("/api/config",{cache:"no-store"});if(r.ok){clearInterval(t);location.href="/"}}catch(e){}},2000)},4000)}
 catch(e){$("m4").innerHTML=`<span class="bad">${esc(e.message)}</span>`}}
</script></body></html>"""


# --------------------------------------------------------------------------
# Start
# --------------------------------------------------------------------------

def main():
    global CFG
    if is_hidden():
        log = open(LOG_PATH, "a", encoding="utf-8", buffering=1)
        sys.stdout = sys.stderr = log
        print(f"\n==== {time.strftime('%Y-%m-%d %H:%M:%S')} starting in background ====")
    if not os.path.exists(CONFIG_PATH):
        return run_setup()
    CFG = load_config()
    if is_hidden():  # after a self-restart the old copy may still be letting go of the port
        for _ in range(20):
            if not port_in_use(CFG["listen_port"]):
                break
            time.sleep(1)
    if port_in_use(CFG["listen_port"]):
        print(f"Plex Library Builder is already running. Open http://localhost:{CFG['listen_port']}")
        if not is_hidden() and "--console" not in sys.argv:
            print("(To restart it, run stop.bat first.)")
        return
    print(f"Plex Library Builder version {current_version()}")
    startup_update()
    port = CFG["listen_port"]
    if IS_WINDOWS and not is_hidden() and "--console" not in sys.argv:
        try:
            path = install_autostart()
            launch_background()
            print("\n✓ Plex Library Builder is now running in the background, and will start by itself with Windows.")
            print(f"  Open http://localhost:{port} here, or http://<this-PC's-IP>:{port} from your other PC.")
            print("  You can close this window. To stop it, run stop.bat. Log: app.log")
            return
        except Exception as ex:
            print(f"Couldn't switch to background mode ({ex}); running in this window instead.")
    print(f"\nOpen http://localhost:{port} on this PC, or http://<this-PC's-IP>:{port} from your other computer.")
    print("Close this window to stop the app.\n")
    from waitress import serve  # production-grade server that works well on Windows

    threading.Thread(target=_pinned_loop, daemon=True).start()

    serve(app, host=CFG["listen_host"], port=port, threads=8)


try:
    import webget  # the web page, direct downloads and qBittorrent
    webget.register(sys.modules[__name__])
except ImportError as ex:
    print(f"Downloads unavailable: {ex}")


if __name__ == "__main__":
    main()
