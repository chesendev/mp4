"""Downloads one video per job with yt-dlp and hands it back as an MP4 that iPhone Photos accepts.

Listens on 127.0.0.1 unless HOST says otherwise. It has no login: anyone who finds the address can use it.
"""
import json
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

import yt_dlp

HERE = Path(__file__).resolve().parent
PAGE = HERE.parent / "index.html"
COOKIES = HERE / "cookies.txt"
HOST = os.environ.get("HOST", "127.0.0.1")
PORT = int(os.environ.get("PORT", "8765"))
ORIGIN = os.environ.get("ALLOWED_ORIGIN", "https://chesendev.github.io")

SITES = ("youtube.com", "youtu.be", "tiktok.com", "facebook.com", "fb.watch", "instagram.com")
EXTRACTORS = [r"youtube.*", r".*tiktok.*", r"facebook.*", r"instagram.*"]
MAX_SECONDS = 2 * 60 * 60
MAX_BYTES = 700 * 1024 * 1024
MAX_WAITING = 5
KEEP_SECONDS = 60 * 60

WORK = Path(tempfile.mkdtemp(prefix="mp4-"))
jobs = {}
lock = threading.Lock()
LIGHT = os.environ.get("LIGHT") == "1"  # a server too weak to re-encode video
pool = ThreadPoolExecutor(max_workers=int(os.environ.get("WORKERS", "2")))


class UserError(Exception):
    """A failure whose message is shown on the page as is."""


def check_url(url):
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        plain = parts.scheme in ("http", "https") and not parts.username and parts.port is None
    except ValueError:
        host, plain = "", False
    if not plain or not any(host == s or host.endswith("." + s) for s in SITES):
        raise UserError("Bu link desteklenmiyor. YouTube, TikTok, Facebook veya Instagram linki yapıştır.")
    return url


class SafeRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        check_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def expand(url):
    """Facebook's share links are redirects that yt-dlp does not recognise."""
    parts = urlsplit(url)
    if parts.hostname != "fb.watch" and not ("facebook.com" in parts.hostname and parts.path.startswith("/share/")):
        return url
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.build_opener(SafeRedirect).open(req, timeout=20) as res:
        return check_url(res.url)


def explain(error):
    text = str(error).lower()
    if "not a bot" in text:
        return "YouTube bu servise izin vermiyor. TikTok, Instagram ve Facebook videoları iner."
    if "private" in text or "login" in text or "log in" in text or "cookies" in text or "rate-limit" in text:
        return "Bu video gizli olabilir ya da site giriş istiyor. Başka bir video dene."
    if "no video" in text or "unsupported url" in text or "not a video" in text:
        return "Bu linkte video bulunamadı."
    if "unavailable" in text or "removed" in text or "404" in text:
        return "Bu video artık yayında değil."
    return "Video indirilemedi. Biraz sonra tekrar dene."


