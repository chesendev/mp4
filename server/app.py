"""Video ve fotoğraf indirici: /api/info paylaşımı tanıtır, /api/download MP4 ya da MP3, /api/photo fotoğraf gönderir."""
import asyncio
import copy
import html
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as NotReady
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote, urlencode, urlsplit

import yt_dlp
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from gallery_dl import config as gallery_config
from gallery_dl import extractor as gallery
from pydantic import BaseModel, Field

PAGE = Path(__file__).resolve().parent.parent
ORIGIN = os.environ.get("ALLOWED_ORIGIN", "https://chesendev.github.io")
LIGHT = os.environ.get("LIGHT") == "1"  # videoyu yeniden kodlayamayacak kadar zayıf sunucu
# YouTube ve Instagram veri merkezlerini engeller; anahtar varsa bu iki site RapidAPI üzerinden alınır.
API_KEY = os.environ.get("RAPIDAPI_KEY", "").strip()
API_HOST = "instagram-tiktok-youtube-downloader.p.rapidapi.com"
DAILY_CREDITS = int(os.environ.get("DAILY_CREDITS", "150"))
LINK_SECONDS = 8 * 60  # YouTube indirme adresleri 10 dakika geçerli
READY = ("h264", "hevc")  # iPhone'un olduğu gibi açtığı görüntü türleri
SITES = ("youtube.com", "youtu.be", "tiktok.com", "facebook.com", "fb.watch", "instagram.com")
EXTRACTORS = [r"youtube.*", r".*tiktok.*", r"facebook.*", r"instagram.*"]
MAX_SECONDS = 2 * 60 * 60
MAX_BYTES = 1024 ** 3
KEEP_SECONDS = 2 * 60 * 60  # bağlantısı kopan indirmelerden kalan klasörler için
WORK = Path(tempfile.mkdtemp(prefix="indirici-"))
MAX_PHOTOS = 20
MAX_PHOTO_BYTES = 40 * 1024 * 1024
REMEMBER_SECONDS = 15 * 60  # bulunan paylaşım bu süre boyunca yeniden aranmaz
PREPARE_AHEAD_SECONDS = 10 * 60  # daha uzun videolar ancak seçilince iner
AGENT = {"User-Agent": "Mozilla/5.0"}
slots = threading.BoundedSemaphore(8)
pool = ThreadPoolExecutor(max_workers=2 if LIGHT else 4)
posts = {}
posts_lock = threading.Lock()
gallery_lock = threading.Lock()
gallery_config.set(("extractor",), "timeout", 8)
spent = {"day": "", "credits": 0}


class UserError(Exception):
    """Mesajı sayfada olduğu gibi gösterilen hata."""


class InfoRequest(BaseModel):
    url: str = Field(max_length=2048)


class PhotoRequest(InfoRequest):
    index: int = Field(ge=-1, lt=MAX_PHOTOS)  # -1 kapak fotoğrafı


class DownloadRequest(InfoRequest):
    quality: str = Field(pattern=r"^(1080|720|best|mp3|v\d{1,2})$")


def check_url(url):
    try:
        parts = urlsplit(url.strip())
        host = (parts.hostname or "").lower()
        plain = parts.scheme in ("http", "https") and not parts.username and parts.port is None
    except ValueError:
        host, plain = "", False
    if not plain or not any(host == s or host.endswith("." + s) for s in SITES):
        raise UserError("Bu link desteklenmiyor. YouTube, TikTok, Facebook veya Instagram linki yapıştır.")
    return url.strip()


class SafeRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        check_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def resolve(url):
    """Uygulamaların verdiği kısa paylaşım linklerini asıl adrese çevirir."""
    url = check_url(url)
    parts = urlsplit(url)
    short = parts.hostname in ("fb.watch", "vm.tiktok.com", "vt.tiktok.com") or parts.path.startswith(("/share/", "/t/"))
    if not short:
        return url
    with urllib.request.build_opener(SafeRedirect).open(urllib.request.Request(url, headers=AGENT), timeout=20) as res:
        return check_url(res.url)


