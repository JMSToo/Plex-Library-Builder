"""
Plex Library Builder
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
DEFAULT_UPDATE_SOURCE = "github:JMSToo/Plex-Library-Builder"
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
RESUME_PATH = os.path.join(APP_DIR, "resume.json")  # copies to pick up again after a restart
UPDATE_PENDING = {"version": None}


def save_resume():
    """Remember unfinished copies you started by hand, so a restart (update, reboot) picks them up again."""
    with JOBS_LOCK:
        todo = [{"items": j["items"], "library": j["library"], "dest": j["dest"]}
                for j in JOBS.values() if j.get("manual") and j["status"] in ("queued", "running")]
    try:
        tmp = RESUME_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(todo, f, indent=1)
        os.replace(tmp, RESUME_PATH)
    except Exception as ex:
        print(f"Couldn't save resume list: {ex}")


def resume_jobs():
    try:
        with open(RESUME_PATH, "r", encoding="utf-8") as f:
            todo = json.load(f)
    except Exception:
        return 0
    for t in todo:
        job = new_job(t["items"], t["library"], t["dest"])
        job["manual"] = True
        log(job, "Picking this copy up again after a restart (files already copied are skipped).")
        threading.Thread(target=run_job, args=(job,), daemon=True).start()
    save_resume()
    return len(todo)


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
            if job.get("manual"):
                save_resume()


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
        has_seedbox=bool(CFG["seedbox"].get("host")),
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
    base = real_path(resolve_dest(library, folder, request.args.get("in", "")))
    if not os.path.isdir(base):
        return jsonify(folders=[], exists=False)
    names = sorted((e.name for e in os.scandir(base) if e.is_dir()), key=str.lower)
    return jsonify(folders=names, exists=True)


def _norm_title(n):
    import re
    n = re.sub(r"[\(\[]?\b(19|20)\d{2}\b[\)\]]?", " ", n.lower())
    return re.sub(r"[^a-z0-9]+", "", n.replace("&", "and"))


@app.get("/api/find_show")
def api_find_show():
    """Which of this library's drives already has a folder for this show, and its season folders."""
    library, name = request.args.get("library"), request.args.get("name") or ""
    if library not in CFG["libraries"]:
        abort(400, "Unknown library")
    want = _norm_title(name)
    if not want:
        return jsonify(matches=[])
    out = []
    for folder in CFG["libraries"][library]["paths"]:
        base = real_path(folder)
        try:
            entries = [e for e in os.scandir(base) if e.is_dir()]
        except OSError:
            continue
        for e in entries:
            have = _norm_title(e.name)
            if have == want or (len(want) >= 6 and have.startswith(want)):
                try:
                    seasons = sorted((x.name for x in os.scandir(e.path) if x.is_dir()), key=str.lower)
                except OSError:
                    seasons = []
                out.append({"folder": folder, "show": e.name, "seasons": seasons, "exact": have == want})
    out.sort(key=lambda m: not m["exact"])
    return jsonify(matches=out)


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
    job["manual"] = True
    save_resume()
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
                "complete": size > 0 and (left == 0 or (chunks_all > 0 and chunks_done == chunks_all)),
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


_SEARCH_CACHE = {}
_INDEXERS = {"at": 0, "list": None}


@app.get("/api/indexers")
def api_indexers():
    """The trackers set up in Prowlarr, so the page can ask each one at the same time."""
    base, key = prowlarr_cfg()
    if _INDEXERS["list"] is None or time.time() - _INDEXERS["at"] > 600:
        try:
            raw, _ = prowlarr_get(f"{base}/api/v1/indexer", key, timeout=20)
            _INDEXERS["list"] = [{"id": i["id"], "name": i.get("name", "")} for i in json.loads(raw)
                                 if i.get("enable") and i.get("protocol") in (None, "torrent")]
            _INDEXERS["at"] = time.time()
        except Exception as ex:
            return jsonify(indexers=[], error=str(ex))
    return jsonify(indexers=_INDEXERS["list"])


@app.get("/api/search")
def api_search():
    base, key = prowlarr_cfg()
    q = (request.args.get("q") or "").strip()
    if not q:
        abort(400, "Type something to search for")
    cat = request.args.get("cat", "")
    ix = request.args.get("indexer", "")
    ck = (q.lower(), cat, ix)
    hit = _SEARCH_CACHE.get(ck)
    if hit and time.time() - hit[0] < 300:
        return jsonify(results=hit[1], cached=True, secs=0)
    params = [("query", q), ("type", "search"), ("limit", "100")]
    for c in {"movies": ["2000"], "tv": ["5000"], "audio": ["3000", "7000"]}.get(cat, []):
        params.append(("categories", c))
    if ix.isdigit():
        params.append(("indexerIds", ix))
    url = f"{base}/api/v1/search?{urllib.parse.urlencode(params)}"
    t0 = time.time()
    try:
        raw, _ = prowlarr_get(url, key, timeout=90)
    except urllib.error.HTTPError as ex:
        abort(502, f"Prowlarr said {ex.code} {ex.reason}" + (" (check api_key)" if ex.code == 401 else ""))
    except Exception as ex:
        abort(502, f"Could not reach Prowlarr at {base} ({ex}). Is it running on your main PC?")
    secs = round(time.time() - t0, 1)
    out = _prowlarr_results(raw)
    print(f"[search] {q!r} indexer={ix or 'all'}: {len(out)} results in {secs}s")
    out.sort(key=lambda x: x["seeders"], reverse=True)
    if len(_SEARCH_CACHE) > 200:
        _SEARCH_CACHE.clear()
    _SEARCH_CACHE[ck] = (time.time(), out)
    return jsonify(results=out, secs=secs)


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


BROWSE_CATS = {  # Newznab category numbers, which Prowlarr maps for every tracker
    "movies": ["2000"], "tv": ["5000"], "anime": ["5070"], "music": ["3000"],
    "audiobooks": ["3030"], "books": ["7000"], "games": ["1000", "4050"], "apps": ["4000"],
}
_BROWSE_CACHE = {}


def _prowlarr_results(raw):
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
            "grabs": r.get("grabs") or 0,
            "date": r.get("publishDate", ""),
            "cats": [c.get("name", "") for c in (r.get("categories") or [])][:2],
            "url": r["downloadUrl"],
            "info": r.get("infoUrl") or "",
            "guid": r.get("guid") or r["downloadUrl"],
        })
    return out


def _age_days(iso):
    try:
        t = calendar.timegm(time.strptime(iso[:19], "%Y-%m-%dT%H:%M:%S"))
        return max(0.0, (time.time() - t) / 86400)  # some trackers' clocks run a few hours ahead
    except Exception:
        return None


