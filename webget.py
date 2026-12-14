"""Get videos from Internet Archive, YouTube, a web page, a magnet link or a .torrent
into a Plex library folder. Magnet links and torrents are handed to qBittorrent on this PC,
which saves them straight into the folder you pick.

Only download what you have the right to: public domain, openly licensed,
your own uploads, or videos whose owner allows it.
"""
import base64
import datetime
import hashlib
import http.cookiejar
import html.parser
import ipaddress
import json
import os
import re
import shutil
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

from flask import Response, abort, jsonify, request

VIDEO_EXTS = (".mp4", ".mkv", ".m4v", ".avi", ".mov", ".mpg", ".mpeg", ".webm", ".ogv")
YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be"}
ARCHIVE_HOSTS = {"archive.org", "www.archive.org"}
TORRENT_KINDS = ("magnet", "torrent")

TORRENT_CACHE = {}  # link -> .torrent bytes, so picking files and sending fetch it once

core = None  # the main app module, set by register()
CANCELLED = set()


class Cancelled(Exception):
    pass


def link_kind(url):
    """'magnet', 'torrent', 'youtube', 'archive', 'web' (any other web address) or None."""
    if url.lower().startswith("magnet:?"):
        return "magnet" if info_hash(url) else None
    if re.fullmatch(r"upload:[0-9a-f]{40}", url):
        return "torrent"  # a .torrent file chosen on the page
    u = urllib.parse.urlparse(url)
    if u.scheme not in ("http", "https"):
        return None
    host = (u.hostname or "").lower()
    if host and u.path.lower().endswith(".torrent"):
        return "torrent"
    if host in YOUTUBE_HOSTS:
        return "youtube"
    if host in ARCHIVE_HOSTS:
        return "archive"
    return "web" if host else None


def info_hash(magnet):
    m = re.search(r"[?&]xt=urn:btih:([0-9a-fA-F]{40}|[A-Za-z2-7]{32})(?:&|$)", magnet)
    return m.group(1).lower() if m else None


def magnet_name(magnet):
    names = urllib.parse.parse_qs(magnet.partition("?")[2]).get("dn")
    return names[0] if names else "Magnet " + (info_hash(magnet) or "")[:12]


def is_video_link(url):
    return urllib.parse.urlparse(url).path.lower().endswith(VIDEO_EXTS)


def check_public(url):
    """Refuse addresses on this PC or the home network, so a pasted link can't reach them."""
    u = urllib.parse.urlparse(url)
    if u.scheme not in ("http", "https") or not u.hostname:
        raise ValueError("That is not a web address.")
    for info in socket.getaddrinfo(u.hostname, None):
        if not ipaddress.ip_address(info[4][0].split("%")[0]).is_global:
            raise ValueError("Links to this PC or your home network aren't allowed.")


class _PublicRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        check_public(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def open_web(url):
    check_public(url)
    url = urllib.parse.quote(url, safe=":/?&=#%+@!$,;'()*[]~")
    opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=core._ssl_context()),
                                         _PublicRedirects())
    return opener.open(urllib.request.Request(url, headers={"User-Agent": "PlexLibraryBuilder"}), timeout=60)


class _VideoLinks(html.parser.HTMLParser):
    def __init__(self):
        super().__init__()
        self.found = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "a":
            self.found.append(a.get("href"))
        elif tag in ("video", "source"):
            self.found.append(a.get("src"))
        elif tag == "meta" and (a.get("property") or "").startswith("og:video"):
            self.found.append(a.get("content"))


def video_name(url):
    return urllib.parse.unquote(os.path.basename(urllib.parse.urlparse(url).path))


def page_videos(url):
    """Video files a web page links to or plays directly, plus its magnet and .torrent links."""
    if is_video_link(url):
        check_public(url)
        found = [url]
    else:
        with open_web(url) as r:
            base = r.geturl()
            text = r.read(5 * 1024 * 1024).decode("utf-8", "replace")
        parser = _VideoLinks()
        parser.feed(text)
        found = [urllib.parse.urljoin(base, link.strip()) for link in parser.found if link]
    links = dict.fromkeys(u for u in found if link_kind(u) and is_video_link(u))
    torrents = dict.fromkeys(u for u in found if link_kind(u) in TORRENT_KINDS)
    return ([{"name": u, "label": video_name(u), "size": 0} for u in list(links)[:100]]
            + [{"link": u, "label": magnet_name(u) if link_kind(u) == "magnet" else video_name(u), "size": 0}
               for u in list(torrents)[:100]])


def archive_id(url):
    parts = urllib.parse.urlparse(url).path.split("/")
    if len(parts) > 2 and parts[1] in ("details", "download") and re.fullmatch(r"[\w.\-]+", parts[2]):
        return parts[2]
    return None


def _get_json(url, headers=None):
    req = urllib.request.Request(url, headers={"User-Agent": "PlexLibraryBuilder", **(headers or {})})
    with urllib.request.urlopen(req, timeout=30, context=core._ssl_context()) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


# ---- search ---------------------------------------------------------------

def search_archive(q):
    words = " ".join(re.findall(r"[\w']+", q))
    if not words:
        return []
    params = [("q", f"({words}) AND mediatype:movies"), ("rows", "25"), ("output", "json"),
              ("sort[]", "downloads desc")]
    params += [("fl[]", f) for f in ("identifier", "title", "year", "licenseurl")]
    docs = _get_json("https://archive.org/advancedsearch.php?" + urllib.parse.urlencode(params))["response"]["docs"]
    out = []
    for d in docs:
        lic = d.get("licenseurl") or ""
        note = [str(d.get("year") or ""), "license listed" if lic else "no license listed"]
        ident = d["identifier"]
        out.append({"title": str(d.get("title") or ident),
                    "url": "https://archive.org/details/" + ident,
                    "torrent": f"https://archive.org/download/{ident}/{ident}_archive.torrent",
                    "note": " · ".join(n for n in note if n)})
    return out


def search_youtube(q):
    import yt_dlp
    with yt_dlp.YoutubeDL({"quiet": True, "extract_flat": True, "skip_download": True}) as y:
        found = y.extract_info(f"ytsearch15:{q}", download=False)
    out = []
    for e in found.get("entries") or []:
        secs = int(e.get("duration") or 0)
        length = f"{secs // 3600}:{secs // 60 % 60:02}:{secs % 60:02}" if secs else ""
        out.append({"title": e.get("title") or e.get("id"),
                    "url": "https://www.youtube.com/watch?v=" + e["id"],
                    "note": " · ".join(n for n in (e.get("channel") or e.get("uploader") or "", length) if n)})
    return out


def search_indexers(q):
    """Magnet and torrent results from the indexers set up in the user's own Prowlarr."""
    base, key = core.prowlarr_cfg()
    params = urllib.parse.urlencode({"query": q, "type": "search", "limit": "100"})
    raw, _ = core.prowlarr_get(f"{base}/api/v1/search?{params}", key, timeout=90)
    found = []
    for r in json.loads(raw):
        links = [str(r.get(k) or "") for k in ("magnetUrl", "guid", "downloadUrl")]
        link = next((x for x in links if x.lower().startswith("magnet:?")), "") or links[2] or links[0]
        if r.get("protocol") not in (None, "torrent") or not link:
            continue
        seeders = r.get("seeders") or 0
        size = r.get("size") or 0
        note = [r.get("indexer") or "", core.human(size), f"{seeders} seeders"]
        found.append({"title": r.get("title") or "?", "url": r.get("infoUrl") or "", "link": link,
                      "note": " · ".join(n for n in note if n), "seeders": seeders, "size": size,
                      "added": _added(r), "indexer": r.get("indexer") or ""})
    found.sort(key=lambda f: -f["seeders"])
    return found[:100]


def _added(r):
    """When the release was posted, as seconds since 1970 (0 if the indexer doesn't say)."""
    try:
        d = datetime.datetime.fromisoformat(str(r.get("publishDate") or "").replace("Z", "+00:00"))
        if d.tzinfo is None:
            d = d.replace(tzinfo=datetime.timezone.utc)
        return int(d.timestamp())
    except ValueError:
        pass
    try:
        return int(time.time() - float(r["age"]) * 86400) if r.get("age") is not None else 0
    except (TypeError, ValueError):
        return 0


def from_prowlarr(url):
    p = (core.CFG.get("prowlarr") or {}).get("url") or ""
    return bool(p) and url.startswith(p.rstrip("/") + "/")


def archive_files(item):
    """Video files inside an Internet Archive item, biggest first."""
    meta = _get_json("https://archive.org/metadata/" + urllib.parse.quote(item))
    files = [{"name": f["name"], "size": int(f.get("size") or 0)}
             for f in meta.get("files") or []
             if f.get("name", "").lower().endswith(VIDEO_EXTS) and str(f.get("private", "")).lower() != "true"]
    return sorted(files, key=lambda f: -f["size"])


# ---- downloading ------------------------------------------------------------

def _check_cancel(job):
    if job["id"] in CANCELLED:
        raise Cancelled()