def explain(error):
    text = str(error).lower()
    if "not a bot" in text:
        return "YouTube bu sunucunun bağlantısını engelliyor."
    if "empty media response" in text:
        return "Instagram bu paylaşımı vermedi. Gizli olabilir ya da bu bağlantı engelleniyor."
    if "ip address is blocked" in text:
        return "TikTok bu bağlantıyı engelliyor."
    if any(word in text for word in ("private", "login", "log in", "cookies", "rate-limit")):
        return "Bu paylaşım gizli olabilir ya da site giriş istiyor."
    if any(word in text for word in ("no video", "unsupported url", "no suitable extractor")):
        return "Bu linkte video ya da fotoğraf bulunamadı."
    if any(word in text for word in ("unavailable", "removed", "404")):
        return "Bu paylaşım artık yayında değil."
    return "Paylaşım alınamadı. Biraz sonra tekrar dene."


def guarded(task, *args):
    """İşi sınırlı sayıda aynı anda çalıştırır, hataları sayfanın göstereceği mesaja çevirir."""
    if not slots.acquire(blocking=False):
        raise HTTPException(429, "Şu an çok iş var. Birazdan tekrar dene.")
    try:
        return task(*args)
    except UserError as error:
        raise HTTPException(400, str(error))
    except Exception as error:  # noqa: BLE001
        detail = getattr(error, "stderr", None) or error
        print(f"{type(error).__name__}: {detail}", flush=True)
        raise HTTPException(502, explain(error))
    finally:
        slots.release()


def ask_api(path, credits, query=None, body=None):
    """RapidAPI'ye sorar. Günlük sınır, aylık ücretsiz kredinin bir günde bitmesini önler."""
    today = time.strftime("%Y-%m-%d")
    with posts_lock:
        if spent["day"] != today:
            spent.update(day=today, credits=0)
        if spent["credits"] + credits > DAILY_CREDITS:
            raise UserError("Bugünlük YouTube ve Instagram hakkı doldu. Yarın tekrar dene.")
        spent["credits"] += credits
    request = urllib.request.Request(
        f"https://{API_HOST}{path}" + (f"?{urlencode(query)}" if query else ""),
        data=json.dumps(body).encode() if body else None,
        headers={"X-RapidAPI-Key": API_KEY, "X-RapidAPI-Host": API_HOST, "Content-Type": "application/json", **AGENT})
    done = False
    try:
        with urllib.request.urlopen(request, timeout=60) as res:
            data = json.load(res)
        done = bool(data.get("ok"))
        if not done:
            raise UserError("Bu paylaşım alınamadı. Gizli ya da silinmiş olabilir.")
        return data
    except urllib.error.HTTPError as error:
        print(f"API {path}: {error.code} {error.read(300)!r}", flush=True)
        if error.code == 429:
            raise UserError("Bu ayki ücretsiz YouTube ve Instagram hakkı doldu.") from None
        if error.code in (401, 403):
            raise UserError("Servis ayarı eksik: RapidAPI anahtarı kabul edilmedi.") from None
        raise UserError("Bu paylaşım alınamadı. Gizli ya da silinmiş olabilir.") from None
    finally:
        if not done:
            with posts_lock:
                spent["credits"] -= credits  # başarısız istek kredi harcamaz


def api_post(url):
    """Instagram için; TikTok ve Facebook'ta da kendi yolumuz tıkanınca kullanılır."""
    data = ask_api("/fetch", 2, query={"url": url})
    items = data.get("items") if data.get("type") == "album" else [data]
    videos, photos = [], []
    for item in items or []:
        link = item.get("download_url") or ""
        if link.startswith("https://"):
            (videos if item.get("type") == "video" else photos).append(link)
    options = [{"id": f"v{i}", "label": f"{i + 1}. video" if len(videos) > 1 else "Video", "kind": "MP4"} for i in range(len(videos))]
    if len(videos) == 1:
        options.append({"id": "mp3", "label": "Sadece ses", "kind": "MP3"})
    title = " ".join((data.get("caption") or "").split())
    return make_post(title or ("Video" if videos else "Fotoğraflar"), "", data.get("duration") or 0,
                     data.get("thumbnail_url") if videos else None, photos, options, videos=videos)


