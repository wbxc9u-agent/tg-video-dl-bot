#!/usr/bin/env python3
"""Telegram video downloader bot: send a link, get every quality, pick one, get the file."""
import json, os, re, shutil, subprocess, sys, threading, time, traceback, uuid
import urllib.request, urllib.parse, urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TOKEN = os.environ.get("BOT_TOKEN", "").strip()
WEBHOOK_URL = os.environ.get("WEBHOOK_URL", "").strip()
WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET", "tgvdsecret").strip()
ALLOWED = {int(x) for x in re.split(r"[,\s]+", os.environ.get("ALLOWED_IDS", "")) if x.strip().isdigit()}
API = "https://api.telegram.org/bot" + TOKEN
WORK = os.environ.get("WORKDIR", "/tmp/tgvd")
MAX_UPLOAD = 50 * 1024 * 1024          # Telegram Bot API bot upload cap
MAX_DOWNLOAD = 450 * 1024 * 1024       # refuse anything bigger (disk safety on free hosts)
PART_BYTES = 44 * 1024 * 1024          # split size for files over the upload cap
PUBLIC_BASE = os.environ.get("PUBLIC_BASE_URL", "").strip().rstrip("/")
PORT = int(os.environ.get("PORT", "0") or 0)
LOG = lambda *a: print(*a, flush=True)

os.makedirs(WORK, exist_ok=True)
JOBS = {}            # token -> job
SHARES = {}          # share token -> (path, expires_at)
SEEN = set()
LOCK = threading.Lock()