def _check_space(dest, need):
    free = shutil.disk_usage(dest).free
    if free < need + 1024 ** 3:  # keep at least 1 GB spare
        raise RuntimeError(f"Not enough free space: need {core.human(need)}, have {core.human(free)}.")


def _keep(job, source, target):
    """Move a finished file into place without ever overwriting one."""
    if os.path.exists(target):
        core.log(job, f"SKIPPED (already exists, not overwritten): {target}")
        return False
    os.rename(source, target)
    core.log(job, f"Saved: {target}")
    return True


def _download_archive(job, item, files, dest, name, work):
    sizes = {f["name"]: f["size"] for f in archive_files(item)}
    wanted = [f for f in files if f in sizes]
    if not wanted:
        raise RuntimeError("None of the chosen files are in this Internet Archive item.")
    job["bytes_total"] = sum(sizes[f] for f in wanted)
    _check_space(dest, job["bytes_total"])
    saved = False
    for f in wanted:
        base = os.path.basename(f)
        if name and len(wanted) == 1:
            base = name + os.path.splitext(base)[1].lower()
        target = os.path.join(dest, core.safe_local_name(base))
        if os.path.exists(target):
            core.log(job, f"SKIPPED (already exists, not overwritten): {target}")
            job["bytes_done"] += sizes[f]
            continue
        job["current"] = base
        url = f"https://archive.org/download/{urllib.parse.quote(item)}/{urllib.parse.quote(f)}"
        partial = os.path.join(work, "download.partial")
        req = urllib.request.Request(url, headers={"User-Agent": "PlexLibraryBuilder"})
        got = 0
        with urllib.request.urlopen(req, timeout=60, context=core._ssl_context()) as r, open(partial, "wb") as out:
            while True:
                _check_cancel(job)
                chunk = r.read(1 << 20)
                if not chunk:
                    break
                out.write(chunk)
                got += len(chunk)
                job["bytes_done"] += len(chunk)
        if sizes[f] and got != sizes[f]:
            raise RuntimeError(f"{base}: the download was cut off. Try again.")
        saved |= _keep(job, partial, target)
    return saved


def _download_web(job, files, dest, name, work):
    saved = False
    for url in files:
        base = video_name(url)
        if name and len(files) == 1:
            base = name + os.path.splitext(base)[1].lower()
        target = os.path.join(dest, core.safe_local_name(base))
        if os.path.exists(target):
            core.log(job, f"SKIPPED (already exists, not overwritten): {target}")
            continue
        job["current"] = base
        partial = os.path.join(work, "download.partial")
        with open_web(url) as r, open(partial, "wb") as out:
            if (r.headers.get_content_type() or "").startswith("text/"):
                raise RuntimeError(f"{base}: the site sent a web page instead of a video.")
            size = int(r.headers.get("Content-Length") or 0)
            _check_space(dest, size)
            job["bytes_total"], job["bytes_done"] = size, 0
            while True:
                _check_cancel(job)
                chunk = r.read(1 << 20)
                if not chunk:
                    break
                out.write(chunk)
                job["bytes_done"] += len(chunk)
        if size and job["bytes_done"] != size:
            raise RuntimeError(f"{base}: the download was cut off. Try again.")
        saved |= _keep(job, partial, target)
    return saved


def _download_youtube(job, url, dest, name, work):
    import yt_dlp

    done_bytes = {}

    def progress(d):
        _check_cancel(job)
        key = d.get("filename")
        done_bytes[key] = d.get("downloaded_bytes") or 0
        job["bytes_done"] = sum(done_bytes.values())
        total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
        job["bytes_total"] = max(job["bytes_total"], int(total), job["bytes_done"])
        job["current"] = os.path.basename(key or "")

    template = (name.replace("%", "%%") if name else "%(title).150B") + ".%(ext)s"
    opts = {"quiet": True, "noprogress": True, "noplaylist": True, "windowsfilenames": True,
            "format": "bv*+ba/b", "format_sort": ["res:1080", "vcodec:h264", "acodec:aac"],
            "merge_output_format": "mp4", "outtmpl": os.path.join(work.replace("%", "%%"), template),
            "progress_hooks": [progress]}
    try:
        import imageio_ffmpeg  # bundled ffmpeg, to join YouTube's separate video and audio
        opts["ffmpeg_location"] = imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        pass
    try:
        import deno  # YouTube downloads need a JavaScript runtime
        opts["js_runtimes"] = {"deno": {"path": deno.find_deno_bin()}}
    except Exception:
        pass
    with yt_dlp.YoutubeDL(opts) as y:
        y.download([url])
    _check_cancel(job)
    finished = [f for f in os.listdir(work) if f.lower().endswith(VIDEO_EXTS)]
    if len(finished) != 1:
        raise RuntimeError("The download did not produce a single video file. Run start.bat to update, then retry.")
    return _keep(job, os.path.join(work, finished[0]), os.path.join(dest, finished[0]))


# ---- magnet links and .torrent files: handed to qBittorrent -----------------

class QBitError(RuntimeError):
    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code


class QBit:
    """The small part of qBittorrent's Web API this app needs (4.x and 5.x)."""

    def __init__(self, url=None, username=None, password=None):
        cfg = (core.CFG or {}).get("qbittorrent") or {}
        self.url = (url or cfg.get("url") or core.DEFAULT_QBIT_URL).rstrip("/")
        user = cfg.get("username") or "" if username is None else username
        pw = core.qbit_password(self.url, user) if password is None else password
        handlers = [urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())]
        if self.url.startswith("https:"):
            handlers.append(urllib.request.HTTPSHandler(context=core._ssl_context()))
        self.opener = urllib.request.build_opener(*handlers)
        if user:
            reply = self.call("auth/login", {"username": user, "password": pw}, post=True)
            if reply.strip() == b"Fails.":
                raise QBitError("qBittorrent refused the username or password. Check them in Settings.", 401)

    def call(self, path, params=None, post=False, torrent=None):
        url = f"{self.url}/api/v2/{path}"
        headers = {"Referer": self.url}
        data = None
        if torrent is not None or (post and path == "torrents/add"):
            boundary = "----plb" + uuid.uuid4().hex
            parts = [f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
                     for k, v in (params or {}).items()]
            if torrent is not None:
                parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="torrents"; filename="add.torrent"\r\n'
                             "Content-Type: application/x-bittorrent\r\n\r\n".encode() + torrent + b"\r\n")
            data = b"".join(parts) + f"--{boundary}--\r\n".encode()
            headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
        elif post:
            data = urllib.parse.urlencode(params or {}).encode()
        elif params:
            url += "?" + urllib.parse.urlencode(params)
        try:
            with self.opener.open(urllib.request.Request(url, data=data, headers=headers), timeout=30) as r:
                return r.read()
        except urllib.error.HTTPError as ex:
            if ex.code in (401, 403):
                raise QBitError("qBittorrent didn't accept the login. Check the Web UI username and password "
                                "in Settings.", ex.code)
            raise QBitError(f"qBittorrent said {ex.code} {ex.reason}.", ex.code)
        except OSError as ex:
            raise QBitError(f"Couldn't reach qBittorrent at {self.url}. Is it open, with Web UI turned on "
                            f"(Tools → Options → Web UI)? ({ex})")

    def version(self):
        return self.call("app/version").decode("utf-8", "replace").strip()

    def info(self, h):
        found = json.loads(self.call("torrents/info", {"hashes": h}))
        return found[0] if found else None

    def files(self, h):
        return json.loads(self.call("torrents/files", {"hash": h}))

    def add(self, savepath, magnet=None, torrent=None, stopped=False):
        flag = "true" if stopped else "false"
        # autoTMM off, so qBittorrent really saves where we say
        params = {"savepath": savepath, "autoTMM": "false", "contentLayout": "NoSubfolder",
                  "stopped": flag, "paused": flag}
        if magnet:
            params["urls"] = magnet
        if self.call("torrents/add", params, post=True, torrent=torrent).strip() == b"Fails.":
            raise QBitError("qBittorrent didn't accept that torrent.")

    def action(self, name, old_name, h):
        """stop/start (qBittorrent 5) or pause/resume (4)."""
        try:
            self.call("torrents/" + name, {"hashes": h}, post=True)
        except QBitError as ex:
            if ex.code != 404:
                raise
            self.call("torrents/" + old_name, {"hashes": h}, post=True)


def torrent_data(url):
    """What's behind a .torrent address, Prowlarr result or chosen file: ('torrent', bytes) or ('magnet', link)."""
    if link_kind(url) == "magnet":
        return "magnet", url
    if url in TORRENT_CACHE:
        return "torrent", TORRENT_CACHE[url]
    if url.startswith("upload:"):
        raise RuntimeError("Choose the .torrent file again.")
    try:
        if from_prowlarr(url):
            data, _ = core.prowlarr_get(url, core.prowlarr_cfg()[1])
        else:
            with open_web(url) as r:
                data = r.read(core.MAX_TORRENT_BYTES + 1)
    except urllib.error.HTTPError as ex:
        # some indexers answer a download link by redirecting to a magnet link
        target = (ex.headers or {}).get("Location") or ""
        if link_kind(target) != "magnet":
            raise
        return "magnet", target
    if not core.looks_like_torrent(data):
        raise RuntimeError("That link did not give a .torrent file.")
    remember(url, data)
    return "torrent", data