def api_youtube(url):
    """Başlık ve kapak YouTube'un açık bilgi adresinden gelir; kredi ancak indirirken harcanır."""
    try:
        with urllib.request.urlopen(urllib.request.Request("https://www.youtube.com/oembed?" + urlencode({"url": url, "format": "json"}), headers=AGENT), timeout=15) as res:
            about = json.load(res)
    except urllib.error.HTTPError:
        raise UserError("Bu video bulunamadı. Gizli ya da silinmiş olabilir.") from None
    return make_post(about.get("title") or "YouTube videosu", about.get("author_name") or "", 0, about.get("thumbnail_url"), [], [
        {"id": "1080", "label": "1080p", "kind": "MP4"}, {"id": "720", "label": "720p", "kind": "MP4"},
        {"id": "mp3", "label": "Sadece ses", "kind": "MP3"}, COVER], youtube=url)


def base_options():
    return {
        "quiet": True, "no_warnings": True, "noprogress": True,
        "noplaylist": True, "playlist_items": "1",
        "allowed_extractors": EXTRACTORS,
        "js_runtimes": {"deno": {}, "node": {}},
        "socket_timeout": 8, "retries": 4, "extractor_retries": 3,  # takılan bağlantı beklenmez, yenilenir
        "concurrent_fragment_downloads": 6,
    }


def check_info(info):
    if info.get("is_live"):
        raise UserError("Canlı yayınlar indirilemez.")
    if (info.get("duration") or 0) > MAX_SECONDS:
        raise UserError("Bu video 2 saatten uzun.")


def read_video(url):
    """yt-dlp ile videoyu bulur; dosyayı indirmez."""
    with yt_dlp.YoutubeDL(base_options()) as ydl:
        info = ydl.extract_info(url, download=False)
        if info and info.get("entries") is not None:
            info = next((e for e in info["entries"] if e), None)
        if not info:
            raise UserError("Bu linkte video bulunamadı.")
        check_info(info)
        # İlk seçimin izleri silinir; yoksa sonradan seçilen MP3 yanlış adresten istenir.
        return ydl.sanitize_info(info, remove_private_keys=True)


def video_options(info):
    formats = info.get("formats") or [info]
    videos = [f for f in formats if f.get("vcodec") != "none" and f.get("ext") != "mhtml"]
    if LIGHT:  # yeniden kodlama gerektiren kaliteler zayıf sunucuda sunulmaz
        videos = [{**f, "width": None} if re.match(r"vp0?9|av01", f.get("vcodec") or "") else f for f in videos]
    # Dik videolarda "1080p" kısa kenarı anlatır.
    side = max((min(f["width"], f["height"]) for f in videos if f.get("width") and f.get("height")), default=0)
    options = [{"id": str(s), "label": f"{s}p", "kind": "MP4"} for s in (1080, 720) if side >= s]
    if videos and not options:
        options.append({"id": "best", "label": f"{side}p" if side else "Video", "kind": "MP4"})
    if any(f.get("acodec") != "none" for f in formats):
        options.append({"id": "mp3", "label": "Sadece ses", "kind": "MP3"})
    return options