# ---------------------------------------------------------------- telegram io
def api(method, params=None, files=None, timeout=60):
    params = params or {}
    if files:
        boundary = "----tgvd" + uuid.uuid4().hex
        body = b""
        for k, v in params.items():
            body += ("--%s\r\nContent-Disposition: form-data; name=\"%s\"\r\n\r\n%s\r\n" % (boundary, k, v)).encode()
        for k, (fname, data, ctype) in files.items():
            body += ("--%s\r\nContent-Disposition: form-data; name=\"%s\"; filename=\"%s\"\r\nContent-Type: %s\r\n\r\n"
                     % (boundary, k, fname, ctype)).encode() + data + b"\r\n"
        body += ("--%s--\r\n" % boundary).encode()
        req = urllib.request.Request(API + "/" + method, data=body,
                                     headers={"Content-Type": "multipart/form-data; boundary=" + boundary})
    else:
        req = urllib.request.Request(API + "/" + method, data=json.dumps(params).encode(),
                                     headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        err = e.read().decode(errors="replace")
        LOG("API", method, "HTTP", e.code, err[:400])
        try:
            return json.loads(err)
        except Exception:
            return {"ok": False, "description": err[:300]}
    except Exception as e:
        LOG("API", method, "ERR", e)
        return {"ok": False, "description": str(e)}

def send(chat_id, text, kb=None, reply_to=None):
    p = {"chat_id": chat_id, "text": text[:4000], "disable_web_page_preview": True}
    if kb:
        p["reply_markup"] = {"inline_keyboard": kb}
    if reply_to:
        p["reply_to_message_id"] = reply_to
    return api("sendMessage", p)

def edit(chat_id, msg_id, text):
    api("editMessageText", {"chat_id": chat_id, "message_id": msg_id, "text": text[:4000],
                            "disable_web_page_preview": True})

# ---------------------------------------------------------------- yt-dlp
YTDLP = [sys.executable, "-m", "yt_dlp"]
IMPERSONATE = None
try:
    import curl_cffi  # noqa: F401
    IMPERSONATE = "chrome"
except Exception:
    IMPERSONATE = None
FFMPEG = None
try:
    import imageio_ffmpeg
    FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()
except Exception:
    FFMPEG = shutil.which("ffmpeg")

COOKIES = os.environ.get("COOKIES_FILE", "").strip()

def base_args():
    a = YTDLP + ["--no-playlist", "--no-warnings", "--ignore-config",
                 "--socket-timeout", "20", "--retries", "3", "--fragment-retries", "5",
                 "--concurrent-fragments", "8", "--http-chunk-size", "10485760",
                 "--no-mtime", "--add-header", "Accept-Language:en-US,en;q=0.9",
                 "--geo-bypass", "--no-check-certificates"]
    if FFMPEG:
        a += ["--ffmpeg-location", FFMPEG]
    if IMPERSONATE:
        a += ["--impersonate", IMPERSONATE]
    if COOKIES and os.path.exists(COOKIES):
        a += ["--cookies", COOKIES]
    return a

def est_size(f, duration=0):
    n = f.get("filesize") or f.get("filesize_approx")
    if not n and duration and f.get("tbr"):
        n = f["tbr"] * 1000 / 8 * duration
    return n or 0

def fmt_size(n):
    if not n:
        return "?"
    n = float(n)
    for u in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return "%.0f%s" % (n, u)
        n /= 1024.0
    return "%.1fTB" % n

URL_RE = re.compile(r"https?://[^\s<>\"']+")

def find_url(text):
    m = URL_RE.search(text or "")
    return m.group(0).rstrip(").,;") if m else None

def codec_rank(f):
    c = (f.get("vcodec") or "")
    return 0 if c.startswith(("avc1", "h264")) else 1

def build_options(info):
    fmts = info.get("formats") or []
    audios = [f for f in fmts if (f.get("vcodec") in (None, "none")) and (f.get("acodec") not in (None, "none"))]
    best_audio = None
    for f in audios:
        if best_audio is None or (f.get("abr") or 0) > (best_audio.get("abr") or 0):
            best_audio = f
    vids, prog = {}, {}
    for f in fmts:
        if f.get("vcodec") in (None, "none") or f.get("ext") in ("mhtml", "none"):
            continue
        h = f.get("height") or 0
        if h <= 0:
            continue
        bucket = prog if f.get("acodec") not in (None, "none") else vids
        cur = bucket.get(h)
        if cur is None or (codec_rank(f), -(f.get("tbr") or 0)) < (codec_rank(cur), -(cur.get("tbr") or 0)):
            bucket[h] = f
    opts, seen = [], set()
    for h in sorted(set(list(vids) + list(prog)), reverse=True):
        if h in seen:
            continue
        if h in vids and best_audio:
            v = vids[h]
            dur = info.get("duration") or 0
            size = est_size(v, dur) + est_size(best_audio, dur)
            opts.append({"label": "%dp" % h, "sel": "%s+%s" % (v["format_id"], best_audio["format_id"]),
                         "size": size, "audio": False})
            seen.add(h)
        elif h in prog:
            f = prog[h]
            opts.append({"label": "%dp" % h, "sel": f["format_id"],
                         "size": est_size(f, info.get("duration") or 0), "audio": False})
            seen.add(h)
    opts = opts[:9]
    head = [{"label": "أفضل جودة", "sel": "bv*+ba/b", "size": info.get("filesize_approx") or 0, "audio": False}]
    tail = []
    if audios:
        tail = [{"label": "صوت MP3", "sel": "ba/b",
                 "size": best_audio.get("filesize") or best_audio.get("filesize_approx") or 0, "audio": True}]
    return head + opts + tail

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/131.0.0.0 Safari/537.36")
MEDIA_RE = re.compile(r'https?://[^\s"\'<>\\]+?\.(?:mp4|m4v|mov|webm|m3u8|mpd)(?:\?[^\s"\'<>\\]*)?', re.I)
META_RE = re.compile(r'<meta[^>]+(?:property|name)=["\'](?:og:video|og:video:url|og:video:secure_url|'
                     r'twitter:player:stream)["\'][^>]*content=["\']([^"\']+)', re.I)
SRC_RE = re.compile(r'<(?:video|source|iframe)[^>]+src=["\']([^"\']+)', re.I)

def http_get(url, timeout=25):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read(6 * 1024 * 1024).decode("utf-8", "replace")

def sniff_media(url, depth=0):
    """Find direct media or embedded players on a page yt-dlp does not know."""
    out = []
    try:
        html = http_get(url)
    except Exception as e:
        LOG("sniff fetch failed", str(e)[:120])
        return out
    raw = []
    raw += META_RE.findall(html)
    raw += SRC_RE.findall(html)
    raw += MEDIA_RE.findall(html)
    clean = []
    skip = ("googletagmanager", "google-analytics", "doubleclick", "facebook.com/tr",
            "googleadservices", "gstatic.com", "fonts.", "hotjar", "segment.io")
    for u in raw:
        u = u.replace("\\/", "/").strip()
        if u.startswith("//"):
            u = "https:" + u
        elif not u.startswith("http"):
            try:
                u = urllib.parse.urljoin(url, u)
            except Exception:
                continue
        if not u.startswith("http") or u in clean:
            continue
        if any(k in u for k in skip):
            continue
        clean.append(u)
    if depth < 1:
        for u in list(clean):
            if re.search(r"\.(mp4|m4v|mov|webm|m3u8|mpd)(\?|$)", u, re.I):
                continue
            if re.search(r"(embed|player|iframe|watch|video)", u, re.I):
                for v in sniff_media(u, depth + 1):
                    if v not in clean:
                        clean.append(v)
    return clean

def extract(url):
    p = subprocess.run(base_args() + ["-J", url], capture_output=True, text=True, timeout=180)
    if p.returncode != 0 or not p.stdout.strip():
        raise RuntimeError((p.stderr or "extract failed").strip().splitlines()[-1][:300])
    return json.loads(p.stdout)

def human_err(msg):
    m = (msg or "").lower()
    if "unsupported url" in m:
        return "مقدرتش أوصل للفيديو من اللينك ده، هجرّب طريقة تانية."
    if any(k in m for k in ("sign in", "logged-in", "login", "private", "cookies", "account")):
        return "الموقع طالب تسجيل دخول أو الفيديو خاص، ومش بشتغل بحسابك."
    if any(k in m for k in ("not available", "unavailable", "removed", "deleted")):
        return "الفيديو مش متاح (متمسوح أو مقيّد)."
    if "geo" in m or "country" in m:
        return "الفيديو محجوب جغرافياً عن سيرفر البوت."
    if "403" in m or "forbidden" in m:
        return "الموقع رفض الطلب من سيرفر البوت (حماية من البوتات)."
    if "timed out" in m or "timeout" in m:
        return "الموقع خد وقت طويل ومردش."
    return "مقدرتش أقرا الفيديو: " + (msg or "")[:160]

# ---------------------------------------------------------------- download
def download(job, opt):
    d = os.path.join(WORK, job["token"])
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d, exist_ok=True)
    out = os.path.join(d, "%(title).80B.%(ext)s")
    cmd = base_args() + ["-o", out, "--no-part", "-f", opt["sel"]]
    if opt.get("audio"):
        cmd += ["-x", "--audio-format", "mp3", "--audio-quality", "0"]
    else:
        cmd += ["--merge-output-format", "mp4"]
    if job.get("referer"):
        cmd += ["--add-header", "Referer:" + job["referer"]]
    cmd.append(job["url"])
    t0 = time.time()
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=2400)
    files = [os.path.join(d, f) for f in os.listdir(d) if not f.endswith((".part", ".ytdl"))]
    files = [f for f in files if os.path.getsize(f) > 0]
    if not files:
        raise RuntimeError((p.stderr or "download failed").strip().splitlines()[-1][:300])
    files.sort(key=os.path.getsize, reverse=True)
    dt = max(time.time() - t0, 0.001)
    size = os.path.getsize(files[0])
    LOG("downloaded %s in %.1fs = %.2f MB/s (%s)" % (fmt_size(size), dt, size / dt / 1048576.0, opt["label"]))
    return files[0]