def remember(key, data):
    if len(TORRENT_CACHE) >= 20:
        TORRENT_CACHE.clear()
    TORRENT_CACHE[key] = data


def torrent_hash(data):
    """The id qBittorrent knows a .torrent by: SHA-1 of its 'info' section, exactly as written."""
    i = 1
    while data[i:i + 1] != b"e":
        key, i = core.bdecode(data, i)
        end = core.bdecode(data, i)[1]
        if key == b"info":
            return hashlib.sha1(data[i:end]).hexdigest()
        i = end
    raise RuntimeError("That .torrent file is damaged.")


def magnet_hash(magnet):
    h = info_hash(magnet)
    return base64.b32decode(h.upper()).hex() if len(h) == 32 else h


def torrent_entries(data):
    """[(path inside the torrent, size)]"""
    meta = core.bdecode(data)[0][b"info"]

    def text(v):
        return v.decode("utf-8", "replace")

    if b"files" not in meta:
        return [(text(meta.get(b"name.utf-8") or meta[b"name"]), meta[b"length"])]
    return [("/".join(text(p) for p in f.get(b"path.utf-8") or f[b"path"]), f[b"length"])
            for f in meta[b"files"] if b"p" not in f.get(b"attr", b"")]  # skip padding


def torrent_choices(data):
    """Files to offer: the videos, or everything if there are none (music, audiobooks)."""
    entries = torrent_entries(data)
    shown = [e for e in entries if e[0].lower().endswith(VIDEO_EXTS)] or entries
    return [{"name": path, "label": path, "size": size} for path, size in sorted(shown, key=lambda e: -e[1])]


def _new_folder(dest, title):
    """A fresh folder for this torrent, so qBittorrent can never write over something in the library."""
    base = core.safe_local_name(title[:120].strip(" .") or "Torrent")
    os.makedirs(dest, exist_ok=True)
    for n in range(1, 100):
        path = os.path.join(dest, base if n == 1 else f"{base} ({n})")
        try:
            os.mkdir(path)
            return path
        except FileExistsError:
            continue
    raise RuntimeError("There are already too many folders with that name.")


def _wait_for(check, what, seconds=30):
    for _ in range(seconds * 2):
        found = check()
        if found:
            return found
        core.time.sleep(0.5)
    raise RuntimeError(what)


def _choose_files(qb, h, wanted):
    """Tell qBittorrent to skip every file that wasn't ticked."""
    listed = _wait_for(lambda: qb.files(h), "qBittorrent didn't list the torrent's files.")

    def matches(f):
        name = f["name"].replace("\\", "/")
        return any(f["size"] == size and (name == path or name.rsplit("/", 1)[-1] == path.rsplit("/", 1)[-1])
                   for path, size in wanted)

    skip = [str(f.get("index", i)) for i, f in enumerate(listed) if not matches(f)]
    if len(skip) == len(listed):
        raise RuntimeError("Couldn't match your choice to qBittorrent's file list. It is stopped there; "
                           "pick the files in qBittorrent.")
    if skip:
        qb.call("torrents/filePrio", {"hash": h, "id": "|".join(skip), "priority": 0}, post=True)


def _send_torrent(job, url, files, dest, name):
    """Add to qBittorrent. Returns (client, torrent id, folder it saves into)."""
    kind, thing = torrent_data(url)
    qb = QBit()
    if kind == "magnet":
        h, title, wanted = magnet_hash(thing), name or magnet_name(thing), None
    else:
        entries = torrent_entries(thing)
        h, title = torrent_hash(thing), name or core.torrent_name(thing) or "Torrent"
        wanted = [e for e in entries if e[0] in files]
        if not wanted:
            raise RuntimeError("None of the chosen files are in this torrent.")
        _check_space(core.real_path(job["dest"]), sum(e[1] for e in wanted))
    if qb.info(h):
        raise RuntimeError("That torrent is already in qBittorrent. Nothing was changed.")
    folder = _new_folder(dest, title)
    try:
        if kind == "magnet":
            qb.add(folder, magnet=thing)
        else:
            qb.add(folder, torrent=thing, stopped=True)
        _wait_for(lambda: qb.info(h), "qBittorrent didn't add the torrent.")
    except Exception:
        try:
            os.rmdir(folder)  # only removes it if still empty
        except OSError:
            pass
        raise
    if wanted:
        _choose_files(qb, h, wanted)
        qb.action("start", "resume", h)
    core.log(job, f"Sent to qBittorrent. Saving into {folder}")
    return qb, h, folder


def _watch_torrent(job, qb, h):
    """Follow it until qBittorrent has everything. Cancel stops it there; nothing is removed."""
    misses = 0
    while True:
        if job["id"] in CANCELLED:
            qb.action("stop", "pause", h)
            core.log(job, "Stopped in qBittorrent. Remove it there if you don't want it.")
            raise Cancelled()
        try:
            t = qb.info(h)
            misses = 0
        except (QBitError, ValueError):
            misses += 1
            if misses > 150:
                raise RuntimeError("Lost contact with qBittorrent. Check the torrent there.")
            job["current"] = "Waiting for qBittorrent to respond"
            core.time.sleep(2)
            try:
                qb = QBit()  # it may have restarted and forgotten the login
            except QBitError:
                pass
            continue
        if t is None:
            raise RuntimeError("The torrent was removed from qBittorrent.")
        state = t.get("state") or ""
        size = max(int(t.get("size") or 0), 0)
        job["bytes_total"] = size
        job["bytes_done"] = max(size - int(t.get("amount_left") or 0), 0) if size else 0
        job["current"] = f"{t.get('name') or h}" + (" (getting the file list)" if "metaDL" in state else
                                                    " (stalled, waiting for seeders)" if state == "stalledDL" else "")
        if state in ("error", "missingFiles"):
            raise RuntimeError("qBittorrent reports a problem with this torrent. Check it there.")
        if size and t.get("progress", 0) >= 1 and "meta" not in state.lower() and state != "moving" \
                and not state.startswith("checking"):
            return
        core.time.sleep(2)


def run_torrent(job, url, files, name):
    try:
        job["status"] = "running"
        job["current"] = "Sending to qBittorrent"
        dest = core.real_path(job["dest"])
        qb, h, folder = _send_torrent(job, url, files, dest, name)
        _watch_torrent(job, qb, h)
        plex_scan(job, folder)
        job["status"] = "done"
        core.log(job, "Finished.")
    except Cancelled:
        job["status"] = "error"
    except Exception as ex:
        job["status"] = "error"
        core.log(job, f"ERROR: {getattr(ex, 'description', None) or ex}")
    finally:
        job["current"] = ""
        job["finished"] = core.time.time()
        CANCELLED.discard(job["id"])


def plex_scan(job, dest):
    """Ask Plex to rescan whichever of its libraries contains the folder we saved to."""
    base = ((core.CFG.get("plex") or {}).get("url") or "http://127.0.0.1:32400").rstrip("/")
    token = core._plex_token()
    headers = {"Accept": "application/json", **({"X-Plex-Token": token} if token else {})}

    def norm(p):
        return os.path.normcase(os.path.normpath(p)).rstrip(os.sep) + os.sep

    try:
        sections = _get_json(base + "/library/sections", headers)["MediaContainer"].get("Directory", [])
        keys = [s["key"] for s in sections
                if any(norm(dest).startswith(norm(l["path"])) for l in s.get("Location", []))]
        for key in keys:
            req = urllib.request.Request(f"{base}/library/sections/{key}/refresh", headers=headers)
            urllib.request.urlopen(req, timeout=15).read()
        if keys:
            core.log(job, "Asked Plex to rescan the library.")
        else:
            core.log(job, "Saved, but no Plex library uses that folder. Add the folder to a library in Plex.")
    except Exception as ex:
        core.log(job, f"Could not reach Plex ({ex}). The file is saved; scan the library in Plex.")


def run(job, kind, url, files, name):
    with core.COPY_LOCK:
        dest = core.real_path(job["dest"])
        work = os.path.join(dest, ".plb-tmp-" + job["id"])
        try:
            _check_cancel(job)
            job["status"] = "running"
            os.makedirs(work, exist_ok=True)
            _check_space(dest, 0)
            if kind == "archive":
                saved = _download_archive(job, archive_id(url), files, dest, name, work)
            elif kind == "web":
                saved = _download_web(job, files, dest, name, work)
            else:
                saved = _download_youtube(job, url, dest, name, work)
            if saved:
                plex_scan(job, dest)
            job["status"] = "done"
            core.log(job, "Finished.")
        except Exception as ex:
            job["status"] = "error"
            cancelled = job["id"] in CANCELLED
            core.log(job, "Cancelled." if cancelled else f"ERROR: {ex}")
        finally:
            job["current"] = ""
            job["finished"] = core.time.time()
            CANCELLED.discard(job["id"])
            shutil.rmtree(work, ignore_errors=True)


