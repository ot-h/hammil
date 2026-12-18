"""
حمّل — خادم تحميل المقاطع بأعلى جودة.
يستقبل الرابط، ينزّل المقطع بأفضل جودة متاحة (يدمج الصورة والصوت)، ثم يرسله للجوال.
"""
import ipaddress
import os
import sys
import socket
from collections import defaultdict, deque
import re
import shutil
import tempfile
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import quote

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from yt_dlp import YoutubeDL
from yt_dlp.utils import match_filter_func

# السجلات ما تطيح بسبب إيموجي أو أحرف عربية في أسماء الملفات
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass

BASE = Path(__file__).parent
STATIC = BASE / "static"
WORK = Path(tempfile.gettempdir()) / "hammil-jobs"
WORK.mkdir(exist_ok=True)

KEEP_SECONDS = 30 * 60          # نحذف الملفات بعد نصف ساعة
MAX_PARALLEL = int(os.environ.get("MAX_PARALLEL", "2"))


def _cookies_path() -> str | None:
    """الكوكيز من متغيّر TIKTOK_COOKIES، أو cookies.txt من Secret Files في Render (أو COOKIES_FILE). ننسخه لمكان قابل للكتابة
    لأن yt-dlp يحدّث الكوكيز بعد كل تحميل، و/etc/secrets للقراءة فقط."""
    src = os.environ.get("COOKIES_FILE") or "/etc/secrets/cookies.txt"
    # في Railway: الكوكيز في متغيّر اسمه TIKTOK_COOKIES بدل ملف
    text = (os.environ.get("TIKTOK_COOKIES") or "").strip()
    if not text:
        if not os.path.isfile(src):
            return None
        text = Path(src).read_text(encoding="utf-8", errors="ignore").strip()
    if not text:
        return None
    dst = Path(tempfile.gettempdir()) / "hammil-cookies.txt"
    if "\t" not in text:
        # بس قيمة sessionid (أو "sessionid=..." أو سطر Cookie كامل): نبني ملف Netscape منها
        pairs = [p.strip().split("=", 1) for p in text.replace("\n", ";").split(";") if p.strip()]
        if len(pairs) == 1 and len(pairs[0]) == 1:
            pairs = [["sessionid", pairs[0][0]]]
        # قيم مربوطة بمتصفح المستخدم وجهازه (حماية البوتات وغيرها): إرسالها من خادم ثاني يخلي تيك توك يرفض (403)
        browser_bound = {"_waftokenid", "msToken", "s_v_web_id", "tt_chain_token", "tt_csrf_token", "g_state",
                         "last_visited_page", "passport_fe_beating_status", "delay_guest_mode_vid",
                         "tiktok_webapp_theme", "tiktok_webapp_theme_source", "tt_ticket_guard_has_set_public_key"}
        lines = ["# Netscape HTTP Cookie File"]
        seen = set()
        for kv in pairs:
            if len(kv) == 2 and kv[0].strip() and kv[1].strip():
                name, value = kv[0].strip(), kv[1].strip().strip('"')
                if name in browser_bound or name in seen:
                    continue
                seen.add(name)
                lines.append(f".tiktok.com\tTRUE\t/\tTRUE\t2147483647\t{name}\t{value}")
        text = "\n".join(lines)
    dst.write_text(text + "\n", encoding="utf-8")
    os.chmod(dst, 0o600)
    print(f"[cookies] loaded ({text.count(chr(10))} entries)", flush=True)
    return str(dst)


COOKIES = _cookies_path()
MAX_BYTES = int(os.environ.get("MAX_MB", "2000")) * 1024 * 1024   # أقصى حجم ملف
MAX_DURATION = int(os.environ.get("MAX_MINUTES", "180")) * 60     # أقصى مدة مقطع
RATE_LIMIT = int(os.environ.get("RATE_LIMIT", "30"))              # طلبات لكل 10 دقائق لكل جهاز  # اختياري: cookies.txt لإنستقرام/يوتيوب


def find_ffmpeg() -> str | None:
    """ffmpeg من النظام، وإلا النسخة المرفقة مع imageio-ffmpeg (للتشغيل المحلي)."""
    if shutil.which("ffmpeg"):
        return None  # yt-dlp يلقاه بنفسه
    try:
        import imageio_ffmpeg
        src = Path(imageio_ffmpeg.get_ffmpeg_exe())
        bin_dir = BASE / ".bin"
        bin_dir.mkdir(exist_ok=True)
        dst = bin_dir / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg")
        if not dst.exists():
            shutil.copy2(src, dst)
            dst.chmod(0o755)
        return str(bin_dir)
    except Exception:
        return None