PL_HINT = re.compile(r"(list=|/playlist|/sets/|/album/)", re.I)


def playlist_entries(url):
    if not PL_HINT.search(url):
        return []
    cmd = [a for a in base_args() if a != "--no-playlist"] + ["-J", "--flat-playlist", url]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        if p.returncode != 0 or not p.stdout.strip():
            return []
        pj = json.loads(p.stdout)
        out = []
        for e in (pj.get("entries") or []):
            if not e:
                continue
            u = e.get("url") or e.get("webpage_url")
            if u:
                out.append(u)
        return out[:10]
    except Exception:
        return []


def download_playlist(job):
    d = os.path.join(WORK, job["token"] + "_pl")
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d, exist_ok=True)
    out = os.path.join(d, "%(playlist_index)02d - %(title).60B.%(ext)s")
    cmd = [a for a in base_args() if a != "--no-playlist"] + [
        "-o", out, "--no-part", "--merge-output-format", "mp4", "--playlist-items", "1-10",
        "-f", "bv*[height<=1080]+ba/b[height<=1080]/b", job["url"]]
    if job.get("referer"):
        cmd += ["--add-header", "Referer:" + job["referer"]]
    subprocess.run(cmd, capture_output=True, text=True, timeout=3000)
    files = [os.path.join(d, f) for f in os.listdir(d) if not f.endswith((".part", ".ytdl"))]
    files = [f for f in files if os.path.getsize(f) > 0]
    files.sort()
    return files