def instagram_photos(url):
    """Herkese açık paylaşımın gömme sayfasını okur. (fotoğraflar, video var mı, kullanıcı) döndürür."""
    found = re.search(r"/p/([\w-]+)", urlsplit(url).path)
    if not found:
        return [], True, ""
    with urllib.request.urlopen(urllib.request.Request(f"https://www.instagram.com/p/{found[1]}/embed/captioned/", headers=AGENT), timeout=20) as res:
        text = res.read(5_000_000).decode("utf-8", "replace")
    owner = re.search(r'class="UsernameText"[^>]*>([^<]+)', text)
    owner = html.unescape(owner[1]) if owner else ""
    context = re.search(r'"contextJSON":("(?:\\.|[^"\\])*")', text)
    media = ((json.loads(json.loads(context[1])).get("gql_data") or {}) if context else {}).get("shortcode_media") or {}
    children = [e["node"] for e in (media.get("edge_sidecar_to_children") or {}).get("edges") or []]
    if children:
        return [n["display_url"] for n in children if not n.get("is_video")], any(n.get("is_video") for n in children), owner
    if "GraphImage" not in text:
        return [], True, owner
    tag = re.search(r'<img[^>]*class="EmbeddedMediaImage"[^>]*>', text)
    if not tag:
        return [], True, owner
    sizes = re.search(r'srcset="([^"]+)"', tag[0])
    if sizes:
        pairs = [part.split() for part in html.unescape(sizes[1]).split(",") if part.strip()]
        return [max(pairs, key=lambda pair: int(re.sub(r"\D", "", pair[-1]) or 0))[0]], False, owner
    return [html.unescape(re.search(r'src="([^"]+)"', tag[0])[1])], False, owner


def gallery_photos(url):
    """TikTok ve Facebook fotoğraflarını gallery-dl ile bulur."""
    with gallery_lock:  # gallery-dl modüllerini ilk aramada yükler, aynı anda iki kez yapamaz
        source = gallery.find(url)
    if not source or type(source).__name__ not in ("TiktokPostExtractor", "FacebookPhotoExtractor", "FacebookSetExtractor"):
        return [], ""
    source.initialize()
    photos, owner = [], ""
    for message in source:
        if message[0] == 3 and message[2].get("extension") in ("jpg", "jpeg", "png", "webp"):
            photos.append(message[1])
            author = message[2].get("author") or message[2].get("username") or ""
            owner = owner or (author.get("nickname", "") if isinstance(author, dict) else author)
            if len(photos) >= MAX_PHOTOS:
                break
    return photos, owner


COVER = {"id": "cover", "label": "Kapak fotoğrafı", "kind": "JPG"}


def make_post(title, author, duration, cover, photos, options, info=None, videos=(), youtube=None):
    if not photos and not options:
        raise UserError("Bu linkte video ya da fotoğraf bulunamadı.")
    photos = photos[:MAX_PHOTOS]
    return {
        "born": time.time(), "title": title[:200], "photos": photos, "cover": cover, "jobs": {},
        "info": info, "videos": list(videos), "youtube": youtube, "links": {},
        "answer": {"title": title[:200], "author": author, "duration": round(duration), "cover": bool(cover), "photos": len(photos), "options": options},
    }


def find_post(url):
    url = resolve(url)
    host = urlsplit(url).hostname
    if API_KEY and host.endswith("instagram.com"):
        return api_post(url)
    if API_KEY and host.endswith(("youtube.com", "youtu.be")):
        return api_youtube(url)
    try:
        return own_post(url)
    except UserError:
        raise
    except Exception as error:  # noqa: BLE001
        if not API_KEY:
            raise
        print(f"own lookup failed, asking the API: {type(error).__name__}", flush=True)
        return api_post(url)


def own_post(url):
    host, path = urlsplit(url).hostname, urlsplit(url).path
    photos, owner, video = [], "", None
    if host.endswith("instagram.com"):
        photos, has_video, owner = instagram_photos(url)
        if has_video:
            video = read_video(url)
    elif (host.endswith("tiktok.com") and "/photo/" in path) or (host.endswith("facebook.com") and path.startswith("/photo")) or "/photos/" in path:
        photos, owner = gallery_photos(url)
    elif host.endswith("facebook.com") and ("/posts/" in path or "/permalink" in path):
        with ThreadPoolExecutor(1) as side:
            search = side.submit(gallery_photos, url)  # hangisi olduğu linkten anlaşılmaz, ikisi birden aranır
            try:
                video = read_video(url)
            except yt_dlp.utils.DownloadError:
                photos, owner = search.result()
                if not photos:
                    raise
    else:
        video = read_video(url)
    options = video_options(video) if video else []
    video = video or {}
    if video.get("thumbnail") and (video.get("extractor_key") or "").lower().startswith("youtube"):
        options.append(COVER)
    return make_post(video.get("title") or (f"{owner} paylaşımı" if owner else "Fotoğraflar"),
                     video.get("uploader") or video.get("channel") or owner, video.get("duration") or 0,
                     video.get("thumbnail"), photos, options, info=video or None)


