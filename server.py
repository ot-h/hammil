"""
حمّل — خادم تحميل المقاطع بأعلى جودة.
يستقبل الرابط، ينزّل المقطع بأفضل جودة متاحة (يدمج الصورة والصوت)، ثم يرسله للجوال.
"""
import ipaddress
import os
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

BASE = Path(__file__).parent
STATIC = BASE / "static"
WORK = Path(tempfile.gettempdir()) / "hammil-jobs"
WORK.mkdir(exist_ok=True)

KEEP_SECONDS = 30 * 60          # نحذف الملفات بعد نصف ساعة
MAX_PARALLEL = int(os.environ.get("MAX_PARALLEL", "2"))
COOKIES = os.environ.get("COOKIES_FILE")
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
        "playlist_items": "1",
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
            ok = "[vcodec~='^(avc|h264|hev|hvc|h265)']"
            opts["format"] = f"bv*{ok}+ba/b{ok}/bv*+ba/b"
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


def run_job(job_id: str, url: str, mode: str, compat: bool = False):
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
        try:
            with YoutubeDL(ydl_options(job_dir, mode, hook, compat)) as ydl:
                info = ydl.extract_info(url, download=True)
                if info.get("_type") == "playlist" and info.get("entries"):
                    info = next(e for e in info["entries"] if e)
                files = [p for p in job_dir.iterdir()
                         if p.is_file() and not p.name.endswith((".part", ".ytdl"))]
                if not files:
                    raise RuntimeError("ما لقيت ملف بعد التحميل")
                path = max(files, key=lambda p: p.stat().st_size)

            update(
                job_id,
                stage="done",
                progress=100,
                file=str(path),
                filename=path.name,
                size=path.stat().st_size,
                title=info.get("title") or info.get("description") or "مقطع",
                thumbnail=info.get("thumbnail"),
                duration=info.get("duration"),
                uploader=info.get("uploader") or info.get("channel"),
                platform=platform_name(info.get("extractor_key") or info.get("extractor")),
                width=info.get("width"),
                height=info.get("height"),
                fps=info.get("fps"),
                vcodec=codec_label(info.get("vcodec")),
                quality=quality_label(info, mode),
                ext=path.suffix.lstrip("."),
            )
        except Exception as e:  # noqa: BLE001
            print(f"[job {job_id}] {url} -> {e}", flush=True)
            update(job_id, stage="error", error=friendly_error(str(e)))


def friendly_error(msg: str) -> str:
    m = msg.lower()
    if "unsupported url" in m:
        return "هذا الرابط غير مدعوم. تأكد إنه رابط مقطع وليس صفحة حساب."
    if "private" in m or "login" in m or "sign in" in m or "cookies" in m:
        return "المقطع خاص أو المنصة تطلب تسجيل دخول. جرّب مقطع عام."
    if "not available" in m or "removed" in m or "404" in m:
        return "المقطع غير متوفر أو انحذف."
    if "larger than max-filesize" in m or "file is larger" in m:
        return "المقطع أكبر من الحد المسموح (2 جيجا)."
    if "is live" in m or "does not pass filter" in m:
        return "ما نقدر نحمّل بث مباشر أو مقطع أطول من 3 ساعات."
    if "no video" in m:
        return "ما فيه فيديو في هذا الرابط (يمكن صورة فقط)."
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
    return {k: v for k, v in job.items() if k not in ("file", "created", "url")}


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


def send_file(path: str, filename: str) -> FileResponse:
    ascii_name = re.sub(r"[^A-Za-z0-9._ -]", "", filename).strip() or "video.mp4"
    media = "audio/mpeg" if filename.endswith(".mp3") else "video/mp4"
    return FileResponse(
        path,
        media_type=media,
        headers={"Content-Disposition":
                 f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(filename)}"},
    )


@app.get("/api/file/{job_id}")
def job_file(job_id: str):
    job = jobs.get(job_id)
    if not job or job.get("stage") != "done":
        raise HTTPException(404, "الملف غير جاهز أو انتهت صلاحيته")
    return send_file(job["file"], job["filename"])


@app.get("/api/download")
def direct_download(request: Request, url: str = Query(...), mode: str = "video", compat: bool = True):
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
    return send_file(job["file"], job["filename"])


@app.get("/api/health")
def health():
    return {"ok": True}


app.mount("/", StaticFiles(directory=STATIC, html=True), name="static")

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