def fetch_subs(job):
    """Grab Arabic/English subtitles for the same video, if the site has any."""
    d = os.path.join(WORK, job["token"] + "_subs")
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d, exist_ok=True)
    out = os.path.join(d, "%(title).60B.%(ext)s")
    for auto in (False, True):
        cmd = [a for a in base_args() if a != "--no-playlist"] + [
            "--skip-download", "--sub-langs", "ar,en", "--sub-format", "srt",
            "--convert-subs", "srt", "-o", out, job["url"]]
        cmd.append("--write-auto-subs" if auto else "--write-subs")
        try:
            subprocess.run(cmd, capture_output=True, text=True, timeout=240)
        except Exception:
            continue
        found = [os.path.join(d, f) for f in os.listdir(d) if f.endswith(".srt")]
        if found:
            return found
    return []


def split_parts(path, limit=PART_BYTES):
    d = os.path.join(os.path.dirname(path), "parts")
    os.makedirs(d, exist_ok=True)
    if not FFMPEG:
        return []
    pat = os.path.join(d, "part_%03d" + os.path.splitext(path)[1])
    cmd = [FFMPEG, "-y", "-i", path, "-c", "copy", "-f", "segment", "-segment_size", str(limit),
           "-reset_timestamps", "1", pat]
    subprocess.run(cmd, capture_output=True, timeout=1800)
    parts = sorted(os.path.join(d, f) for f in os.listdir(d) if f.startswith("part_"))
    return [p for p in parts if os.path.getsize(p) > 0]

def make_share(path, hours=2):
    """Serve the file from this bot's own host under an unguessable link."""
    if not PUBLIC_BASE:
        return None
    tok = uuid.uuid4().hex
    with LOCK:
        SHARES[tok] = (path, time.time() + hours * 3600)
    return "%s/f/%s/%s" % (PUBLIC_BASE, tok, urllib.parse.quote(os.path.basename(path)))

def send_file(chat_id, path, caption, as_audio=False):
    size = os.path.getsize(path)
    with open(path, "rb") as fh:
        blob = fh.read()
    name = os.path.basename(path)
    mime = "audio/mpeg" if as_audio else "video/mp4"
    field = "audio" if as_audio else "video"
    method = "sendAudio" if as_audio else "sendVideo"
    r = api(method, {"chat_id": chat_id, "caption": caption}, files={field: (name, blob, mime)}, timeout=900)
    if not r.get("ok"):
        r = api("sendDocument", {"chat_id": chat_id, "caption": caption},
                files={"document": (name, blob, mime)}, timeout=900)
    return r