@app.get("/api/browse")
def api_browse():
    """What's new on your trackers in a category, newest uploads from each tracker's own
    browse/RSS feed via Prowlarr, then ranked. Cached 10 minutes to go easy on the trackers."""
    base, key = prowlarr_cfg()
    cat = request.args.get("cat", "movies")
    if cat not in BROWSE_CATS:
        abort(400, "Unknown category")
    days = max(0.5, min(float(request.args.get("days") or 1), 30))
    ck = (cat, days)
    hit = _BROWSE_CACHE.get(ck)
    if hit and time.time() - hit[0] < 600 and not request.args.get("refresh"):
        items, note = hit[1], hit[2]
    else:
        pages = 6 if days <= 1 else 10 if days <= 3 else 15 if days <= 7 else 20
        seen, items, note = set(), [], ""
        for page in range(pages):
            params = [("query", ""), ("type", "search"), ("limit", "100"), ("offset", str(page * 100))]
            params += [("categories", c) for c in BROWSE_CATS[cat]]
            try:
                raw, _ = prowlarr_get(f"{base}/api/v1/search?{urllib.parse.urlencode(params)}", key, timeout=90)
            except urllib.error.HTTPError as ex:
                if items:
                    break
                abort(502, f"Prowlarr said {ex.code} {ex.reason}" + (" (check api_key)" if ex.code == 401 else ""))
            except Exception as ex:
                if items:
                    break
                abort(502, f"Could not reach Prowlarr at {base} ({ex}). Is it running on your main PC?")
            new = [r for r in _prowlarr_results(raw) if r["guid"] not in seen]
            if not new:
                break
            for r in new:
                seen.add(r["guid"])
            items += new
            ages = [a for a in (_age_days(r["date"]) for r in new) if a is not None]
            if ages and min(ages) > days:
                break  # this page is already older than the window
        ages = [a for a in (_age_days(r["date"]) for r in items) if a is not None]
        if ages and max(ages) < days * 0.8:
            note = f"Your trackers' feeds only reached back {max(ages):.0f} day(s), so this shows that much."
            if max(ages) < 1:
                note = f"Your trackers' feeds only reached back {max(ages) * 24:.0f} hours, so this shows that much."
        _BROWSE_CACHE[ck] = (time.time(), items, note)
    win = [r for r in items if (_age_days(r["date"]) or 0) <= days]
    sort = request.args.get("sort", "seeders")
    keyf = {"seeders": lambda r: (r["seeders"], r["grabs"]), "grabs": lambda r: (r["grabs"], r["seeders"]),
            "new": lambda r: r["date"]}.get(sort, lambda r: r["seeders"])
    win.sort(key=keyf, reverse=True)
    return jsonify(results=win[:60], total=len(win), note=note)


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
            if not waiting or UPDATE_PENDING["version"]:
                continue  # an update is waiting for the current copy: start new ones after the restart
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
    return jsonify(dict(check_update(), pending=UPDATE_PENDING["version"]))


def copies_running():
    with JOBS_LOCK:
        return any(j["status"] in ("queued", "running") for j in JOBS.values())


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
    if not CFG["seedbox"].get("host"):
        return Response(status=302, headers={"Location": "/get"})
    return Response(PAGE, mimetype="text/html")