def run(args):
    return subprocess.run(args, check=True, capture_output=True, stdin=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace")


def streams(source):
    return json.loads(run(["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(source)]).stdout)["streams"]


def has_audio(source):
    return any(s["codec_type"] == "audio" for s in streams(source))


def needs_encoding(source):
    return any(s["codec_type"] == "video" and s["codec_name"] not in ("h264", "hevc") for s in streams(source))


def make_iphone_ready(source, target):
    found = streams(source)
    video = next((s for s in found if s["codec_type"] == "video"), None)
    audio = next((s for s in found if s["codec_type"] == "audio"), None)
    if not video:
        raise UserError("Bu linkte video bulunamadı.")
    if video["codec_name"] == "h264" and video.get("pix_fmt") in ("yuv420p", "yuvj420p"):
        v = ["-c:v", "copy"]
    elif video["codec_name"] == "hevc":
        v = ["-c:v", "copy", "-tag:v", "hvc1"]  # Apple players refuse the hev1 tag
    else:
        v = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-pix_fmt", "yuv420p", "-threads", "2",
             "-vf", "scale='if(gte(iw,ih),min(1280,iw),-2)':'if(gte(iw,ih),-2,min(1280,ih))',scale=trunc(iw/2)*2:trunc(ih/2)*2"]
    a = ["-c:a", "copy"] if audio and audio["codec_name"] == "aac" else ["-c:a", "aac", "-b:a", "160k"]
    run(["ffmpeg", "-y", "-v", "error", "-threads", "2", "-i", str(source), "-map", "0:v:0", "-map", "0:a:0?", *v, *a, "-movflags", "+faststart", str(target)])


def download(url, options, folder):
    with yt_dlp.YoutubeDL(options) as ydl:
        info = ydl.extract_info(url)
    source = next((f for f in folder.iterdir() if f.stem == "source" and f.suffix != ".part"), None)
    if not source:
        raise UserError("Bu linkte video bulunamadı.")
    if not has_audio(source):
        # Tells a silent original apart from a format choice that lost the sound.
        listed = [(f.get("format_id"), f.get("vcodec"), f.get("acodec")) for f in (info or {}).get("formats") or []]
        print(f"no audio, formats: {listed}", flush=True)
    return source


def work(job_id, url):
    job = jobs[job_id]
    folder = WORK / job_id
    folder.mkdir()
    seen = []

    def progress(d):
        if d["status"] != "downloading":
            return
        if d.get("downloaded_bytes", 0) > MAX_BYTES:
            raise UserError("Bu video çok büyük.")
        name = d.get("filename")
        if name not in seen:
            seen.append(name)
        total = d.get("total_bytes") or d.get("total_bytes_estimate")
        if total:
            # Picture and sound often arrive as two files; the sound is the small second one.
            part = min(1, d.get("downloaded_bytes", 0) / total)
            value = part * 0.85 if len(seen) == 1 else 0.85 + part * 0.1
            job["progress"] = max(job["progress"], round(value, 3))

    def allow(info, *, incomplete):
        if info.get("is_live"):
            raise UserError("Canlı yayınlar indirilemez.")
        if (info.get("duration") or 0) > MAX_SECONDS:
            raise UserError("Bu video 2 saatten uzun.")
        if info.get("title"):
            job["title"] = info["title"][:120]

    options = {
        "quiet": True, "no_warnings": True, "noprogress": True,
        "noplaylist": True, "playlist_items": "1",
        "allowed_extractors": EXTRACTORS,
        "js_runtimes": {"deno": {}, "node": {}},
        # Ready-made iPhone formats first: re-encoding VP9 or AV1 is slow and memory-hungry on a small server.
        "format": "bv*[vcodec~='^(avc|h264|h265|hvc|hev)'][height<=?1920]+ba/b/bv*[height<=?1920]+ba/bv*",
        "format_sort": ["vcodec:h264", "res:1080", "acodec:aac"],
        "merge_output_format": "mkv",
        "outtmpl": str(folder / "source.%(ext)s"),
        "progress_hooks": [progress], "match_filter": allow,
        "socket_timeout": 20, "retries": 3,
    }
    if COOKIES.exists():
        options["cookiefile"] = str(COOKIES)
    try:
        job["state"] = "downloading"
        url = expand(url)
        source = download(url, options, folder)
        if LIGHT and "facebook" in urlsplit(url).hostname and needs_encoding(source):
            # Facebook's "hd" file is sometimes VP9; its smaller "sd" file plays on iPhone as it is.
            source.unlink()
            source = download(url, {**options, "format": "sd/b"}, folder)
        job["state"], job["progress"] = "converting", 0.96
        make_iphone_ready(source, folder / "video.mp4")
        source.unlink()
        job["silent"] = not has_audio(folder / "video.mp4")
        job["size"] = (folder / "video.mp4").stat().st_size
        job["progress"], job["state"] = 1, "ready"
    except Exception as error:  # noqa: BLE001 - every failure must reach the page
        detail = getattr(error, "stderr", None) or error
        print(f"job failed: {type(error).__name__}: {detail}", flush=True)
        shutil.rmtree(folder, ignore_errors=True)
        job["error"] = str(error) if isinstance(error, UserError) else explain(error)
        job["state"] = "failed"
    job["done"] = time.time()


def sweep():
    while True:
        time.sleep(60)
        for job_id, job in list(jobs.items()):
            if job["done"] and time.time() - job["done"] > KEEP_SECONDS:
                shutil.rmtree(WORK / job_id, ignore_errors=True)
                jobs.pop(job_id, None)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 60

    def log_message(self, *args):
        pass  # links stay out of the log

    def head(self, status, kind, length):
        self.send_response(status)
        if self.headers.get("Origin") == ORIGIN:
            self.send_header("Access-Control-Allow-Origin", ORIGIN)
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.send_header("Access-Control-Max-Age", "86400")
        self.send_header("Vary", "Origin")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(length))
        self.end_headers()

    def reply(self, status, data):
        body = json.dumps(data, ensure_ascii=False).encode()
        self.head(status, "application/json; charset=utf-8", len(body))
        self.wfile.write(body)

    def allowed(self):
        """Keeps other websites from starting jobs through a visitor's browser."""
        if self.headers.get("Origin") in (ORIGIN, "http://" + self.headers.get("Host", "")):
            return True
        self.close_connection = True
        self.reply(403, {"error": "Bu sayfadan kullanılamaz."})
        return False

    def do_OPTIONS(self):
        self.head(204, "text/plain", 0)

    def do_POST(self):
        if not self.allowed():
            return
        try:
            length = int(self.headers.get("Content-Length", ""))
            if self.path != "/jobs" or not 0 < length <= 4096:
                raise ValueError
            url = check_url(json.loads(self.rfile.read(length))["url"].strip())
        except UserError as error:
            return self.reply(400, {"error": str(error)})
        except (ValueError, KeyError, TypeError, AttributeError):
            self.close_connection = True
            return self.reply(400, {"error": "Geçersiz istek."})
        with lock:
            if sum(not j["done"] for j in jobs.values()) >= MAX_WAITING:
                return self.reply(429, {"error": "Şu an çok iş var. Birazdan tekrar dene."})
            job_id = secrets.token_hex(8)
            jobs[job_id] = {"state": "waiting", "progress": 0, "title": "", "size": 0, "silent": False, "error": "", "done": 0}
        pool.submit(work, job_id, url)
        self.reply(202, {"id": job_id})

    def do_GET(self):
        if self.path.split("?")[0] == "/":
            body = PAGE.read_bytes()
            self.head(200, "text/html; charset=utf-8", len(body))
            self.wfile.write(body)
            return
        if self.path in ("/uyan", "/health"):  # the page uses /uyan: ad blockers stop /health
            return self.reply(200, {"ok": True})
        found = re.fullmatch(r"/jobs/([0-9a-f]{16})(/file)?", self.path)
        job = jobs.get(found[1]) if found else None
        if not job:
            return self.reply(404, {"error": "Video bulunamadı. Linki tekrar yapıştır."})
        if not found[2]:
            return self.reply(200, {k: v for k, v in job.items() if k != "done"})
        if job["state"] != "ready":
            return self.reply(409, {"error": "Video henüz hazır değil."})
        with open(WORK / found[1] / "video.mp4", "rb") as file:
            self.head(200, "video/mp4", job["size"])
            shutil.copyfileobj(file, self.wfile, 256 * 1024)


if __name__ == "__main__":
    missing = [t for t in ("ffmpeg", "ffprobe") if not shutil.which(t)]
    if missing:
        raise SystemExit("Missing: " + ", ".join(missing))
    threading.Thread(target=sweep, daemon=True).start()
    print(f"Listening on http://{HOST}:{PORT}", flush=True)
    try:
        ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        shutil.rmtree(WORK, ignore_errors=True)