def handle_link(chat_id, url, msg_id):
    job = {"token": uuid.uuid4().hex[:8], "url": url, "chat_id": chat_id}
    note = send(chat_id, "بشوف الجودات المتاحة…", reply_to=msg_id)
    if not note.get("ok"):
        return
    status_id = note["result"]["message_id"]
    src = url
    try:
        info = extract(url)
    except Exception as e:
        first_err = str(e)
        info = None
        for cand in sniff_media(url)[:10]:
            try:
                info = extract(cand)
                src = cand
                LOG("sniffed fallback worked:", cand[:120])
                break
            except Exception:
                continue
        if info is None:
            edit(chat_id, status_id, human_err(first_err))
            return
    if info.get("_type") == "playlist":
        entries = [e for e in (info.get("entries") or []) if e]
        if not entries:
            edit(chat_id, status_id, "اللينك ده قائمة تشغيل فاضية.")
            return
        info = entries[0]
    if info.get("is_live"):
        edit(chat_id, status_id, "ده بث مباشر، مش هقدر أنزله.")
        return
    opts = build_options(info)
    pl = playlist_entries(url)
    if len(pl) > 1:
        opts.append({"label": "كل القائمة (أول %d)" % len(pl), "sel": "bv*+ba/b",
                     "size": 0, "audio": False, "playlist": True})
    with LOCK:
        JOBS[job["token"]] = {"url": url if len(pl) > 1 else src, "opts": opts,
                              "title": info.get("title") or "",
                              "referer": url if src != url else ""}
        if len(JOBS) > 300:
            for k in list(JOBS)[:100]:
                JOBS.pop(k, None)
    kb, row = [], []
    for i, o in enumerate(opts):
        lab = o["label"] + ("" if o["audio"] else " · " + fmt_size(o["size"]))
        row.append({"text": lab, "callback_data": "d|%s|%d" % (job["token"], i)})
        if len(row) == 2:
            kb.append(row); row = []
    if row:
        kb.append(row)
    dur = info.get("duration") or 0
    head = "🎬 %s\n" % (info.get("title") or "الفيديو")[:120]
    if dur:
        head += "⏱ %d:%02d\n" % (dur // 60, dur % 60)
    head += "\nاختار الجودة:"
    thumb = info.get("thumbnail")
    if thumb:
        r = api("sendPhoto", {"chat_id": chat_id, "photo": thumb, "caption": head[:1000],
                              "reply_markup": {"inline_keyboard": kb}})
        if r.get("ok"):
            edit(chat_id, status_id, "اختار الجودة 👇")
            return
    edit(chat_id, status_id, head)
    api("editMessageReplyMarkup", {"chat_id": chat_id, "message_id": status_id,
                                   "reply_markup": {"inline_keyboard": kb}})

def handle_choice(chat_id, data, cb_id, msg_id):
    api("answerCallbackQuery", {"callback_query_id": cb_id})
    try:
        _, token, idx = data.split("|")
        job = JOBS[token]
        opt = job["opts"][int(idx)]
    except Exception:
        send(chat_id, "الجلسة دي انتهت، ابعت اللينك تاني.")
        return
    if opt.get("playlist"):
        edit(chat_id, msg_id, "بنزّل أول %d في القائمة…" % 10)
        files = download_playlist(job)
        if not files:
            edit(chat_id, msg_id, "مقدرتش أنزّل القائمة دي.")
            return
        sent = 0
        for f in files:
            if os.path.getsize(f) > MAX_UPLOAD:
                continue
            r = send_file(chat_id, f, os.path.basename(f)[:100])
            if r.get("ok"):
                sent += 1
            time.sleep(1)
        edit(chat_id, msg_id, "تم ✅ %d/%d فيديو من القائمة" % (sent, len(files)))
        return
    if opt.get("size") and opt["size"] > MAX_DOWNLOAD:
        edit(chat_id, msg_id, "الجودة دي %s، أكبر من اللي السيرفر المجاني يقدر ينزّله. اختار جودة أقل." % fmt_size(opt["size"]))
        return
    edit(chat_id, msg_id, "بنزّل %s… استنى شوية." % opt["label"])
    try:
        path = download(job, opt)
    except Exception as e:
        edit(chat_id, msg_id, human_err(str(e)))
        return
    size = os.path.getsize(path)
    cap = "%s · %s · %s" % ((job.get("title") or os.path.basename(path))[:80], opt["label"], fmt_size(size))
    try:
        if size <= MAX_UPLOAD:
            r = send_file(chat_id, path, cap, as_audio=opt.get("audio"))
            edit(chat_id, msg_id, ("تم ✅ " if r.get("ok") else "تليجرام رفض الملف: " + str(r.get("description"))[:120]) + cap)
            if r.get("ok") and not opt.get("audio"):
                for sub in fetch_subs({"token": job["token"], "url": job["url"]})[:2]:
                    api("sendDocument", {"chat_id": chat_id, "caption": "الترجمة · " + os.path.basename(sub)[-40:]},
                        files={"document": (os.path.basename(sub), open(sub, "rb").read(), "application/x-subrip")}, timeout=300)
            return
        link = make_share(path)
        if link:
            send(chat_id, "الملف %s، وتليجرام بيمنع البوت يبعت أكتر من ٥٠ ميجا في المرة.\n"
                          "لينك تحميل مباشر من البوت (شغال ساعتين):\n%s" % (fmt_size(size), link))
            edit(chat_id, msg_id, "جاهز ✅ " + cap)
            return
        parts = split_parts(path)
        if not parts:
            edit(chat_id, msg_id, "الملف %s أكبر من ٥٠ ميجا ومقدرتش أقسّمه. جرّب جودة أقل." % fmt_size(size))
            return
        edit(chat_id, msg_id, "الملف %s أكبر من حد تليجرام (٥٠ ميجا)، فبعته على %d أجزاء:" % (fmt_size(size), len(parts)))
        ok = 0
        for i, p in enumerate(parts, 1):
            r = api("sendDocument", {"chat_id": chat_id, "caption": "جزء %d/%d · %s" % (i, len(parts), cap)},
                    files={"document": (os.path.basename(p), open(p, "rb").read(), "video/mp4")}, timeout=900)
            if r.get("ok"):
                ok += 1
            time.sleep(1)
        edit(chat_id, msg_id, "تم ✅ %s · %d/%d جزء" % (cap, ok, len(parts)))
    finally:
        pass


PAGE = """<!doctype html><html lang="ar" dir="rtl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>تنزيل فيديو</title>
<style>
:root{color-scheme:light dark}
body{font-family:system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;margin:0;padding:18px;background:#0f1115;color:#eef1f5}
h1{font-size:20px;margin:0 0 14px}
input{width:100%;box-sizing:border-box;font-size:17px;padding:14px;border-radius:12px;border:1px solid #2b3140;background:#171a21;color:#eef1f5}
button{width:100%;font-size:17px;padding:14px;margin-top:10px;border-radius:12px;border:0;background:#2f7cf6;color:#fff;font-weight:600}
button.q{background:#1d2330;border:1px solid #2b3140;color:#eef1f5;text-align:right}
a.dl{display:block;text-align:center;background:#1f9d55;color:#fff;padding:16px;border-radius:12px;text-decoration:none;font-weight:700;margin-top:12px}
#out{margin-top:16px}
p{line-height:1.6}
small{color:#98a2b3}
</style></head><body>
<h1>نزّل أي فيديو</h1>
<form id="f"><input id="u" inputmode="url" autocomplete="off" placeholder="الصق لينك الفيديو هنا" required>
<button id="go">هات الجودات</button></form>
<div id="out"><small>اختار الجودة بعد ما اللينك يتحمّل، والملف ينزل على الموبايل مباشرة.</small></div>
<script>
const out=document.getElementById('out');
document.getElementById('f').onsubmit=async function(e){
 e.preventDefault(); out.innerHTML='<p>بجيب الجودات…</p>';
 try{
  const r=await fetch('/api/info',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({url:document.getElementById('u').value})});
  const j=await r.json();
  if(!j.ok){out.innerHTML='<p>'+(j.msg||'مقدرتش أجيب الفيديو')+'</p>';return;}
  let h='<p><b>'+(j.title||'الفيديو')+'</b></p>';
  j.options.forEach(function(o,i){h+='<button class="q" data-i="'+i+'">'+o.label+(o.size?' · '+o.size:'')+'</button>';});
  out.innerHTML=h;
  out.querySelectorAll('.q').forEach(function(b){b.onclick=function(){pick(j.token,b.dataset.i);};});
 }catch(err){out.innerHTML='<p>حصل خطأ في الاتصال، جرّب تاني.</p>';}
};
async function pick(t,i){
 out.innerHTML='<p>بنزّل… سيب الصفحة مفتوحة.</p>';
 await fetch('/api/prep',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({token:t,i:Number(i)})});
 const timer=setInterval(async function(){
  try{
   const r=await fetch('/api/status?t='+t); const j=await r.json();
   if(j.state==='ready'){clearInterval(timer);out.innerHTML='<p>جاهز ✅</p><a class="dl" href="'+j.url+'">اضغط هنا لو التنزيل ما بدأش</a>';window.location=j.url;}
   else if(j.state==='error'){clearInterval(timer);out.innerHTML='<p>'+(j.msg||'مقدرتش أنزّل الجودة دي')+'</p>';}
  }catch(e){}
 },2500);
}
</script></body></html>"""

WEBJOBS = {}
MAX_WEB = 700 * 1024 * 1024


def web_info(payload):
    url = find_url(payload.get("url") or "") or (payload.get("url") or "").strip()
    if not url.startswith("http"):
        return {"ok": False, "msg": "اللينك مش صحيح."}
    src = url
    try:
        info = extract(url)
    except Exception as e:
        info = None
        for cand in sniff_media(url)[:10]:
            try:
                info = extract(cand); src = cand; break
            except Exception:
                continue
        if info is None:
            return {"ok": False, "msg": human_err(str(e))}
    if info.get("_type") == "playlist":
        entries = [x for x in (info.get("entries") or []) if x]
        if not entries:
            return {"ok": False, "msg": "اللينك قائمة تشغيل فاضية."}
        info = entries[0]
    opts = build_options(info)
    tok = uuid.uuid4().hex[:10]
    with LOCK:
        WEBJOBS[tok] = {"url": src, "opts": opts, "state": "new", "msg": "", "path": None,
                        "referer": url if src != url else "", "title": info.get("title") or ""}
        if len(WEBJOBS) > 200:
            for k in list(WEBJOBS)[:80]:
                WEBJOBS.pop(k, None)
    return {"ok": True, "token": tok, "title": (info.get("title") or "")[:120],
            "options": [{"label": o["label"], "size": fmt_size(o["size"]) if o["size"] else ""} for o in opts]}


def web_prep(payload):
    tok = payload.get("token") or ""
    try:
        i = int(payload.get("i"))
    except Exception:
        return {"ok": False, "msg": "اختيار غير صحيح."}
    job = WEBJOBS.get(tok)
    if not job or i < 0 or i >= len(job["opts"]):
        return {"ok": False, "msg": "الجلسة انتهت، ابعت اللينك تاني."}
    if job["state"] in ("downloading", "ready"):
        return {"ok": True}
    opt = job["opts"][i]
    if opt.get("size") and opt["size"] > MAX_WEB:
        job["state"] = "error"
        job["msg"] = "الجودة دي %s، أكبر من اللي السيرفر المجاني يقدر ينزّلها." % fmt_size(opt["size"])
        return {"ok": False, "msg": job["msg"]}

    def work():
        job["state"] = "downloading"
        try:
            path = download({"token": "w" + tok, "url": job["url"], "referer": job["referer"]}, opt)
            job["path"] = path
            job["state"] = "ready"
            job["url_dl"] = make_share(path, hours=2)
        except Exception as e:
            job["state"] = "error"
            job["msg"] = human_err(str(e))
    threading.Thread(target=work, daemon=True).start()
    return {"ok": True}


def web_status(tok):
    job = WEBJOBS.get(tok)
    if not job:
        return {"state": "error", "msg": "الجلسة انتهت، ابعت اللينك تاني."}
    if job["state"] == "ready":
        return {"state": "ready", "url": job.get("url_dl") or "", "title": job.get("title", "")}
    return {"state": job["state"], "msg": job.get("msg", "")}

# ---------------------------------------------------------------- updates
def allowed(uid):
    return (not ALLOWED) or (uid in ALLOWED)

def on_update(u):
    try:
        if "message" in u:
            m = u["message"]
            uid = (m.get("from") or {}).get("id")
            chat_id = m.get("chat", {}).get("id")
            text = m.get("text") or m.get("caption") or ""
            if not allowed(uid):
                send(chat_id, "البوت ده خاص بصاحبه بس.")
                return
            url = find_url(text)
            if not url:
                send(chat_id, "ابعتلي لينك فيديو من أي موقع وأنا أجيبلك كل الجودات.")
                return
            handle_link(chat_id, url, m.get("message_id"))
        elif "callback_query" in u:
            q = u["callback_query"]
            if not allowed((q.get("from") or {}).get("id")):
                api("answerCallbackQuery", {"callback_query_id": q["id"], "text": "مش مسموح"})
                return
            handle_choice(q["message"]["chat"]["id"], q.get("data", ""), q["id"], q["message"]["message_id"])
    except Exception:
        LOG("update error", traceback.format_exc()[-800:])

def run_update(u):
    uid = u.get("update_id")
    with LOCK:
        if uid in SEEN:
            return
        SEEN.add(uid)
        if len(SEEN) > 5000:
            SEEN.clear()
    threading.Thread(target=on_update, args=(u,), daemon=True).start()

def poll_loop():
    offset = None
    LOG("polling started")
    while True:
        p = {"timeout": 50, "allowed_updates": ["message", "callback_query"]}
        if offset:
            p["offset"] = offset
        r = api("getUpdates", p, timeout=70)
        if not r.get("ok"):
            time.sleep(3)
            continue
        for u in r.get("result", []):
            offset = u["update_id"] + 1
            run_update(u)

# ---------------------------------------------------------------- web server
class H(BaseHTTPRequestHandler):
    def _head(self, code, ctype="text/plain", length=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        if length is not None:
            self.send_header("Content-Length", str(length))
        self.end_headers()
    def do_GET(self):
        if self.path.startswith("/diag"):
            if self.headers.get("X-Diag-Token") != WEBHOOK_SECRET:
                self._head(403); return
            q = urllib.parse.urlparse(self.path).query
            params = urllib.parse.parse_qs(q)
            if "url" in params:
                u = params["url"][0]
                try:
                    t0 = time.time(); info = extract(u); dt = time.time() - t0
                    nf = len(info.get("formats") or [])
                    body = ("extract %.2fs, %d formats, title=%s" % (dt, nf, (info.get("title") or "")[:40])).encode()
                except Exception as e:
                    body = ("extract failed after %.1fs: %s" % (time.time() - t0, str(e)[:200])).encode()
                self._head(200, length=len(body)); self.wfile.write(body); return
            try:
                t0 = time.time(); n = 0
                req = urllib.request.Request("https://speed.cloudflare.com/__down?bytes=26214400",
                                             headers={"User-Agent": "tgvd-diag"})
                with urllib.request.urlopen(req, timeout=120) as r:
                    while True:
                        b = r.read(1 << 16)
                        if not b:
                            break
                        n += len(b)
                dt = max(time.time() - t0, 0.001)
                body = ("%.1f MB in %.1fs = %.2f MB/s" % (n / 1048576.0, dt, n / dt / 1048576.0)).encode()
            except Exception as e:
                body = ("diag failed: %s" % e).encode()
            self._head(200, length=len(body)); self.wfile.write(body); return
        if self.path.startswith("/f/"):
            parts = self.path.split("/")
            tok = parts[2] if len(parts) > 2 else ""
            with LOCK:
                item = SHARES.get(tok)
            if not item or item[1] < time.time():
                self._head(410); self.wfile.write(b"link expired"); return
            path = item[0]
            if not os.path.exists(path):
                self._head(410); self.wfile.write(b"file gone"); return
            size = os.path.getsize(path)
            self._head(200, "application/octet-stream", size)
            with open(path, "rb") as fh:
                shutil.copyfileobj(fh, self.wfile)
            return
        self._head(200, length=5); self.wfile.write(b"alive")
    def do_POST(self):
        if self.headers.get("X-Telegram-Bot-Api-Secret-Token") not in (None, WEBHOOK_SECRET):
            self._head(403); return
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b""
        self._head(200, length=2); self.wfile.write(b"ok")
        try:
            run_update(json.loads(raw.decode()))
        except Exception:
            LOG("bad update", raw[:200])
    def log_message(self, *a):
        pass

def janitor():
    while True:
        time.sleep(600)
        now = time.time()
        with LOCK:
            for tok, (path, exp) in list(SHARES.items()):
                if exp < now:
                    SHARES.pop(tok, None)
                    shutil.rmtree(os.path.dirname(path), ignore_errors=True)

def main():
    if not TOKEN:
        LOG("BOT_TOKEN missing")
        sys.exit(1)
    me = api("getMe")
    LOG("getMe ok=%s username=%s" % (me.get("ok"), (me.get("result") or {}).get("username")))
    threading.Thread(target=janitor, daemon=True).start()
    if PORT:
        if WEBHOOK_URL:
            r = api("setWebhook", {"url": WEBHOOK_URL.rstrip("/") + "/tg/" + TOKEN.split(":")[0],
                                   "secret_token": WEBHOOK_SECRET,
                                   "allowed_updates": ["message", "callback_query"],
                                   "drop_pending_updates": False})
            LOG("setWebhook", r.get("ok"), r.get("description", ""))
        else:
            threading.Thread(target=poll_loop, daemon=True).start()
        LOG("http on", PORT)
        ThreadingHTTPServer(("0.0.0.0", PORT), H).serve_forever()
    else:
        api("deleteWebhook", {"drop_pending_updates": False})
        poll_loop()

if __name__ == "__main__":
    main()