PAGE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="theme-color" content="#0b0e14"><meta name="apple-mobile-web-app-capable" content="yes"><meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-title" content="Plex Builder"><link rel="manifest" href="/manifest.json"><link rel="icon" href="/icon.svg" type="image/svg+xml"><link rel="apple-touch-icon" href="/icon.png">
<title>Plex Library Builder</title>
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
.pane.find{border-top:3px solid var(--seed2)}
.pane.want{border-top:3px solid var(--ok)}
.want .ph .ic{filter:drop-shadow(0 0 10px rgba(61,220,151,.5))}
.wl-in{display:flex;gap:8px}.wl-in input{flex:1;padding:10px 12px;border-radius:12px;border:1px solid var(--line);background:#0f131c;color:var(--txt);font-size:14px}
.wl-in select{background:#1a2030;color:var(--txt);border:1px solid var(--line);border-radius:12px;padding:0 8px}
#wtext{width:100%;padding:10px;border-radius:12px;border:1px solid var(--line);background:#0f131c;color:var(--txt);font-family:inherit}
.wsum{display:flex;align-items:center;gap:12px;margin:12px 0 8px;flex-wrap:wrap}
.wring{width:54px;height:54px;border-radius:50%;display:grid;place-items:center;font-weight:800;font-size:13px}
.wring span{width:44px;height:44px;border-radius:50%;background:var(--panel);display:grid;place-items:center}
.wtabs{display:flex;gap:6px}
.wlist{max-height:46vh;overflow:auto;border:1px solid var(--line);border-radius:12px}
.wi{display:grid;grid-template-columns:34px 1fr auto;gap:8px;align-items:center;padding:7px 10px;border-bottom:1px solid #1b2232;font-size:13px}
.wi .n{color:#4b5468;font-size:11px;text-align:right}.wi .y{color:var(--mut)}
.wi .cl{display:block;font-size:11px;color:var(--plex2);opacity:.8;margin-top:2px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.wi .wb{display:flex;gap:6px;align-items:center}.wi button.mk{background:transparent;border:1px solid #2c3550;color:var(--mut)}.wi button.mk:hover{background:var(--ok);color:#0b0e14;border-color:var(--ok)}
.wi.have{opacity:.55}.wi .ok{color:var(--ok);font-size:12px}
.wi button{background:#253047;color:var(--txt);border:0;border-radius:9px;padding:5px 10px;cursor:pointer;font-size:12px}.wi button:hover{background:var(--seed);color:#0b0e14}
.find .ph .ic{filter:drop-shadow(0 0 10px rgba(76,201,240,.6))}
.leftcol{display:flex;flex-direction:column;gap:14px;min-width:0}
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
#mid.cp .pipe:last-of-type i{animation-delay:.45s}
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
/* hub: what's moving right now */
#go{position:relative}
#go::before{content:"";position:absolute;inset:-9px;border-radius:50%;opacity:0;transition:opacity .4s;z-index:-1;
 background:conic-gradient(from 0deg,transparent 0 55%,var(--hub1,#4cc9f0) 75%,var(--hub2,#7c5cff) 90%,transparent);filter:blur(2px)}
#mid.dl #go::before,#mid.cp #go::before{opacity:1;animation:spin 1.4s linear infinite}
#mid.cp{--hub1:#ffcd57;--hub2:#e5a00d}
#mid.cp #go::before{animation-duration:.9s}
@keyframes spin{to{transform:rotate(360deg)}}
#mid.dl #go:disabled,#mid.cp #go:disabled{filter:none}
#go.talk #gocount{font-size:12.5px;line-height:1.15;max-width:92px;text-align:center;font-weight:700}
#go.talk small{font-size:15px;font-weight:800;color:var(--txt)}
#mid.dl #go.talk #gocount{color:var(--seed2)}#mid.cp #go.talk #gocount{color:var(--plex2)}#mid.dl #go:disabled .inner,#mid.cp #go:disabled .inner{opacity:.75}
#mid.dl .pipe:first-child i,#mid.cp .pipe i{animation:drip 1.6s linear infinite}
#mid.dl .pipe:first-child i{background:var(--seed2);box-shadow:0 0 10px var(--seed2)}
#mid.cp .pipe i{animation-duration:.9s}
.pipe i:nth-child(5){animation-delay:1.3s!important}.pipe i:nth-child(6){animation-delay:.2s!important;left:2px}
#mid.dl .pipe:first-child::before{opacity:.5;background:linear-gradient(180deg,transparent,var(--seed2))}
#mid.cp .pipe::before{opacity:.55;background:linear-gradient(180deg,var(--seed),var(--plex2))}
#hubmsg{font-size:12px;text-align:center;color:var(--mut);min-height:30px;max-width:150px;line-height:1.35;overflow-wrap:anywhere}
#hubmsg b{display:block;font-size:13px}
#mid.dl #hubmsg b{color:var(--seed2)}#mid.cp #hubmsg b{color:var(--plex2)}
#hubmsg .bar{height:5px;margin-top:5px}
#mid.cp #hubmsg .bar>div{background:linear-gradient(90deg,var(--plex),var(--plex2))}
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
.subgrid{display:grid;grid-template-columns:1fr 150px;gap:8px}.subgrid.nos{grid-template-columns:1fr}.subgrid.nos #season{display:none}
.subhint{font-size:12px;color:var(--mut);margin-top:6px;min-height:15px}.subhint .new{color:var(--warn)}.subhint .hit{color:var(--ok)}
#show,#season{width:100%;padding:9px 11px;border-radius:10px;border:1px solid var(--line);background:#0f131c;color:var(--txt);font-size:14px}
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
.res{display:grid;grid-template-columns:1fr 70px 62px 74px 64px;gap:10px;align-items:center;padding:8px 10px;border-bottom:1px solid #1b2232;font-size:13px}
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
/* discover */
.disc{margin-bottom:12px}
.dh{display:flex;align-items:baseline;gap:8px;margin:2px 0 10px}.dh b{font-size:16px}
.dh .hl{background:linear-gradient(90deg,var(--seed2),var(--plex2));-webkit-background-clip:text;color:transparent;font-weight:800}
.cats{display:flex;gap:8px;overflow-x:auto;padding:2px 2px 8px}
.cat{flex:0 0 auto;display:flex;flex-direction:column;align-items:center;gap:4px;background:none;border:0;color:var(--mut);cursor:pointer;font-size:12px;min-width:62px}
.cat .o{width:46px;height:46px;border-radius:14px;display:grid;place-items:center;font-size:22px;background:#1a2030;border:1px solid var(--line);transition:.2s}
.cat:hover .o{transform:translateY(-2px);border-color:var(--seed)}
.cat.on{color:var(--txt);font-weight:600}.cat.on .o{background:linear-gradient(135deg,var(--seed),var(--plex));border-color:transparent;box-shadow:0 6px 20px rgba(124,92,255,.35);transform:rotate(-4deg)}
.range{display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin:4px 0 6px}
.pills{display:flex;background:#0f131c;border:1px solid var(--line);border-radius:999px;padding:3px}
.pills button{background:none;border:0;color:var(--mut);padding:5px 11px;border-radius:999px;cursor:pointer;font-size:12px}
.pills button.on{background:#2a2350;color:var(--txt);box-shadow:inset 0 0 0 1px var(--seed)}
.res .grab{color:var(--seed2);text-align:right;min-width:44px;font-size:12px}
.rank{font-weight:800;color:#4b5468;width:22px;text-align:right;font-size:13px}
.res.ranked{grid-template-columns:22px 1fr 70px 62px 74px 64px}
.reshead{display:grid;grid-template-columns:1fr 70px 62px 74px 64px;gap:10px;padding:4px 10px;font-size:11px;color:var(--mut);border-bottom:1px solid var(--line);position:sticky;top:0;background:var(--panel);z-index:1}
.reshead.ranked{grid-template-columns:22px 1fr 70px 62px 74px 64px}
.reshead span{cursor:pointer;text-align:right;user-select:none;white-space:nowrap}.reshead span:hover{color:var(--txt)}.reshead span.on{color:var(--seed2);font-weight:700}
.reshead span.l{text-align:left;cursor:default}
.res .age{font-size:11px;color:var(--mut)}
/* phones */
@media (max-width:640px){
 .top{padding:12px 12px 4px;justify-content:flex-start}.top h1{font-size:17px}
 .top>.btn{right:10px!important;top:9px!important;padding:6px 9px}
 .sub{display:none}
 #now{margin:4px 8px 10px!important}#nowcards,#fincards{grid-template-columns:minmax(0,1fr)!important}.steps{grid-template-columns:minmax(0,1fr) 14px minmax(0,1fr) 14px minmax(0,1fr)!important}
 .nc .tt{font-size:13px}.step{font-size:11px;padding:5px 4px}
 .wrap{padding:0 8px 18px}.body{padding:10px}.ph{padding:10px 12px}.ph .ic{font-size:24px}.ph .tag{display:none}
 .dh{flex-wrap:wrap}.dh #dsub{font-size:12px}
 .pills{overflow-x:auto;max-width:100%}.pills button{white-space:nowrap;padding:6px 10px}
 .cat{min-width:54px}.cat .o{width:42px;height:42px;font-size:20px}
 .search{flex-wrap:wrap}.search .qbox{flex:1 1 100%}.search select{flex:1;height:40px}.search .sbtn{flex:1;height:40px}
 .res,.res.ranked{grid-template-columns:1fr auto 58px;gap:8px;padding:9px 6px}
 .res .sz,.res .grab,.res .rank{display:none}
 .reshead,.reshead.ranked{grid-template-columns:1fr 70px 58px}.reshead span:not(.l):not(:last-child){display:none}.reshead.ranked span.l:first-child{display:none}
 .reshead span[onclick*=seeders]{display:block!important}
 .get{padding:9px 0}
 .row,.sorthead{grid-template-columns:28px 1fr 64px}.row .dt,.sorthead span:nth-child(4){display:none}
 #upd{left:8px;top:auto;bottom:12px;font-size:13px;padding:9px 14px}
 .mid{padding:8px 0!important}#go{width:110px;height:110px}#go .inner{width:94px;height:94px}
 .ver{display:none}
}
/* quality badges */
.qb{display:inline-flex;gap:3px;margin-right:6px;vertical-align:1px}
.qb i{font-style:normal;font-size:9.5px;font-weight:700;letter-spacing:.4px;padding:1px 5px;border-radius:5px;border:1px solid;line-height:13px}
.qb .k4{color:var(--plex2);border-color:rgba(255,205,87,.55);background:rgba(229,160,13,.1)}
.qb .hd{color:var(--seed2);border-color:rgba(76,201,240,.45)}
.qb .hd7,.qb .sd{color:var(--mut);border-color:#3a4256}
.qb .fx{color:#d9b8ff;border-color:rgba(124,92,255,.5)}
.qb .rx{color:var(--ok);border-color:rgba(61,220,151,.4)}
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
#now{margin:0 18px 16px;display:none;position:sticky;top:0;z-index:7;padding:8px 10px 10px;border-radius:0 0 16px 16px;
 background:rgba(11,14,20,.88);backdrop-filter:blur(10px);-webkit-backdrop-filter:blur(10px);box-shadow:0 10px 30px rgba(0,0,0,.35)}
#nowbody{max-height:42vh;overflow:auto}
#now .bolt{display:inline-block}
#now.live .bolt{animation:boltz 1.1s ease-in-out infinite;filter:drop-shadow(0 0 6px #ffcd57)}
@keyframes boltz{0%,100%{transform:scale(1) rotate(0)}30%{transform:scale(1.35) rotate(-12deg)}60%{transform:scale(.95) rotate(8deg)}}
#nowmini{margin-left:auto;display:none;align-items:center;gap:8px;font-size:13px;font-weight:700;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;max-width:55%}
#now.live #nowmini{display:flex}
#nowmini .dot{width:8px;height:8px;border-radius:50%;background:var(--seed2);box-shadow:0 0 10px var(--seed2);animation:blink 1s infinite;flex:0 0 auto}
#now.cp #nowmini{color:var(--plex2)}#now.cp #nowmini .dot{background:var(--plex2);box-shadow:0 0 10px var(--plex2)}
#now.dl #nowmini{color:var(--seed2)}
#nowmini .nm{color:var(--mut);font-weight:400;overflow:hidden;text-overflow:ellipsis}
#nowline{position:absolute;left:0;right:0;bottom:0;height:3px;border-radius:0 0 16px 16px;overflow:hidden;opacity:0;transition:opacity .3s}
#now.live #nowline{opacity:1}
#nowline>div{height:100%;width:0;transition:width .8s;background:linear-gradient(90deg,var(--seed),var(--seed2),var(--seed));background-size:200% 100%;animation:barflow 1.2s linear infinite}
#now.cp #nowline>div{background-image:linear-gradient(90deg,var(--plex),var(--plex2),var(--plex))}
#now.live::before{content:"";position:absolute;inset:0;border-radius:inherit;pointer-events:none;
 background:linear-gradient(100deg,transparent 30%,rgba(255,255,255,.06) 50%,transparent 70%);background-size:250% 100%;animation:sweep 2.4s linear infinite}
@keyframes sweep{from{background-position:150% 0}to{background-position:-100% 0}}
#now{border:2px solid transparent;border-top:0}
#now.live{background:linear-gradient(100deg,rgba(20,16,44,.92),rgba(10,30,44,.92),rgba(20,16,44,.92)) padding-box,
 linear-gradient(90deg,var(--seed),var(--seed2),var(--plex2),var(--plex),var(--seed)) border-box;
 background-size:200% 100%,300% 100%;animation:livebord 3s linear infinite,nowwash 6s ease-in-out infinite,liveglow 2s ease-in-out infinite}
#now.live.cp{background:linear-gradient(100deg,rgba(44,30,8,.92),rgba(30,18,44,.92),rgba(44,30,8,.92)) padding-box,
 linear-gradient(90deg,var(--plex),var(--plex2),var(--seed2),var(--seed),var(--plex)) border-box;
 background-size:200% 100%,300% 100%;animation:livebord 1.6s linear infinite,nowwash 4s ease-in-out infinite,liveglowp 2s ease-in-out infinite}
@keyframes nowwash{0%,100%{background-position:0 0,0 0}50%{background-position:100% 0,150% 0}}
#now.live::before{background:linear-gradient(100deg,transparent 25%,rgba(76,201,240,.10) 42%,rgba(255,255,255,.12) 50%,rgba(124,92,255,.10) 58%,transparent 75%);background-size:250% 100%}
#now.live.cp::before{background:linear-gradient(100deg,transparent 25%,rgba(229,160,13,.12) 42%,rgba(255,240,200,.14) 50%,rgba(255,205,87,.12) 58%,transparent 75%);background-size:250% 100%}
#now.live #nowmini{background:linear-gradient(90deg,var(--seed2),#a78bfa,var(--seed2));background-size:200% 100%;-webkit-background-clip:text;background-clip:text;color:transparent;animation:textflow 2s linear infinite}
#now.live.cp #nowmini{background-image:linear-gradient(90deg,var(--plex2),#fff1c2,var(--plex),var(--plex2))}
#now.live #nowmini .nm{-webkit-text-fill-color:var(--mut);color:var(--mut)}
@keyframes textflow{to{background-position:-200% 0}}
#now.live #nowmini .dot{width:10px;height:10px;background:radial-gradient(circle,#fff 0,var(--seed2) 45%,var(--seed) 100%);box-shadow:0 0 12px var(--seed2),0 0 22px var(--seed);animation:dotpulse 1s ease-in-out infinite}
#now.live.cp #nowmini .dot{background:radial-gradient(circle,#fff 0,var(--plex2) 45%,var(--plex) 100%);box-shadow:0 0 12px var(--plex2),0 0 22px var(--plex)}
@keyframes dotpulse{50%{transform:scale(1.5);opacity:.75}}
#now.live #nowline{height:4px}
#now.live #nowline>div{background-image:linear-gradient(90deg,var(--seed),var(--seed2),#a78bfa,var(--seed2),var(--seed));box-shadow:0 0 10px var(--seed2)}
#now.live.cp #nowline>div{background-image:linear-gradient(90deg,var(--plex),var(--plex2),#fff1c2,var(--plex2),var(--plex));box-shadow:0 0 10px var(--plex2)}
@media (max-width:640px){#nowbody{max-height:34vh}}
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
<div class="top"><a class="btn" style="position:absolute;left:18px;top:16px;text-decoration:none" href="/get">⬇ Get videos</a><button class="btn" style="position:absolute;right:18px;top:16px" onclick="openSettings()">⚙ Settings</button><h1><span class="s">☁ Seedbox</span> &nbsp;➜&nbsp; <span class="p">🖥 Plex PC</span></h1></div>
<div class="sub">Pick on the left · choose where it goes on the right · hit the button in the middle. Nothing is ever deleted or overwritten.</div>
<section id="now" data-col="now"><div class="nh" onclick="toggleCol('now')"><button class="tog" title="Collapse / expand">▾</button><h2><span class="bolt">⚡</span> Now</h2><span class="muted" id="nowsum">Your latest grabs and copies, from seedbox to Plex</span><span id="nowmini"></span></div><div id="nowline"><div></div></div>
 <div id="nowbody"><div id="nowcards"></div><details id="findrawer" ontoggle="localStorage.finOpen=this.open?1:''"><summary id="finsum"></summary><div id="fincards"></div></details></div></section>
<div class="wrap" id="wrap">
 <div class="leftcol">
 <section class="pane find" data-col="find" id="findpane" style="display:none">
  <div class="ph" onclick="toggleCol('find')"><button class="tog" title="Collapse / expand">▾</button><span class="ic">🔭</span><div><h2>Discover</h2><div class="tag">Trending and search on your trackers</div></div></div>
  <div class="body">
   <div id="searchwrap">
    <div class="disc" id="disc">
     <div class="dh"><b>🔥 <span class="hl" id="dtitle">Top movies</span></b><span class="muted" id="dsub">from the past day, on your trackers</span><span class="grow" style="flex:1"></span><span class="link" onclick="loadBrowse(true)" title="Fetch fresh results">↻</span></div>
     <div class="cats" id="cats"></div>
     <div class="range"><div class="pills" id="ranges"></div><div class="pills" id="sorts"></div></div>
    </div>
    <form class="search" onsubmit="event.preventDefault();doSearch()">
     <span class="qbox"><input id="q" placeholder="🔍 Search TorrentLeech &amp; IPTorrents..." autocomplete="off" oninput="qClearShow()"><button type="button" id="qclear" title="Clear search and results" onclick="clearSearch()">✕</button></span>
     <select id="qcat"><option value="">All</option><option value="movies">Movies</option><option value="tv">TV</option><option value="audio">Audio</option></select>
     <button class="sbtn">Search</button>
    </form>
    <div id="sres"></div>
   </div>
  </div>
 </section>
 <section class="pane seed" data-col="seed">
  <div class="ph" onclick="toggleCol('seed')"><button class="tog" title="Collapse / expand">▾</button><span class="ic">☁️</span><div><h2>Seedbox</h2><div class="tag">Your downloads in the cloud</div></div><span class="grow"></span><button class="btn" onclick="event.stopPropagation();load(cur);torrents()">↻ Refresh</button></div>
  <div class="body">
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
 <section class="pane want" data-col="want">
  <div class="ph" onclick="toggleCol('want')"><button class="tog" title="Collapse / expand">▾</button><span class="ic">🎯</span><div><h2>Want list</h2><div class="tag">What's on your list that you don't have yet</div></div></div>
  <div class="body">
   <div class="wl-in"><input id="wurl" placeholder="Paste a Letterboxd or IMDb list address" autocomplete="off" onkeydown="if(event.key=='Enter')wantCheck()">
    <select id="wkind"><option value="movie">Movies</option><option value="tv">TV shows</option></select>
    <button class="sbtn" onclick="wantCheck()">Check</button></div>
   <div class="muted" style="margin:6px 2px"><span class="link" onclick="$('wtextwrap').style.display=$('wtextwrap').style.display=='none'?'block':'none'">or paste a list / CSV export</span></div>
   <div id="wtextwrap" style="display:none"><textarea id="wtext" rows="5" placeholder="One per line, like: The Godfather (1972)&#10;Or a whole IMDb list page (Ctrl+A, Ctrl+C on the page), or a Letterboxd / IMDb CSV export"></textarea>
    <label class="link" style="display:inline-block;margin-top:4px">📄 open a .csv file<input type="file" accept=".csv,.txt" style="display:none" onchange="wantFile(this.files[0])"></label></div>
   <div id="wsum"></div><div id="wres"></div>
  </div>
 </section>
 </div>
 <div class="mid" id="mid">
  <div class="pipe"><i></i><i></i><i></i><i></i><i></i><i></i></div>
  <button id="go" disabled onclick="openConfirm()"><span class="inner"><span class="arrow">➜</span><span id="gocount">Pick files</span><small id="gosub">to Plex PC</small></span></button>
  <div id="hubmsg"></div>
  <div class="pipe"><i></i><i></i><i></i><i></i><i></i><i></i></div>
 </div>
 <section class="pane plex" data-col="plex">
  <div class="ph" onclick="toggleCol('plex')"><button class="tog" title="Collapse / expand">▾</button><span class="ic">🖥️</span><div><h2>Plex PC</h2><div class="tag">Where your files will land</div></div></div>
  <div class="body">
   <div class="lbl">1 · Library</div><div class="libs" id="libs"></div>
   <div class="lbl">2 · Drive</div><div id="drives"></div>
   <div class="lbl" id="sublbl">3 · Subfolder</div>
   <div class="subgrid" id="subgrid"><input id="show" list="subs" placeholder="Leave empty to drop it straight in" oninput="showChanged()" autocomplete="off"><datalist id="subs"></datalist>
    <input id="season" list="seasons" placeholder="Season" oninput="showDest()" autocomplete="off"><datalist id="seasons"></datalist></div>
   <div class="subhint" id="subhint"></div>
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
 try{const se=await api("/api/search_enabled");if(se.enabled){$("findpane").style.display="block";loadBrowse()}}catch(e){}
 applyCols();if(localStorage.finOpen)$("findrawer").open=true;if(localStorage.wurl)$("wurl").value=localStorage.wurl;
 renderSortHead();autos();setInterval(autos,3000);
 checkUpdate();setInterval(checkUpdate,10*60*1000);
}
let lastResults=[];
const BCATS=[["movies","🎬","Movies"],["tv","📺","TV"],["anime","🍥","Anime"],["music","🎵","Music"],["audiobooks","🎧","Audiobooks"],["books","📚","Books"],["games","🎮","Games"],["apps","💾","Apps"]];
const BRANGES=[[1,"24 hrs"],[2,"2 days"],[3,"3 days"],[7,"1 week"],[14,"2 weeks"],[30,"1 month"]];
const BSORTS=[["seeders","Most seeded"],["grabs","Most snatched"],["new","Newest"]];
let bcat=localStorage.bcat||"movies",bdays=+(localStorage.bdays||1),bsort=localStorage.bsort||"seeders",browsing=true;
function renderDisc(){
 $("cats").innerHTML=BCATS.map(([k,e,n])=>`<button class="cat ${k==bcat?"on":""}" onclick="setB('cat','${k}')"><span class="o">${e}</span>${n}</button>`).join("");
 $("ranges").innerHTML=BRANGES.map(([d,n])=>`<button class="${d==bdays?"on":""}" onclick="setB('days',${d})">${n}</button>`).join("");
 $("sorts").innerHTML=BSORTS.map(([k,n])=>`<button class="${k==bsort?"on":""}" onclick="setB('sort','${k}')">${n}</button>`).join("");
 const c=BCATS.find(x=>x[0]==bcat),r=BRANGES.find(x=>x[0]==bdays);
 $("dtitle").textContent=(bsort=="new"?"Newest in ":"Top ")+c[2];$("dsub").textContent=`from the past ${r[1].replace("24 hrs","day").replace(/^1 /,"")}, on your trackers`;
}
function libForCat(k){const want={movies:"movie",tv:"tv",anime:"anime",music:"music",audiobooks:"audio",books:"book"}[k];if(!want)return -1;
 return libs.findIndex(l=>{const n=l.name.toLowerCase();return want=="tv"?(n.includes("tv")||n.includes("show")):n.includes(want)})}
function setB(what,v){if(what=="cat"){bcat=v;localStorage.bcat=v;const i=libForCat(v);if(i>=0&&libs[i]!==lib)pickLib(i)}
 if(what=="days"){bdays=v;localStorage.bdays=v}if(what=="sort"){bsort=v;localStorage.bsort=v}renderDisc();loadBrowse()}
let browseSeq=0;
async function loadBrowse(refresh){
 browsing=true;$("disc").style.display="block";renderDisc();const my=++browseSeq;
 $("sres").innerHTML='<div class="muted" style="padding:10px">🔥 Checking what\'s hot on your trackers... (longer time ranges take a little longer)</div>';
 try{const d=await api("/api/browse?"+new URLSearchParams({cat:bcat,days:bdays,sort:bsort,...(refresh?{refresh:1}:{})}));if(my!=browseSeq||!browsing)return;
  showResults(d.results,true,d.note)}
 catch(e){if(my==browseSeq)$("sres").innerHTML=`<div class="warn" style="padding:10px">${esc(e.message)}</div>`}
}
function ago(iso){let h=(Date.now()-new Date(iso))/36e5;if(isNaN(h))return"";h=Math.max(h,0);return h<1?Math.max(1,Math.round(h*60))+"m ago":h<48?Math.round(h)+"h ago":Math.round(h/24)+"d ago"}
function qual(n){const b=[],t=" "+n.replace(/[._]/g," ")+" ";
 if(/\b(2160p|4k|uhd)\b/i.test(t))b.push(["k4","4K"]);else if(/\b1080[pi]\b/i.test(t))b.push(["hd","1080p"]);else if(/\b720p\b/i.test(t))b.push(["hd7","720p"]);else if(/\b(480p|576p|dvdrip|sdtv)\b/i.test(t))b.push(["sd","SD"]);
 if(/\b(dv|dovi|dolby vision)\b/i.test(t))b.push(["fx","DV"]);else if(/\bhdr(10)?(\+|plus)?\b/i.test(t))b.push(["fx","HDR"]);
 if(/\bremux\b/i.test(t))b.push(["rx","REMUX"]);
 return b.length?`<span class="qb">${b.map(([c,x])=>`<i class="${c}">${x}</i>`).join("")}</span>`:""}
let wantItems=[],wantShow="missing";
function wantFile(f){if(!f)return;const r=new FileReader();r.onload=()=>{$("wtext").value=r.result;$("wurl").value="";wantCheck()};r.readAsText(f)}
async function wantCheck(){
 const text=$("wtext").value,useText=$("wtextwrap").style.display!="none"&&text.trim(),url=useText?"":$("wurl").value.trim();if(url)localStorage.wurl=url;
 $("wsum").innerHTML='<div class="muted" style="margin:10px 2px">🎯 Reading the list and checking your Plex folders... (big lists take a minute)</div>';$("wres").innerHTML="";
 try{const d=await api("/api/wantlist",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({url,text:useText?text:"",kind:$("wkind").value})});
  wantItems=d.items.map((x,i)=>({...x,n:i+1}));wantD=d;wantSummary(d.have);
 }catch(e){$("wsum").innerHTML=`<div class="warn" style="margin:10px 2px">${esc(e.message)}</div>`;if(/Ctrl\+A/.test(e.message)){$("wtextwrap").style.display="block";$("wtext").focus()}}
}
let wantD=null;
function wantSummary(have){const d=wantD;if(!d)return;const pct=d.total?Math.round(100*have/d.total):0;
  $("wsum").innerHTML=`<div class="wsum"><div class="wring" style="background:conic-gradient(var(--ok) ${pct}%,#253047 0)"><span>${pct}%</span></div>
   <div><b>You have ${have} of ${d.total}</b><div class="muted">${d.total-have} still to get · checked ${d.plex!=null?d.plex+" titles in Plex and ":""}${d.scanned} items in your Plex folders</div></div>
   <span style="flex:1"></span><div class="pills wtabs" id="wtabs"></div></div>`;renderWant()}
function renderWant(){
 $("wtabs").innerHTML=[["missing","Missing"],["have","Have"],["all","All"]].map(([k,n])=>`<button class="${k==wantShow?"on":""}" onclick="wantShow='${k}';renderWant()">${n}</button>`).join("");
 const list=wantItems.filter(x=>wantShow=="all"||(wantShow=="have")==x.have);
 $("wres").innerHTML=list.length?`<div class="wlist">${list.map(x=>`<div class="wi ${x.have?"have":""}"><span class="n">${x.n}</span><span>${esc(x.title)} <span class="y">${x.year||""}</span>${x.close&&!x.have?`<span class="cl" title="Closest name in your library. If that's the same film, click Have it">≈ ${esc(x.close)}</span>`:""}</span>
  <span class="wb">${x.have?`<span class="ok">✓ ${x.manual?"you have it":x.where?"in "+esc(x.where):"in Plex"}</span><button class="mk" title="Not actually in Plex" onclick="wantMark(${x.n},false)">✕</button>`:`<button class="mk" title="I already have this" onclick="wantMark(${x.n},true)">✓ Have it</button><button onclick='wantFind(${esc(JSON.stringify(x.title+(x.year?" "+x.year:"")))})'>🔍 Find</button>`}</span></div>`).join("")}</div>`:'<div class="muted" style="padding:8px">Nothing here.</div>'}
async function wantMark(n,have){const x=wantItems.find(i=>i.n==n);if(!x)return;
 try{await api("/api/wantlist/mark",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({title:x.title,year:x.year,have})});
  x.have=have;x.manual=true;const h=wantItems.filter(i=>i.have).length;wantSummary(h)}catch(e){alert(e.message)}}
function wantFind(q){const st=colState();if(st.find){toggleCol("find")}
 const i=libForCat($("wkind").value=="tv"?"tv":"movies");if(i>=0&&libs[i]!==lib)pickLib(i);
 $("q").value=q;$("qcat").value=$("wkind").value=="tv"?"tv":"movies";doSearch();$("findpane").scrollIntoView({behavior:"smooth",block:"start"})}
let resSort="seeders",resRanked=false,resNote="";
const RSORT={seeders:(a,b)=>b.seeders-a.seeders||(b.grabs||0)-(a.grabs||0),grabs:(a,b)=>(b.grabs||0)-(a.grabs||0)||b.seeders-a.seeders,
 size:(a,b)=>b.size-a.size,new:(a,b)=>(b.date||"").localeCompare(a.date||"")};
let resDir=1;
function sortRes(k){if(k==resSort)resDir=-resDir;else resDir=1;resSort=k;if(browsing&&k!="size"){bsort=k;localStorage.bsort=k;renderDisc()}showResults(lastResults,resRanked,resNote,true)}
function showResults(list,ranked,note,keep){if(!keep&&browsing){resSort=bsort;resDir=1}resRanked=ranked;resNote=note||"";const cmp=RSORT[resSort]||RSORT.seeders;list=[...list].sort((a,b)=>cmp(a,b)*resDir);lastResults=list;
 const hd=[["size","Size"],["seeders","▲ Seeds"],["grabs","⤓ Snatched"]].map(([k,n])=>`<span class="${resSort==k?"on":""}" onclick="sortRes('${k}')" title="Click again to reverse">${n}${resSort==k?(resDir>0?" ▼":" ▲"):""}</span>`).join("");
 $("sres").innerHTML=(note?`<div class="muted" style="padding:6px 10px">${esc(note)}</div>`:"")+(list.length?`<div class="reshead ${ranked?"ranked":""}">${ranked?"<span class='l'>#</span>":""}<span class="l" style="cursor:pointer" onclick="sortRes('new')">${resSort=="new"?`<b style='color:var(--seed2)'>${resDir>0?"Newest first":"Oldest first"}</b>`:"Name · age"}</span>${hd}<span></span></div>`:"")+(list.length?list.map((r,i)=>`<div class="res ${ranked?"ranked":""}">${ranked?`<span class="rank">${i+1}</span>`:""}<div class="t"><div title="${esc(r.title)}">${qual(r.title)}${esc(r.title)}</div>
   <div class="meta"><span class="ix">${esc(r.indexer)}</span>${esc(r.cats.filter(Boolean).join(" · "))}${r.date?" · "+ago(r.date):""}</div></div>
   <span class="sz">${fmt(r.size)}</span><span class="seed" title="seeders / leechers">▲${r.seeders}</span><span class="grab" title="times snatched">⤓${r.grabs||0}</span>
   <button class="get" id="get${i}" onclick="grab(${i})">Get</button></div>`).join(""):'<div class="muted" style="padding:10px">Nothing here for that time range.</div>');
 qClearShow()}
function qClearShow(){$("qclear").style.display=($("q").value||!browsing)?"block":"none"}
function clearSearch(){$("q").value="";lastResults=[];loadBrowse();qClearShow();$("q").focus()}
function colState(){try{return JSON.parse(localStorage.collapsed||"{}")}catch(e){return{}}}
function applyCols(){const st=colState();document.querySelectorAll("[data-col]").forEach(el=>el.classList.toggle("collapsed",!!st[el.dataset.col]))}
function toggleCol(k){const st=colState();st[k]=!st[k];localStorage.collapsed=JSON.stringify(st);applyCols()}
let indexers=null,searchSeq=0;
async function doSearch(){
 const q=$("q").value.trim();if(!q){clearSearch();return}
 browsing=false;browseSeq++;$("disc").style.display="none";const my=++searchSeq,cat=$("qcat").value;
 $("sres").innerHTML='<div class="muted" style="padding:10px">🔎 Searching your trackers...</div>';qClearShow();
 if(indexers===null){try{indexers=(await api("/api/indexers")).indexers}catch(e){indexers=[]}}
 const ixs=indexers.length>1?indexers:[{id:"",name:"your trackers"}];
 const st=Object.fromEntries(ixs.map(i=>[i.id,"⏳"]));let all=[],errs=[];const t0=Date.now();
 const status=()=>ixs.map(i=>`${esc(i.name)} ${st[i.id]}`).join(" · ");
 const paint=()=>{if(my!=searchSeq)return;showResults(all,false,status());if(!all.length&&Object.values(st).includes("⏳"))$("sres").innerHTML=`<div class="muted" style="padding:10px">🔎 ${status()}</div>`};
 await Promise.all(ixs.map(async i=>{
  try{const d=await api("/api/search?"+new URLSearchParams({q,cat,indexer:i.id}));all=all.concat(d.results);st[i.id]=`✓ ${d.results.length} (${d.cached?"instant":((Date.now()-t0)/1000).toFixed(1)+"s"})`}
  catch(e){st[i.id]="⚠";errs.push(`${i.name}: ${e.message}`)}
  paint()}));
 if(my==searchSeq&&!all.length&&errs.length)$("sres").innerHTML=`<div class="warn" style="padding:10px">${esc(errs.join(" · "))}</div>`;
}
async function grab(i){
 const r=lastResults[i];if(!folder){alert("Pick a drive on the Plex PC side first.");return}
 await autoPlace(r.title);
 const subfolder=subPath();
 const where=folder+(subfolder?"\\"+subfolder.replace(/\//g,"\\"):"");
 if(!confirm(`Get "${r.title}" (${fmt(r.size)})?\n\n1. Sends it to the seedbox to download\n2. When finished, copies it automatically to the Plex PC:\n   ${lib.name} → ${where}\n\nChange the library/drive on the right first if that's not where it should go.`))return;
 const b=$("get"+i);b.disabled=true;b.textContent="...";$("mid").classList.add("dl");$("hubmsg").innerHTML="<b>⬇ Sending to the seedbox...</b>";hubLabel=["Sending to","seedbox"];updateGo();
 try{const d=await api("/api/grab",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({url:r.url,title:r.title,library:lib.name,folder,subfolder})});
  b.textContent="✓";setTimeout(torrents,2000);autos();window.scrollTo({top:0,behavior:"smooth"});
 }catch(e){b.disabled=false;b.textContent="Get";alert(e.message)}
}
let lastJobs=[],lastAutos=[];
async function autos(){
 let d;try{d=await api("/api/auto")}catch(e){return}
 lastAutos=d.items;renderNow();hub();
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
  const se=await api("/api/search_enabled");if(se.enabled){$("findpane").style.display="block";autos();loadBrowse()}
  checkUpdate();
 }catch(e){$("s_msg").innerHTML=`<span class="warn">${esc(e.message)}</span>`}
}
async function checkUpdate(){
 try{const u=await api("/api/update/check");if(window._ver&&window._ver!=u.current){location.reload();return}window._ver=u.current;$("ver").textContent="v"+u.current;$("upd").style.display=u.available?"block":"none";
  if(u.pending)updWaiting()}catch(e){}
}
function updWaiting(){
 $("upd").textContent="⏳ Update waits for the copy to finish, then installs";
 if(!window._updPoll)window._updPoll=setInterval(checkUpdate,8000);
}
async function doUpdate(){
 const busy=lastJobs.some(j=>j.status=="running"||j.status=="queued");
 if(!confirm(busy?"A copy is running. The update will wait until it finishes, then install and restart by itself (copies are never cut off). OK?":"Install the update now? The app restarts itself (takes ~20 seconds). Your settings and password are kept."))return;
 $("upd").textContent="Updating...";
 const waitBack=()=>{$("upd").textContent="Restarting... (about 20s)";
  const t=setInterval(async()=>{try{const r=await fetch("/api/config",{cache:"no-store"});if(r.ok){clearInterval(t);location.reload()}}catch(e){}},2500)};
 try{const r=await api("/api/update/apply",{method:"POST"});if(r.deferred){updWaiting();return}waitBack()}
 catch(e){if(e instanceof TypeError){waitBack()}else{alert(e.message);$("upd").textContent="✨ Update available, click to install"}}
}
function pickLib(i){
 lib=libs[i];document.querySelectorAll(".lib").forEach(el=>el.classList.toggle("on",+el.dataset.i==i));
 const best=lib.folders.filter(f=>f.ok).sort((a,b)=>b.free-a.free)[0];folder=best?best.path:"";
 renderDrives();clearSub();loadSubs();
}
function renderDrives(){
 $("drives").innerHTML=lib.folders.map((f,i)=>{const used=f.total?100*(1-f.free/f.total):0;
  return `<label class="drive ${f.ok?"":"off"} ${f.path==folder?"on":""}" ${f.ok?`onclick="pickDrive(${i})"`:""}>
   <input type="radio" name="drv" ${f.path==folder?"checked":""} ${f.ok?"":"disabled"}>
   <div><div class="p">💾 ${esc(f.path)}</div>${f.ok?`<div class="bar"><div style="width:${used}%"></div></div><div class="f">${fmt(f.free)} free of ${fmt(f.total)}</div>`:`<div class="f">Drive not available right now</div>`}</div></label>`}).join("");
 showDest();
}
function pickDrive(i){folder=lib.folders[i].path;renderDrives();clearSub();loadSubs()}
let shows=new Set(),seasons=new Set(),seasonSeq=0;
const isTvLib=()=>{const n=(lib&&lib.name||"").toLowerCase();return n.includes("tv")||n.includes("show")||n.includes("anime")||n.includes("series")};
function clearSub(){$("show").value="";$("season").value="";seasons=new Set();$("seasons").innerHTML=""}
function subPath(){return [$("show").value.trim(),isTvLib()?$("season").value.trim():""].filter(Boolean).join("/")}
async function loadSubs(){
 const tv=isTvLib();$("subgrid").classList.toggle("nos",!tv);
 $("sublbl").innerHTML=tv?'3 · Show &amp; season <span style="text-transform:none;letter-spacing:0">(picked for you from the name when possible)</span>':'3 · Subfolder <span style="text-transform:none;letter-spacing:0">(optional)</span>';
 $("show").placeholder=tv?"Show name (leave empty to drop it straight in)":"Leave empty to drop it straight in";
 shows=new Set();$("subs").innerHTML="";if(!folder){showDest();return}
 const q=new URLSearchParams({library:lib.name,folder});
 try{const d=await api("/api/subfolders?"+q);shows=new Set(d.folders);$("subs").innerHTML=d.folders.map(n=>`<option value="${esc(n)}">`).join("")}catch(e){}
 showDest();
}
async function loadSeasons(){
 const show=$("show").value.trim(),my=++seasonSeq;seasons=new Set();$("seasons").innerHTML="";
 if(!show||!isTvLib()||!shows.has(show)){showDest();return}
 try{const d=await api("/api/subfolders?"+new URLSearchParams({library:lib.name,folder,in:show}));if(my!=seasonSeq)return;
  seasons=new Set(d.folders);$("seasons").innerHTML=d.folders.map(n=>`<option value="${esc(n)}">`).join("")}catch(e){}
 showDest();
}
let showT;function showChanged(){showDest();clearTimeout(showT);showT=setTimeout(loadSeasons,250)}
function seasonName(n,existing){const m=[...existing].find(x=>{const k=x.match(/(?:season|series|s)\s*0*(\d+)\s*$/i);return k&&+k[1]==n});if(m)return m;
 const two=[...existing].some(x=>/season\s+0\d/i.test(x));const one=[...existing].some(x=>/season\s+[1-9]$/i.test(x));
 return "Season "+(one&&!two?n:String(n).padStart(2,"0"))}
function parseRelease(t){const m=t.match(/^(.*?)[\s._-]+(?:S(\d{1,2})(?:E\d{1,3}|[\s._-]|$)|Season[\s._-]*(\d{1,2}))/i);
 if(!m)return null;let name=m[1].replace(/[._]+/g," ").replace(/\s+(19|20)\d{2}$/,"").replace(/\s+\((19|20)\d{2}\)$/,"").trim();return name?{show:name,season:+(m[2]||m[3])}:null}
async function autoPlace(title){
 if(!isTvLib())return false;const r=parseRelease(title);if(!r)return false;
 let match=null;try{const d=await api("/api/find_show?"+new URLSearchParams({library:lib.name,name:r.show}));match=d.matches.find(m=>lib.folders.some(f=>f.path==m.folder&&f.ok))}catch(e){}
 if(match){folder=match.folder;renderDrives();await loadSubs();$("show").value=match.show;await loadSeasons();$("season").value=seasonName(r.season,new Set(match.seasons))}
 else{$("show").value=r.show;await loadSeasons();$("season").value=seasonName(r.season,new Set())}
 showDest();return true}
function showDest(){
 const sub=subPath().replace(/\//g,"\\");
 const show=$("show").value.trim(),season=$("season").value.trim(),tv=isTvLib();
 let hint="";
 if(show){if(!shows.has(show))hint=`<span class="new">📁 New folder "${esc(show)}" will be created on this drive</span>`;
  else if(tv&&season&&!seasons.has(season))hint=`<span class="hit">✓ Found "${esc(show)}"</span> · <span class="new">📁 new season folder "${esc(season)}"</span>`;
  else hint=`<span class="hit">✓ Found "${esc(show)}"${tv&&season?" / "+esc(season):""} on this drive</span>`}
 $("subhint").innerHTML=hint;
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
   <span class="n">${e.dir?`<span class="dir" data-p="${esc(e.path)}" onclick="load(this.dataset.p)">📁 ${qual(e.name)}${esc(e.name)}</span>`:"📄 "+qual(e.name)+esc(e.name)}${badge}</span>
   <span class="sz">${e.dir?(t?fmt(t.size):""):fmt(e.size)}</span><span class="dt" title="${e.mtime?new Date(e.mtime*1000).toLocaleString():""}">${fdate(e.mtime)}</span></div>`}).join("")||'<div class="row"><span></span><span class="muted">Empty folder</span></div>';
 updateGo();
}
function pick(cb){cb.checked?picked.set(cb.dataset.p,1):picked.delete(cb.dataset.p);cb.closest(".row").classList.toggle("sel",cb.checked);updateGo();
 if(cb.checked&&picked.size==1)autoPlace(cb.dataset.p.split("/").pop())}
let hubLabel=null;
function updateGo(){const n=picked.size;$("go").disabled=!n;$("go").classList.toggle("pulse",n>0);
 const busy=!n&&hubLabel;$("go").classList.toggle("talk",!!busy);
 $("gocount").textContent=n?`Send ${n}`:busy?hubLabel[0]:"Pick files";$("gosub").textContent=n?"to Plex PC":busy?hubLabel[1]:"to Plex PC"}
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
 $("dlpanel").innerHTML=html;renderRows();hub();
}
function hub(){
 const run=lastJobs.filter(j=>j.status=="running"||j.status=="queued");
 const dl=[...tors.values()].filter(t=>!t.complete&&t.active);
 // grabs: from the moment Get is clicked until the copy to Plex is done
 const g=lastAutos.filter(a=>a.status=="downloading"||a.status=="copying");
 const gReady=g.filter(a=>a.status=="downloading"&&a.pct>=100),gWait=g.filter(a=>a.status=="downloading"&&(a.pct==null||a.pct<100));
 const cpOn=run.length>0||gReady.length>0,dlOn=!cpOn&&(dl.length>0||gWait.length>0);
 const m=$("mid");m.classList.toggle("cp",cpOn);m.classList.toggle("dl",dlOn);m.classList.toggle("flowing",cpOn);
 let h="";
 if(run.length){const tot=run.reduce((a,j)=>a+(j.bytes_total||0),0),done=run.reduce((a,j)=>a+(j.bytes_done||0),0),pct=tot?Math.round(100*done/tot):0;
  const cur=run.find(j=>j.current);h=`<b>🚚 Copying to Plex ${pct}%</b>${cur?esc(cur.current).slice(0,40):""}<div class="bar"><div style="width:${pct}%"></div></div>`}
 else if(gReady.length){h=`<b>📦 Downloaded!</b>Getting the copy to Plex ready...`}
 else if(!dl.length&&gWait.length){const a=gWait[0];h=`<b>⬇ ${a.pct!=null?"Seedbox downloading "+a.pct+"%":"Sending to the seedbox..."}</b>${esc(a.name).slice(0,40)}<div class="bar"><div style="width:${a.pct||0}%"></div></div>`}
 else if(dl.length){const rate=dl.reduce((a,t)=>a+(t.down_rate||0),0),sz=dl.reduce((a,t)=>a+t.size,0),dn=dl.reduce((a,t)=>a+t.size*t.pct/100,0),pct=sz?Math.round(100*dn/sz):0;
  h=`<b>⬇ Seedbox downloading ${pct}%</b>${dl.length} item${dl.length>1?"s":""}${rate?" · "+fmt(rate)+"/s":""}<div class="bar"><div style="width:${pct}%"></div></div>`}
 $("hubmsg").innerHTML=h;
 const cpPct=run.length?(()=>{const t=run.reduce((a,j)=>a+(j.bytes_total||0),0),d=run.reduce((a,j)=>a+(j.bytes_done||0),0);return t?Math.round(100*d/t):0})():0;
 const dlPct=dl.length?Math.round(100*dl.reduce((a,t)=>a+t.size*t.pct/100,0)/Math.max(1,dl.reduce((a,t)=>a+t.size,0))):(gWait.length&&gWait[0].pct!=null?Math.round(gWait[0].pct):null);
 hubLabel=run.length?["Moving to server",cpPct+"%"]:gReady.length?["Getting ready","to move"]:(dl.length||gWait.length)?(dlPct==null?["Sending to","seedbox"]:["Downloading to seedbox",dlPct+"%"]):null;
 const nowName=(run.find(j=>j.current)||{}).current||(g[0]||{}).name||(dl[0]||{}).name||"";
 const nw=$("now"),isCp=run.length>0||gReady.length>0;nw.classList.toggle("live",!!hubLabel);nw.classList.toggle("cp",!!hubLabel&&isCp);nw.classList.toggle("dl",!!hubLabel&&!isCp);
 if(hubLabel){nw.style.display="block";$("nowmini").innerHTML=`<span class="dot"></span>${esc(hubLabel[0])}${hubLabel[1]=="to move"?"":" "+esc(hubLabel[1])}<span class="nm">${esc(nowName)}</span>`;
  $("nowline").firstElementChild.style.width=(run.length?cpPct:gReady.length?100:(dlPct??8))+"%"}
 updateGo();
}
async function openConfirm(){
 if(!folder){alert("No available drive for this library.");return}
 const subfolder=subPath(),paths=[...picked.keys()];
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
 hub();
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


@setup_app.get("/icon.svg")
def setup_icon():
    return Response(ICON_SVG, mimetype="image/svg+xml")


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
    global CFG
    b = request.get_json(force=True) or {}
    no_seedbox = bool(b.get("no_seedbox"))
    if no_seedbox:
        CFG = {"seedbox": {"host": "", "username": ""}, "libraries": {}}
    else:
        r = _setup_connect(b)
        try:
            has_files = any(e["dir"] and e["name"] == "files" for e in r.list("/"))
        finally:
            r.close()
        CFG["seedbox"]["downloads_dir"] = "/files" if has_files else "/"
    cfg = CFG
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
        if not no_seedbox:
            import keyring
        sd = cfg["seedbox"]
        if not no_seedbox:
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
<button class="go" onclick="step1()">Test connection</button> <button class="sec" onclick="skipSeedbox()">I don't have a seedbox</button><div class="msg" id="m1"></div></div>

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

<div class="st" id="st4"><h2><span class="n">4</span>Finish</h2>
<div id="prow">
<p class="help">If you use <b>Prowlarr</b> (free, from prowlarr.com) to search your trackers, enter its address and API key (Prowlarr → Settings → General). You can also do this later in ⚙ Settings.</p>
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
let libs=[],pickFor=null,curPath="",noSeedbox=false;
function skipSeedbox(){noSeedbox=true;$("prow").style.display="none";if(!libs.length){addLib("Movies");addLib("TV Shows")}stepOn(3)}
function pdef(){if(!$("port").value||$("port").value=="21"||$("port").value=="22")$("port").value=$("protocol").value=="sftp"?"22":"21"}
function body(){const o={};for(const k of["host","protocol","port","username","password","rt_url","rt_user","rt_password","seedbox_base","home","prowlarr_url","prowlarr_key"])o[k]=$(k).value;
 o.untrusted=$("untrusted").checked;o.auto_update=$("auto_update").checked;if(!$("rt_sep").checked){o.rt_user="";o.rt_password=""}o.libraries=libs;o.no_seedbox=noSeedbox;return o}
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
 $("m4").innerHTML='<span class="ok">All set! Starting Plex Library Builder... (about 20 seconds)</span>';
 setTimeout(()=>{const t=setInterval(async()=>{try{const r=await fetch("/api/config",{cache:"no-store"});if(r.ok){clearInterval(t);location.href="/"}}catch(e){}},2000)},4000)}
 catch(e){$("m4").innerHTML=`<span class="bad">${esc(e.message)}</span>`}}
pdef();
</script></body></html>"""



def start_seedbox():
    """Log in to the seedbox and start the auto-copy watcher."""
    global PASSWORD, RUTORRENT_PASSWORD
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
    if CFG["seedbox"].get("host"):
        start_seedbox()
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
    n = resume_jobs()
    if n:
        print(f"Picking up {n} copy job(s) that a restart interrupted.")
    from waitress import serve  # production-grade server that works well on Windows

    serve(app, host=CFG["listen_host"], port=port, threads=8)


try:
    import webget  # Get videos page (Internet Archive and YouTube)
    webget.register(sys.modules[__name__])
except ImportError as ex:
    print(f"Get videos page unavailable: {ex}")


if __name__ == "__main__":
    main()