# ---- web --------------------------------------------------------------------

def register(main_module):
    global core
    core = main_module
    app = core.app

    @app.get("/")
    @app.get("/get")
    def get_page():
        return Response(PAGE, mimetype="text/html")

    @app.get("/api/get/search")
    def get_search():
        q = (request.args.get("q") or "").strip()
        search = {"archive": search_archive, "youtube": search_youtube,
                  "indexers": search_indexers}.get(request.args.get("source"))
        if not q or not search:
            abort(400, "Type something to search for.")
        try:
            return jsonify(results=search(q))
        except Exception as ex:
            return jsonify(error=f"Search failed: {ex}"), 502

    @app.get("/api/get/files")
    def get_files():
        url = (request.args.get("url") or "").strip()
        kind = "torrent" if from_prowlarr(url) else link_kind(url)
        if kind in (None, "youtube") or (kind == "archive" and not archive_id(url)):
            return jsonify(error="Paste a web link or a magnet link."), 400
        try:
            if kind in TORRENT_KINDS:
                found, thing = torrent_data(url)
                return jsonify(send=thing) if found == "magnet" else jsonify(files=torrent_choices(thing))
            return jsonify(files=archive_files(archive_id(url)) if kind == "archive" else page_videos(url))
        except Exception as ex:
            return jsonify(error=f"Couldn't read that link: {ex}"), 502

    @app.post("/api/get/start")
    def get_start():
        b = request.get_json() or {}
        url = (b.get("url") or "").strip()
        kind = "torrent" if from_prowlarr(url) else link_kind(url)
        if not kind or (kind == "archive" and not archive_id(url)):
            return jsonify(error="Paste a web link or a magnet link."), 400
        files = [str(f) for f in b.get("files") or []]
        if kind not in ("youtube", "magnet") and not files:
            return jsonify(error="Pick at least one file."), 400
        if kind == "web" and not all(link_kind(f) and is_video_link(f) for f in files):
            return jsonify(error="Only video files can be downloaded."), 400
        dest = core.resolve_dest(b.get("library"), b.get("folder"), b.get("subfolder"))
        name = (b.get("name") or "").strip()
        name = core.safe_local_name(name[:150]) if name else ""
        job = core.new_job([url], b.get("library"), dest)
        if kind in TORRENT_KINDS:
            job["torrent"] = True
            threading.Thread(target=run_torrent, args=(job, url, files, name), daemon=True).start()
        else:
            threading.Thread(target=run, args=(job, kind, url, files, name), daemon=True).start()
        return jsonify(ok=True, id=job["id"])

    @app.post("/api/get/upload")
    def get_upload():
        f = request.files.get("torrent")
        data = f.read(core.MAX_TORRENT_BYTES + 1) if f else b""
        try:
            if not core.looks_like_torrent(data):
                raise ValueError("not a torrent")
            key = "upload:" + torrent_hash(data)
            choices = torrent_choices(data)
        except Exception:
            return jsonify(error="That doesn't look like a valid .torrent file."), 400
        remember(key, data)
        return jsonify(link=key, files=choices)

    @app.get("/api/get/jobs")
    def get_jobs():
        with core.JOBS_LOCK:
            jobs = [j for j in core.JOBS.values()
                    if link_kind((j["items"] or [""])[0]) or from_prowlarr((j["items"] or [""])[0])]
            jobs.sort(key=lambda j: -j["started"])
            return jsonify(jobs=[{k: j[k] for k in ("id", "status", "current", "bytes_done", "bytes_total")}
                                 | {"message": j["log"][-1][9:] if j["log"] else "Waiting",
                                    "log": [line[9:] for line in j["log"][-4:]]} for j in jobs[:10]])

    @app.post("/api/get/cancel")
    def get_cancel():
        job_id = (request.get_json() or {}).get("id")
        with core.JOBS_LOCK:
            job = core.JOBS.get(job_id)
            if job and job["status"] in ("queued", "running"):
                CANCELLED.add(job_id)
        return jsonify(ok=True)


