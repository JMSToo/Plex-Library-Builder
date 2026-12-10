"""
Seedbox Picker
--------------
A small web app that runs on the Plex PC. Open it from any browser on your home
network, browse your seedbox over FTPS (or SFTP), tick the files or folders you want, pick
a Plex library, and it copies ONLY those items into that library folder.

Safety rules built in:
  * It never deletes or changes anything on the seedbox (it only lists folders and downloads).
  * It never overwrites or deletes anything on the Plex PC. If the destination
    already exists, that item is skipped and reported.
  * Downloads go to a ".partial" file first and are renamed only when complete,
    so Plex never sees half-copied files.
"""

import json
import os
import posixpath
import shutil
import stat
import sys
import threading
import time
import uuid
import getpass
import io
import zipfile
import base64
import urllib.parse
import urllib.request
import urllib.error

import calendar
import ftplib
import ssl

from flask import Flask, jsonify, request, Response, abort

APP_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(APP_DIR, "config.json")
DEFAULT_UPDATE_SOURCE = "github:mcmahaaj/seedbox-picker"
KEYRING_SERVICE = "seedbox-picker"

# --------------------------------------------------------------------------
# Config and password
# --------------------------------------------------------------------------


def load_config():
    if not os.path.exists(CONFIG_PATH):
        sys.exit(
            f"config.json not found next to this script ({CONFIG_PATH}).\n"
            "Copy config.example.json to config.json and fill it in."
        )
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    s = cfg["seedbox"]
    s["remote_root"] = posixpath.normpath(s.get("remote_root") or "/") or "/"
    cfg.setdefault("listen_host", "0.0.0.0")
    cfg.setdefault("listen_port", 8765)
    cfg.setdefault("access_pin", "")
    cfg.setdefault("plex", {})
    s.setdefault("downloads_dir", s["remote_root"])
    s.setdefault("watch_dir", "")
    cfg.setdefault("rutorrent", {})
    cfg.setdefault("prowlarr", {})
    cfg.setdefault("update_source", DEFAULT_UPDATE_SOURCE)
    s.setdefault("home", "/home/user")
    s.setdefault("seedbox_base", "/files/AMDownloads")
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


def get_password(cfg, reset=False, account=None, label="Seedbox"):
    """Password is kept in Windows Credential Manager (via keyring), never in config."""
    if account is None:
        account = f"{cfg['seedbox']['username']}@{cfg['seedbox']['host']}"
    try:
        import keyring
    except ImportError:
        keyring = None
    if keyring and not reset:
        pw = keyring.get_password(KEYRING_SERVICE, account)
        if pw:
            return pw
    if is_hidden():
        print(f"No saved {label} password; run start.bat once to enter it.")
        sys.exit(1)
    pw = getpass.getpass(f"{label} password for {account} (input hidden): ")
    if keyring:
        keyring.set_password(KEYRING_SERVICE, account, pw)
        print("Saved in Windows Credential Manager. Run with --reset-password to change it.")
    return pw


CFG = None
PASSWORD = None
RUTORRENT_PASSWORD = None

# --------------------------------------------------------------------------
# Seedbox connection (read-only: list folders and download files)
# Supports "ftps" (FTP over explicit TLS, what FileZilla uses for Seedboxes.cc)
# and "sftp".
# --------------------------------------------------------------------------


class _ReusingFTP_TLS(ftplib.FTP_TLS):
    """Many seedbox FTP servers require the data connection to reuse the
    control connection's TLS session. Python's ftplib doesn't do that by default."""

    def ntransfercmd(self, cmd, rest=None):
        conn, size = ftplib.FTP.ntransfercmd(self, cmd, rest)
        if self._prot_p:
            conn = self.context.wrap_socket(conn, server_hostname=self.host, session=self.sock.session)
        return conn, size


class FTPSRemote:
    def __init__(self):
        s = CFG["seedbox"]
        ctx = ssl.create_default_context()
        if s.get("allow_untrusted_certificate"):
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        self.ftp = _ReusingFTP_TLS(context=ctx, timeout=60)
        self.ftp.connect(s["host"], int(s.get("port") or 21))
        self.ftp.login(s["username"], PASSWORD)
        self.ftp.prot_p()
        self._mlsd = True

    def list(self, path):
        out = []
        if self._mlsd:
            try:
                for name, facts in self.ftp.mlsd(path, facts=["type", "size", "modify"]):
                    t = facts.get("type", "")
                    if t in ("cdir", "pdir") or name in (".", ".."):
                        continue
                    mtime = None
                    if facts.get("modify"):
                        try:
                            mtime = calendar.timegm(time.strptime(facts["modify"][:14], "%Y%m%d%H%M%S"))
                        except ValueError:
                            pass
                    out.append(dict(name=name, path=posixpath.join(path, name), dir=(t == "dir"),
                                    size=int(facts.get("size") or 0), mtime=mtime))
                return out
            except ftplib.error_perm as ex:
                if not str(ex).startswith("500"):
                    raise
                self._mlsd = False
        # Fallback: parse a Unix-style LIST
        lines = []
        self.ftp.retrlines("LIST -a " + path, lines.append)
        for line in lines:
            parts = line.split(None, 8)
            if len(parts) < 9 or parts[8] in (".", ".."):
                continue
            out.append(dict(name=parts[8], path=posixpath.join(path, parts[8]), dir=line.startswith("d"),
                            size=int(parts[4]) if parts[4].isdigit() else 0, mtime=None))
        return out

    def download(self, remote, local, callback):
        done = [0]
        with open(local, "wb") as f:
            def write(chunk):
                f.write(chunk)
                done[0] += len(chunk)
                callback(done[0])
            self.ftp.retrbinary("RETR " + remote, write, blocksize=1024 * 1024)

    def upload(self, data, remote):
        self.ftp.storbinary("STOR " + remote, io.BytesIO(data))

    def close(self):
        try:
            self.ftp.quit()
        except Exception:
            try:
                self.ftp.close()
            except Exception:
                pass


class SFTPRemote:
    def __init__(self):
        import paramiko
        s = CFG["seedbox"]
        self.t = paramiko.Transport((s["host"], int(s.get("port") or 22)))
        self.t.set_keepalive(30)
        self.t.connect(username=s["username"], password=PASSWORD)
        self.sftp = paramiko.SFTPClient.from_transport(self.t)

    def list(self, path):
        return [dict(name=e.filename, path=posixpath.join(path, e.filename), dir=stat.S_ISDIR(e.st_mode),
                     size=e.st_size or 0, mtime=e.st_mtime)
                for e in self.sftp.listdir_attr(path) if e.filename not in (".", "..")]

    def download(self, remote, local, callback):
        self.sftp.get(remote, local, callback=lambda d, _t: callback(d))

    def upload(self, data, remote):
        self.sftp.putfo(io.BytesIO(data), remote)

    def close(self):
        self.t.close()


def connect():
    proto = CFG["seedbox"].get("protocol", "ftps").lower()
    return SFTPRemote() if proto == "sftp" else FTPSRemote()


def safe_remote(path):
    """Resolve a remote path and make sure it stays inside remote_root."""
    root = CFG["seedbox"]["remote_root"]
    path = path or root
    if not path.startswith("/"):
        path = posixpath.join(root, path)
    p = posixpath.normpath(path)
    if p != root and not p.startswith(root.rstrip("/") + "/"):
        abort(400, "Path is outside the seedbox folder set in config.json")
    return p


def safe_local_name(name):
    bad = '<>:"/\\|?*'
    cleaned = "".join("_" if c in bad or ord(c) < 32 else c for c in name).strip().rstrip(".")
    if cleaned in ("", ".", ".."):
        abort(400, f"Unsafe name: {name!r}")
    return cleaned


def info(remote, path):
    """Look up one item by listing its parent folder."""
    parent, name = posixpath.split(path)
    for e in remote.list(parent):
        if e["name"] == name:
            return e
    raise FileNotFoundError(f"Not found on seedbox: {path}")


def walk_size(remote, entry):
    if not entry["dir"]:
        return entry["size"]
    return sum(walk_size(remote, e) for e in remote.list(entry["path"]))


# --------------------------------------------------------------------------
# Copy jobs
# --------------------------------------------------------------------------

JOBS = {}
JOBS_LOCK = threading.Lock()
COPY_LOCK = threading.Lock()  # one copy at a time keeps the seedbox and disk happy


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


def download_file(remote, job, entry, local):
    if os.path.exists(local):
        log(job, f"SKIPPED (already exists, not overwritten): {local}")
        job["bytes_done"] += entry["size"]
        return False
    partial = local + ".partial"
    if os.path.exists(partial):
        os.remove(partial)  # leftover from an interrupted run of this tool
    job["current"] = entry["name"]
    base_done = job["bytes_done"]

    def progress(done):
        job["bytes_done"] = base_done + done

    try:
        remote.download(entry["path"], partial, progress)
    except BaseException:
        if os.path.exists(partial):
            os.remove(partial)
        raise
    if os.path.exists(local):  # something appeared while copying: keep the existing one
        os.remove(partial)
        log(job, f"SKIPPED (appeared during copy, kept existing): {local}")
        return False
    os.rename(partial, local)  # os.rename never overwrites on Windows
    log(job, f"Copied: {local}")
    return True


def download_tree(remote, job, entry, local_dir):
    target = os.path.join(local_dir, safe_local_name(entry["name"]))
    if not entry["dir"]:
        return download_file(remote, job, entry, target)
    os.makedirs(target, exist_ok=True)
    copied = False
    for e in sorted(remote.list(entry["path"]), key=lambda a: a["name"]):
        copied |= bool(download_tree(remote, job, e, target))
    return copied


def plex_refresh(job, library):
    plex = CFG.get("plex") or {}
    section = CFG["libraries"][library].get("plex_section_id")
    if not (plex.get("url") and plex.get("token") and section):
        log(job, "Plex scan not configured; Plex will pick up the files on its next scan.")
        return
    url = f"{plex['url'].rstrip('/')}/library/sections/{section}/refresh"
    req = urllib.request.Request(url, headers={"X-Plex-Token": plex["token"]})
    try:
        urllib.request.urlopen(req, timeout=15).read()
        log(job, f"Asked Plex to rescan the {library} library.")
    except Exception as ex:
        log(job, f"Could not trigger Plex scan ({ex}). Files are copied; scan manually in Plex.")


def run_job(job):
    with COPY_LOCK:
        job["status"] = "running"
        dest = real_path(job["dest"])
        remote = None
        try:
            remote = connect()
            entries = [info(remote, p) for p in job["items"]]
            job["bytes_total"] = sum(walk_size(remote, e) for e in entries)
            os.makedirs(dest, exist_ok=True)
            free = shutil.disk_usage(dest).free
            if free < job["bytes_total"] + 1024 ** 3:  # keep at least 1 GB spare
                raise RuntimeError(f"Not enough free space in {dest}: need {human(job['bytes_total'])}, "
                                   f"have {human(free)} (keeping 1 GB spare). Nothing was copied.")
            log(job, f"Copying {len(entries)} item(s), {human(job['bytes_total'])}, into {dest}")
            any_copied = False
            for e in entries:
                any_copied |= bool(download_tree(remote, job, e, dest))
            job["current"] = ""
            if any_copied:
                plex_refresh(job, job["library"])
            job["status"] = "done"
            log(job, "Finished.")
        except Exception as ex:
            job["status"] = "error"
            log(job, f"ERROR: {ex}")
        finally:
            job["finished"] = time.time()
            if remote:
                remote.close()


def human(n):
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{n} B"
        n /= 1024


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
        root=CFG["seedbox"]["remote_root"],
        start=CFG["seedbox"]["downloads_dir"],
        can_add=bool(CFG["seedbox"]["watch_dir"] or (CFG.get("rutorrent") or {}).get("url")),
        libraries=[{"name": n, "folders": [folder_info(p) for p in lib["paths"]]}
                   for n, lib in CFG["libraries"].items()],
        pin_required=bool(CFG.get("access_pin")),
    )


@app.get("/api/list")
def api_list():
    path = safe_remote(request.args.get("path", ""))
    remote = connect()
    try:
        entries = [e for e in remote.list(path) if not e["name"].startswith(".")]
        entries.sort(key=lambda x: x["mtime"] or 0, reverse=True)
        return jsonify(path=path, entries=entries)
    finally:
        remote.close()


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


@app.get("/api/subfolders")
def api_subfolders():
    library, folder = request.args.get("library"), request.args.get("folder")
    base = real_path(resolve_dest(library, folder, ""))
    names = sorted((e.name for e in os.scandir(base) if e.is_dir()), key=str.lower)
    return jsonify(folders=names)


@app.get("/api/check")
def api_check():
    """Before copying: which picked items already exist in the chosen destination?"""
    library = request.args.get("library")
    dest = resolve_dest(library, request.args.get("folder"), request.args.get("subfolder"))
    out = []
    for p in request.args.getlist("path"):
        p = safe_remote(p)
        target = os.path.join(dest, safe_local_name(posixpath.basename(p)))
        out.append({"path": p, "exists": os.path.exists(target), "target": target})
    return jsonify(items=out, dest=dest, free=folder_info(request.args.get("folder"))["free"])


