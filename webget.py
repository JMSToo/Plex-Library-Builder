"""Get videos from Internet Archive, YouTube or a web page into a Plex library folder.

Only download what you have the right to: public domain, openly licensed,
your own uploads, or videos whose owner allows it.
"""
import html.parser
import ipaddress
import json
import os
import re
import shutil
import socket
import threading
import urllib.parse
import urllib.request
import uuid

from flask import Response, abort, jsonify, request

VIDEO_EXTS = (".mp4", ".mkv", ".m4v", ".avi", ".mov", ".mpg", ".mpeg", ".webm", ".ogv")
YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be"}
ARCHIVE_HOSTS = {"archive.org", "www.archive.org"}

core = None  # the main app module, set by register()
CANCELLED = set()


class Cancelled(Exception):
    pass


def link_kind(url):
    """'youtube', 'archive', 'web' (any other web address) or None."""
    u = urllib.parse.urlparse(url)
    if u.scheme not in ("http", "https"):
        return None
    host = (u.hostname or "").lower()
    if host in YOUTUBE_HOSTS:
        return "youtube"
    if host in ARCHIVE_HOSTS:
        return "archive"
    return "web" if host else None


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
    """Video files a web page links to or plays directly."""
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
    return [{"name": u, "label": video_name(u), "size": 0} for u in list(links)[:100]]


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
        out.append({"title": str(d.get("title") or d["identifier"]),
                    "url": "https://archive.org/details/" + d["identifier"],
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

    @app.get("/get")
    def get_page():
        return Response(PAGE, mimetype="text/html")

    @app.get("/api/get/search")
    def get_search():
        q = (request.args.get("q") or "").strip()
        search = {"archive": search_archive, "youtube": search_youtube}.get(request.args.get("source"))
        if not q or not search:
            abort(400, "Type something to search for.")
        try:
            return jsonify(results=search(q))
        except Exception as ex:
            return jsonify(error=f"Search failed: {ex}"), 502

    @app.get("/api/get/files")
    def get_files():
        url = (request.args.get("url") or "").strip()
        kind = link_kind(url)
        if kind not in ("archive", "web") or (kind == "archive" and not archive_id(url)):
            return jsonify(error="Paste a web link (magnet links aren't supported)."), 400
        try:
            return jsonify(files=archive_files(archive_id(url)) if kind == "archive" else page_videos(url))
        except Exception as ex:
            return jsonify(error=f"Couldn't read that link: {ex}"), 502

    @app.post("/api/get/start")
    def get_start():
        b = request.get_json() or {}
        url = (b.get("url") or "").strip()
        kind = link_kind(url)
        if not kind or (kind == "archive" and not archive_id(url)):
            return jsonify(error="Paste a web link (magnet links aren't supported)."), 400
        files = [str(f) for f in b.get("files") or []]
        if kind != "youtube" and not files:
            return jsonify(error="Pick at least one file."), 400
        if kind == "web" and not all(link_kind(f) and is_video_link(f) for f in files):
            return jsonify(error="Only video files can be downloaded."), 400
        dest = core.resolve_dest(b.get("library"), b.get("folder"), b.get("subfolder"))
        name = (b.get("name") or "").strip()
        name = core.safe_local_name(name[:150]) if name else ""
        job = core.new_job([url], b.get("library"), dest)
        threading.Thread(target=run, args=(job, kind, url, files, name), daemon=True).start()
        return jsonify(ok=True, id=job["id"])

    @app.get("/api/get/jobs")
    def get_jobs():
        with core.JOBS_LOCK:
            jobs = [j for j in core.JOBS.values() if link_kind((j["items"] or [""])[0])]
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
<meta name="theme-color" content="#0b0e14"><link rel="icon" href="/icon.svg" type="image/svg+xml">
<title>Get videos - Plex Library Builder</title>
<style>
*{box-sizing:border-box}body{margin:0;font-family:"Segoe UI",system-ui,sans-serif;background:#0b0e14;color:#e8ecf4}
main{max-width:720px;margin:0 auto;padding:18px 14px 60px}h1{font-size:22px;margin:0 0 4px}
.mut{color:#8b95a8;font-size:13px}section{background:#121722;border:1px solid #232b3d;border-radius:16px;padding:14px;margin-top:14px}
.row{display:flex;gap:8px;margin-top:8px;flex-wrap:wrap}input,select{flex:1;min-width:0;padding:11px;border-radius:10px;border:1px solid #232b3d;background:#0f131c;color:#e8ecf4;font-size:16px}
button{border:0;border-radius:10px;padding:11px 14px;font-weight:700;cursor:pointer;background:linear-gradient(90deg,#e5a00d,#ffcd57);color:#1a1203}
.item{display:flex;gap:10px;align-items:center;padding:10px 0;border-top:1px solid #232b3d;overflow-wrap:anywhere}.item div,.item span{flex:1}
.item input[type=checkbox]{flex:0}progress{width:100%}a{color:#4cc9f0}
</style></head><body><main>
<h1>Get videos</h1>
<div class="mut">Internet Archive, YouTube, or video files on a web page. Download only public domain or openly licensed videos, your own uploads, or ones the owner allows. <span id="back"></span></div>

<section><b>1. Save to</b>
<div class="row"><select id="lib" onchange="folders()"></select><select id="folder"></select></div>
<div class="row"><input id="sub" placeholder="Subfolder, e.g. Show Name/Season 01 (optional)"></div>
<div class="row"><input id="name" placeholder="File name, e.g. Title (1925) (optional)"></div></section>

<section><b>2. Paste a link</b>
<div class="row"><input id="url" placeholder="Paste a link"><button onclick="pick($('url').value.trim())">Get</button></div>
<div id="files"></div><div class="mut" id="msg"></div></section>

<section><b>Or search</b>
<div class="row"><select id="source" style="flex:0 0 auto"><option value="archive">Internet Archive</option><option value="youtube">YouTube</option></select>
<input id="q" placeholder="Search" onkeydown="if(event.key=='Enter')search()"><button onclick="search()">Search</button></div>
<div id="results"></div></section>

<section><b>Downloads</b><div id="jobs" class="mut">Nothing yet.</div></section>
</main><script>
const $=id=>document.getElementById(id);
const esc=s=>String(s).replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const gb=n=>n>1e9?(n/1e9).toFixed(1)+" GB":Math.round(n/1e6)+" MB";
let libs=[],found=[],current="";
async function api(url,body){
  const o=body?{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(body)}:{};
  const r=await fetch(url,o);
  if(r.status==401){const pin=prompt("PIN");if(pin===null)throw new Error("PIN needed");await fetch("/api/login",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({pin})});return api(url,body)}
  const t=await r.text();let d;try{d=JSON.parse(t)}catch(e){const m=t.match(/<p>([\s\S]*?)<\/p>/);throw new Error(m?m[1]:"Something went wrong")}
  if(!r.ok)throw new Error(d.error||"Something went wrong");return d}
const say=m=>$("msg").textContent=m;
function folders(){const l=libs.find(x=>x.name==$("lib").value);$("folder").innerHTML=l.folders.map(f=>`<option value="${esc(f.path)}">${esc(f.path)}${f.ok?" ("+gb(f.free)+" free)":" (unavailable)"}</option>`).join("")}
async function init(){const c=await api("/api/config");libs=c.libraries;$("lib").innerHTML=libs.map(l=>`<option>${esc(l.name)}</option>`).join("");folders();
  if(c.has_seedbox)$("back").innerHTML='<a href="/">Back to seedbox</a>';jobs()}
async function search(){$("results").textContent="Searching...";
  try{const d=await api("/api/get/search?"+new URLSearchParams({source:$("source").value,q:$("q").value}));found=d.results;
  $("results").innerHTML=found.map((r,i)=>`<div class="item"><div>${esc(r.title)}<div class="mut">${esc(r.note)} · <a href="${esc(r.url)}" target="_blank" rel="noopener">view</a></div></div><button onclick="pick(found[${i}].url)">Get</button></div>`).join("")||"No results."}
  catch(e){$("results").textContent=e.message}}
async function start(url,files){say("Adding...");
  try{await api("/api/get/start",{url,files,library:$("lib").value,folder:$("folder").value,subfolder:$("sub").value,name:$("name").value});
  say("Added to Downloads below.");$("files").innerHTML="";$("name").value="";jobs()}catch(e){say(e.message)}}
async function pick(url){$("files").innerHTML="";say("");$("url").value=url;
  if(/^https?:\/\/((www|m)\.)?(youtube\.com|youtu\.be)\//i.test(url))return start(url,[]);
  say("Looking for videos...");
  try{const d=await api("/api/get/files?"+new URLSearchParams({url}));current=url;
  if(!d.files.length)return say("No downloadable video files found there.");say("Choose what to download (often one copy is enough).");
  $("files").innerHTML=d.files.map(f=>`<label class="item"><input type="checkbox" value="${esc(f.name)}"><span>${esc(f.label||f.name)}</span><small class="mut">${f.size?gb(f.size):""}</small></label>`).join("")+'<button onclick="chosen()">Download selected</button>';
  $("files").scrollIntoView({behavior:"smooth"})}catch(e){say(e.message)}}
function chosen(){start(current,[...document.querySelectorAll("#files input:checked")].map(i=>i.value))}
async function cancel(id){await api("/api/get/cancel",{id});jobs()}
async function jobs(){clearTimeout(jobs.t);
  try{const d=await api("/api/get/jobs");
  if(d.jobs.length)$("jobs").innerHTML=d.jobs.map(j=>`<div class="item"><div>${esc(j.current||j.message)}${j.status=="running"?`<progress max="${j.bytes_total||1}" value="${j.bytes_done}"></progress>`:""}<div>${j.status=="done"?j.log.map(esc).join("<br>"):esc(j.status)}</div></div>${j.status=="running"||j.status=="queued"?`<button onclick="cancel('${j.id}')">Cancel</button>`:""}</div>`).join("")}catch(e){}
  jobs.t=setTimeout(jobs,2000)}
init().catch(e=>say(e.message));
</script></body></html>"""