def get_post(url):
    key = check_url(url)
    post = posts.get(key)
    if not post or time.time() - post["born"] > REMEMBER_SECONDS:
        post = find_post(key)
        with posts_lock:
            old, posts[key] = posts.get(key), post
        if old:
            forget(old)
    return post


def start_job(post, quality):
    with posts_lock:
        if quality not in post["jobs"]:
            post["jobs"][quality] = pool.submit(prepare, post, quality)
        return post["jobs"][quality]


def forget(post):
    """Hazırlanıp hiç istenmemiş dosyaları siler."""
    def remove(job):
        if not job.cancelled() and not job.exception():
            shutil.rmtree(job.result()[0].parent, ignore_errors=True)
    for job in post["jobs"].values():
        job.cancel()
        job.add_done_callback(remove)


def read_info(url):
    post = get_post(url)
    first = next(iter(post["answer"]["options"]), None)
    known = post["videos"] or 0 < post["answer"]["duration"] <= PREPARE_AHEAD_SECONDS
    if first and first["kind"] == "MP4" and known and not post["youtube"]:  # YouTube kredi harcar, seçilince iner
        start_job(post, first["id"])
    return post["answer"]


def take_file(url, quality):
    """Dosya hazırsa verir, değilse None döndürür; sayfa birkaç saniyede bir yeniden sorar."""
    post = get_post(url)
    if quality not in [option["id"] for option in post["answer"]["options"]]:
        raise UserError("Bu paylaşımda bu seçenek yok.")
    job = start_job(post, quality)
    try:
        result = job.result(timeout=20)
    except NotReady:
        if not job.done():
            return None
        result = job.result()
    except BaseException:
        with posts_lock:
            post["jobs"].pop(quality, None)
        raise
    with posts_lock:
        mine = post["jobs"].get(quality) is job
        if mine:
            del post["jobs"][quality]  # dosya bir kez gönderilir, sonra silinir
    return result if mine else None


def read_photo(url, index):
    post = get_post(url)
    source = post["cover"] if index < 0 else post["photos"][index] if index < len(post["photos"]) else None
    if not source or not source.startswith("https://"):
        raise UserError("Fotoğraf bulunamadı.")
    for wait in (6, 6, 20):  # resim sunucuları bazen takılır; beklemek yerine yeniden istemek hızlıdır
        try:
            with urllib.request.urlopen(urllib.request.Request(source, headers=AGENT), timeout=wait) as res:
                kind = (res.headers.get("Content-Type") or "").split(";")[0]
                data = res.read(MAX_PHOTO_BYTES + 1)
            break
        except OSError:
            if wait == 20:
                raise
    if not kind.startswith("image/") or len(data) > MAX_PHOTO_BYTES:
        raise UserError("Fotoğraf alınamadı.")
    if kind not in ("image/jpeg", "image/png"):  # WEBP gibi türler galeride sorun çıkarabilir
        kind = "image/jpeg"
        data = subprocess.run(["ffmpeg", "-v", "error", "-i", "pipe:0", "-frames:v", "1", "-q:v", "2", "-f", "mjpeg", "pipe:1"], input=data, check=True, capture_output=True).stdout
    return data, kind