FFMPEG_DIR = find_ffmpeg()
slots = threading.Semaphore(MAX_PARALLEL)
jobs: dict[str, dict] = {}
jobs_lock = threading.Lock()

PLATFORMS = {
    "tiktok": "تيك توك", "instagram": "إنستقرام", "youtube": "يوتيوب",
    "twitter": "إكس", "snapchat": "سناب شات", "facebook": "فيسبوك",
    "reddit": "ريديت", "pinterest": "بنترست", "threads": "ثريدز",
    "twitch": "تويتش", "vimeo": "فيميو", "soundcloud": "ساوند كلاود",
    "dailymotion": "ديلي موشن", "linkedin": "لينكدإن", "tumblr": "تمبلر",
}


def platform_name(extractor: str) -> str:
    key = (extractor or "").lower()
    for k, v in PLATFORMS.items():
        if k in key:
            return v
    return extractor or "رابط"


def ydl_options(job_dir: Path, mode: str, hook, compat: bool = False) -> dict:
    opts = {
        "outtmpl": str(job_dir / "%(title).80B [%(id)s].%(ext)s"),
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "restrictfilenames": False,
        "windowsfilenames": True,
        "concurrent_fragment_downloads": 4,
        "retries": 5,
        "fragment_retries": 5,
        "progress_hooks": [hook],
        "postprocessor_hooks": [hook],
        # أمان: نمنع المستخرج العام (يفتح أي رابط) ونحدّ الحجم والمدة والبث المباشر
        "allowed_extractors": ["default", "-generic"],
        "max_filesize": MAX_BYTES,
        "match_filter": match_filter_func(f"!is_live & duration <? {MAX_DURATION}"),
    }
    # يوتيوب يحتاج محرّك JavaScript (deno أو node) لفك أعلى الجودات
    runtimes = {name: {} for name in ("deno", "node") if shutil.which(name)}
    if runtimes:
        opts["js_runtimes"] = runtimes
    if FFMPEG_DIR:
        opts["ffmpeg_location"] = FFMPEG_DIR
    if COOKIES and Path(COOKIES).exists():
        opts["cookiefile"] = COOKIES
    # يوتيوب يحجب السيرفرات أحياناً؛ نجرب أكثر من نوع مشغّل (قابل للتعديل من YT_CLIENTS)
    clients = os.environ.get("YT_CLIENTS", "default,tv_simply,web_safari,mweb,android_vr")
    opts["extractor_args"] = {"youtube": {"player_client": clients.split(",")}}

    if mode == "audio":
        opts["format"] = "bestaudio/best"
        opts["postprocessors"] = [{
            "key": "FFmpegExtractAudio",
            "preferredcodec": "mp3",
            "preferredquality": "0",
        }]
    else:
        # أعلى دقة أولاً، ثم أعلى fps، وعند تساوي الدقة نفضّل H.264/AAC
        # لأنها تشتغل على كل الجوالات وتنحفظ في الاستوديو بدون مشاكل.
        opts["format"] = "bv*+ba/b"
        if compat:
            # الآيفون: استوديو الصور يقبل H.264/H.265 فقط، فنختار أعلى دقة بهذه الترميزات
            # 1) ترميز معروف إنه يشتغل  2) ترميز غير معروف لكنه مو VP9/AV1  3) أي شي (ونحوّله بعدين)
            ok = "[vcodec~='^(avc|h26|hev|hvc)']"
            unknown_ok = "[vcodec!~=?'^(vp|av)']"
            opts["format"] = f"bv*{ok}+ba/b{ok}/b{unknown_ok}/bv*{unknown_ok}+ba/bv*+ba/b"
        opts["format_sort"] = ["res", "fps", "vcodec:h264", "acodec:aac", "br"]
        opts["merge_output_format"] = "mp4"
    return opts


CODECS = {"avc1": "H.264", "h264": "H.264", "hev1": "H.265", "hvc1": "H.265",
          "h265": "H.265", "vp09": "VP9", "vp9": "VP9", "av01": "AV1"}


def codec_label(vcodec: str | None) -> str | None:
    if not vcodec or vcodec == "none":
        return None
    v = vcodec.lower()
    for k, name in CODECS.items():
        if v.startswith(k):
            return name
    return vcodec.split(".")[0].upper()


def quality_label(info: dict, mode: str) -> str:
    if mode == "audio":
        return "صوت MP3"
    h = info.get("height")
    w = info.get("width")
    if h and w:
        short = min(h, w)  # المقاطع العمودية: 1080×1920 = 1080p
        tags = {2160: "4K", 1440: "2K"}
        p = f"{short}p"
        return f"{tags[short]} · {p}" if short in tags else p
    return "أعلى جودة متاحة"