@app.post("/api/copy")
def api_copy():
    body = request.get_json(force=True)
    library = body.get("library")
    dest = resolve_dest(library, body.get("folder"), body.get("subfolder"))
    items = [safe_remote(p) for p in body.get("paths", [])]
    if not items:
        abort(400, "Nothing picked")
    torrents, _ = rutorrent_list()
    unfinished = {t["name"] for t in (torrents or []) if not t["complete"]}
    busy = [p for p in items if posixpath.basename(p) in unfinished]
    if busy:
        abort(400, "Still downloading on the seedbox: " + ", ".join(posixpath.basename(p) for p in busy))
    job = new_job(items, library, dest)
    threading.Thread(target=run_job, args=(job,), daemon=True).start()
    return jsonify(job_id=job["id"])


@app.get("/api/jobs")
def api_jobs():
    with JOBS_LOCK:
        jobs = sorted(JOBS.values(), key=lambda j: j["started"], reverse=True)[:20]
        return jsonify(jobs=jobs)


# --------------------------------------------------------------------------
# Adding torrents and watching their progress
# --------------------------------------------------------------------------

MAX_TORRENT_BYTES = 10 * 1024 * 1024


@app.post("/api/add_torrent")
def api_add_torrent():
    """Send dropped .torrent files to the seedbox (into the chosen library's seedbox
    folder via ruTorrent if set, otherwise the watch folder). Never overwrites."""
    files = request.files.getlist("torrents")
    if not files:
        abort(400, "No files received")
    library = request.form.get("library")
    results = []
    for f in files:
        name = safe_local_name(os.path.basename(f.filename or ""))
        data = f.read(MAX_TORRENT_BYTES + 1)
        if not name.lower().endswith(".torrent"):
            results.append({"name": name, "ok": False, "msg": "Not a .torrent file"})
        elif not looks_like_torrent(data):
            results.append({"name": name, "ok": False, "msg": "Doesn't look like a valid .torrent"})
        else:
            try:
                ok, msg = send_torrent(name, data, library)
            except Exception as ex:
                ok, msg = False, f"ruTorrent didn't take it: {ex}"
            results.append({"name": name, "ok": ok, "msg": msg})
            if ok:
                print(f"Added torrent to seedbox: {name} ({msg})")
    return jsonify(results=results)


_TORRENT_CACHE = {"at": 0, "data": None}


def rutorrent_list():
    """Ask ruTorrent (httprpc plugin) for the torrent list. Returns (torrents, error)."""
    rt = CFG.get("rutorrent") or {}
    if not rt.get("url"):
        return None, "ruTorrent not configured"
    if time.time() - _TORRENT_CACHE["at"] < 3 and _TORRENT_CACHE["data"] is not None:
        return _TORRENT_CACHE["data"], None
    user = rt.get("username") or CFG["seedbox"]["username"]
    pw = RUTORRENT_PASSWORD or PASSWORD
    url = rt["url"].rstrip("/") + "/plugins/httprpc/action.php"
    req = urllib.request.Request(url, data=b"mode=list", method="POST", headers={
        "Content-Type": "application/x-www-form-urlencoded",
        "Authorization": "Basic " + base64.b64encode(f"{user}:{pw}".encode()).decode(),
    })
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            raw = json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as ex:
        return None, f"ruTorrent said {ex.code} {ex.reason}" + (" (login not accepted)" if ex.code in (401, 403) else "")
    except Exception as ex:
        return None, f"Could not reach ruTorrent: {ex}"
    out = []
    items = (raw.get("t") or {}) if isinstance(raw, dict) else {}
    for h, f in items.items():
        try:
            size, done = int(f[5]), int(f[8])
            left = int(f[19]) if len(f) > 19 and str(f[19]).isdigit() else max(size - done, 0)
            chunks_done = int(f[6]) if str(f[6]).isdigit() else -1
            chunks_all = int(f[7]) if str(f[7]).isdigit() else -2
            out.append({
                "hash": h, "name": f[4], "size": size, "done": size - left,
                "pct": round(100.0 * (size - left) / size, 1) if size else 0,
                "complete": size > 0 and (left == 0 or chunks_done == chunks_all),
                "left": left,
                "active": f[3] == "1",
                "down_rate": int(f[12]) if str(f[12]).isdigit() else 0,
            })
        except (IndexError, ValueError, TypeError):
            continue
    out.sort(key=lambda t: (t["complete"], t["name"].lower()))
    _TORRENT_CACHE.update(at=time.time(), data=out)
    return out, None


@app.get("/api/torrents")
def api_torrents():
    torrents, err = rutorrent_list()
    waiting = []
    watch = CFG["seedbox"]["watch_dir"]
    if watch:
        try:
            remote = connect()
            try:
                waiting = [e["name"] for e in remote.list(safe_remote(watch))
                           if e["name"].lower().endswith(".torrent")]
            finally:
                remote.close()
        except Exception:
            pass
    return jsonify(available=torrents is not None, error=err, torrents=torrents or [], waiting=waiting)


# --------------------------------------------------------------------------
# Tracker search through Prowlarr (runs on your main PC, behind its VPN),
# and "Get": send to seedbox + auto-copy to Plex when finished.
# --------------------------------------------------------------------------

AUTO_PATH = os.path.join(APP_DIR, "autocopy.json")
AUTO_LOCK = threading.Lock()
AUTO_INTERVAL = 30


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


def rutorrent_auth_header():
    rt = CFG.get("rutorrent") or {}
    user = rt.get("username") or CFG["seedbox"]["username"]
    pw = RUTORRENT_PASSWORD or PASSWORD
    return "Basic " + base64.b64encode(f"{user}:{pw}".encode()).decode()


LIB_KEYWORDS = {"movie": ["movie", "film"], "tv": ["tv", "show", "series"], "anime": ["anime"],
                "audio": ["audiobook", "audio", "book"], "music": ["music"]}


def library_kind(name):
    n = name.lower()
    for kind in ("anime", "audio", "music", "tv", "movie"):
        if any(k in n for k in LIB_KEYWORDS[kind]):
            return kind
    return None


def auto_map_seedbox_dirs():
    """For libraries with no seedbox folder yet, pick the matching existing subfolder
    of seedbox_base (e.g. /files/AMDownloads/Movies). Never creates folders."""
    base = (CFG["seedbox"].get("seedbox_base") or "").strip()
    todo = [n for n, l in CFG["libraries"].items() if not l.get("seedbox_dir")]
    if not base or not todo:
        return {}
    remote = connect()
    try:
        subs = [e for e in remote.list(safe_remote(base)) if e["dir"]]
    finally:
        remote.close()
    found = {}
    for n in todo:
        kind = library_kind(n)
        if not kind:
            continue
        exact = [e for e in subs if e["name"].lower() == n.lower()]
        # only plain folder names like "Movies" or "TV-Shows", never a download such as Some.Movie.2024.1080p
        plain = [e for e in subs if len(e["name"]) <= 24 and "." not in e["name"] and not any(c.isdigit() for c in e["name"])]
        match = exact or [e for e in plain if library_kind(e["name"]) == kind]
        if len(match) >= 1:
            found[n] = match[0]["path"]
    if found:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            raw = json.load(f)
        for n, p in found.items():
            raw["libraries"][n]["seedbox_dir"] = p
            CFG["libraries"][n]["seedbox_dir"] = p
        with open(CONFIG_PATH + ".tmp", "w", encoding="utf-8") as f:
            json.dump(raw, f, indent=2)
        os.replace(CONFIG_PATH + ".tmp", CONFIG_PATH)
    return found


@app.get("/api/seedbox_folders")
def api_seedbox_folders():
    base = CFG["seedbox"].get("seedbox_base") or CFG["seedbox"]["downloads_dir"]
    remote = connect()
    try:
        subs = sorted(e["path"] for e in remote.list(safe_remote(base)) if e["dir"])
    finally:
        remote.close()
    return jsonify(base=base, folders=subs)


def add_via_rutorrent(filename, data, ftp_dir, label):
    """Add a torrent through ruTorrent so it saves into a chosen folder.
    ftp_dir is the folder as seen over FTP (e.g. /files/AMDownloads/Movies)."""
    rt = CFG.get("rutorrent") or {}
    home = (CFG["seedbox"].get("home") or "").rstrip("/")
    abs_dir = home + "/" + ftp_dir.strip("/")
    boundary = "----seedboxpicker" + uuid.uuid4().hex
    parts = []
    fields = (("dir_edit", abs_dir), ("label", label or "")) if ftp_dir else (("label", label or ""),)
    for k, v in fields:
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
    parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="torrent_file"; filename="{filename}"\r\n'
                 f'Content-Type: application/x-bittorrent\r\n\r\n'.encode() + data + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    req = urllib.request.Request(rt["url"].rstrip("/") + "/php/addtorrent.php?json=1", data=b"".join(parts), method="POST",
                                 headers={"Content-Type": f"multipart/form-data; boundary={boundary}",
                                          "Authorization": rutorrent_auth_header()})
    with urllib.request.urlopen(req, timeout=60) as r:
        body = r.read().decode("utf-8", "replace").lower()
    if "fail" in body or "error" in body:
        raise RuntimeError("ruTorrent refused the torrent")
    return abs_dir


def send_torrent(filename, data, library=None):
    """Send a .torrent to the seedbox. If the library has a seedbox download folder
    and ruTorrent is set up, add it there via ruTorrent; otherwise use the watch folder."""
    lib = CFG["libraries"].get(library or "") or {}
    sdir = (lib.get("seedbox_dir") or "").strip()
    if sdir and (CFG.get("rutorrent") or {}).get("url") and CFG["seedbox"].get("home"):
        where = add_via_rutorrent(filename, data, safe_remote(sdir), library)
        return True, f"Sent to seedbox → {sdir}"
    if not CFG["seedbox"].get("watch_dir") and (CFG.get("rutorrent") or {}).get("url"):
        add_via_rutorrent(filename, data, "", library)  # ruTorrent's own default folder
        return True, "Sent to seedbox"
    return send_torrent_to_seedbox(filename, data)


def send_torrent_to_seedbox(filename, data):
    """Upload one .torrent into the watch folder. Never replaces an existing file."""
    if not CFG["seedbox"].get("watch_dir"):
        return False, "No watch folder or seedbox download folder set (see ⚙ Settings)"
    watch = safe_remote(CFG["seedbox"]["watch_dir"])
    remote = connect()
    try:
        existing = {e["name"] for e in remote.list(watch)}
        if filename in existing:
            return False, "Already waiting in the watch folder (not replaced)"
        remote.upload(data, posixpath.join(watch, filename))
        return True, "Sent to seedbox"
    finally:
        remote.close()


def prowlarr_cfg():
    p = CFG.get("prowlarr") or {}
    if not (p.get("url") and p.get("api_key")):
        abort(400, "Search isn't set up yet: add your Prowlarr url and api_key to config.json (see README).")
    return p["url"].rstrip("/"), p["api_key"]