def run(args):
    return subprocess.run(args, check=True, capture_output=True, stdin=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace").stdout


def convert(source, target, quality):
    """iPhone ve Windows'un açtığı MP4'ü ya da MP3'ü üretir; gerekmedikçe yeniden kodlamaz."""
    streams = json.loads(run(["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(source)]))["streams"]
    video = next((s for s in streams if s["codec_type"] == "video"), None)
    audio = next((s for s in streams if s["codec_type"] == "audio"), None)
    command = ["ffmpeg", "-y", "-v", "error", *(["-threads", "2"] if LIGHT else []), "-i", str(source)]
    if quality == "mp3":
        if not audio:
            raise UserError("Bu videoda ses yok.")
        run([*command, "-map", "0:a:0", "-c:a", "libmp3lame", "-b:a", "192k", str(target)])
        return
    if not video:
        raise UserError("Bu linkte video bulunamadı.")
    if video["codec_name"] == "h264" and video.get("pix_fmt") in ("yuv420p", "yuvj420p"):
        picture_args = ["-c:v", "copy"]
    elif video["codec_name"] == "hevc":
        picture_args = ["-c:v", "copy", "-tag:v", "hvc1"]
    else:
        picture_args = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
                        "-vf", ("scale='if(gte(iw,ih),min(1280,iw),-2)':'if(gte(iw,ih),-2,min(1280,ih))'," if LIGHT else "") + "scale=trunc(iw/2)*2:trunc(ih/2)*2",
                        *(["-threads", "2"] if LIGHT else [])]
    sound_args = ["-c:a", "copy"] if audio and audio["codec_name"] == "aac" else ["-c:a", "aac", "-b:a", "160k"]
    run([*command, "-map", "0:v:0", "-map", "0:a:0?", *picture_args, *sound_args, "-movflags", "+faststart", str(target)])


def codec(source):
    return run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=codec_name", "-of", "csv=p=0", str(source)]).strip().strip(",")


def too_big(d):
    if d.get("downloaded_bytes", 0) > MAX_BYTES:
        raise UserError("Bu video çok büyük.")


def fetch_own(info, quality, folder):
    """yt-dlp ile indirir."""
    options = {**base_options(), "outtmpl": str(folder / "source.%(ext)s"), "merge_output_format": "mkv", "progress_hooks": [too_big],
               "format": "ba/b" if quality == "mp3" else "bv*+ba/b/bv*"}
    if quality != "mp3":
        options["format_sort"] = [f"res:{'1080' if quality == 'best' else quality}", "vcodec:h264", "acodec:aac"]
        if LIGHT:
            options["format"] = "bv*[vcodec~='^(avc|h264|h265|hvc|hev)']+ba/hd/b/bv*+ba/bv*"

    def get(selected):
        with yt_dlp.YoutubeDL({**options, "format": selected}) as ydl:
            ydl.process_ie_result(copy.deepcopy(info), download=True)
        source = next((f for f in folder.iterdir() if f.stem == "source" and f.suffix != ".part"), None)
        if not source:
            raise UserError("Bu linkte video bulunamadı.")
        return source

    source = get(options["format"])
    # Facebook'un "hd" dosyası bazen iPhone'un açmadığı türdedir; "sd" dosyası olduğu gibi açılır.
    if LIGHT and quality != "mp3" and codec(source) not in READY and any(f.get("format_id") == "sd" for f in info.get("formats") or []):
        source.unlink()
        source = get("sd")
    return source


def fetch_link(link, folder):
    if not link.startswith("https://"):
        raise UserError("Video alınamadı. Biraz sonra tekrar dene.")
    source, got = folder / "source.bin", 0
    with urllib.request.urlopen(urllib.request.Request(link, headers=AGENT), timeout=60) as res, open(source, "wb") as file:
        size = int(res.headers.get("Content-Length") or 0)
        while chunk := res.read(256 * 1024):
            got += len(chunk)
            too_big({"downloaded_bytes": got})
            file.write(chunk)
    if not got or (size and got != size):
        raise UserError("Video yarıda kesildi. Tekrar dene.")
    return source


def youtube_link(post, quality):
    kept = post["links"].get(quality)
    if not kept or time.time() - kept[1] > LINK_SECONDS:
        data = ask_api("/youtube/download", 15, body={"url": post["youtube"], "format": "mp3" if quality == "mp3" else f"{quality}p"})
        kept = post["links"][quality] = (data["download_url"], time.time())
    return kept[0]


def prepare(post, quality):
    folder = Path(tempfile.mkdtemp(dir=WORK))
    try:
        if post["youtube"]:
            source = fetch_link(youtube_link(post, quality), folder)
        elif post["videos"]:
            source = fetch_link(post["videos"][int(quality[1:]) if quality.startswith("v") else 0], folder)
        else:
            source = fetch_own(post["info"], quality, folder)
        target = folder / ("result.mp3" if quality == "mp3" else "result.mp4")
        convert(source, target, quality)
        source.unlink()
        title = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', " ", post["title"])
        return target, " ".join(title.split())[:80].strip(". ") or "video"
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)
        raise


def send(path):
    """Dosyayı parça parça gönderir; bitince ya da bağlantı kopunca klasörünü siler."""
    try:
        with open(path, "rb") as file:
            while chunk := file.read(256 * 1024):
                yield chunk
    finally:
        shutil.rmtree(path.parent, ignore_errors=True)


async def sweep():
    while True:
        await asyncio.sleep(60)
        for key, post in list(posts.items()):
            if time.time() - post["born"] > REMEMBER_SECONDS:
                posts.pop(key, None)
                forget(post)
        for folder in WORK.iterdir():
            if time.time() - folder.stat().st_mtime > KEEP_SECONDS:
                shutil.rmtree(folder, ignore_errors=True)


@asynccontextmanager
async def lifespan(_):
    missing = [tool for tool in ("ffmpeg", "ffprobe") if not shutil.which(tool)]
    if missing:
        raise RuntimeError("Kurulu değil: " + ", ".join(missing))
    sweeper = asyncio.create_task(sweep())
    yield
    sweeper.cancel()
    pool.shutdown(cancel_futures=True)
    shutil.rmtree(WORK, ignore_errors=True)


app = FastAPI(title="Video ve fotoğraf indirici", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


@app.middleware("http")
async def only_our_page(request: Request, call_next):
    """Başka sitelerin, ziyaretçinin tarayıcısı üzerinden kredi harcamasını engeller."""
    if request.method == "POST":
        host = request.headers.get("host", "")
        if request.headers.get("origin") not in (ORIGIN, f"http://{host}", f"https://{host}"):
            return JSONResponse({"detail": "Bu sayfadan kullanılamaz."}, 403)
    return await call_next(request)


app.add_middleware(CORSMiddleware, allow_origins=[ORIGIN], allow_methods=["GET", "POST"], allow_headers=["Content-Type"],
                   expose_headers=["Content-Disposition", "X-Size"], max_age=86400)


@app.get("/", include_in_schema=False)
def page():
    return FileResponse(PAGE / "index.html")


@app.get("/style.css", include_in_schema=False)
def style():
    return FileResponse(PAGE / "style.css")


@app.get("/fonts/{name}", include_in_schema=False)
def font(name: str):
    if not re.fullmatch(r"gabarito-[a-z-]+\.woff2", name):
        raise HTTPException(404)
    return FileResponse(PAGE / "fonts" / name)


@app.get("/health")  # Render buradan yoklar
@app.get("/uyan")  # sayfa bunu kullanır; /health adını reklam engelleyiciler kesiyor
def awake():
    return {"ok": True}


@app.post("/api/info")
def info(body: InfoRequest):
    return guarded(read_info, body.url)


@app.post("/api/photo")
def photo(body: PhotoRequest):
    data, kind = guarded(read_photo, body.url, body.index)
    return Response(data, media_type=kind, headers={"Cache-Control": "no-store"})


@app.post("/api/download")
def download(body: DownloadRequest):
    ready = guarded(take_file, body.url, body.quality)
    if not ready:
        return JSONResponse({"state": "hazırlanıyor"}, 202)
    path, title = ready
    return StreamingResponse(send(path), media_type="audio/mpeg" if path.suffix == ".mp3" else "video/mp4", headers={
        "Content-Length": str(path.stat().st_size),
        "X-Size": str(path.stat().st_size),
        "Content-Disposition": f"attachment; filename=\"video{path.suffix}\"; filename*=UTF-8''{quote(title + path.suffix)}",
        "Cache-Control": "no-store",
    })