def update(job_id: str, **kw):
    with jobs_lock:
        jobs[job_id].update(kw)


MEDIA_EXT = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp",
             "image/heic": "heic", "image/gif": "gif"}
POST_EXTRACTORS = ("instagram", "tiktok", "twitter", "threads", "facebook",
                   "reddit", "pinterest", "snapchat", "tumblr", "bluesky", "vk")
MAX_ITEMS = 20
GALLERY_ALLOWED = {"instagram", "tiktok", "twitter", "pinterest", "reddit", "tumblr",
                   "bluesky", "threads", "facebook", "vk", "imgur", "flickr",
                   "deviantart", "artstation", "weibo", "pixiv"}
gallery_lock = threading.Lock()


def list_files(d: Path) -> set[Path]:
    return {p for p in d.rglob("*") if p.is_file()
            and not p.name.endswith((".part", ".ytdl", ".json", ".temp"))}


SAFE_IMAGE_FORMATS = ["JPEG", "PNG", "WEBP", "GIF", "BMP", "TIFF", "AVIF", "HEIF"]


def safe_open_image(path: Path):
    """نفتح الصور بصيغ معروفة فقط، ونرفض الصور العملاقة (قنابل الضغط)."""
    import warnings
    from PIL import Image
    Image.MAX_IMAGE_PIXELS = 80_000_000
    warnings.simplefilter("error", Image.DecompressionBombWarning)
    return Image.open(path, formats=SAFE_IMAGE_FORMATS)


def image_size(path: Path):
    try:
        with safe_open_image(path) as im:
            return im.size
    except Exception:  # noqa: BLE001
        return (None, None)


MAX_IMAGE_BYTES = 50 * 1024 * 1024