def prowlarr_get(url, key, timeout=60):
    req = urllib.request.Request(url, headers={"X-Api-Key": key, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read(), r.headers


@app.get("/api/search_enabled")
def api_search_enabled():
    p = CFG.get("prowlarr") or {}
    return jsonify(enabled=bool(p.get("url") and p.get("api_key")))


@app.get("/api/search")
def api_search():
    base, key = prowlarr_cfg()
    q = (request.args.get("q") or "").strip()
    if not q:
        abort(400, "Type something to search for")
    cat = request.args.get("cat", "")
    params = [("query", q), ("type", "search"), ("limit", "100")]
    for c in {"movies": ["2000"], "tv": ["5000"], "audio": ["3000", "7000"]}.get(cat, []):
        params.append(("categories", c))
    url = f"{base}/api/v1/search?{urllib.parse.urlencode(params)}"
    try:
        raw, _ = prowlarr_get(url, key, timeout=90)
    except urllib.error.HTTPError as ex:
        abort(502, f"Prowlarr said {ex.code} {ex.reason}" + (" (check api_key)" if ex.code == 401 else ""))
    except Exception as ex:
        abort(502, f"Could not reach Prowlarr at {base} ({ex}). Is it running on your main PC?")
    out = []
    for r in json.loads(raw):
        if r.get("protocol") not in (None, "torrent") or not r.get("downloadUrl"):
            continue
        out.append({
            "title": r.get("title", ""),
            "indexer": r.get("indexer", ""),
            "size": r.get("size") or 0,
            "seeders": r.get("seeders") or 0,
            "leechers": r.get("leechers") or 0,
            "date": r.get("publishDate", ""),
            "cats": [c.get("name", "") for c in (r.get("categories") or [])][:2],
            "url": r["downloadUrl"],
            "info": r.get("infoUrl") or "",
        })
    out.sort(key=lambda x: x["seeders"], reverse=True)
    return jsonify(results=out)


def load_auto():
    if os.path.exists(AUTO_PATH):
        with open(AUTO_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    return []


def save_auto(items):
    tmp = AUTO_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(items, f, indent=1)
    os.replace(tmp, AUTO_PATH)


@app.post("/api/grab")
def api_grab():
    """Fetch the .torrent through Prowlarr, send it to the seedbox, and remember
    where it should be copied once it finishes."""
    base, key = prowlarr_cfg()
    body = request.get_json(force=True)
    url = body.get("url", "")
    if not url.startswith(base + "/"):
        abort(400, "Download link doesn't come from your Prowlarr")
    if not CFG["seedbox"]["watch_dir"]:
        abort(400, "No watch_dir set in config.json")
    library = body.get("library")
    dest = resolve_dest(library, body.get("folder"), body.get("subfolder"))
    try:
        data, _ = prowlarr_get(url, key)
    except Exception as ex:
        abort(502, f"Couldn't fetch the .torrent through Prowlarr: {ex}")
    if not looks_like_torrent(data):
        abort(502, "Prowlarr didn't return a .torrent file (magnet-only results aren't supported).")
    name = torrent_name(data) or body.get("title") or "download"
    try:
        ok, msg = send_torrent(safe_local_name(name)[:150] + ".torrent", data, library)
    except Exception as ex:
        abort(502, f"Couldn't add the torrent through ruTorrent ({ex}). Nothing was sent.")
    if not ok:
        abort(409, msg)
    with AUTO_LOCK:
        items = load_auto()
        items.append({"id": uuid.uuid4().hex[:8], "name": name, "title": body.get("title", name),
                      "library": library, "folder": body.get("folder"), "dest": dest, "status": "downloading",
                      "added": time.time(), "job": None, "note": ""})
        save_auto(items)
    print(f"Grabbed: {name} -> auto-copy to {dest} when finished")
    return jsonify(ok=True, name=name, dest=dest)


@app.get("/api/auto")
def api_auto():
    with AUTO_LOCK:
        items = load_auto()
    torrents, _ = rutorrent_list()
    by_name = {t["name"]: t for t in (torrents or [])}
    for it in items:
        t = by_name.get(it["name"])
        it["pct"] = t["pct"] if t else None
        it["size"] = t["size"] if t else None
        it["down_rate"] = t["down_rate"] if t else 0
        job = JOBS.get(it.get("job") or "")
        if job:
            it["copy_pct"] = round(100.0 * job["bytes_done"] / job["bytes_total"], 1) if job["bytes_total"] else 0
            it["copy_current"] = job["current"]
    cutoff = time.time() - 7 * 86400
    return jsonify(items=[i for i in items if i["status"] in ("downloading", "copying") or i["added"] > cutoff][::-1])


@app.post("/api/auto/cancel")
def api_auto_cancel():
    """Stop waiting to auto-copy (doesn't touch the seedbox or the torrent)."""
    aid = (request.get_json(force=True) or {}).get("id")
    with AUTO_LOCK:
        items = load_auto()
        for it in items:
            if it["id"] == aid and it["status"] == "downloading":
                it["status"] = "cancelled"
        save_auto(items)
    return jsonify(ok=True)


def find_on_seedbox(remote, name, max_depth=4):
    """Look for a finished download by name under downloads_dir, including label
    folders such as files/AMDownloads/Movies. Breadth-first, folders only."""
    root = CFG["seedbox"]["downloads_dir"]
    level = [root]
    for _ in range(max_depth):
        nxt = []
        for d in level:
            try:
                entries = remote.list(d)
            except Exception:
                continue
            for e in entries:
                if e["name"] == name:
                    return e["path"]
                if e["dir"] and not e["name"].startswith("."):
                    nxt.append(e["path"])
        level = nxt[:400]
    return None


def auto_step(it, by_name):
    """Move one auto-copy item forward, and always say in its note what it is waiting on."""
    if it["status"] == "copying":
        job = JOBS.get(it["job"])
        if job is None or job["status"] in ("done", "error"):
            it["status"] = "copied" if job and job["status"] == "done" else "error"
            it["note"] = job["log"][-1] if job and job["log"] else "Copy was interrupted (app restarted?)"
        return
    t = by_name.get(it["name"])
    if t is None:
        it["note"] = "Not in ruTorrent's list right now; will keep checking."
        return
    if not t["complete"]:
        it["note"] = f"Waiting for the seedbox to finish ({human(t.get('left', 0))} left)."
        return
    dest_dir = it.get("folder") or it["dest"]
    if not os.path.isdir(real_path(dest_dir)):
        it["note"] = (f"Downloaded, but this PC can't reach {dest_dir} right now. Open that drive in File "
                      f"Explorer (or cancel this and copy it by hand); it will start by itself.")
        return
    remote = connect()
    try:
        path = find_on_seedbox(remote, it["name"])
    finally:
        remote.close()
    if not path:
        it["misses"] = it.get("misses", 0) + 1
        it["note"] = f"Finished, but not found on the seedbox yet (check {it['misses']}); will keep looking."
        if it["misses"] >= 20:
            it["status"] = "error"
            it["note"] = f"Finished, but couldn't find {it['name']} under {CFG['seedbox']['downloads_dir']}. Copy it by hand."
        return
    it["seedbox_path"] = path
    job = new_job([path], it["library"], it["dest"])
    threading.Thread(target=run_job, args=(job,), daemon=True).start()
    it["status"], it["job"], it["note"] = "copying", job["id"], ""
    print(f"Auto-copy started: {it['name']} -> {it['dest']}")


def auto_copy_loop():
    """Every 30s: if a grabbed torrent has finished, copy just that item to its destination."""
    while True:
        time.sleep(AUTO_INTERVAL)
        try:
            with AUTO_LOCK:
                items = load_auto()
            waiting = [i for i in items if i["status"] in ("downloading", "copying")]
            if not waiting:
                continue
            torrents, err = rutorrent_list()
            if torrents is None:
                continue
            by_name = {t["name"]: t for t in torrents}
            changed = False
            for it in waiting:
                before = (it["status"], it.get("note"))
                try:
                    auto_step(it, by_name)
                except Exception as ex:
                    it["note"] = f"Will retry: {ex}"
                    print(f"[auto-copy] {it['name']}: {ex}")
                changed |= before != (it["status"], it.get("note"))
            if changed:
                with AUTO_LOCK:
                    current = {i["id"]: i for i in load_auto()}
                    for it in waiting:
                        if it["id"] in current and current[it["id"]]["status"] != "cancelled":
                            current[it["id"]] = it
                    save_auto(list(current.values()))
        except Exception as ex:
            print(f"[auto-copy] {ex}")


# --------------------------------------------------------------------------
# Self-update. Only replaces the app's own files; never config.json,
# autocopy.json, start.bat or the saved password.
# update_source in config.json is either "github:owner/repo" or a folder path
# (e.g. a shared folder like \\MAINPC\seedbox-picker).
# --------------------------------------------------------------------------

UPDATE_FILES = ["seedbox_picker.py", "requirements.txt", "README.md", "config.example.json", "VERSION",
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
        vtxt = _http_get(f"https://raw.githubusercontent.com/{repo}/{branch}/VERSION").decode().strip()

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
    return jsonify(check_update())


@app.post("/api/update/apply")
def api_update_apply():
    if any(j["status"] in ("queued", "running") for j in JOBS.values()):
        abort(409, "A copy is running. Update when it finishes.")
    latest, fetch = update_latest()
    if latest is None:
        abort(400, "No update_source in config.json")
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
                        "Seedbox Picker.vbs")


def install_autostart():
    """Start hidden with Windows (a small script in your Startup folder)."""
    vbs = ('Set sh = CreateObject("WScript.Shell")\r\n'
           f'sh.CurrentDirectory = "{APP_DIR}"\r\n'
           f'sh.Run """{pythonw_path()}"" ""{os.path.join(APP_DIR, "seedbox_picker.py")}"" --background", 0, False\r\n')
    path = startup_vbs_path()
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
# Settings editable from the page (search + updates), saved into config.json
# --------------------------------------------------------------------------

@app.get("/api/settings")
def api_settings_get():
    p = CFG.get("prowlarr") or {}
    guess = request.remote_addr if request.remote_addr not in ("127.0.0.1", "::1") else "MAIN-PC-IP"
    return jsonify(prowlarr_url=p.get("url") or f"http://{guess}:9696", has_key=bool(p.get("api_key")),
                   update_source=CFG.get("update_source") or "",
                   seedbox_dirs={n: l.get("seedbox_dir", "") for n, l in CFG["libraries"].items()})


@app.post("/api/settings")
def api_settings_set():
    body = request.get_json(force=True) or {}
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        raw = json.load(f)
    raw.setdefault("prowlarr", {})
    url = (body.get("prowlarr_url") or "").strip().rstrip("/")
    if url and not url.startswith(("http://", "https://")):
        abort(400, "Prowlarr address must start with http://")
    if "prowlarr_url" in body:
        raw["prowlarr"]["url"] = url
    url = raw["prowlarr"].get("url", "")
    if body.get("prowlarr_api_key"):
        raw["prowlarr"]["api_key"] = body["prowlarr_api_key"].strip()
    if "update_source" in body:
        raw["update_source"] = (body.get("update_source") or "").strip()
    dirs = body.get("seedbox_dirs") or {}
    if dirs:
        remote = connect()
        try:
            for name, d in dirs.items():
                if name not in raw.get("libraries", {}):
                    continue
                d = (d or "").strip()
                if d:
                    d = "/" + d.strip("/")
                    try:
                        e = info(remote, safe_remote(d))
                        if not e["dir"]:
                            raise FileNotFoundError
                    except FileNotFoundError:
                        abort(400, f"{name}: folder {d} doesn't exist on the seedbox. Nothing was saved.")
                raw["libraries"][name]["seedbox_dir"] = d
                CFG["libraries"][name]["seedbox_dir"] = d
        finally:
            remote.close()
    shutil.copy2(CONFIG_PATH, CONFIG_PATH + ".bak")
    with open(CONFIG_PATH + ".tmp", "w", encoding="utf-8") as f:
        json.dump(raw, f, indent=2)
    os.replace(CONFIG_PATH + ".tmp", CONFIG_PATH)
    CFG["prowlarr"] = raw["prowlarr"]
    CFG["update_source"] = raw.get("update_source", "")
    result = {"ok": True}
    if url and raw["prowlarr"].get("api_key"):
        try:
            prowlarr_get(f"{url}/api/v1/indexer", raw["prowlarr"]["api_key"], timeout=10)
            result["prowlarr"] = "Connected to Prowlarr ✓"
        except Exception as ex:
            result["prowlarr"] = f"Saved, but couldn't reach Prowlarr yet: {ex}"
    return jsonify(result)


@app.get("/")
def index():
    return Response(PAGE, mimetype="text/html")


PAGE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Seedbox → Plex</title>
<style>
:root{--bg:#0b0e14;--panel:#121722;--panel2:#171d2b;--line:#232b3d;--txt:#e8ecf4;--mut:#8b95a8;
 --seed:#7c5cff;--seed2:#4cc9f0;--plex:#e5a00d;--plex2:#ffcd57;--ok:#3ddc97;--warn:#ff9f43}
*{box-sizing:border-box}
body{margin:0;font-family:"Segoe UI",system-ui,sans-serif;color:var(--txt);min-height:100vh;
 background:radial-gradient(1200px 600px at 0% 0%,#1d1640 0%,transparent 60%),radial-gradient(1000px 600px at 100% 0%,#3a2a08 0%,transparent 55%),var(--bg)}
.top{position:relative;display:flex;align-items:center;justify-content:center;gap:14px;padding:18px 20px 6px}
.top h1{margin:0;font-size:22px;letter-spacing:.5px}
.top h1 .s{background:linear-gradient(90deg,var(--seed),var(--seed2));-webkit-background-clip:text;color:transparent}
.top h1 .p{background:linear-gradient(90deg,var(--plex),var(--plex2));-webkit-background-clip:text;color:transparent}
.sub{text-align:center;color:var(--mut);font-size:13px;margin-bottom:12px}
.wrap{display:grid;grid-template-columns:minmax(0,1.25fr) 150px minmax(0,1fr);gap:0;padding:0 18px 24px;align-items:start}
@media (max-width:1000px){.wrap{grid-template-columns:1fr}.mid{flex-direction:row!important;height:auto!important;padding:14px 0!important}.pipe{width:100%!important;height:10px!important}}
.pane{background:var(--panel);border:1px solid var(--line);border-radius:18px;overflow:hidden;box-shadow:0 10px 40px rgba(0,0,0,.35)}
.pane.seed{border-top:3px solid var(--seed)}
.pane.plex{border-top:3px solid var(--plex)}
.ph{display:flex;align-items:center;gap:12px;padding:16px 18px;border-bottom:1px solid var(--line);background:var(--panel2)}
.ph .ic{font-size:30px;filter:drop-shadow(0 0 10px rgba(124,92,255,.6))}
.plex .ph .ic{filter:drop-shadow(0 0 10px rgba(229,160,13,.6))}
.ph h2{margin:0;font-size:18px}.ph .tag{font-size:12px;color:var(--mut)}
.ph .grow{flex:1}
.body{padding:14px 16px}
.btn{background:#253047;color:var(--txt);border:0;border-radius:10px;padding:8px 12px;font-size:13px;cursor:pointer}
.btn:hover{background:#2e3a56}
.muted{color:var(--mut);font-size:13px}
.warn{color:var(--warn)}.ok{color:var(--ok)}
/* drop zone */
#drop{border:2px dashed #3a3170;border-radius:14px;padding:14px;text-align:center;color:var(--mut);cursor:pointer;transition:.2s;margin-bottom:12px}
#drop:hover,#drop.over{border-color:var(--seed);color:var(--txt);background:rgba(124,92,255,.08);transform:scale(1.01)}
#drop b{color:var(--txt)}
/* downloading */
.dlh{font-size:13px;font-weight:600;margin:6px 0;color:var(--seed2)}
.tor{display:grid;grid-template-columns:110px 44px 1fr;gap:8px;align-items:center;font-size:13px;margin:5px 0}
.tor .nm{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.bar{height:8px;background:#222a3b;border-radius:6px;overflow:hidden}
.bar>div{height:100%;border-radius:6px;background:linear-gradient(90deg,var(--seed),var(--seed2));transition:width .6s}
.plex .bar>div,.job .bar>div{background:linear-gradient(90deg,var(--plex),var(--plex2))}
.link{cursor:pointer;color:var(--seed2);font-size:12px}
/* browser */
.crumbs{font-size:13px;margin:12px 0 6px;color:var(--mut)}
.crumbs span{cursor:pointer;color:var(--seed2)}
.list{max-height:56vh;overflow:auto;border:1px solid var(--line);border-radius:12px}
.row{display:grid;grid-template-columns:30px 1fr 80px 92px;gap:8px;align-items:center;padding:8px 10px;border-bottom:1px solid #1b2232;font-size:14px;transition:background .15s}
.row:hover{background:#161c2a}.row.sel{background:rgba(124,92,255,.14)}
.row .n{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.row .dir{cursor:pointer;color:#bfb2ff}
.row .sz{text-align:right;color:var(--mut);font-size:12px}
.row input{width:17px;height:17px;accent-color:var(--seed)}
.badge{font-size:11px;padding:2px 7px;border-radius:10px;margin-left:6px;background:#222a3b;color:var(--mut)}
.badge.done{background:rgba(61,220,151,.15);color:var(--ok)}
.badge.dl{background:rgba(76,201,240,.15);color:var(--seed2)}
/* middle */
.mid{display:flex;flex-direction:column;align-items:center;justify-content:center;gap:14px;height:70vh;padding:0 12px;position:sticky;top:10px}
.pipe{position:relative;width:10px;flex:1;max-height:260px;border-radius:10px;background:#1a2030;overflow:hidden}
.pipe::before{content:"";position:absolute;inset:0;background:linear-gradient(180deg,var(--seed),var(--plex));opacity:.25}
.pipe i{position:absolute;left:1px;width:8px;height:8px;border-radius:50%;background:#fff;box-shadow:0 0 10px #fff;opacity:0}
.flowing .pipe i{animation:drip 1.4s linear infinite}
.pipe i:nth-child(2){animation-delay:.35s!important}.pipe i:nth-child(3){animation-delay:.7s!important}.pipe i:nth-child(4){animation-delay:1.05s!important}
@keyframes drip{0%{top:-10px;opacity:0;background:var(--seed2)}15%{opacity:1}85%{opacity:1}100%{top:100%;opacity:0;background:var(--plex2)}}
@media (max-width:1000px){.pipe{max-height:none}.flowing .pipe i{animation:dripx 1.4s linear infinite}@keyframes dripx{0%{left:-10px;top:1px;opacity:0}15%{opacity:1}100%{left:100%;top:1px;opacity:0}}}
#go{width:130px;height:130px;border-radius:50%;border:0;cursor:pointer;color:#111;font-weight:800;font-size:15px;
 background:conic-gradient(from 200deg,var(--seed),var(--seed2),var(--plex2),var(--plex),var(--seed));box-shadow:0 0 0 6px #0b0e14,0 0 30px rgba(229,160,13,.35);transition:.2s;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:2px}
#go .inner{background:#0f131c;color:var(--txt);width:112px;height:112px;border-radius:50%;display:flex;flex-direction:column;align-items:center;justify-content:center}
#go .arrow{font-size:34px;line-height:1;background:linear-gradient(90deg,var(--seed2),var(--plex2));-webkit-background-clip:text;color:transparent}
#go small{color:var(--mut);font-weight:500;font-size:11px}
#go:not(:disabled):hover{transform:scale(1.07);box-shadow:0 0 0 6px #0b0e14,0 0 45px rgba(229,160,13,.6)}
#go:disabled{filter:grayscale(.8) brightness(.6);cursor:default}
#go.pulse{animation:pulse 1.6s ease-in-out infinite}
@keyframes pulse{50%{box-shadow:0 0 0 6px #0b0e14,0 0 55px rgba(124,92,255,.8)}}
/* plex side */
.libs{display:grid;grid-template-columns:repeat(auto-fit,minmax(110px,1fr));gap:8px;margin-bottom:12px}
.lib{background:#1a2030;border:2px solid transparent;border-radius:12px;padding:10px;text-align:center;cursor:pointer;transition:.15s}
.lib:hover{border-color:#5a4613}.lib.on{border-color:var(--plex);background:rgba(229,160,13,.1)}
.lib .e{font-size:26px}.lib .t{font-size:13px;margin-top:2px}
.lbl{font-size:12px;text-transform:uppercase;letter-spacing:1px;color:var(--mut);margin:12px 0 6px}
.drive{display:grid;grid-template-columns:22px 1fr;gap:8px;align-items:center;background:#1a2030;border:2px solid transparent;border-radius:12px;padding:9px 11px;margin:6px 0;cursor:pointer;transition:.15s}
.drive.on{border-color:var(--plex)}.drive.off{opacity:.4;cursor:not-allowed}
.drive .p{font-size:14px;font-family:Consolas,monospace}
.drive .f{font-size:12px;color:var(--mut);margin-top:3px}
.drive .bar{margin-top:5px;height:6px}
.drive input{accent-color:var(--plex)}
#sub{width:100%;padding:9px 11px;border-radius:10px;border:1px solid var(--line);background:#0f131c;color:var(--txt);font-size:14px}
.dest{margin-top:12px;padding:10px 12px;border-radius:12px;background:rgba(229,160,13,.08);border:1px dashed #6b5418;font-family:Consolas,monospace;font-size:13px;word-break:break-all}
.dest b{font-family:"Segoe UI",sans-serif;color:var(--plex2)}
.job{background:#1a2030;border-radius:12px;padding:10px 12px;margin:8px 0;font-size:13px}
.job .h{display:flex;justify-content:space-between;gap:8px}
.job pre{white-space:pre-wrap;font-size:11px;color:#a9b3c6;margin:6px 0 0;max-height:110px;overflow:auto}
.st-running{color:var(--plex2)}.st-done{color:var(--ok)}.st-error{color:var(--warn)}
/* search */
.search{display:flex;gap:8px;margin-bottom:10px}
.search input{flex:1;padding:11px 14px;border-radius:12px;border:1px solid #3a3170;background:#0f131c;color:var(--txt);font-size:15px}
.search input:focus{outline:none;border-color:var(--seed);box-shadow:0 0 0 3px rgba(124,92,255,.25)}
.search select{background:#1a2030;color:var(--txt);border:1px solid var(--line);border-radius:12px;padding:0 10px}
.sbtn{background:linear-gradient(90deg,var(--seed),var(--seed2));color:#0b0e14;font-weight:700;border:0;border-radius:12px;padding:0 16px;cursor:pointer}
#sres{max-height:46vh;overflow:auto;margin-bottom:12px}
.res{display:grid;grid-template-columns:1fr auto auto 64px;gap:10px;align-items:center;padding:8px 10px;border-bottom:1px solid #1b2232;font-size:13px}
.res:hover{background:#161c2a}
.res .t{overflow:hidden}.res .t div{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.res .meta{font-size:11px;color:var(--mut)}
.res .seed{color:var(--ok);font-weight:600;text-align:right;min-width:48px}
.res .sz{color:var(--mut);text-align:right;min-width:66px}
.get{background:linear-gradient(90deg,var(--plex),var(--plex2));color:#1a1203;border:0;border-radius:9px;padding:6px 0;font-weight:700;cursor:pointer}
.get:disabled{filter:grayscale(1);opacity:.5}
.ix{font-size:10px;padding:1px 6px;border-radius:6px;background:#222a3b;margin-right:4px}
.auto{background:#1a2030;border-radius:12px;padding:9px 12px;margin:6px 0;font-size:13px;display:grid;grid-template-columns:1fr auto;gap:4px 10px}
.auto .n{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.auto .d{grid-column:1/3;font-family:Consolas,monospace;font-size:11px;color:var(--mut);word-break:break-all}
#upd{display:none;position:fixed;left:16px;top:14px;z-index:8;background:linear-gradient(90deg,var(--seed),var(--seed2),var(--plex2),var(--plex));background-size:300% 100%;color:#0b0e14;font-weight:800;font-size:14px;border:0;border-radius:999px;padding:10px 18px;cursor:pointer;box-shadow:0 0 0 3px rgba(255,205,87,.25),0 8px 30px rgba(0,0,0,.5);animation:updglow 2.2s ease-in-out infinite,updslide 6s linear infinite}
#upd:hover{transform:scale(1.05)}
@keyframes updglow{50%{box-shadow:0 0 0 6px rgba(255,205,87,.35),0 0 30px rgba(229,160,13,.6)}}
@keyframes updslide{to{background-position:300% 0}}
/* collapsible sections */
.tog{background:none;border:0;color:var(--mut);font-size:16px;cursor:pointer;padding:4px 8px;border-radius:8px;transition:transform .2s}
.tog:hover{color:var(--txt);background:#253047}
.collapsed .tog{transform:rotate(-90deg)}
.pane.collapsed>.body{display:none}.pane.collapsed>.ph{border-bottom:0}
.pane>.ph{cursor:pointer}
#now.collapsed #nowbody{display:none}
#now .nh{cursor:pointer}
/* search clear */
.qbox{position:relative;flex:1;display:flex}
.qbox input{padding-right:38px!important}
#qclear{position:absolute;right:8px;top:50%;transform:translateY(-50%);width:26px;height:26px;border-radius:50%;border:0;background:#253047;color:var(--txt);cursor:pointer;display:none;font-size:13px}
#qclear:hover{background:var(--warn);color:#111}
.ver{position:fixed;left:14px;bottom:10px;font-size:11px;color:#4b5468}
.row .dt{text-align:right;color:var(--mut);font-size:12px}
.sorthead{display:grid;grid-template-columns:30px 1fr 80px 92px;gap:8px;padding:6px 10px;font-size:12px;color:var(--mut);border-bottom:1px solid var(--line);background:#141a26;position:sticky;top:0;z-index:1}
.sorthead span{cursor:pointer;user-select:none}.sorthead span:hover{color:var(--txt)}
.sorthead span.on{color:var(--seed2);font-weight:600}
.sorthead .r{text-align:right}
#now{margin:0 18px 16px;display:none}
#now .nh{display:flex;align-items:center;gap:10px;margin-bottom:8px}
#now .nh h2{margin:0;font-size:16px}
#nowcards{display:grid;grid-template-columns:repeat(auto-fill,minmax(420px,1fr));gap:10px}
.nc{background:linear-gradient(135deg,rgba(124,92,255,.12),rgba(229,160,13,.10));border:1px solid #2c3550;border-radius:16px;padding:12px 14px;position:relative;overflow:hidden}
.nc.live{border-color:transparent;background:linear-gradient(#141a28,#141a28) padding-box,linear-gradient(90deg,var(--seed),var(--seed2),var(--plex2),var(--plex),var(--seed)) border-box;background-size:100% 100%,300% 100%;border:2px solid transparent;animation:livebord 3s linear infinite,liveglow 2s ease-in-out infinite}
.nc.live.cping{animation:livebord 1.5s linear infinite,liveglowp 2s ease-in-out infinite}
@keyframes livebord{to{background-position:0 0,300% 0}}
@keyframes liveglow{0%,100%{box-shadow:0 0 14px rgba(124,92,255,.25)}50%{box-shadow:0 0 30px rgba(76,201,240,.45)}}
@keyframes liveglowp{0%,100%{box-shadow:0 0 14px rgba(229,160,13,.25)}50%{box-shadow:0 0 30px rgba(255,205,87,.5)}}
.nc .livetag{display:inline-block;font-size:10px;font-weight:800;letter-spacing:1px;padding:2px 7px;border-radius:999px;margin-right:6px;vertical-align:2px;background:var(--seed2);color:#0b0e14}
.nc.cping .livetag{background:var(--plex2)}
.nc .livetag::before{content:"";display:inline-block;width:6px;height:6px;border-radius:50%;background:#0b0e14;margin-right:5px;vertical-align:1px;animation:blink 1s infinite}
@keyframes blink{50%{opacity:.2}}
.step.act .ic{animation:bob 1.2s ease-in-out infinite}
@keyframes bob{50%{transform:translateY(-3px)}}
.step.act .mini>div{background-size:200% 100%!important;animation:barflow 1.2s linear infinite}
@keyframes barflow{to{background-position:-200% 0}}
.nc.fin{opacity:.6;background:#151b28;padding:8px 12px}.nc.fin:hover{opacity:1}
.nc.fin .steps{margin:6px 0 4px}.nc.fin .step{padding:4px 6px}.nc.fin .step .ic{display:inline;font-size:13px;margin-right:4px}
#findrawer{margin-top:10px}
#findrawer summary{cursor:pointer;color:var(--mut);font-size:13px;padding:6px 2px;user-select:none;list-style:none}
#findrawer summary::before{content:"▸ ";}#findrawer[open] summary::before{content:"▾ ";}
#findrawer summary:hover{color:var(--txt)}
#fincards{display:grid;grid-template-columns:repeat(auto-fill,minmax(420px,1fr));gap:8px;margin-top:6px}
.nonelive{color:var(--mut);font-size:13px;padding:4px 2px}
.nc .tt{font-weight:600;font-size:14px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;padding-right:60px}
.nc .x{position:absolute;right:12px;top:10px;font-size:12px}
.steps{display:grid;grid-template-columns:1fr 18px 1fr 18px 1fr;align-items:center;gap:4px;margin:10px 0 6px}
.step{background:#151b28;border-radius:10px;padding:7px 8px;font-size:12px;text-align:center;color:var(--mut);border:1px solid transparent}
.step .ic{font-size:16px;display:block}
.step.act{border-color:var(--seed);color:var(--txt);background:rgba(124,92,255,.12)}
.step.act.cp{border-color:var(--plex);background:rgba(229,160,13,.12)}
.step.ok{color:var(--ok);border-color:rgba(61,220,151,.35)}
.step.bad{color:var(--warn);border-color:rgba(255,159,67,.4)}
.step .mini{height:4px;background:#222a3b;border-radius:3px;margin-top:5px;overflow:hidden}
.step .mini>div{height:100%;background:linear-gradient(90deg,var(--seed),var(--seed2))}
.step.cp .mini>div{background:linear-gradient(90deg,var(--plex),var(--plex2))}
.steps .ar{text-align:center;color:#4b5468}
.nc .d{font-family:Consolas,monospace;font-size:11px;color:var(--mut);word-break:break-all}
/* modal */
.modal{position:fixed;inset:0;background:rgba(5,7,12,.75);display:none;align-items:center;justify-content:center;z-index:9;backdrop-filter:blur(4px)}
.modal.show{display:flex}
.card{background:var(--panel);border:1px solid var(--line);border-radius:18px;width:min(720px,94vw);padding:20px;box-shadow:0 20px 60px rgba(0,0,0,.6)}
.fromto{display:grid;grid-template-columns:1fr 50px 1fr;gap:10px;align-items:center;margin:10px 0 14px}
.box{border-radius:12px;padding:12px;font-size:13px;max-height:200px;overflow:auto}
.box.a{background:rgba(124,92,255,.1);border:1px solid #3a3170}.box.b{background:rgba(229,160,13,.08);border:1px solid #6b5418}
.box h4{margin:0 0 6px;font-size:13px}
.fromto .ar{font-size:30px;text-align:center;background:linear-gradient(90deg,var(--seed2),var(--plex2));-webkit-background-clip:text;color:transparent}
.card .acts{display:flex;justify-content:flex-end;gap:10px;margin-top:14px}
.go2{background:linear-gradient(90deg,var(--plex),var(--plex2));color:#1a1203;font-weight:700}
</style></head><body>
<div class="top"><button class="btn" style="position:absolute;right:18px;top:16px" onclick="openSettings()">⚙ Settings</button><h1><span class="s">☁ Seedbox</span> &nbsp;➜&nbsp; <span class="p">🖥 Plex PC</span></h1></div>
<div class="sub">Pick on the left · choose where it goes on the right · hit the button in the middle. Nothing is ever deleted or overwritten.</div>
<section id="now" data-col="now"><div class="nh" onclick="toggleCol('now')"><button class="tog" title="Collapse / expand">▾</button><h2>⚡ Now</h2><span class="muted" id="nowsum">Your latest grabs and copies, from seedbox to Plex</span></div>
 <div id="nowbody"><div id="nowcards"></div><details id="findrawer" ontoggle="localStorage.finOpen=this.open?1:''"><summary id="finsum"></summary><div id="fincards"></div></details></div></section>
<div class="wrap" id="wrap">
 <section class="pane seed" data-col="seed">
  <div class="ph" onclick="toggleCol('seed')"><button class="tog" title="Collapse / expand">▾</button><span class="ic">☁️</span><div><h2>Seedbox</h2><div class="tag">Your downloads in the cloud</div></div><span class="grow"></span><button class="btn" onclick="event.stopPropagation();load(cur);torrents()">↻ Refresh</button></div>
  <div class="body">
   <div id="searchwrap" style="display:none">
    <form class="search" onsubmit="event.preventDefault();doSearch()">
     <span class="qbox"><input id="q" placeholder="🔍 Search TorrentLeech &amp; IPTorrents..." autocomplete="off" oninput="qClearShow()"><button type="button" id="qclear" title="Clear search and results" onclick="clearSearch()">✕</button></span>
     <select id="qcat"><option value="">All</option><option value="movies">Movies</option><option value="tv">TV</option><option value="audio">Audio</option></select>
     <button class="sbtn">Search</button>
    </form>
    <div id="sres"></div>
   </div>
   <div id="drop" style="display:none" onclick="document.getElementById('tfile').click()">
    <b>🧲 Drop .torrent files here</b> (or click) to start them on the seedbox
    <input type="file" id="tfile" accept=".torrent" multiple style="display:none" onchange="sendTorrents(this.files);this.value=''">
    <div id="dropmsg"></div>
   </div>
   <div id="dlpanel"></div>
   <div class="crumbs" id="crumbs"></div>
   <div class="list"><div class="sorthead" id="sorthead"></div><div id="rows"><div class="row"><span></span><span class="muted">Loading...</span></div></div></div>
  </div>
 </section>
 <div class="mid" id="mid">
  <div class="pipe"><i></i><i></i><i></i><i></i></div>
  <button id="go" disabled onclick="openConfirm()"><span class="inner"><span class="arrow">➜</span><span id="gocount">Pick files</span><small>to Plex PC</small></span></button>
  <div class="pipe"><i></i><i></i><i></i><i></i></div>
 </div>
 <section class="pane plex" data-col="plex">
  <div class="ph" onclick="toggleCol('plex')"><button class="tog" title="Collapse / expand">▾</button><span class="ic">🖥️</span><div><h2>Plex PC</h2><div class="tag">Where your files will land</div></div></div>
  <div class="body">
   <div class="lbl">1 · Library</div><div class="libs" id="libs"></div>
   <div class="lbl">2 · Drive</div><div id="drives"></div>
   <div class="lbl">3 · Subfolder <span style="text-transform:none;letter-spacing:0">(optional, e.g. a show name)</span></div>
   <input id="sub" list="subs" placeholder="Leave empty to drop it straight in" oninput="showDest()"><datalist id="subs"></datalist>
   <div class="dest" id="dest"></div>
   <div class="lbl">Transfers to this PC</div><div id="jobs" class="muted">Nothing yet. Your copies will show up here.</div>
  </div>
 </section>
</div>
<button id="upd" onclick="doUpdate()">✨ Update available, click to install</button><div class="ver" id="ver"></div>
<div class="modal" id="smodal"><div class="card">
 <h3 style="margin:0 0 6px">⚙ Settings</h3>
 <div class="lbl">🔍 Tracker search (Prowlarr on your main PC)</div>
 <div class="muted" style="margin-bottom:6px">Prowlarr address (we guessed your main PC's address)</div>
 <input id="s_url" style="width:100%;padding:9px;border-radius:10px;border:1px solid var(--line);background:#0f131c;color:var(--txt)">
 <div class="muted" style="margin:10px 0 6px">Prowlarr API key (Prowlarr → Settings → General → API Key) <span id="s_has"></span></div>
 <input id="s_key" type="password" placeholder="paste to set or change" style="width:100%;padding:9px;border-radius:10px;border:1px solid var(--line);background:#0f131c;color:var(--txt)">
 <div class="lbl">📥 Seedbox download folder per library</div>
 <div class="muted" style="margin-bottom:6px">Where Get and dropped torrents save on the seedbox (e.g. /files/AMDownloads/Movies). Empty = ruTorrent's default.</div>
 <div id="s_dirs"></div>
 <div class="lbl">✨ Automatic updates</div>
 <div class="muted" style="margin-bottom:6px">Update source (Claude will tell you what to put here)</div>
 <input id="s_upd" style="width:100%;padding:9px;border-radius:10px;border:1px solid var(--line);background:#0f131c;color:var(--txt)">
 <div id="s_msg" style="margin-top:10px"></div>
 <div class="acts"><button class="btn" onclick="$('smodal').classList.remove('show')">Close</button><button class="btn go2" onclick="saveSettings()">Save</button></div>
</div></div>
<div class="modal" id="modal"><div class="card">
 <h3 style="margin:0">Ready to move to your Plex PC?</h3>
 <div class="fromto">
  <div class="box a"><h4>☁ From Seedbox</h4><div id="mfrom"></div></div>
  <div class="ar">➜</div>
  <div class="box b"><h4>🖥 To Plex PC</h4><div id="mto"></div></div>
 </div>
 <div id="mwarn"></div>
 <div class="muted">Copies only. Nothing on the seedbox is touched, and existing files on the Plex PC are skipped, never overwritten.</div>
 <div class="acts"><button class="btn" onclick="closeConfirm()">Cancel</button><button class="btn go2" id="mgo" onclick="doCopy()">➜ Copy to Plex PC</button></div>
</div></div>
<script>
let cur="",root="",picked=new Map(),libs=[],lib=null,folder="",tors=new Map(),lastEntries=null,showPaused=false,pendingCheck=null,openJ=new Set();
const fmt=n=>{const u=["B","KB","MB","GB","TB"];let i=0;while(n>=1024&&i<4){n/=1024;i++}return (i?n.toFixed(1):n)+" "+u[i]};
const esc=s=>String(s).replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const $=id=>document.getElementById(id);
async function api(url,opt){let r=await fetch(url,opt);if(r.status==401){await askPin();r=await fetch(url,opt)}if(!r.ok){let t=await r.text();const m=t.match(/<p>(.*?)<\/p>/s);t=m?m[1]:t;const ta=document.createElement("textarea");ta.innerHTML=t;throw new Error(ta.value)}return r.json()}
async function askPin(){const pin=prompt("Access PIN");await fetch("/api/login",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({pin})})}
const libEmoji=n=>{n=n.toLowerCase();return n.includes("movie")?"🎬":n.includes("tv")||n.includes("show")?"📺":n.includes("anime")?"🍥":n.includes("audio")||n.includes("book")?"🎧":n.includes("music")?"🎵":"📁"};
async function init(){
 const c=await api("/api/config");root=c.root;libs=c.libraries;
 $("libs").innerHTML=libs.map((l,i)=>`<div class="lib" data-i="${i}" onclick="pickLib(${i})"><div class="e">${libEmoji(l.name)}</div><div class="t">${esc(l.name)}</div></div>`).join("");
 pickLib(0);
 load(c.start||root);setInterval(jobs,2000);jobs();
 if(c.can_add){const d=$("drop");d.style.display="block";
  d.ondragover=e=>{e.preventDefault();d.classList.add("over")};d.ondragleave=()=>d.classList.remove("over");
  d.ondrop=e=>{e.preventDefault();d.classList.remove("over");sendTorrents(e.dataTransfer.files)}}
 torrents();setInterval(torrents,5000);
 try{const se=await api("/api/search_enabled");if(se.enabled)$("searchwrap").style.display="block"}catch(e){}
 applyCols();if(localStorage.finOpen)$("findrawer").open=true;
 renderSortHead();autos();setInterval(autos,3000);
 checkUpdate();setInterval(checkUpdate,10*60*1000);
}
let lastResults=[];
function qClearShow(){$("qclear").style.display=($("q").value||lastResults.length||$("sres").innerHTML)?"block":"none"}
function clearSearch(){$("q").value="";lastResults=[];$("sres").innerHTML="";qClearShow();$("q").focus()}
function colState(){try{return JSON.parse(localStorage.collapsed||"{}")}catch(e){return{}}}
function applyCols(){const st=colState();document.querySelectorAll("[data-col]").forEach(el=>el.classList.toggle("collapsed",!!st[el.dataset.col]))}
function toggleCol(k){const st=colState();st[k]=!st[k];localStorage.collapsed=JSON.stringify(st);applyCols()}
async function doSearch(){
 const q=$("q").value.trim();if(!q)return;
 $("sres").innerHTML='<div class="muted" style="padding:10px">🔎 Searching your trackers...</div>';qClearShow();
 try{const d=await api("/api/search?"+new URLSearchParams({q,cat:$("qcat").value}));lastResults=d.results;
  $("sres").innerHTML=d.results.length?d.results.map((r,i)=>`<div class="res"><div class="t"><div title="${esc(r.title)}">${esc(r.title)}</div>
   <div class="meta"><span class="ix">${esc(r.indexer)}</span>${esc(r.cats.join(" · "))}${r.date?" · "+new Date(r.date).toLocaleDateString():""}</div></div>
   <span class="sz">${fmt(r.size)}</span><span class="seed" title="seeders / leechers">▲${r.seeders}</span>
   <button class="get" id="get${i}" onclick="grab(${i})">Get</button></div>`).join(""):'<div class="muted" style="padding:10px">No results.</div>';qClearShow();
 }catch(e){$("sres").innerHTML=`<div class="warn" style="padding:10px">${esc(e.message)}</div>`}
}
async function grab(i){
 const r=lastResults[i];if(!folder){alert("Pick a drive on the Plex PC side first.");return}
 const subfolder=$("sub").value.trim();
 const where=folder+(subfolder?"\\"+subfolder:"");
 if(!confirm(`Get "${r.title}" (${fmt(r.size)})?\n\n1. Sends it to the seedbox to download\n2. When finished, copies it automatically to the Plex PC:\n   ${lib.name} → ${where}\n\nChange the library/drive on the right first if that's not where it should go.`))return;
 const b=$("get"+i);b.disabled=true;b.textContent="...";
 try{const d=await api("/api/grab",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({url:r.url,title:r.title,library:lib.name,folder,subfolder})});
  b.textContent="✓";setTimeout(torrents,2000);autos();window.scrollTo({top:0,behavior:"smooth"});
 }catch(e){b.disabled=false;b.textContent="Get";alert(e.message)}
}
let lastJobs=[],lastAutos=[];
async function autos(){
 let d;try{d=await api("/api/auto")}catch(e){return}
 lastAutos=d.items;renderNow();
}
function stepHtml(cls,ic,label,pct,mini){return `<div class="step ${cls}"><span class="ic">${ic}</span>${label}${mini?`<div class="mini"><div style="width:${pct||0}%"></div></div>`:""}</div>`}
function renderNow(){
 const cutoff=Date.now()/1000-6*3600,cards=[];
 const autoJobs=new Set(lastAutos.map(a=>a.job).filter(Boolean));
 for(const a of lastAutos){
  if(!(a.status=="downloading"||a.status=="copying"||a.added>cutoff))continue;
  const dl=a.status=="downloading",cp=a.status=="copying",ok=a.status=="copied",bad=a.status=="error",cx=a.status=="cancelled";
  const s1=dl?stepHtml("act","⬇",`On seedbox ${a.pct!=null?a.pct+"%":"(starting...)"}`+(a.down_rate?`<br><span class="muted">${fmt(a.down_rate)}/s</span>`:""),a.pct,true):stepHtml(cx?"":"ok","☁","Downloaded");
  const s2=cp?stepHtml("act cp","🚚",`Copying ${a.copy_pct||0}%`,a.copy_pct,true):ok?stepHtml("ok","🚚","Copied"):bad?stepHtml("bad","⚠️","Problem"):stepHtml("","🚚","Copy to Plex");
  const s3=ok?stepHtml("ok",libEmoji(a.library),"In Plex"):stepHtml("",libEmoji(a.library),a.library);
  cards.push({live:dl||cp,t:a.added,html:`<div class="nc ${dl||cp?"live":"fin"} ${cp?"cping":""}"><div class="tt" title="${esc(a.title||a.name)}">${dl?'<span class="livetag">DOWNLOADING</span>':cp?'<span class="livetag">COPYING</span>':""}${esc(a.name)}</div>
   <span class="x">${dl?`<span class="link" onclick="cancelAuto('${a.id}')">cancel</span>`:cx?'<span class="muted">cancelled</span>':""}</span>
   <div class="steps">${s1}<span class="ar">➜</span>${s2}<span class="ar">➜</span>${s3}</div>
   <div class="d">→ ${esc(a.dest)}${a.note&&!ok?" · "+esc(a.note):""}</div></div>`});
 }
 for(const j of lastJobs){
  if(autoJobs.has(j.id))continue;
  const live=j.status=="running"||j.status=="queued";if(!live&&(j.finished||0)<cutoff)continue;
  const pct=j.status=="done"?100:(j.bytes_total?Math.round(j.bytes_done/j.bytes_total*100):0);
  const name=j.items.length==1?j.items[0].split("/").pop():`${j.items.length} items`;
  const s2=live?stepHtml("act cp","🚚",`Copying ${pct}%`,pct,true):j.status=="done"?stepHtml("ok","🚚","Copied"):stepHtml("bad","⚠️","Problem");
  const s3=j.status=="done"?stepHtml("ok",libEmoji(j.library),"In Plex"):stepHtml("",libEmoji(j.library),j.library);
  cards.push({live,t:j.started,html:`<div class="nc ${live?"live cping":"fin"}"><div class="tt" title="${esc(name)}">${live?'<span class="livetag">COPYING</span>':""}${esc(name)}</div>
   <div class="steps">${stepHtml("ok","☁","On seedbox")}<span class="ar">➜</span>${s2}<span class="ar">➜</span>${s3}</div>
   <div class="d">→ ${esc(j.dest)}${j.current&&live?" · now: "+esc(j.current):""}</div></div>`});
 }
 cards.sort((a,b)=>(b.live-a.live)||(b.t-a.t));
 $("now").style.display=cards.length?"block":"none";
 const live=cards.filter(c=>c.live),fin=cards.filter(c=>!c.live).slice(0,12);
 $("nowcards").innerHTML=live.length?live.map(c=>c.html).join(""):'<div class="nonelive">Nothing moving right now.</div>';
 $("findrawer").style.display=fin.length?"block":"none";
 $("finsum").textContent=`Finished recently (${fin.length})`;
 $("fincards").innerHTML=fin.map(c=>c.html).join("");
 $("nowsum").textContent=live.length?`${live.length} moving now`+(fin.length?` · ${fin.length} finished`:""):`${fin.length} finished recently`;
}
async function cancelAuto(id){if(!confirm("Stop auto-copying this one? (The download on the seedbox is left alone.)"))return;
 await api("/api/auto/cancel",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({id})});autos()}
async function openSettings(){
 const s=await api("/api/settings");$("s_url").value=s.prowlarr_url;$("s_key").value="";$("s_upd").value=s.update_source;
 let opts="";try{const f=await api("/api/seedbox_folders");opts=f.folders.map(p=>`<option value="${esc(p)}">`).join("")}catch(e){}
 $("s_dirs").innerHTML=`<datalist id="sfolders">${opts}</datalist>`+Object.entries(s.seedbox_dirs).map(([n,d])=>`<div style="display:grid;grid-template-columns:130px 1fr;gap:8px;align-items:center;margin:4px 0"><span>${libEmoji(n)} ${esc(n)}</span><input class="sdir" list="sfolders" data-n="${esc(n)}" value="${esc(d)}" placeholder="/files/..." style="padding:8px;border-radius:10px;border:1px solid var(--line);background:#0f131c;color:var(--txt)"></div>`).join("");
 $("s_has").innerHTML=s.has_key?'<span class="ok">(saved ✓)</span>':"";$("s_msg").innerHTML="";$("smodal").classList.add("show");
}
async function saveSettings(){
 $("s_msg").innerHTML='<span class="muted">Saving...</span>';
 try{const r=await api("/api/settings",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({prowlarr_url:$("s_url").value,prowlarr_api_key:$("s_key").value,update_source:$("s_upd").value,seedbox_dirs:Object.fromEntries([...document.querySelectorAll(".sdir")].map(i=>[i.dataset.n,i.value]))})});
  $("s_msg").innerHTML=`<span class="ok">Saved.</span> ${esc(r.prowlarr||"")}`;
  const se=await api("/api/search_enabled");if(se.enabled){$("searchwrap").style.display="block";autos()}
  checkUpdate();
 }catch(e){$("s_msg").innerHTML=`<span class="warn">${esc(e.message)}</span>`}
}
async function checkUpdate(){
 try{const u=await api("/api/update/check");if(window._ver&&window._ver!=u.current){location.reload();return}window._ver=u.current;$("ver").textContent="v"+u.current;$("upd").style.display=u.available?"block":"none"}catch(e){}
}
async function doUpdate(){
 if(!confirm("Install the update now? The app restarts itself (takes ~20 seconds). Your settings and password are kept."))return;
 $("upd").textContent="Updating...";
 const waitBack=()=>{$("upd").textContent="Restarting... (about 20s)";
  const t=setInterval(async()=>{try{const r=await fetch("/api/config",{cache:"no-store"});if(r.ok){clearInterval(t);location.reload()}}catch(e){}},2500)};
 try{await api("/api/update/apply",{method:"POST"});waitBack()}
 catch(e){if(e instanceof TypeError){waitBack()}else{alert(e.message);$("upd").textContent="✨ Update available, click to install"}}
}
function pickLib(i){
 lib=libs[i];document.querySelectorAll(".lib").forEach(el=>el.classList.toggle("on",+el.dataset.i==i));
 const best=lib.folders.filter(f=>f.ok).sort((a,b)=>b.free-a.free)[0];folder=best?best.path:"";
 renderDrives();$("sub").value="";loadSubs();
}
function renderDrives(){
 $("drives").innerHTML=lib.folders.map((f,i)=>{const used=f.total?100*(1-f.free/f.total):0;
  return `<label class="drive ${f.ok?"":"off"} ${f.path==folder?"on":""}" ${f.ok?`onclick="pickDrive(${i})"`:""}>
   <input type="radio" name="drv" ${f.path==folder?"checked":""} ${f.ok?"":"disabled"}>
   <div><div class="p">💾 ${esc(f.path)}</div>${f.ok?`<div class="bar"><div style="width:${used}%"></div></div><div class="f">${fmt(f.free)} free of ${fmt(f.total)}</div>`:`<div class="f">Drive not available right now</div>`}</div></label>`}).join("");
 showDest();
}
function pickDrive(i){folder=lib.folders[i].path;renderDrives();$("sub").value="";loadSubs()}
async function loadSubs(){
 if(!folder){$("subs").innerHTML="";return}
 const q=new URLSearchParams({library:lib.name,folder});
 try{const d=await api("/api/subfolders?"+q);$("subs").innerHTML=d.folders.map(n=>`<option value="${esc(n)}">`).join("")}catch(e){}
}
function showDest(){
 const sub=$("sub").value.trim().replace(/\//g,"\\");
 $("dest").innerHTML=folder?`<b>Lands in:</b> ${esc(folder+(sub?(folder.endsWith("\\")?"":"\\")+sub:""))}`:`<span class="warn">No drive available for this library</span>`;
}
async function load(path){
 $("rows").innerHTML='<div class="row"><span></span><span class="muted">Loading...</span></div>';
 try{
  const d=await api("/api/list?path="+encodeURIComponent(path));cur=d.path;
  const rel=cur.slice(root.length).split("/").filter(Boolean);let acc=root;
  let html=`<span data-p="${esc(root)}" onclick="load(this.dataset.p)">☁ Seedbox</span>`;
  for(const p of rel){acc+=(acc.endsWith("/")?"":"/")+p;html+=` / <span data-p="${esc(acc)}" onclick="load(this.dataset.p)">${esc(p)}</span>`}
  $("crumbs").innerHTML=html;lastEntries=d.entries;renderRows();
 }catch(err){$("rows").innerHTML=`<div class="row"><span></span><span class="warn">${esc(err.message)}</span></div>`}
}
let sortKey=localStorage.getItem("sortKey")||"mtime",sortDir=+(localStorage.getItem("sortDir")||-1);
function renderSortHead(){
 const col=(k,l,cls="")=>`<span class="${cls} ${sortKey==k?"on":""}" onclick="setSort('${k}')">${l}${sortKey==k?(sortDir>0?" ▲":" ▼"):""}</span>`;
 $("sorthead").innerHTML=`<span></span>${col("name","Name")}${col("size","Size","r")}${col("mtime","Added","r")}`;
}
function setSort(k){if(sortKey==k)sortDir=-sortDir;else{sortKey=k;sortDir=k=="name"?1:-1}
 localStorage.setItem("sortKey",sortKey);localStorage.setItem("sortDir",sortDir);renderSortHead();renderRows()}
function entrySize(e){const t=tors.get(e.name);return e.dir?(t?t.size:0):e.size}
function sorted(list){return [...list].sort((a,b)=>{let v;
 if(sortKey=="name")v=a.name.localeCompare(b.name,undefined,{numeric:true,sensitivity:"base"});
 else if(sortKey=="size")v=entrySize(a)-entrySize(b);
 else v=(a.mtime||0)-(b.mtime||0);
 return v*sortDir||a.name.localeCompare(b.name)})}
const fdate=t=>{if(!t)return"";const d=new Date(t*1000),now=new Date();return d.toDateString()==now.toDateString()?d.toLocaleTimeString([],{hour:"numeric",minute:"2-digit"}):d.toLocaleDateString([],{month:"short",day:"numeric",year:d.getFullYear()==now.getFullYear()?undefined:"2-digit"})};
function renderRows(){
 if(!lastEntries)return;
 $("rows").innerHTML=sorted(lastEntries).map(e=>{const t=tors.get(e.name),busy=t&&!t.complete;
  const badge=t?(t.complete?'<span class="badge done">✓ ready</span>':`<span class="badge dl">⬇ ${t.pct}%</span>`):"";
  if(busy&&picked.has(e.path))picked.delete(e.path);const on=picked.has(e.path);
  return `<div class="row ${on?"sel":""}"><input type=checkbox data-p="${esc(e.path)}" ${on?"checked":""} ${busy?'disabled title="Still downloading"':""} onchange="pick(this)">
   <span class="n">${e.dir?`<span class="dir" data-p="${esc(e.path)}" onclick="load(this.dataset.p)">📁 ${esc(e.name)}</span>`:"📄 "+esc(e.name)}${badge}</span>
   <span class="sz">${e.dir?(t?fmt(t.size):""):fmt(e.size)}</span><span class="dt" title="${e.mtime?new Date(e.mtime*1000).toLocaleString():""}">${fdate(e.mtime)}</span></div>`}).join("")||'<div class="row"><span></span><span class="muted">Empty folder</span></div>';
 updateGo();
}
function pick(cb){cb.checked?picked.set(cb.dataset.p,1):picked.delete(cb.dataset.p);cb.closest(".row").classList.toggle("sel",cb.checked);updateGo()}
function updateGo(){const n=picked.size;$("go").disabled=!n;$("go").classList.toggle("pulse",n>0);$("gocount").textContent=n?`Send ${n}`:"Pick files"}
async function sendTorrents(files){
 if(!files||!files.length)return;
 const fd=new FormData();for(const f of files)fd.append("torrents",f);fd.append("library",lib?lib.name:"");
 $("dropmsg").innerHTML="Sending...";
 try{const d=await api("/api/add_torrent",{method:"POST",body:fd});
  $("dropmsg").innerHTML=d.results.map(r=>`<div class="${r.ok?"ok":"warn"}">${r.ok?"🚀":"✗"} ${esc(r.name)}: ${esc(r.msg)}</div>`).join("");
  setTimeout(torrents,1500);
 }catch(e){$("dropmsg").innerHTML=`<div class="warn">${esc(e.message)}</div>`}
}
async function torrents(){
 let d;try{d=await api("/api/torrents")}catch(e){return}
 tors=new Map(d.torrents.map(t=>[t.name,t]));
 const active=d.torrents.filter(t=>!t.complete),running=active.filter(t=>t.active),paused=active.filter(t=>!t.active);
 const shown=showPaused?active:running;let html="";
 if(d.waiting.length)html+=`<div class="muted">⏳ Waiting for ruTorrent to pick up: ${d.waiting.map(esc).join(", ")}</div>`;
 if(active.length){html+=`<div class="dlh">⬇ Downloading on seedbox</div>`+(shown.length?"":'<div class="muted">Nothing downloading right now.</div>')+
  shown.map(t=>`<div class="tor"><div class="bar"><div style="width:${t.pct}%"></div></div><span>${t.pct}%</span>
   <span class="nm" title="${esc(t.name)}">${esc(t.name)} <span class="muted">${fmt(t.size)}${t.down_rate?" · "+fmt(t.down_rate)+"/s":""}${t.active?"":" · paused"}</span></span></div>`).join("")+
  (paused.length?`<div class="link" onclick="showPaused=!showPaused;torrents()">${showPaused?"Hide":"Show"} ${paused.length} paused</div>`:"")}
 if(!d.available&&d.error)html+=`<div class="muted">Download progress unavailable: ${esc(d.error)}</div>`;
 $("dlpanel").innerHTML=html;renderRows();
}
async function openConfirm(){
 if(!folder){alert("No available drive for this library.");return}
 const subfolder=$("sub").value.trim(),paths=[...picked.keys()];
 const q=new URLSearchParams({library:lib.name,folder,subfolder});paths.forEach(p=>q.append("path",p));
 let chk;try{chk=await api("/api/check?"+q)}catch(e){alert(e.message);return}
 pendingCheck={paths,subfolder};
 $("mfrom").innerHTML=paths.map(p=>`<div>${tors.get(p.split("/").pop())?"🎞":"📄"} ${esc(p.split("/").pop())}</div>`).join("");
 $("mto").innerHTML=`<div>${libEmoji(lib.name)} <b>${esc(lib.name)}</b></div><div style="font-family:Consolas,monospace;margin-top:6px;word-break:break-all">${esc(chk.dest)}</div><div class="muted" style="margin-top:6px">${fmt(chk.free)} free on this drive</div>`;
 const ex=chk.items.filter(i=>i.exists);
 $("mwarn").innerHTML=ex.length?`<div class="warn" style="margin-bottom:8px">⚠ Already on the Plex PC (will be skipped, not overwritten): ${ex.map(i=>esc(i.target)).join(", ")}</div>`:"";
 $("modal").classList.add("show");
}
function closeConfirm(){$("modal").classList.remove("show")}
async function doCopy(){
 const {paths,subfolder}=pendingCheck;$("mgo").disabled=true;
 try{await api("/api/copy",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({library:lib.name,folder,subfolder,paths})});
  picked.clear();closeConfirm();renderRows();jobs();
 }catch(e){alert(e.message)}finally{$("mgo").disabled=false}
}
async function jobs(){
 let d;try{d=await api("/api/jobs")}catch(e){return}
 lastJobs=d.jobs;renderNow();
 $("mid").classList.toggle("flowing",d.jobs.some(j=>j.status=="running"||j.status=="queued"));
 if(!d.jobs.length)return;
 $("jobs").innerHTML=d.jobs.map(j=>{const pct=j.status=="done"?100:(j.bytes_total?Math.min(100,j.bytes_done/j.bytes_total*100):0);
  const icon={queued:"⏳",running:"🚚",done:"✅",error:"⚠️"}[j.status]||"";
  return `<div class="job"><div class="h"><span>${icon} ${libEmoji(j.library)} <b>${esc(j.library)}</b> · ${j.items.length} item(s)</span><span class="st-${j.status}">${j.status}</span></div>
  <div class="muted" style="font-family:Consolas,monospace;margin:3px 0">→ ${esc(j.dest)}</div>
  ${j.current?`<div class="muted">Now: ${esc(j.current)}</div>`:""}
  <div class="bar" style="margin:6px 0"><div style="width:${pct}%"></div></div>
  <span class="muted">${fmt(j.bytes_done)} of ${fmt(j.bytes_total)} (${pct.toFixed(0)}%)</span>
  <details data-j="${j.id}" ${openJ.has(j.id)?"open":""} ontoggle="this.open?openJ.add(this.dataset.j):openJ.delete(this.dataset.j)"><summary class="muted" style="cursor:pointer">Details</summary><pre>${esc(j.log.join("\n"))}</pre></details></div>`}).join("");
}
document.addEventListener("keydown",e=>{if(e.key=="Escape"){closeConfirm();$("smodal").classList.remove("show")}});
init();
</script></body></html>
"""


# --------------------------------------------------------------------------
# First-run setup: when there's no config.json yet, serve a setup page on this
# PC only (127.0.0.1), test each connection, then write config.json and the
# saved passwords. An existing config.json is never touched by this.
# --------------------------------------------------------------------------

setup_app = Flask("seedbox_picker_setup")


def _setup_cfg(b):
    """Build a config dict from the setup form (no passwords in it)."""
    proto = (b.get("protocol") or "ftps").lower()
    if proto not in ("ftps", "sftp"):
        abort(400, "Protocol must be FTPS or SFTP")
    host = (b.get("host") or "").strip()
    host = host.split("://")[-1].strip("/")
    if not host or "/" in host or " " in host:
        abort(400, "Enter the seedbox server name, e.g. yourname.example.com")
    try:
        port = int(b.get("port") or (22 if proto == "sftp" else 21))
    except ValueError:
        abort(400, "Port must be a number")
    user = (b.get("username") or "").strip()
    if not user:
        abort(400, "Enter your seedbox username")
    return {"seedbox": {"protocol": proto, "host": host, "port": port, "username": user, "remote_root": "/",
                        "allow_untrusted_certificate": bool(b.get("untrusted")),
                        "downloads_dir": "/", "watch_dir": "", "home": (b.get("home") or "").strip() or "/home/user",
                        "seedbox_base": (b.get("seedbox_base") or "").strip()},
            "libraries": {}, "rutorrent": {}, "prowlarr": {}}


def _setup_connect(b):
    global CFG, PASSWORD
    CFG = _setup_cfg(b)
    PASSWORD = b.get("password") or ""
    if not PASSWORD:
        abort(400, "Enter your seedbox password")
    try:
        r = connect()
    except ftplib.error_perm as ex:
        abort(400, f"The seedbox refused the login ({ex}). Check the username and password.")
    except Exception as ex:
        abort(400, f"Couldn't reach {CFG['seedbox']['host']} on port {CFG['seedbox']['port']} ({ex}). "
                   "Check the server name, port and FTPS/SFTP choice (copy them from FileZilla's Site Manager).")
    return r


@setup_app.get("/")
def setup_page():
    return Response(SETUP_PAGE, mimetype="text/html")


@setup_app.post("/api/setup/seedbox")
def setup_seedbox():
    r = _setup_connect(request.get_json(force=True) or {})
    try:
        top = [e for e in r.list("/") if e["dir"] and not e["name"].startswith(".")]
        folders = [e["path"] for e in top]
        for e in top[:30]:
            try:
                folders += [c["path"] for c in r.list(e["path"]) if c["dir"] and not c["name"].startswith(".")][:40]
            except Exception:
                pass
    finally:
        r.close()
    return jsonify(ok=True, folders=sorted(folders, key=str.lower))


@setup_app.post("/api/setup/rutorrent")
def setup_rutorrent():
    global RUTORRENT_PASSWORD
    b = request.get_json(force=True) or {}
    url = (b.get("rt_url") or "").strip().rstrip("/")
    if not url:
        return jsonify(ok=True, msg="Skipped")
    if not url.startswith(("http://", "https://")):
        abort(400, "The ruTorrent address should start with https://")
    _setup_connect(b).close()
    CFG["rutorrent"] = {"url": url, "username": (b.get("rt_user") or "").strip()}
    RUTORRENT_PASSWORD = b.get("rt_password") or None
    _TORRENT_CACHE.update(at=0, data=None)
    torrents, err = rutorrent_list()
    if err:
        abort(400, err)
    return jsonify(ok=True, msg=f"Connected to ruTorrent ✓ ({len(torrents)} torrents)")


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
    b = request.get_json(force=True) or {}
    r = _setup_connect(b)
    try:
        has_files = any(e["dir"] and e["name"] == "files" for e in r.list("/"))
    finally:
        r.close()
    cfg = CFG
    cfg["seedbox"]["downloads_dir"] = "/files" if has_files else "/"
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
    cfg["libraries"] = libs
    url = (b.get("rt_url") or "").strip().rstrip("/")
    cfg["rutorrent"] = {"url": url, "separate_login": bool(url and b.get("rt_password")),
                        "username": (b.get("rt_user") or "").strip()}
    purl = (b.get("prowlarr_url") or "").strip().rstrip("/")
    cfg["prowlarr"] = {"url": purl, "api_key": (b.get("prowlarr_key") or "").strip() if purl else ""}
    cfg["plex"] = {"url": "http://127.0.0.1:32400", "token": ""}
    cfg.update(listen_host="0.0.0.0", listen_port=8765, access_pin="",
               update_source=DEFAULT_UPDATE_SOURCE if b.get("auto_update", True) else "")
    try:
        import keyring
        sd = cfg["seedbox"]
        keyring.set_password(KEYRING_SERVICE, f"{sd['username']}@{sd['host']}", PASSWORD)
        if cfg["rutorrent"]["separate_login"]:
            keyring.set_password(KEYRING_SERVICE, f"{cfg['rutorrent']['username'] or sd['username']}@{url}",
                                 b["rt_password"])
    except Exception as ex:
        abort(500, f"Couldn't save the password in Windows Credential Manager: {ex}")
    if os.path.exists(CONFIG_PATH):
        abort(409, "config.json already exists; not overwriting it.")
    with open(CONFIG_PATH + ".tmp", "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)
    os.replace(CONFIG_PATH + ".tmp", CONFIG_PATH)
    print("Setup saved. Starting Seedbox Picker...")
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


SETUP_PAGE = r"""<!doctype html><html><head><meta charset="utf-8"><title>Seedbox Picker setup</title>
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
<h1><span class="s">☁ Seedbox</span> ➜ <span class="p">🖥 Plex</span> setup</h1>
<div class="sub">Four quick steps. Your passwords are saved in Windows Credential Manager on this PC, never in a file.</div>

<div class="st on" id="st1"><h2><span class="n">1</span>Your seedbox</h2>
<p class="help">Copy these from FileZilla's Site Manager, or from your seedbox provider's welcome email (look for "FTP" or "SFTP").</p>
<div class="g3"><div><label>Server (host)</label><input id="host" placeholder="yourname.example.com"></div>
<div><label>Type</label><select id="protocol" onchange="pdef()"><option value="ftps">FTPS</option><option value="sftp">SFTP</option></select></div>
<div><label>Port</label><input id="port" placeholder="21"></div></div>
<div class="g2"><div><label>Username</label><input id="username" autocomplete="off"></div>
<div><label>Password</label><input id="password" type="password" autocomplete="new-password"></div></div>
<div class="chk"><input type="checkbox" id="untrusted"><span>The seedbox uses a self-signed certificate (FileZilla asked me to trust it)</span></div>
<button class="go" onclick="step1()">Test connection</button><div class="msg" id="m1"></div></div>

<div class="st" id="st2"><h2><span class="n">2</span>ruTorrent (optional, for progress and the Get button)</h2>
<p class="help">The web address you open to see your torrents. Leave empty to skip.</p>
<label>ruTorrent address</label><input id="rt_url" placeholder="https://yourname-rutorrent.example.com">
<div class="chk"><input type="checkbox" id="rt_sep" onchange="$('rtsep').style.display=this.checked?'grid':'none'"><span>ruTorrent uses a different login than the seedbox</span></div>
<div class="g2" id="rtsep" style="display:none"><div><label>ruTorrent username</label><input id="rt_user" autocomplete="off"></div><div><label>ruTorrent password</label><input id="rt_password" type="password" autocomplete="new-password"></div></div>
<label>Folder on the seedbox where new downloads should go (optional)</label><input id="seedbox_base" list="sfolders" placeholder="leave empty to use ruTorrent's default"><datalist id="sfolders"></datalist>
<details style="margin-top:8px"><summary class="help" style="cursor:pointer">Advanced</summary>
<label>Seedbox home folder (the full server path of the FTP root; /home/user on Seedboxes.cc)</label><input id="home" value="/home/user"></details>
<button class="go" onclick="step2()">Test and continue</button> <button class="sec" onclick="$('rt_url').value='';step2()">Skip</button><div class="msg" id="m2"></div></div>

<div class="st" id="st3"><h2><span class="n">3</span>Your Plex libraries</h2>
<p class="help">Add each Plex library and the folder(s) on this PC where its files live. Files are only ever copied into these folders.</p>
<div class="presets"><button class="sec" onclick="addLib('Movies')">+ Movies</button><button class="sec" onclick="addLib('TV Shows')">+ TV Shows</button><button class="sec" onclick="addLib('Anime')">+ Anime</button><button class="sec" onclick="addLib('Music')">+ Music</button><button class="sec" onclick="addLib('AudioBooks')">+ AudioBooks</button><button class="sec" onclick="addLib('')">+ Other</button></div>
<div id="libs"></div>
<button class="go" onclick="step3()">Continue</button><div class="msg" id="m3"></div></div>

<div class="st" id="st4"><h2><span class="n">4</span>Tracker search (optional)</h2>
<p class="help">If you use <b>Prowlarr</b> (free, from prowlarr.com) to search your trackers, enter its address and API key (Prowlarr → Settings → General). You can also do this later in ⚙ Settings.</p>
<div class="g2"><div><label>Prowlarr address</label><input id="prowlarr_url" placeholder="http://192.168.1.20:9696"></div><div><label>Prowlarr API key</label><input id="prowlarr_key" type="password" autocomplete="off"></div></div>
<div class="chk"><input type="checkbox" id="auto_update" checked><span>Get automatic updates from the Seedbox Picker project on GitHub</span></div>
<button class="go go2" onclick="save()">✨ Finish setup</button><div class="msg" id="m4"></div></div>
</div>
<div class="modal" id="pick"><div class="card"><b>Choose a folder on this PC</b><div class="cur" id="cur"></div><div class="fl" id="fl"></div>
<div style="display:flex;gap:8px;justify-content:flex-end"><button class="sec" onclick="$('pick').classList.remove('show')">Cancel</button><button class="go2" id="usebtn" onclick="useFolder()">Use this folder</button></div></div></div>
<script>
const $=id=>document.getElementById(id);
const esc=s=>String(s).replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
let libs=[],pickFor=null,curPath="";
function pdef(){if(!$("port").value||$("port").value=="21"||$("port").value=="22")$("port").value=$("protocol").value=="sftp"?"22":"21"}
function body(){const o={};for(const k of["host","protocol","port","username","password","rt_url","rt_user","rt_password","seedbox_base","home","prowlarr_url","prowlarr_key"])o[k]=$(k).value;
 o.untrusted=$("untrusted").checked;o.auto_update=$("auto_update").checked;if(!$("rt_sep").checked){o.rt_user="";o.rt_password=""}o.libraries=libs;return o}
async function post(url){const r=await fetch(url,{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(body())});
 const t=await r.text();let d;try{d=JSON.parse(t)}catch(e){const m=t.match(/<p>([\s\S]*?)<\/p>/);throw new Error(m?m[1].replace(/&#39;/g,"'").replace(/&quot;/g,'"').replace(/&amp;/g,"&"):t)}
 if(!r.ok)throw new Error(d.error||t);return d}
function stepOn(n){for(let i=1;i<=4;i++){const e=$("st"+i);e.classList.toggle("on",i==n);if(i<n)e.classList.add("done")}$("st"+n).scrollIntoView({behavior:"smooth",block:"center"})}
async function step1(){$("m1").innerHTML="Connecting...";try{const d=await post("/api/setup/seedbox");
 $("sfolders").innerHTML=d.folders.map(f=>`<option value="${esc(f)}">`).join("");$("m1").innerHTML='<span class="ok">Connected ✓</span>';stepOn(2)}
 catch(e){$("m1").innerHTML=`<span class="bad">${esc(e.message)}</span>`}}
async function step2(){$("m2").innerHTML="Checking...";try{const d=await post("/api/setup/rutorrent");$("m2").innerHTML=`<span class="ok">${esc(d.msg)}</span>`;if(!libs.length){addLib("Movies");addLib("TV Shows")}stepOn(3)}
 catch(e){$("m2").innerHTML=`<span class="bad">${esc(e.message)}</span>`}}
function addLib(name){libs.push({name,paths:[]});renderLibs()}
function renderLibs(){$("libs").innerHTML=libs.map((l,i)=>`<div class="lib"><div class="top"><input value="${esc(l.name)}" placeholder="Library name" oninput="libs[${i}].name=this.value"><button class="x" onclick="libs.splice(${i},1);renderLibs()" title="Remove">✕</button></div>
 ${l.paths.map((p,j)=>`<div class="path"><span>💾 ${esc(p)}</span><button class="x" onclick="libs[${i}].paths.splice(${j},1);renderLibs()">✕</button></div>`).join("")}
 <button class="sec" style="margin-top:8px" onclick="browse(${i})">📁 Add folder</button></div>`).join("")}
async function browse(i,path){pickFor=i;$("pick").classList.add("show");await nav(path||"")}
async function nav(path){const r=await fetch("/api/setup/browse?"+new URLSearchParams({path}));if(!r.ok){alert("Can't open that folder");return}const d=await r.json();curPath=d.path;
 $("cur").textContent=d.path||"Pick a drive";$("usebtn").disabled=!d.path;
 $("fl").innerHTML=(d.path?`<div onclick='nav(${JSON.stringify(d.parent||"")})'>⬆ Up</div>`:"")+d.folders.map(f=>`<div onclick='nav(${esc(JSON.stringify(f))})'>📁 ${esc(f)}</div>`).join("")}
function useFolder(){if(!curPath)return;libs[pickFor].paths.push(curPath);$("pick").classList.remove("show");renderLibs()}
function step3(){const ok=libs.filter(l=>l.name.trim()&&l.paths.length);if(!ok.length){$("m3").innerHTML='<span class="bad">Add at least one library with a folder.</span>';return}$("m3").innerHTML="";stepOn(4)}
async function save(){$("m4").innerHTML="Saving...";try{await post("/api/setup/save");
 $("m4").innerHTML='<span class="ok">All set! Starting Seedbox Picker... (about 20 seconds)</span>';
 setTimeout(()=>{const t=setInterval(async()=>{try{const r=await fetch("/api/config",{cache:"no-store"});if(r.ok){clearInterval(t);location.href="/"}}catch(e){}},2000)},4000)}
 catch(e){$("m4").innerHTML=`<span class="bad">${esc(e.message)}</span>`}}
pdef();
</script></body></html>"""



def main():
    global CFG, PASSWORD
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
        print(f"Seedbox Picker is already running. Open http://localhost:{CFG['listen_port']}")
        if not is_hidden() and "--console" not in sys.argv:
            print("(To restart it, run stop.bat first.)")
        return
    print(f"Seedbox Picker version {current_version()}")
    startup_update()
    PASSWORD = get_password(CFG, reset="--reset-password" in sys.argv)
    print("Testing seedbox connection...")
    try:
        r = connect()
        r.list(CFG["seedbox"]["remote_root"])
        r.close()
    except ftplib.error_perm as ex:
        sys.exit(f"Seedbox refused the login ({ex}). If the password changed, run again with --reset-password.")
    except Exception as ex:
        sd = CFG["seedbox"]
        port = sd.get("port") or (22 if sd.get("protocol") == "sftp" else 21)
        sys.exit(f"Could not reach the seedbox at {sd['host']} port {port} ({sd.get('protocol', 'ftps')}): {ex}\n"
                 "Check that the port in config.json matches the Port box in FileZilla's Site Manager.")
    print("Connected OK.")
    try:
        mapped = auto_map_seedbox_dirs()
        for n, p in mapped.items():
            print(f"{n} torrents will download to {p} on the seedbox.")
    except Exception as ex:
        print(f"Couldn't match seedbox download folders ({ex}); set them in Settings.")
    rt = CFG.get("rutorrent") or {}
    if rt.get("url"):
        global RUTORRENT_PASSWORD
        if rt.get("separate_login"):
            acct = f"{rt.get('username') or CFG['seedbox']['username']}@{rt['url']}"
            RUTORRENT_PASSWORD = get_password(CFG, reset="--reset-password" in sys.argv, account=acct, label="ruTorrent")
        torrents, err = rutorrent_list()
        if err:
            print(f"Note: download progress won't show ({err}). Everything else works.")
            print('      If ruTorrent uses a different password, set "separate_login": true under "rutorrent" in config.json.')
        else:
            print(f"ruTorrent OK ({len(torrents)} torrents).")
    threading.Thread(target=auto_copy_loop, daemon=True).start()
    with AUTO_LOCK:
        allx = load_auto()
        for i in allx:  # older versions gave up when a download sat in a subfolder: retry those
            if i["status"] == "error" and "not found" in (i.get("note") or ""):
                i["status"], i["note"], i["misses"] = "downloading", "Retrying: looking in subfolders now", 0
        save_auto(allx)
        pending = [i for i in load_auto() if i["status"] in ("downloading", "copying")]
        for i in pending:
            if i["status"] == "copying":
                i["status"] = "downloading"  # app restarted mid-copy: try again (existing files are skipped)
        if pending:
            allitems = {i["id"]: i for i in load_auto()}
            allitems.update({i["id"]: i for i in pending})
            save_auto(list(allitems.values()))
    if pending:
        print(f"{len(pending)} grabbed download(s) waiting to auto-copy.")
    port = CFG["listen_port"]
    if IS_WINDOWS and not is_hidden() and "--console" not in sys.argv:
        try:
            path = install_autostart()
            launch_background()
            print("\n✓ Seedbox Picker is now running in the background, and will start by itself with Windows.")
            print(f"  Open http://localhost:{port} here, or http://<this-PC's-IP>:{port} from your other PC.")
            print("  You can close this window. To stop it, run stop.bat. Log: app.log")
            return
        except Exception as ex:
            print(f"Couldn't switch to background mode ({ex}); running in this window instead.")
    print(f"\nOpen http://localhost:{port} on this PC, or http://<this-PC's-IP>:{port} from your other computer.")
    print("Close this window to stop the app.\n")
    from waitress import serve  # production-grade server that works well on Windows

    serve(app, host=CFG["listen_host"], port=port, threads=8)


if __name__ == "__main__":
    main()