PAGE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="theme-color" content="#0b0e14"><meta name="apple-mobile-web-app-capable" content="yes"><meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-title" content="Plex Builder"><link rel="manifest" href="/manifest.json"><link rel="icon" href="/icon.svg" type="image/svg+xml"><link rel="apple-touch-icon" href="/icon.png">
<title>Plex Library Builder</title>
<style>
*{box-sizing:border-box}body{margin:0;font-family:"Segoe UI",system-ui,sans-serif;background:#0b0e14;color:#e8ecf4}
main{max-width:720px;margin:0 auto;padding:18px 14px 60px}h1{font-size:22px;margin:0 0 4px;color:#ffcd57}
.mut{color:#8b95a8;font-size:13px}section,details{background:#121722;border:1px solid #232b3d;border-radius:16px;padding:14px;margin-top:14px}
summary{cursor:pointer;font-weight:700}label{display:block;margin-top:10px}
.row{display:flex;gap:8px;margin-top:8px;flex-wrap:wrap}input,select,textarea{flex:1;min-width:0;padding:11px;border-radius:10px;border:1px solid #232b3d;background:#0f131c;color:#e8ecf4;font-size:16px}
textarea{width:100%;margin-top:8px;font-family:inherit}
button{border:0;border-radius:10px;padding:11px 14px;font-weight:700;cursor:pointer;background:linear-gradient(90deg,#e5a00d,#ffcd57);color:#1a1203}
button.sec{background:#253047;color:#e8ecf4;font-weight:500}
.item{display:flex;gap:10px;align-items:center;padding:10px 0;border-top:1px solid #232b3d;overflow-wrap:anywhere;margin:0}.item div,.item span{flex:1}
.item input[type=checkbox]{flex:0 0 20px;width:20px;height:20px;padding:0}progress{width:100%}a{color:#4cc9f0}
#upd{display:none;width:100%;margin-bottom:12px}
@media (max-width:600px){
body{-webkit-text-size-adjust:100%}
main{padding:14px max(10px,env(safe-area-inset-right)) 60px max(10px,env(safe-area-inset-left))}
section,details{padding:12px;border-radius:14px}
summary{padding:6px 0}
.row>select{flex:1 1 100%!important}
.row>input{flex:1 1 150px}
#wkind,#prole{order:-1}
.row>label{flex:1 1 100%;min-width:0}
input[type=file]{width:100%;max-width:100%;margin-top:6px;font-size:14px}
.item:has(>button~button){flex-wrap:wrap}
.item:has(>button~button)>div{flex:1 1 100%}
#sortrow label{display:flex;align-items:center;gap:8px;flex:1 1 100%;margin:0}
#sortrow select{flex:1}
button{min-height:42px}
button[style*="padding:2px 8px"]{padding:8px 12px!important;min-height:0}
button[style*="min-width:34px"]{min-width:42px!important;padding:8px 6px!important;margin:3px 3px 3px 0!important}
}
</style></head><body><main>
<button id="upd" onclick="doUpdate()">✨ Update available, click to install</button>
<h1>Plex Library Builder</h1>
<div class="mut">Internet Archive, YouTube, web pages, magnet links and torrents. Download only public domain or openly licensed videos, your own uploads, or ones the owner allows.</div>

<section><b>1. Save to</b>
<div class="row"><select id="lib" onchange="libTouched=true;$('guess').textContent='';folders()"></select><select id="folder" onchange="subs()"></select></div>
<div id="guess" class="mut"></div>
<div class="row"><input id="sub" list="subs" placeholder="Subfolder, e.g. Show Name/Season 01 (optional)"><datalist id="subs"></datalist></div>
<div class="row"><input id="name" placeholder="Name, e.g. Title (1925) (optional)"></div>
<div class="mut">Torrents get their own folder inside the one you pick.</div></section>

<section><b>2. Paste a link</b>
<div class="row"><input id="url" placeholder="Paste a link or magnet link" onkeydown="if(event.key=='Enter')pick(this.value.trim())"><button onclick="pick($('url').value.trim())">Get</button></div>
<div class="row"><label class="mut" style="margin:0">Or choose a .torrent file: <input type="file" accept=".torrent" onchange="upload(this.files[0]);this.value=''"></label></div>
<div id="files"></div><div class="mut" id="msg"></div></section>

<section><b>Or search</b>
<div class="row"><select id="source" style="flex:0 0 auto"><option value="archive">Internet Archive</option><option value="youtube">YouTube</option></select>
<input id="q" placeholder="Search" onkeydown="if(event.key=='Enter')search()"><button onclick="search()">Search</button></div>
<div id="sortrow" class="row" style="display:none"><label class="mut" style="margin:0">Sort by <select id="sortby" style="flex:0 0 auto" onchange="sortMode=this.value;renderResults()"><option value="seeders">Most seeders</option><option value="new">Newest first</option><option value="old">Oldest first</option><option value="big">Biggest first</option><option value="small">Smallest first</option><option value="name">Indexer name A–Z</option></select></label>
<label class="mut" style="margin:0">Show <select id="indexerby" style="flex:0 0 auto" onchange="indexerFilter=this.value;renderResults()"></select></label></div>
<div id="results"></div></section>

<section><b>Downloads</b><div id="jobs" class="mut">Nothing yet.</div></section>

<details><summary>🎯 Want list: what you don't have yet</summary>
<div class="row"><input id="wurl" placeholder="Letterboxd or IMDb list address" oninput="$('wtext').value=''" onkeydown="if(event.key=='Enter')wantCheck()">
<select id="wkind" style="flex:0 0 auto"><option value="movie">Movies</option><option value="tv">TV shows</option></select><button onclick="wantCheck()">Check</button></div>
<textarea id="wtext" rows="4" placeholder="Or paste a list here, one per line, like: The General (1926)"></textarea>
<div class="row"><button class="sec" onclick="watchlist('movie')">Use my Plex Watchlist: movies</button><button class="sec" onclick="watchlist('tv')">Use my Plex Watchlist: shows</button></div>
<div id="wsum" class="mut"></div><div id="wres"></div></details>

<details id="disc"><summary>🔥 What's popular</summary>
<div class="mut" style="margin-top:8px">Trending and new movies and shows from TMDB (uses your TMDB key from ⚙ Settings) and anime from AniList (no key needed), with the ones you already have marked.</div>
<div class="row"><select id="dkind" style="flex:0 0 auto" onchange="discoLists();discoLoad(false)"><option value="movie">Movies</option><option value="tv">TV shows</option><option value="anime">Anime</option></select>
<select id="dlist" style="flex:0 0 auto" onchange="discoLoad(false)"></select></div>
<label class="mut" style="display:block;margin:6px 0"><input type="checkbox" id="dhide" checked onchange="discoShow()"> Hide ones I already have</label>
<div id="dres"></div><button class="sec" id="dmore" style="display:none;margin-top:8px" onclick="discoLoad(true)">Show more</button></details>

<details id="scan" ontoggle="if(this.open){scanTick();pinLoad()}"><summary>🔎 What am I missing?</summary>
<div class="mut" style="margin-top:8px">Checks your Plex libraries against TMDB, a free movie and TV database. It needs a free TMDB key in ⚙ Settings, and Plex running on this PC.</div>
<div class="row"><button onclick="scan('episodes')">Missing episodes</button><button onclick="scan('collections')">Missing franchise entries</button></div>
<div id="pinned"></div>
<div class="mut" style="margin-top:14px">Or look up one person:</div>
<div class="row"><input id="pname" placeholder="Actor or director name" onkeydown="if(event.key=='Enter')personFind()"><select id="prole"><option value="acting">Actor</option><option value="directing">Director</option></select><button onclick="personFind()">Search</button></div>
<div id="pcands"></div><div id="pres"></div>
<progress id="scanbar" style="display:none;margin-top:10px"></progress><div id="scansum" class="mut"></div><div id="scanres"></div></details>

<details id="settings" ontoggle="if(this.open)loadSettings()"><summary>⚙ Settings</summary>
<label>qBittorrent Web UI address<div class="row"><input id="qbit_url"></div></label>
<label>qBittorrent username<div class="row"><input id="qbit_user" autocomplete="off"></div></label>
<label>qBittorrent password<div class="row"><input id="qbit_password" type="password" autocomplete="new-password" placeholder="Leave empty to keep the saved one"></div></label>
<label>Prowlarr address (optional)<div class="row"><input id="prowlarr_url" placeholder="http://127.0.0.1:9696"></div></label>
<label>Prowlarr API key<div class="row"><input id="prowlarr_api_key" type="password" autocomplete="off"></div></label>
<label>TMDB key, free (for "What am I missing?")<div class="row"><input id="tmdb_key" type="password" autocomplete="off" placeholder="Paste the API Key from themoviedb.org → Settings → API"></div></label>
<label>Update source (empty turns updates off)<div class="row"><input id="update_source"></div></label>
<div class="row"><button onclick="saveSettings()">Save</button></div><div class="mut" id="smsg"></div></details>
<div class="mut" id="ver" style="margin-top:12px"></div>
</main><script>
const $=id=>document.getElementById(id);
const esc=s=>String(s).replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const gb=n=>n>1e9?(n/1e9).toFixed(1)+" GB":Math.round(n/1e6)+" MB";
let libs=[],found=[],links=[],current="",wantItems=[];
async function api(url,body){
  const o=body?(body instanceof FormData?{method:"POST",body}:{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(body)}):{};
  const r=await fetch(url,o);
  if(r.status==401){const pin=prompt("PIN");if(pin===null)throw new Error("PIN needed");await fetch("/api/login",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({pin})});return api(url,body)}
  const t=await r.text();let d;try{d=JSON.parse(t)}catch(e){const m=t.match(/<p>([\s\S]*?)<\/p>/);throw new Error(m?m[1]:"Something went wrong")}
  if(!r.ok)throw new Error(d.error||"Something went wrong");return d}
const say=m=>$("msg").textContent=m;
function folders(){const l=libs.find(x=>x.name==$("lib").value);$("folder").innerHTML=l.folders.map(f=>`<option value="${esc(f.path)}">${esc(f.path)}${f.ok?" ("+gb(f.free)+" free)":" (unavailable)"}</option>`).join("");subs()}
async function subs(){$("subs").innerHTML="";try{const d=await api("/api/subfolders?"+new URLSearchParams({library:$("lib").value,folder:$("folder").value}));
  $("subs").innerHTML=d.folders.map(f=>`<option value="${esc(f)}">`).join("")}catch(e){}}
async function indexerOption(){const on=(await api("/api/search_enabled")).enabled,o=$("source").querySelector("[value=indexers]");
  if(on&&!o)$("source").add(new Option("My indexers (Prowlarr)","indexers"));if(!on&&o)o.remove()}
async function init(){const c=await api("/api/config");libs=c.libraries;$("lib").innerHTML=libs.map(l=>`<option>${esc(l.name)}</option>`).join("");folders();
  $("ver").textContent="v"+c.version;jobs();checkUpdate();await indexerOption()}
let sortMode="seeders",indexerFilter="";
function ago(t){const d=(Date.now()/1000-t)/86400;return d<1?"today":d<30?Math.floor(d)+" days ago":d<365?Math.floor(d/30)+" months ago":(d/365).toFixed(1).replace(".0","")+" years ago"}
function renderResults(){const sortable=found.length&&found[0].seeders!==undefined;$("sortrow").style.display=sortable?"flex":"none";
  if(sortable){const k={seeders:r=>-r.seeders,new:r=>-r.added,old:r=>r.added||1e12,big:r=>-r.size,small:r=>r.size||1e18}[sortMode];
  $("sortby").value=sortMode;found.sort(sortMode=="name"?(a,b)=>(a.indexer||"~").localeCompare(b.indexer||"~",undefined,{sensitivity:"base"})||b.seeders-a.seeders:(a,b)=>k(a)-k(b)||b.seeders-a.seeders)}
  const shown=found.map((r,i)=>[r,i]).filter(x=>!indexerFilter||x[0].indexer==indexerFilter);
  $("results").innerHTML=shown.map(([r,i])=>`<div class="item"><div>${esc(r.title)}<div class="mut">${esc(r.note)}${r.added?" · "+ago(r.added):""}${/^https?:/i.test(r.url)?` · <a href="${esc(r.url)}" target="_blank" rel="noopener">view</a>`:""}</div></div><button onclick="pick(found[${i}].link||found[${i}].url,found[${i}].title)">Get</button>${r.torrent?`<button class="sec" onclick="pick(found[${i}].torrent,found[${i}].title)">Torrent</button>`:""}</div>`).join("")||"No results."}
function indexerList(){const n={};for(const r of found)if(r.indexer)n[r.indexer]=(n[r.indexer]||0)+1;
  const names=Object.keys(n).sort((a,b)=>a.toLowerCase().localeCompare(b.toLowerCase()));if(!n[indexerFilter])indexerFilter="";
  $("indexerby").innerHTML=`<option value="">All indexers (${found.length})</option>`+names.map(x=>`<option value="${esc(x)}">${esc(x)} (${n[x]})</option>`).join("");$("indexerby").value=indexerFilter;
  $("indexerby").parentElement.style.display=names.length>1?"":"none"}
async function search(){$("results").textContent="Searching...";$("sortrow").style.display="none";
  try{const d=await api("/api/get/search?"+new URLSearchParams({source:$("source").value,q:$("q").value}));found=d.results;indexerList();renderResults()}
  catch(e){$("results").textContent=e.message}}
async function start(url,files){say("Adding...");
  try{await api("/api/get/start",{url,files,library:$("lib").value,folder:$("folder").value,subfolder:$("sub").value,name:$("name").value});
  say("Added to Downloads below.");$("files").innerHTML="";$("name").value="";libTouched=false;jobs()}catch(e){say(e.message)}}
function show(url,list){current=url;
  if(!list.length)return say("No downloadable files found there.");say("Choose what to download (often one copy is enough).");
  links=list.filter(f=>f.link);const files=list.filter(f=>!f.link);
  $("files").innerHTML=files.map(f=>`<label class="item"><input type="checkbox" value="${esc(f.name)}"><span>${esc(f.label||f.name)}</span><small class="mut">${f.size?gb(f.size):""}</small></label>`).join("")+(files.length?'<button onclick="chosen()">Download selected</button>':"")+links.map((f,i)=>`<div class="item"><span>${esc(f.label)}</span><button onclick="pick(links[${i}].link)">${/^magnet:/i.test(f.link)?"Send to qBittorrent":"Open torrent"}</button></div>`).join("");
  $("files").scrollIntoView({behavior:"smooth"})}
let libTouched=false;
async function autoLib(url,title){$("guess").textContent="";
  if(libTouched||/^https?:\/\/((www|m)\.)?(youtube\.com|youtu\.be)\//i.test(url||""))return;
  try{const d=await Promise.race([api("/api/get/guess?"+new URLSearchParams({title:title||"",url:url||""})),new Promise((_,no)=>setTimeout(no,4000))]);
  if(d.library){if($("lib").value!=d.library){$("lib").value=d.library;folders()}
    $("guess").textContent=`Saving to ${d.library}: ${d.why}. Choose another library first if that's wrong.`}
  else if(d.kind)$("guess").textContent=`Looks like ${d.kind}, but you have no ${d.kind} library, so I left it alone.`}catch(e){}}
async function pick(url,title){if(!url)return;$("files").innerHTML="";say("");$("url").value=url;await autoLib(url,title);
  if(/^magnet:/i.test(url)||/^https?:\/\/((www|m)\.)?(youtube\.com|youtu\.be)\//i.test(url))return start(url,[]);
  say("Looking...");
  try{const d=await api("/api/get/files?"+new URLSearchParams({url}));if(d.send)return start(d.send,[]);show(url,d.files)}catch(e){say(e.message)}}
async function upload(file){if(!file)return;$("files").innerHTML="";say("Reading the torrent...");await autoLib("",file.name.replace(/\.torrent$/i,""));const fd=new FormData();fd.append("torrent",file);
  try{const d=await api("/api/get/upload",fd);$("url").value="";show(d.link,d.files)}catch(e){say(e.message)}}
function chosen(){const f=[...document.querySelectorAll("#files input:checked")].map(i=>i.value);if(!f.length)return say("Tick at least one file.");start(current,f)}
async function cancel(id){await api("/api/get/cancel",{id});jobs()}
async function jobs(){clearTimeout(jobs.t);
  try{const d=await api("/api/get/jobs");
  if(d.jobs.length)$("jobs").innerHTML=d.jobs.map(j=>{const live=j.status=="running",pct=live&&j.bytes_total?" "+Math.floor(100*j.bytes_done/j.bytes_total)+"%":"";
    return `<div class="item"><div>${esc(j.current||j.message)}${pct}${live?`<progress max="${j.bytes_total||1}" value="${j.bytes_done}"></progress>`:""}<div>${j.status=="queued"?"queued":live?"":j.log.map(esc).join("<br>")}</div></div>${live||j.status=="queued"?`<button class="sec" onclick="cancel('${j.id}')">Cancel</button>`:""}</div>`}).join("")}catch(e){}
  jobs.t=setTimeout(jobs,2000)}
async function wantCheck(){const text=$("wtext").value.trim(),url=text?"":$("wurl").value.trim();
  $("wsum").textContent="Reading the list and checking your Plex folders... (big lists take a minute)";$("wres").innerHTML="";
  try{const d=await api("/api/wantlist",{url,text,kind:$("wkind").value});wantItems=d.items;wantShow()}catch(e){$("wsum").textContent=e.message}}
function wantShow(){const missing=wantItems.map((x,i)=>[x,i]).filter(([x])=>!x.have);
  $("wsum").textContent=`You have ${wantItems.length-missing.length} of ${wantItems.length}. ${missing.length} still to get:`;
  $("wres").innerHTML=missing.map(([x,i])=>`<div class="item"><div>${esc(x.title)} <span class="mut">${x.year||""}${x.close?" · closest in library: "+esc(x.close):""}</span></div><button class="sec" onclick="wantHave(${i})">Have it</button><button onclick="wantFind(${i})">Find</button></div>`).join("")}
async function wantHave(i){const x=wantItems[i];try{await api("/api/wantlist/mark",{title:x.title,year:x.year,have:true});x.have=true;wantShow()}catch(e){alert(e.message)}}
function wantFind(i){const x=wantItems[i];$("q").value=x.title+(x.year&&$("source").value!="archive"?" "+x.year:"");search();$("q").scrollIntoView({behavior:"smooth"})}
async function loadSettings(){try{const s=await api("/api/settings");for(const k of["qbit_url","qbit_user","prowlarr_url","update_source"])$(k).value=s[k];
  $("prowlarr_api_key").placeholder=s.has_key?"Leave empty to keep the saved one":"";
  $("tmdb_key").placeholder=s.has_tmdb?"Leave empty to keep the saved one":"Paste the API Key from themoviedb.org → Settings → API"}catch(e){$("smsg").textContent=e.message}}
async function saveSettings(){$("smsg").textContent="Saving...";const b={};for(const k of["qbit_url","qbit_user","qbit_password","prowlarr_url","prowlarr_api_key","tmdb_key","update_source"])b[k]=$(k).value;
  try{const d=await api("/api/settings",b);$("smsg").textContent=[d.qbit,d.tmdb].filter(Boolean).join(" · ");$("qbit_password").value=$("prowlarr_api_key").value=$("tmdb_key").value="";await indexerOption()}catch(e){$("smsg").textContent=e.message}}
async function watchlist(kind){$("wsum").textContent="Reading your Plex Watchlist...";$("wres").innerHTML="";
  try{const d=await api("/api/plex/watchlist?kind="+kind);
  if(!d.items.length){$("wsum").textContent="Your Plex Watchlist has no "+(kind=="tv"?"shows":"movies")+".";return}
  $("wkind").value=kind;$("wurl").value="";$("wtext").value=d.items.map(i=>i.title+(i.year?" ("+i.year+")":"")).join("\n");wantCheck()}
  catch(e){$("wsum").textContent=e.message}}
function findText(q){const o=$("source").querySelector("[value=indexers]");$("source").value=o?"indexers":"archive";$("q").value=q;search();$("q").scrollIntoView({behavior:"smooth"})}
let scanPoll,scanData=null;
async function scan(what){clearTimeout(scanPoll);$("scanres").innerHTML="";$("scansum").textContent="Starting...";
  try{await api("/api/scan/start",{what});scanTick()}catch(e){$("scansum").textContent=e.message}}
async function scanTick(){clearTimeout(scanPoll);
  try{const s=await api("/api/scan/status"),bar=$("scanbar");
  if(s.state=="running"){bar.style.display="block";bar.max=s.total||1;bar.value=s.done;$("scansum").textContent=(s.msg||"Working")+(s.total?": "+s.done+" of "+s.total:"...");scanPoll=setTimeout(scanTick,1500);return}
  bar.style.display="none";
  if(s.state=="error")$("scansum").textContent=s.error;
  else if(s.state=="done")scanShow(s.results)}catch(e){$("scansum").textContent=e.message}}
const pad=n=>String(n).padStart(2,"0");
function epList(a){const o=[];for(let i=0;i<a.length;){let j=i;while(j+1<a.length&&a[j+1]==a[j]+1)j++;o.push(j>i?"E"+a[i]+"–E"+a[j]:"E"+a[i]);i=j+1}return o.join(", ")}
function scanShow(r){scanData=r;const tv=r.kind=="episodes";
  let head=tv?(r.items.length?`${r.items.length} of ${r.checked} shows are missing episodes.`:`Nothing missing in ${r.checked} shows.`)
    :(r.items.length?`${r.items.length} franchises have entries you don't have (checked ${r.checked} movies).`:`No missing franchise entries in ${r.checked} movies.`);
  if(r.unchecked.length)head+=` ${r.unchecked.length} couldn't be matched on TMDB.`;
  $("scansum").textContent=head;
  const air=tv?r.items.filter(x=>x.airing&&!x.pinned).length:0;
  const rows=(air?`<div class="mut" style="margin:8px 0">${air} of these ${air==1?"is":"are"} still airing. <a href="#" onclick="pinAll();return false">Pin ${air==1?"it":"all of them"}</a> to keep checking ${air==1?"it":"them"} for new episodes.</div>`:"")+r.items.map((x,i)=>tv?
    `<div class="item"><div><b>${esc(x.title)}</b> <span class="mut">${x.year||""}</span>${badge(x)}${missBlock(x,"scan",i)}${nextEp(x)?`<div class="mut">${nextEp(x)}</div>`:""}</div><button onclick="fq('scan',${i},-1,0)">Find all</button><button class="sec" onclick="pinSet(scanData.items[${i}].key,scanData.items[${i}].title,${!x.pinned})">${x.pinned?"Unpin":"Pin"}</button><button class="sec" onclick="scanIgnore(${i},true)">Ignore</button></div>`:
    `<div class="item" style="align-items:flex-start"><div><b>${esc(x.title)}</b><div class="mut">You have ${x.have.length}: ${esc(x.have.join(", "))}</div>${x.missing.map((m,j)=>`<div style="display:flex;gap:8px;align-items:center;margin-top:6px"><span>${esc(m.title)} <span class="mut">${m.year}</span></span><button onclick="findText(scanData.items[${i}].missing[${j}].title+' '+scanData.items[${i}].missing[${j}].year)">Find</button></div>`).join("")}${x.upcoming.length?`<div class="mut" style="margin-top:6px">Not out yet: ${esc(x.upcoming.join(", "))}</div>`:""}</div><button class="sec" onclick="scanIgnore(${i},true)">Ignore</button></div>`).join("");
  const ign=(r.ignored||[]).length?`<div class="mut" style="margin-top:10px">Ignored: ${r.ignored.map((x,i)=>`${esc(x.title)} <a href="#" onclick="scanIgnore(${i},false);return false">stop ignoring</a>`).join(" · ")}</div>`:"";
  const un=r.unchecked.length?`<details style="margin-top:10px"><summary class="mut">Couldn't be matched (${r.unchecked.length})</summary><div class="mut">${r.unchecked.map(esc).join(", ")}</div></details>`:"";
  $("scanres").innerHTML=rows+ign+un}
const chipCss="padding:2px 8px;font-size:12px;margin:2px 4px 2px 0";
function missBlock(x,src,i){return x.seasons.map(s=>{
  const lab=s.whole?`Season ${s.season}: all ${s.missing.length} episodes`:`Season ${s.season}: ${epList(s.missing)}`,
    pack=s.whole||s.missing.length>1?`<button class="sec" style="${chipCss}" onclick="fq('${src}',${i},${s.season},0)">${s.whole?"Search season":"Season pack"}</button>`:"";
  return `<div class="mut">${lab} ${pack}</div>`}).join("")+epGrid(x,src,i)}
function epGrid(x,src,i){if(!x.all||!x.all.length)return"";
  const btn=(S,e,kind)=>`<button class="${kind=="miss"?"":"sec"}" title="S${pad(S)}E${pad(e)}: ${kind=="miss"?"missing":kind=="un"?"not aired yet":"you have it"}" style="${chipCss};min-width:34px;${kind=="have"?"opacity:.4":kind=="un"?"opacity:.25;border:1px dashed #8793aa":""}" onclick="fq('${src}',${i},${S},${e})">${pad(e)}</button>`;
  return `<details style="margin-top:6px"><summary class="mut">Every episode</summary>`+x.all.map(s=>{
    const m=new Set(s.missing||[]),u=new Set(s.unaired||[]);
    let cells="";for(let e=1;e<=s.count;e++)cells+=btn(s.season,e,s.complete?"have":m.has(e)?"miss":u.has(e)?"un":"have");
    return `<div style="margin-top:6px"><span class="mut">Season ${s.season}</span> <button class="sec" style="${chipCss}" onclick="fq('${src}',${i},${s.season},0)">Search whole season</button><div>${cells}</div></div>`}).join("")+`</details>`}
function showQueries(x){const out=[];
  for(const s of x.seasons){const S="S"+pad(s.season),m=s.missing;
    if(s.whole||m.length>12){out.push({q:x.title+" "+S,label:S+" pack"});continue}
    if(m.length>1)out.push({q:x.title+" "+S,label:S+" pack"});
    for(const e of m)out.push({q:x.title+" "+S+"E"+pad(e),label:S+"E"+pad(e)})}
  return out.length>12?x.seasons.slice(0,12).map(s=>({q:x.title+" S"+pad(s.season),label:"S"+pad(s.season)+" pack"})):out}
function fq(src,i,s,e){const x=(src=="pin"?pinData:scanData.items)[i];
  if(s<0)return findMany(x.title,showQueries(x));
  const L="S"+pad(s)+(e?"E"+pad(e):"");findMany(x.title,[{q:x.title+" "+L,label:L+(e?"":" pack")}])}
async function findMany(title,queries){const o=$("source").querySelector("[value=indexers]"),source=o?"indexers":"archive";
  $("source").value=source;$("q").value=queries.length==1?queries[0].q:title;$("q").scrollIntoView({behavior:"smooth"});
  $("sortrow").style.display="none";$("results").textContent=queries.length>1?`Searching ${queries.length} ways...`:"Searching...";
  const out=new Array(queries.length);let next=0;
  await Promise.all([0,1,2].map(async()=>{while(next<queries.length){const k=next++;
    try{out[k]=(await api("/api/get/search?"+new URLSearchParams({source,q:queries[k].q}))).results}catch(e){out[k]=null}}}));
  const seen=new Map(),all=[];
  out.forEach((list,k)=>{for(const r of list||[]){const id=r.link||r.url||r.title,old=seen.get(id);
    if(old){if(!old.for.includes(queries[k].label))old.for.push(queries[k].label)}else{r.for=[queries[k].label];seen.set(id,r);all.push(r)}}});
  for(const r of all)r.note+=" · for "+r.for.join(", ");
  found=all;const failed=out.filter(x=>x===null).length;
  indexerList();renderResults();
  if(!all.length)$("results").textContent=failed==out.length?"Search failed. Is Prowlarr running?":"No results.";
  else if(failed)$("results").insertAdjacentHTML("afterbegin",`<div class="mut">${failed} of ${out.length} searches failed, so this list may be missing some.</div>`)}
async function scanIgnore(i,on){const x=on?scanData.items[i]:scanData.ignored[i];
  try{await api("/api/scan/ignore",{key:x.key,title:x.title,ignore:on});scanTick()}catch(e){alert(e.message)}}
let personData=null;
async function personFind(){$("pres").innerHTML="";$("pcands").innerHTML="";$("scansum").textContent="Looking up...";
  try{const d=await api("/api/person/search?q="+encodeURIComponent($("pname").value));
  $("scansum").textContent=d.people.length?"":"Nobody found with that name.";
  if(d.people.length==1){personPick(d.people[0].id,d.people[0].name);return}
  $("pcands").innerHTML=d.people.map(p=>`<div class="item"><div><b>${esc(p.name)}</b> <span class="mut">${esc(p.dept)}</span><div class="mut">${esc(p.known.join(", "))}</div></div><button onclick="personPick(${p.id},'${esc(p.name).replace(/'/g,"&#39;")}')">Choose</button></div>`).join("")}
  catch(e){$("scansum").textContent=e.message}}
async function personPick(id,name){$("pcands").innerHTML="";$("pres").innerHTML="";$("scansum").textContent="Checking "+name+" against your Plex...";
  try{personData=await api("/api/person/credits?id="+id+"&role="+$("prole").value);personData.name=name;personShow();$("scansum").textContent=""}
  catch(e){$("scansum").textContent=e.message}}
function personShow(){const d=personData;if(!d)return;const hide=$("pobscure")?$("pobscure").checked:true,keep=c=>!hide||c.votes>=20;
  const row=(c,i)=>`<div class="item"><div><b>${esc(c.title)}</b> <span class="mut">${c.year||""}${c.kind=="tv"?" · show, "+c.eps+" episodes":""}</span></div><button onclick="findText(personData.missing[${i}].title+' '+(personData.missing[${i}].year||''))">Find</button></div>`;
  const miss=d.missing.map((c,i)=>[c,i]).filter(x=>keep(x[0])),hv=d.have.filter(keep);
  const part=k=>miss.filter(x=>x[0].kind==k).map(x=>row(x[0],x[1])).join("");
  $("pres").innerHTML=`<div style="margin-top:10px"><b>${esc(d.name)}</b>: you have ${hv.length}, missing ${miss.length}.</div>
<label class="mut" style="display:block;margin:6px 0"><input type="checkbox" id="pobscure" ${hide?"checked":""} onchange="personShow()"> Hide little-known titles</label>
${miss.some(x=>x[0].kind=="movie")?"<div class='mut'>Movies you're missing</div>"+part("movie"):""}${miss.some(x=>x[0].kind=="tv")?"<div class='mut' style='margin-top:8px'>Shows you're missing</div>"+part("tv"):""}
${hv.length?`<details style="margin-top:10px"><summary class="mut">What you already have (${hv.length})</summary><div class="mut">${hv.map(c=>esc(c.title)+(c.year?" ("+c.year+")":"")).join(", ")}</div></details>`:""}`}
const badge=x=>x.airing?' <span style="background:#2e7d32;color:#fff;border-radius:8px;padding:1px 7px;font-size:12px">Airing</span>':"";
const nextEp=x=>x.next?`Next: S${pad(x.next[0])}E${pad(x.next[1])} on ${new Date(x.next[2]+"T00:00").toLocaleDateString(undefined,{month:"short",day:"numeric"})}`:"";
let pinTimer,pinData=[];
async function pinLoad(){clearTimeout(pinTimer);
  try{const d=await api("/api/pinned");
  if(!d.pins.length){$("pinned").innerHTML="";return}
  pinData=d.items;const run=d.state=="running";
  const rows=d.items.map((x,i)=>{
    const body=x.gone?`<div class="mut">Not found in your Plex library</div>`:(x.seasons.length?missBlock(x,"pin",i):`<div class="mut">Up to date</div>`)+(nextEp(x)?`<div class="mut">${nextEp(x)}</div>`:"");
    return `<div class="item"><div><b>${esc(x.title)}</b>${badge(x)}${body}</div>${x.seasons.length?`<button onclick="fq('pin',${i},-1,0)">Find all</button>`:""}<button class="sec" onclick="pinSet('${esc(x.key)}','${esc(x.title).replace(/'/g,"&#39;")}',false)">Unpin</button></div>`}).join("");
  const wait=d.pins.filter(p=>!d.items.some(x=>x.key==p.key));
  $("pinned").innerHTML=`<div style="margin-top:14px"><b>📌 Pinned shows</b> <span class="mut">${run?"checking...":d.at?"checked "+new Date(d.at*1000).toLocaleTimeString([],{hour:"numeric",minute:"2-digit"})+", rechecked every 6 hours":""}</span> <button class="sec" onclick="pinRefresh()" ${run?"disabled":""}>Check now</button></div>${d.error?`<div class="mut">${esc(d.error)}</div>`:""}${rows}${wait.map(p=>`<div class="item"><div><b>${esc(p.title)}</b><div class="mut">${run?"Checking...":"Not checked yet"}</div></div><button class="sec" onclick="pinSet('${esc(p.key)}','${esc(p.title).replace(/'/g,"&#39;")}',false)">Unpin</button></div>`).join("")}`;
  if(run)pinTimer=setTimeout(pinLoad,1500)}catch(e){}}
async function pinRefresh(){try{await api("/api/pinned/refresh",{});pinLoad()}catch(e){$("scansum").textContent=e.message}}
async function pinSet(key,title,pin){try{await api("/api/scan/pin",{key,title,pin});pinLoad();if(scanData)scanTick()}catch(e){alert(e.message)}}
async function pinAll(){for(const x of scanData.items)if(x.airing&&!x.pinned)await api("/api/scan/pin",{key:x.key,title:x.title,pin:true});pinLoad();scanTick()}
let disco={items:[],page:0,pages:0,plex:true,busy:false,open:{},eps:{}};
const grid=x=>x.kind=="tv"&&(x.id||x.eps>0);
function discoLists(){const k=$("dkind").value,o=k=="anime"?[["trending","Trending this week"],["new","This season"],["upcoming","Coming soon"],["popular","Most popular ever"],["top","Top rated"]]:
    [["trending","Trending this week"],["popular","Popular right now"],["new",k=="movie"?"New releases (last 3 months)":"New (last 6 months)"],["top","Top rated"]];
  const cur=$("dlist").value;$("dlist").innerHTML=o.map(x=>`<option value="${x[0]}">${x[1]}</option>`).join("");if(o.some(x=>x[0]==cur))$("dlist").value=cur}
async function discoLoad(more){if(disco.busy)return;disco.busy=true;
  if(!more){disco.items=[];disco.open={};disco.eps={};disco.page=0;$("dres").textContent="Loading...";$("dmore").style.display="none"}
  try{let tries=0;
    do{const d=await api("/api/discover?"+new URLSearchParams({kind:$("dkind").value,list:$("dlist").value,page:disco.page+1}));
      disco.items=disco.items.concat(d.items);disco.page=d.page;disco.pages=d.pages;disco.plex=d.plex;tries++}
    while($("dhide").checked&&disco.plex&&disco.page<disco.pages&&tries<4&&disco.items.filter(x=>!x.owned).length<12);
    discoShow()}catch(e){$("dres").innerHTML=esc(e.message)+' <button class="sec" onclick="discoLoad(false)">Try again</button>'}
  disco.busy=false}
function discoShow(){const hide=$("dhide").checked&&disco.plex,rows=disco.items.map((x,i)=>[x,i]).filter(r=>!(hide&&r[0].owned));
  $("dhide").parentElement.style.display=disco.plex?"block":"none";
  $("dres").innerHTML=rows.map(([x,i])=>`<div class="item"><div><b>${esc(x.title)}</b> <span class="mut">${x.year||""}${x.rating?" · ★ "+x.rating:""}</span><div class="mut">${esc(x.overview)}</div>${disco.open[i]?discoPanel(i):""}</div>${x.owned?`<span class="mut">You have it</span>`:grid(x)?`<button onclick="discoToggle(${i})">Find ${disco.open[i]?"▴":"▾"}</button>`:`<button onclick="discoFind(${i})">Find</button>`}</div>`).join("")||(disco.items.length?"You already have everything on this page.":"Nothing found.");
  $("dmore").style.display=disco.page<disco.pages?"block":"none"}
async function discoToggle(i){const x=disco.items[i];disco.open[i]=!disco.open[i];
  if(disco.open[i]&&!disco.eps[i]){
    if(x.id){disco.eps[i]=null;discoShow();
      try{disco.eps[i]={seasons:(await api("/api/discover/seasons?id="+x.id)).seasons}}catch(e){disco.eps[i]={error:e.message}}}
    else disco.eps[i]={anime:true,seasons:[{season:1,count:x.eps,unaired:Array.from({length:Math.max(0,x.eps-x.aired)},(_,k)=>x.aired+1+k)}]}}
  discoShow()}
function discoPanel(i){const x=disco.items[i],d=disco.eps[i];
  if(!d)return`<div class="mut">Loading...</div>`;if(d.error)return`<div class="mut">${esc(d.error)} <button class="sec" onclick="disco.eps[${i}]=null;disco.open[${i}]=false;discoToggle(${i})">Try again</button></div>`;
  const cell=(s,e,un)=>`<button class="${un?"sec":""}" title="${d.anime?"Episode "+e:"S"+pad(s.season)+"E"+pad(e)}${un?": not aired yet":""}" style="${chipCss};min-width:34px;${un?"opacity:.25;border:1px dashed #8793aa":""}" onclick="discoSearch(${i},${s.season},${e})">${pad(e)}</button>`;
  return `<div style="margin-top:6px"><button class="sec" style="${chipCss}" onclick="discoSearch(${i},0,0)">Search the show</button></div>`+d.seasons.map(s=>{
    const un=new Set(s.unaired);let cells="";for(let e=1;e<=s.count;e++)cells+=cell(s,e,un.has(e));
    return `<div style="margin-top:6px"><span class="mut">${d.anime?"Episodes":"Season "+s.season}</span> <button class="sec" style="${chipCss}" onclick="discoSearch(${i},${s.season},0)">${d.anime?"Search batch":"Search whole season"}</button><div>${cells}</div></div>`}).join("")}
function discoSearch(i,s,e){const x=disco.items[i],anime=disco.eps[i]&&disco.eps[i].anime;
  if(!s&&!e)return findMany(x.title,[{q:x.title,label:"show"}]);
  if(anime)return findMany(x.title,e?[{q:x.title+" "+pad(e),label:"E"+pad(e)}]:[{q:x.title+" batch",label:"batch"}]);
  const L="S"+pad(s)+(e?"E"+pad(e):"");findMany(x.title,[{q:x.title+" "+L,label:L+(e?"":" pack")}])}
function discoFind(i){const x=disco.items[i],k=$("dkind").value;
  findText(k=="movie"?x.title+(x.year?" "+x.year:""):k=="tv"?x.title+" S01":x.title)}
async function checkUpdate(){try{const u=await api("/api/update/check");$("upd").style.display=u.available?"block":"none"}catch(e){}}
async function doUpdate(){if(!confirm("Install the update now? The app restarts itself (takes about 20 seconds). Your settings are kept."))return;
  const back=()=>{$("upd").textContent="Restarting... (about 20s)";const t=setInterval(async()=>{try{const r=await fetch("/api/config",{cache:"no-store"});if(r.ok){clearInterval(t);location.reload()}}catch(e){}},2500)};
  try{const r=await api("/api/update/apply",{});if(r.deferred){$("upd").textContent="Update will install when the current download finishes";return}back()}
  catch(e){if(e instanceof TypeError)back();else alert(e.message)}}
discoLists();
$("disc").addEventListener("toggle",()=>{if($("disc").open&&!disco.items.length)discoLoad(false)});
init().catch(e=>say(e.message));
setInterval(checkUpdate,15*60*1000);
</script></body></html>"""