def fetch_image(url: str, dest_stem: Path) -> Path:
    """تنزيل صورة مع فحص كل تحويل (redirect) ورفض أي شي مو صورة."""
    import urllib.request

    class SafeRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            check_public_host(newurl)
            return super().redirect_request(req, fp, code, msg, headers, newurl)

    check_public_host(url)
    opener = urllib.request.build_opener(SafeRedirect)
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with opener.open(req, timeout=30) as r:
        ctype = (r.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if not ctype.startswith("image/"):
            raise RuntimeError("not an image")
        if int(r.headers.get("Content-Length") or 0) > MAX_IMAGE_BYTES:
            raise RuntimeError("larger than max-filesize")
        path = dest_stem.parent / f"{dest_stem.name}.{MEDIA_EXT.get(ctype, 'jpg')}"
        total = 0
        with open(path, "wb") as f:
            while chunk := r.read(256 * 1024):
                total += len(chunk)
                if total > MAX_IMAGE_BYTES:
                    f.close()
                    path.unlink(missing_ok=True)
                    raise RuntimeError("larger than max-filesize")
                f.write(chunk)
    return path


def ffmpeg_bin() -> str:
    if FFMPEG_DIR:
        return str(Path(FFMPEG_DIR) / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg"))
    return shutil.which("ffmpeg") or "ffmpeg"


def probe_streams(path: Path) -> dict:
    """ترميز الفيديو ووسمه وترميز الصوت الفعلي من الملف."""
    import subprocess
    r = subprocess.run([ffmpeg_bin(), "-hide_banner", "-protocol_whitelist", "file", "-i", str(path)],
                       capture_output=True, text=True, errors="ignore", timeout=30)
    # صورة الغلاف داخل ملفات الصوت تظهر كـ Video (mjpeg/png) — مو مقطع حقيقي
    v = next((m for m in re.finditer(r"Video: (\w+)(?:[^\n]*?\((\w{4}) / 0x)?[^\n]*", r.stderr)
              if "attached pic" not in m.group(0) and m.group(1).lower() not in ("mjpeg", "png", "bmp")), None)
    a = re.search(r"Audio: (\w+)", r.stderr)
    size = re.search(r", (\d{2,5})x(\d{2,5})", v.group(0)) if v else None
    return {"v": v.group(1).lower() if v else None,
            "tag": (v.group(2) or "").lower() if v else "",
            "a": a.group(1).lower() if a else None,
            "w": int(size.group(1)) if size else None, "h": int(size.group(2)) if size else None}


def classify(path: Path) -> dict | None:
    """نحدد نوع الملف من محتواه (مو من امتداده): صورة، مقطع، صوت، أو نتجاهله."""
    w, h = image_size(path)
    if w:
        return item_from_image(path)
    try:
        s = probe_streams(path)
    except Exception:  # noqa: BLE001
        return None
    if s["v"]:
        info = {"width": s["w"], "height": s["h"]}
        return {"path": str(path), "kind": "video", "width": s["w"], "height": s["h"],
                "vcodec": codec_label(s["v"]), "quality": quality_label(info, "video")}
    if s["a"]:
        return {"path": str(path), "kind": "audio", "quality": "صوت"}
    return None


IPHONE_OK = {"h264", "hevc"}
IPHONE_AUDIO_OK = {"aac", "mp3", "alac", "ac3", "eac3"}


def iphone_safe_video(path: Path, info: dict) -> Path:
    """يخلي المقطع ينحفظ في استوديو الآيفون: H.264/H.265(hvc1) + AAC داخل MP4.
    ينسخ اللي سليم بدون إعادة ترميز، ويعيد ترميز اللي ما ينفع بس."""
    import subprocess
    v, tag, a = info["v"], info["tag"], info["a"]
    ext_ok = path.suffix.lower() in (".mp4", ".mov", ".m4v")
    v_ok = v in IPHONE_OK
    tag_ok = v != "hevc" or tag == "hvc1"
    a_ok = a is None or a in IPHONE_AUDIO_OK
    if v_ok and tag_ok and a_ok and ext_ok:
        return path
    if not v_ok:
        vargs = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p"]
    elif v == "hevc":
        vargs = ["-c:v", "copy", "-tag:v", "hvc1"]
    else:
        vargs = ["-c:v", "copy"]
    aargs = ["-c:a", "copy"] if a_ok else ["-c:a", "aac", "-b:a", "192k"]
    out = path.with_name(path.stem + " (iPhone).mp4")
    cmd = [ffmpeg_bin(), "-hide_banner", "-y", "-protocol_whitelist", "file", "-i", str(path),
           "-map", "0:v:0", "-map", "0:a:0?", "-t", str(MAX_DURATION), "-fs", str(MAX_BYTES),
           *vargs, *aargs, "-movflags", "+faststart", str(out)]
    r = subprocess.run(cmd, capture_output=True, text=True, errors="ignore", timeout=1800)
    if r.returncode != 0 or not out.exists() or out.stat().st_size >= MAX_BYTES:
        out.unlink(missing_ok=True)
        raise RuntimeError("iphone-safe failed: " + r.stderr[-300:])
    path.unlink(missing_ok=True)
    return out


IPHONE_IMAGE_OK = {".jpg", ".jpeg", ".png", ".heic", ".heif", ".gif"}


def iphone_safe_image(path: Path) -> Path:
    """صور WebP/AVIF وغيرها نحولها JPEG عشان تنحفظ في الصور بدون مشاكل."""
    if path.suffix.lower() in IPHONE_IMAGE_OK:
        return path
    out = path.with_suffix(".jpg")
    with safe_open_image(path) as im:
        im = im.convert("RGB")
        im.save(out, "JPEG", quality=95, subsampling=0)
    path.unlink(missing_ok=True)
    return out


def item_from_video(path: Path, info: dict, mode: str) -> dict:
    return {"path": str(path), "kind": "audio" if mode == "audio" else "video",
            "width": info.get("width"), "height": info.get("height"),
            "fps": info.get("fps"), "vcodec": codec_label(info.get("vcodec")),
            "quality": quality_label(info, mode), "duration": info.get("duration")}


def item_from_image(path: Path) -> dict:
    w, h = image_size(path)
    return {"path": str(path), "kind": "image", "width": w, "height": h,
            "quality": f"{w}×{h}" if w else "الأصلية"}


def fetch_with_ytdlp(job_dir: Path, url: str, mode: str, compat: bool, hook):
    """يرجّع (عناصر، معلومات). المنشور اللي فيه أكثر من صورة/مقطع ينزل كامل."""
    opts = ydl_options(job_dir, mode, hook, compat)
    opts["ignore_no_formats_error"] = True        # منشورات الصور ما فيها صيغ فيديو
    opts["playlist_items"] = f"1-{MAX_ITEMS}"
    items = []
    with YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)
        if info.get("_type") == "playlist":
            entries = [e for e in (info.get("entries") or []) if e]
            key = (info.get("extractor_key") or "").lower()
            if not any(k in key for k in POST_EXTRACTORS):
                entries = entries[:1]   # قائمة تشغيل كاملة: نكتفي بأول مقطع
        else:
            entries = [info]
        for i, e in enumerate(entries, 1):
            has_media = bool(e.get("requested_formats") or e.get("requested_downloads")
                             or e.get("formats") or e.get("url"))
            if has_media:
                before = list_files(job_dir)
                r = ydl.process_ie_result(e, download=True)
                new = sorted(list_files(job_dir) - before, key=lambda p: p.stat().st_size)
                if new:
                    items.append(item_from_video(new[-1], r or e, mode))
            elif (mode != "audio" and e.get("thumbnail")
                  and any(k in (e.get("extractor_key") or info.get("extractor_key") or "").lower()
                          for k in ("instagram", "threads"))):
                # صور منشورات إنستقرام بس. باقي المنصات: لو ما فيه فيديو ما نحمّل الصورة المصغّرة بداله
                title = re.sub(r'[\\/:*?"<>|.]', " ", (e.get("title") or "image"))[:60].strip()
                p = fetch_image(e["thumbnail"], job_dir / f"{title} {i:02d}")
                items.append(item_from_image(p))
    return items, info


def fetch_with_gallerydl(job_dir: Path, url: str):
    """بديل للصور (تيك توك صور، إكس، بنترست، ريديت...)."""
    from gallery_dl import config, extractor, job as gjob
    ex = extractor.find(url)
    if not ex or ex.category not in GALLERY_ALLOWED:
        return []   # نسمح فقط بمنصات معروفة (بدون روابط مباشرة أو مستخرج عام)
    gdir = job_dir / "g"
    with gallery_lock:
        config.clear()
        config.set(("extractor",), "base-directory", str(gdir))
        config.set(("extractor",), "directory", [])
        config.set(("extractor",), "image-range", f"1-{MAX_ITEMS}")
        config.set(("downloader",), "filesize-max", f"{MAX_BYTES // (1024 * 1024)}M")
        config.set(("extractor", "tiktok"), "audio", False)   # صور تيك توك بدون ملف الموسيقى
        if COOKIES and Path(COOKIES).exists():
            config.set(("extractor",), "cookies", COOKIES)
        gjob.DownloadJob(url).run()
    items = []
    for p in sorted(list_files(gdir)):
        it = classify(p)
        # منشورات صور تيك توك تجي معها الموسيقى: نتركها ونخلي الصور والمقاطع بس
        if it and it["kind"] != "audio":
            items.append(it)
    return items


X_HOSTS = {"x.com", "twitter.com", "www.x.com", "www.twitter.com", "mobile.x.com", "mobile.twitter.com"}


def fetch_x_photos(job_dir: Path, url: str) -> list[dict]:
    """صور منشورات إكس من واجهة التضمين الرسمية العامة (اللي تستخدمها المواقع لعرض التغريدات)."""
    import json
    import math
    import urllib.request
    from urllib.parse import urlsplit
    from yt_dlp.jsinterp import js_number_to_string
    m = re.search(r"/status(?:es)?/(\d+)", url)
    if not m or (urlsplit(url).hostname or "").lower() not in X_HOSTS:
        return []
    twid = m.group(1)
    token = js_number_to_string((int(twid) / 1e15) * math.pi, 36).translate(str.maketrans(dict.fromkeys("0.")))
    req = urllib.request.Request(f"https://cdn.syndication.twimg.com/tweet-result?id={twid}&token={token}",
                                 headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=30) as r:
        data = json.load(r)
    items = []
    photos = [d.get("media_url_https") for d in data.get("mediaDetails") or [] if d.get("type") == "photo"]
    for i, src in enumerate([p for p in photos if p][:MAX_ITEMS], 1):
        if not re.match(r"^https://pbs\.twimg\.com/media/[\w-]+\.(jpg|jpeg|png|webp)$", src):
            continue
        base, ext = src.rsplit(".", 1)
        p = fetch_image(f"{base}?format={ext}&name=orig", job_dir / f"x-{twid}-{i:02d}")   # أعلى دقة
        items.append(item_from_image(p))
    return items


def run_job(job_id: str, url: str, mode: str, compat: bool = False):
    """غلاف: أي خطأ غير متوقع يتحول لرسالة بدل ما يعلق الطلب."""
    try:
        _run_job(job_id, url, mode, compat)
    except Exception as e:  # noqa: BLE001
        print(f"[job {job_id}] crashed -> {e!r}", flush=True)
        update(job_id, stage="error", error=friendly_error(str(e), url), detail=error_detail(str(e)))


def _run_job(job_id: str, url: str, mode: str, compat: bool = False):
    job_dir = WORK / job_id
    job_dir.mkdir(exist_ok=True)

    def hook(d):
        status = d.get("status")
        if "postprocessor" in d:
            if status == "started":
                update(job_id, stage="merging")
            return
        if status == "downloading":
            if (d.get("downloaded_bytes") or 0) > MAX_BYTES:
                raise RuntimeError("larger than max-filesize")
            total = d.get("total_bytes") or d.get("total_bytes_estimate")
            done = d.get("downloaded_bytes") or 0
            pct = round(done / total * 100, 1) if total else None
            fi = d.get("info_dict") or {}
            # عند تنزيل الصورة والصوت منفصلين نعرض تقدم كل جزء
            part = "audio" if (fi.get("vcodec") == "none") else "video"
            update(job_id, stage="downloading", progress=pct, part=part,
                   speed=d.get("speed"))

    update(job_id, stage="queued")
    with slots:
        update(job_id, stage="analyzing")
        info, err = {}, None
        try:
            items, info = fetch_with_ytdlp(job_dir, url, mode, compat, hook)
        except Exception as e:  # noqa: BLE001
            items, err = [], e
        audio_only = []
        if mode != "audio" and items:
            # منشور صور تيك توك: yt-dlp يجيب الموسيقى بس. نعتبره بدون نتيجة ونجرب الصور
            checked = [classify(Path(it["path"])) if it["kind"] == "video" else it for it in items]
            if all(c and c["kind"] == "audio" for c in checked):
                audio_only, items = checked, []
        if mode != "audio":
            try:
                photos = fetch_x_photos(job_dir, url)   # إكس: صور المنشور (مع المقطع لو فيه)
                if photos:
                    items = items + photos
            except Exception as e:  # noqa: BLE001
                print(f"[job {job_id}] x-photos -> {e}", flush=True)
        if not items and mode != "audio":
            try:
                update(job_id, stage="downloading", progress=None, part="image")
                items = fetch_with_gallerydl(job_dir, url)
            except Exception as e:  # noqa: BLE001
                print(f"[job {job_id}] gallery-dl -> {e}", flush=True)
        if not items and audio_only:
            items = audio_only
        if not items:
            msg = str(err) if err else "no media found"
            print(f"[job {job_id}] {url} -> {msg}", flush=True)
            update(job_id, stage="error", error=friendly_error(msg, url), detail=error_detail(msg))
            return

        if compat and mode != "audio":
            heavy = 0
            for it in items:
                p = Path(it["path"])
                try:
                    if it["kind"] == "image":
                        it["path"] = str(iphone_safe_image(p))
                        continue
                    if it["kind"] != "video":
                        continue
                    info_v = probe_streams(p)
                    print(f"[job {job_id}] {p.name}: {info_v}", flush=True)
                    needs_encode = info_v["v"] and info_v["v"] not in IPHONE_OK
                    if needs_encode:
                        if heavy >= 3:
                            continue
                        heavy += 1
                        update(job_id, stage="converting", progress=None)
                    out = iphone_safe_video(p, info_v)
                    if out != p:
                        it["path"] = str(out)
                        if needs_encode:
                            it["vcodec"] = "H.264"
                except Exception as e:  # noqa: BLE001
                    print(f"[job {job_id}] iphone-safe {p.name} -> {e}", flush=True)

        public_items = []
        for it in items:
            p = Path(it["path"])
            public_items.append({k: v for k, v in it.items() if k != "path"} |
                                {"filename": p.name, "size": p.stat().st_size,
                                 "ext": p.suffix.lstrip(".")})
        first = items[0]
        n_img = sum(1 for it in items if it["kind"] == "image")
        n_vid = len(items) - n_img
        if len(items) > 1:
            parts = [f"{n_vid} مقاطع" if n_vid > 1 else ("مقطع" if n_vid else ""),
                     f"{n_img} صور" if n_img > 1 else ("صورة" if n_img else "")]
            summary = " + ".join(x for x in parts if x)
        else:
            summary = first["quality"]
        update(
            job_id,
            stage="done",
            progress=100,
            files=[it["path"] for it in items],
            items=public_items,
            count=len(items),
            file=first["path"],
            filename=public_items[0]["filename"],
            size=sum(it["size"] for it in public_items),
            title=re.sub(r"^(Video|Post) by ", "منشور ", info.get("title") or "")
                  or info.get("description") or "منشور",
            thumbnail=info.get("thumbnail") or next(
                (e.get("thumbnail") for e in (info.get("entries") or []) if e), None),
            duration=first.get("duration"),
            uploader=info.get("uploader") or info.get("channel"),
            platform=platform_name(info.get("extractor_key") or info.get("extractor")
                                   or url.split("/")[2]),
            width=first.get("width"),
            height=first.get("height"),
            fps=first.get("fps"),
            vcodec=first.get("vcodec"),
            quality=summary,
            ext=public_items[0]["ext"],
        )


def error_detail(msg: str) -> str:
    """سبب تقني قصير يظهر تحت الرسالة، عشان نعرف وش صار بالضبط."""
    m = re.sub(r"https?://\S+", "", msg)
    m = re.sub(r"^(ERROR: )?(\[[\w:]+\] )?([\w-]+: )?", "", m.strip()).split(". Use --cookies")[0]
    return m.strip()[:160]


def friendly_error(msg: str, url: str = "") -> str:
    m = msg.lower()
    host = url.lower()
    if ("youtube.com" in host or "youtu.be" in host) and "private video" not in m:
        return "يوتيوب حاجب الخادم المجاني حالياً، فما نقدر نحمّل منه."
    if "ip address is blocked" in m:
        return "المنصة حاجبة هذا المقطع عن الخادم، فما نقدر نحمّله."
    if "unsupported url" in m:
        return "هذا الرابط غير مدعوم. تأكد إنه رابط مقطع وليس صفحة حساب."
    if "not be comfortable" in m:
        return "تيك توك مصنّف هذا المقطع «محتوى حساس» وما يعرضه إلا لحساب مسجّل دخول."
    if "private" in m or "login" in m or "sign in" in m or "cookies" in m:
        return "المقطع خاص أو المنصة تطلب تسجيل دخول. جرّب مقطع عام."
    if "not available" in m or "removed" in m or "404" in m:
        return "المقطع غير متوفر أو انحذف."
    if "larger than max-filesize" in m or "file is larger" in m:
        return "المقطع أكبر من الحد المسموح (2 جيجا)."
    if "is live" in m or "does not pass filter" in m:
        return "ما نقدر نحمّل بث مباشر أو مقطع أطول من 3 ساعات."
    if "no video" in m or "no media" in m:
        return "ما لقيت فيديو ولا صور في هذا الرابط. يمكن المنشور خاص أو يحتاج تسجيل دخول."
    return "صار خطأ أثناء التحميل. جرّب مرة ثانية بعد شوي."


def cleanup_loop():
    while True:
        time.sleep(120)
        cutoff = time.time() - KEEP_SECONDS
        with jobs_lock:
            old = [k for k, j in jobs.items() if j["created"] < cutoff]
            for k in old:
                jobs.pop(k, None)
        for d in WORK.iterdir():
            try:
                if d.stat().st_mtime < cutoff:
                    shutil.rmtree(d, ignore_errors=True)
            except OSError:
                pass


threading.Thread(target=cleanup_loop, daemon=True).start()


STARTED = time.time()
LAST_PING = 0.0


def keep_awake_loop():
    """Render المجاني ينيّم الموقع بعد 15 دقيقة بدون زيارات، فنزوره بأنفسنا كل 10 دقائق."""
    import urllib.request
    base = os.environ.get("RENDER_EXTERNAL_URL") or os.environ.get("KEEP_AWAKE_URL")
    if not base:
        return
    while True:
        time.sleep(600)
        try:
            urllib.request.urlopen(f"{base}/api/health", timeout=30).read()
            global LAST_PING
            LAST_PING = time.time()
            print("[keep-awake] ok", flush=True)
        except Exception as e:  # noqa: BLE001
            print(f"[keep-awake] {e}", flush=True)


threading.Thread(target=keep_awake_loop, daemon=True).start()

URL_RE = re.compile(r"https?://[^\s<>\"']+")


def extract_url(text: str) -> str:
    m = URL_RE.search(text or "")
    if not m:
        raise HTTPException(400, "ما لقيت رابط في النص")
    url = m.group(0).rstrip(").,،")
    check_public_host(url)
    return url


def check_public_host(url: str):
    """نرفض الروابط اللي تشير لعناوين داخلية (localhost، الشبكة المحلية، بيانات السيرفر)."""
    from urllib.parse import urlsplit
    host = urlsplit(url).hostname or ""
    try:
        addrs = {ai[4][0] for ai in socket.getaddrinfo(host, None)}
    except socket.gaierror:
        raise HTTPException(400, "الرابط غير صحيح")
    for a in addrs:
        ip = ipaddress.ip_address(a.split("%")[0])
        if not ip.is_global:
            raise HTTPException(400, "الرابط غير مسموح")


hits: dict[str, deque] = defaultdict(deque)


def rate_limit(request: Request):
    # Render يضيف عنوان الجهاز الحقيقي في آخر X-Forwarded-For، فنأخذ آخر قيمة (ما تنزوّر)
    fwd = [x.strip() for x in request.headers.get("x-forwarded-for", "").split(",") if x.strip()]
    ip = fwd[-1] if fwd else (request.client.host if request.client else "?")
    now = time.time()
    if len(hits) > 5000:
        for k in [k for k, v in hits.items() if not v or v[-1] < now - 600]:
            hits.pop(k, None)
    q = hits[ip]
    while q and q[0] < now - 600:
        q.popleft()
    if len(q) >= RATE_LIMIT:
        raise HTTPException(429, "طلبات كثيرة، استنى شوي وجرّب")
    q.append(now)


app = FastAPI(title="حمّل")


class JobIn(BaseModel):
    url: str
    mode: str = "video"
    compat: bool = False


def public(job: dict) -> dict:
    return {k: v for k, v in job.items() if k not in ("file", "files", "created", "url")}


@app.post("/api/jobs")
def create_job(body: JobIn, request: Request):
    rate_limit(request)
    url = extract_url(body.url)
    mode = "audio" if body.mode == "audio" else "video"
    job_id = uuid.uuid4().hex[:12]
    with jobs_lock:
        jobs[job_id] = {"id": job_id, "stage": "queued", "progress": 0,
                        "created": time.time(), "url": url, "mode": mode}
    threading.Thread(target=run_job, args=(job_id, url, mode, body.compat), daemon=True).start()
    return {"id": job_id}


@app.get("/api/jobs/{job_id}")
def job_status(job_id: str):
    job = jobs.get(job_id)
    if not job:
        raise HTTPException(404, "الطلب انتهى، أرسل الرابط مرة ثانية")
    return public(job)


MIME = {".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".mp4": "video/mp4", ".webm": "video/webm",
        ".mov": "video/quicktime", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
        ".webp": "image/webp", ".heic": "image/heic", ".gif": "image/gif", ".zip": "application/zip"}


def send_file(path: str, filename: str, inline: bool = False) -> FileResponse:
    ext = Path(filename).suffix.lower()
    ascii_name = re.sub(r"[^A-Za-z0-9._ -]", "", filename).strip() or f"file{ext}"
    disp = "inline" if inline else "attachment"
    return FileResponse(
        path,
        media_type=MIME.get(ext, "application/octet-stream"),
        headers={"Content-Disposition":
                 f"{disp}; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(filename)}"},
    )


@app.get("/api/file/{job_id}")
@app.get("/api/file/{job_id}/{index}")
def job_file(job_id: str, index: int = 0, inline: bool = False):
    job = jobs.get(job_id)
    if not job or job.get("stage") != "done" or not 0 <= index < len(job["files"]):
        raise HTTPException(404, "الملف غير جاهز أو انتهت صلاحيته")
    return send_file(job["files"][index], job["items"][index]["filename"], inline)


@app.get("/api/download")
def direct_download(request: Request, url: str = Query(...), mode: str = "video",
                    compat: bool = True, zip: bool = False):
    """للاختصار في الآيفون: يستقبل الرابط ويرجّع الملف مباشرة."""
    rate_limit(request)
    url = extract_url(url)
    mode = "audio" if mode == "audio" else "video"
    job_id = uuid.uuid4().hex[:12]
    with jobs_lock:
        jobs[job_id] = {"id": job_id, "stage": "queued", "created": time.time(),
                        "url": url, "mode": mode}
    run_job(job_id, url, mode, compat)
    job = jobs[job_id]
    if job["stage"] != "done":
        return JSONResponse({"error": job.get("error")}, status_code=422)
    if zip:
        import zipfile
        zpath = WORK / job_id / "hammil.zip"
        with zipfile.ZipFile(zpath, "w", zipfile.ZIP_STORED) as z:
            for f, it in zip_(job["files"], job["items"]):
                z.write(f, it["filename"])
        return send_file(str(zpath), "hammil.zip")
    return send_file(job["file"], job["filename"])


zip_ = zip  # الاسم zip مستخدم كباراميتر فوق


@app.get("/api/health")
def health():
    # uptime يرجع للصفر لو Render نيّم الموقع وصحّاه، فنعرف منه إذا نام ولا لا
    ping = round((time.time() - LAST_PING) / 60, 1) if LAST_PING else None
    return {"ok": True, "uptime_min": round((time.time() - STARTED) / 60, 1), "last_self_ping_min_ago": ping}


_ver = re.search(r'APP_VERSION = "([^"]+)"', (STATIC / "app.js").read_text(encoding="utf-8"))
APP_VERSION = _ver.group(1) if _ver else ""


@app.get("/api/version")
def version():
    return JSONResponse({"version": APP_VERSION}, headers={"Cache-Control": "no-store"})


@app.middleware("http")
async def no_stale_pages(request: Request, call_next):
    """ملفات الواجهة: المتصفح لازم يتأكد من الخادم كل مرة، عشان التحديثات توصل على طول."""
    res = await call_next(request)
    if not request.url.path.startswith("/api/"):
        res.headers["Cache-Control"] = "no-cache"
    return res


app.mount("/", StaticFiles(directory=STATIC, html=True), name="static")

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
