#!/usr/bin/env python3
"""
Video downloader for Omar: paste a TikTok / Facebook / YouTube link, get mp4 or mp3.

Two front ends on one process:
  * a web page (/) + JSON API  -> always on
  * a Telegram bot (webhook or long polling) -> only when a token is present

Engine: yt-dlp + ffmpeg. No AI, no paid API.
"""

import os
import re
import json
import base64
import time
import uuid
import shutil
import threading
import subprocess
from pathlib import Path

import requests
from flask import Flask, request, jsonify, send_file, Response

APP_DIR = Path(__file__).resolve().parent
DL_DIR = Path(os.environ.get("DL_DIR", "/tmp/vidbot"))
DL_DIR.mkdir(parents=True, exist_ok=True)


def find_ffmpeg():
    """ffmpeg from the system, or the static build shipped by imageio-ffmpeg."""
    sys_ff = shutil.which("ffmpeg")
    if sys_ff:
        return sys_ff
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:                                          # noqa: BLE001
        return ""


FFMPEG = find_ffmpeg()

MAX_MB = int(os.environ.get("MAX_MB", "400"))          # hard ceiling per file
JOB_TTL = int(os.environ.get("JOB_TTL", "1800"))       # seconds a file stays downloadable
WEBHOOK_SECRET = os.environ.get("TG_SECRET", "").strip() or "vidbot"
PUBLIC_URL = os.environ.get("PUBLIC_URL", "").strip().rstrip("/")

TG_MAX_UPLOAD = 50 * 1024 * 1024   # Telegram bot upload ceiling


def read_token():
    tok = os.environ.get("TELEGRAM_TOKEN", "").strip()
    if tok:
        return tok
    for p in ("/etc/secrets/telegram_token", str(APP_DIR / "telegram_token")):
        try:
            with open(p) as fh:
                return fh.read().strip()
        except OSError:
            continue
    return ""


TOKEN = read_token()


def read_secret(name, *paths):
    v = os.environ.get(name, "").strip()
    if v:
        return v
    for p in paths:
        try:
            with open(p) as fh:
                return fh.read().strip()
        except OSError:
            continue
    return ""


GEMINI_KEY = read_secret("GEMINI_API_KEY", "/etc/secrets/gemini_key",
                         str(APP_DIR / "gemini_key"))

app = Flask(__name__)

JOBS = {}
JOBS_LOCK = threading.Lock()
PROBES = {}
LAST = {"incoming": None, "deliver": None}


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------

URL_RE = re.compile(r"https?://[^\s<>\"']+", re.I)


def find_url(text: str):
    if not text:
        return None
    m = URL_RE.search(text)
    return m.group(0).rstrip(').,،؛') if m else None


def human(nbytes):
    if not nbytes:
        return ""
    for unit in ("B", "KB", "MB", "GB"):
        if nbytes < 1024 or unit == "GB":
            return f"{nbytes:.1f} {unit}" if unit != "B" else f"{nbytes} B"
        nbytes /= 1024.0


def human_time(sec):
    try:
        sec = int(sec)
    except (TypeError, ValueError):
        return ""
    if sec <= 0:
        return ""
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def friendly_error(raw: str, url: str = "") -> str:
    low = (raw or "").lower()
    is_youtube = "youtube.com" in (url or "").lower() or "youtu.be" in (url or "").lower()
    yt_msg = ("يوتيوب رافض التحميل من السيرفر (بيطلب تسجيل دخول). "
              "جرّب تيك توك أو فيسبوك، أو نزّله من YouTube Studio.")
    if ("sign in to confirm" in low or "not a bot" in low or "player response" in low
            or (is_youtube and ("extract" in low or "unable" in low or "failed" in low))):
        return yt_msg
    if "max-filesize" in low or "larger than max" in low:
        return f"الملف أكبر من {MAX_MB} ميجا، مش هقدر أكمله."
    if "private" in low and "video" in low:
        return "الفيديو خاص (Private)، محتاج يكون عام أو متاح باللينك."
    if "login" in low or "cookies" in low or "authentication" in low:
        return "الفيديو محتاج تسجيل دخول، مش متاح من غير حساب."
    if "unsupported url" in low or "no suitable" in low:
        return "اللينك ده مش مدعوم. ابعته من تيك توك أو فيسبوك أو يوتيوب."
    if "unavailable" in low or "404" in low or "removed" in low or "does not exist" in low:
        return "الفيديو مش موجود أو اتشال."
    if "timed out" in low or "timeout" in low:
        return "التحميل خد وقت أطول من المسموح. جرّب تاني."
    if "geo" in low and "restrict" in low:
        return "الفيديو مقفول في البلد دي."
    if "unable to extract" in low or "unexpected response" in low:
        return "الموقع رافض الطلب دلوقتي. جرّب تاني بعد شوية."
    lines = [l.strip() for l in (raw or "").splitlines() if l.strip()]
    tail = lines[-1] if lines else "حصل خطأ غير معروف"
    tail = re.sub(r"^ERROR:\s*", "", tail)
    return f"مقدرتش أحمّله: {tail[:220]}"


def job_public(job):
    return {
        "id": job["id"],
        "status": job["status"],
        "kind": job["kind"],
        "title": job.get("title") or "",
        "size": job.get("size"),
        "size_text": human(job.get("size")) if job.get("size") else "",
        "error": job.get("error") or "",
        "url": f"{PUBLIC_URL}/f/{job['id']}" if job.get("path") else "",
    }


def new_job(url, kind):
    jid = uuid.uuid4().hex[:12]
    job = {
        "id": jid,
        "url": url,
        "kind": kind,
        "status": "queued",
        "created": time.time(),
        "path": None,
        "error": None,
        "title": None,
        "size": None,
        "duration": None,
        "thumb": None,
        "chat_id": None,
        "message_id": None,
        "on_progress": None,
    }
    with JOBS_LOCK:
        JOBS[jid] = job
    return job


def cleanup_loop():
    while True:
        time.sleep(120)
        now = time.time()
        dead = []
        with JOBS_LOCK:
            for jid, job in list(JOBS.items()):
                if now - job["created"] > JOB_TTL:
                    dead.append((jid, job))
                    JOBS.pop(jid, None)
        for jid, job in dead:
            shutil.rmtree(DL_DIR / jid, ignore_errors=True)


# --------------------------------------------------------------------------
# the downloader
# --------------------------------------------------------------------------

def ytdlp_base():
    cmd = ["yt-dlp", "--no-playlist", "--no-warnings", "--restrict-filenames",
           "--impersonate", "chrome", "--socket-timeout", "20"]
    if FFMPEG:
        cmd += ["--ffmpeg-location", FFMPEG]
    return cmd


def probe(url):
    """Title / duration / size / thumbnail in one quick extraction."""
    hit = PROBES.get(url)
    if hit and time.time() - hit[0] < 600:
        return hit[1]
    cmd = ytdlp_base() + ["-J", "--no-download", url]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
        if p.returncode != 0:
            return None
        d = json.loads(p.stdout)
    except Exception:                                          # noqa: BLE001
        return None
    size = d.get("filesize") or d.get("filesize_approx")
    if not size:
        best = 0
        for f in d.get("formats") or []:
            if f.get("ext") == "mp4" and f.get("vcodec") not in (None, "none") and f.get("acodec") not in (None, "none"):
                best = max(best, f.get("filesize") or f.get("filesize_approx") or 0)
        size = best or None
    info = {
        "title": (d.get("title") or "").strip()[:200],
        "duration": d.get("duration"),
        "size": size,
        "thumb": d.get("thumbnail"),
        "uploader": d.get("uploader") or d.get("channel") or "",
    }
    PROBES[url] = (time.time(), info)
    return info


def run_download(job, on_progress=None):
    """Blocking. One yt-dlp pass: download, remux only when needed, then report."""
    work = DL_DIR / job["id"]
    work.mkdir(parents=True, exist_ok=True)
    job["status"] = "downloading"

    cmd = ytdlp_base() + [
        "--newline",
        "--retries", "3",
        "--concurrent-fragments", "4",
        "--max-filesize", f"{MAX_MB}M",
        "--write-info-json",
        "-o", str(work / "media.%(ext)s"),
    ]
    if job["kind"] == "mp3":
        cmd += ["-f", "ba/b", "-x", "--audio-format", "mp3", "--audio-quality", "192K"]
    else:
        # a single progressive mp4 first: no merge, no re-encode, fastest path
        cmd += ["-f", "b[ext=mp4]/bv*[ext=mp4]+ba[ext=m4a]/b",
                "--merge-output-format", "mp4"]
    cmd.append(job["url"])

    tail = []
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, bufsize=1)
        for line in proc.stdout:
            tail.append(line)
            if len(tail) > 60:
                tail.pop(0)
            if on_progress:
                m = re.search(r"\[download\]\s+(\d+(?:\.\d+)?)%", line)
                if m:
                    try:
                        on_progress(float(m.group(1)))
                    except Exception:                          # noqa: BLE001
                        pass
        proc.wait(timeout=900)
        out = "".join(tail)
    except subprocess.TimeoutExpired:
        job["status"] = "error"
        job["error"] = "التحميل خد وقت أطول من المسموح. جرّب تاني."
        return job
    except Exception as exc:                                   # noqa: BLE001
        job["status"] = "error"
        job["error"] = f"حصل خطأ: {exc}"
        return job

    files = [p for p in work.iterdir()
             if p.is_file() and not p.name.endswith((".part", ".info.json"))]
    if proc.returncode != 0 or not files:
        job["status"] = "error"
        job["error"] = friendly_error(out, job["url"])
        shutil.rmtree(work, ignore_errors=True)
        return job

    files.sort(key=lambda p: p.stat().st_size, reverse=True)
    f = files[0]
    size = f.stat().st_size
    if size > MAX_MB * 1024 * 1024:
        job["status"] = "error"
        job["error"] = f"الملف أكبر من {MAX_MB} ميجا، مش هقدر أكمله."
        shutil.rmtree(work, ignore_errors=True)
        return job

    title = None
    info_path = work / "media.info.json"
    if info_path.exists():
        try:
            info = json.loads(info_path.read_text())
            title = (info.get("title") or "").strip() or None
            job["duration"] = info.get("duration")
            job["thumb"] = info.get("thumbnail")
        except Exception:                                      # noqa: BLE001
            pass
        try:
            info_path.unlink()
        except OSError:
            pass
    for extra in list(work.glob("*.info.json")):
        try:
            extra.unlink()
        except OSError:
            pass

    job["path"] = str(f)
    job["size"] = size
    job["title"] = (title or f.stem)[:200]
    job["status"] = "done"
    return job


def start_job(job, on_progress=None):
    t = threading.Thread(target=run_download, args=(job, on_progress), daemon=True)
    t.start()
    return t


# --------------------------------------------------------------------------
# web: API + page
# --------------------------------------------------------------------------

@app.get("/health")
def health():
    return jsonify(ok=True, bot=bool(TOKEN), url=PUBLIC_URL)


@app.get("/bot")
def bot_status():
    """Self-check of the Telegram side without ever returning the token."""
    if not TOKEN:
        return jsonify(ok=False, error="no token")
    me = tg("getMe")
    info = tg("getWebhookInfo")
    r = info.get("result", {}) or {}
    return jsonify(ok=bool(me.get("ok")),
                   username=(me.get("result") or {}).get("username"),
                   webhook=r.get("url"),
                   pending=r.get("pending_update_count"),
                   last_error=r.get("last_error_message"),
                   last=LAST)


@app.get("/pes")
def pes_status():
    return jsonify(ok=bool(GEMINI_KEY), model=MODEL["name"], calls=PES["calls"],
                   error=PES["error"], last=PES["last"], sessions=len(SESSIONS))


@app.post("/pes/try")
def pes_try():
    """Owner-only check of the vision path with a real screenshot."""
    if request.headers.get("X-Pes-Key") != WEBHOOK_SECRET:
        return Response("forbidden", status=403)
    body = request.get_json(silent=True) or {}
    raw = body.get("image_b64") or ""
    try:
        img = base64.b64decode(raw) if raw else b""
    except Exception:                                          # noqa: BLE001
        img = b""
    answer = pes_answer(0, (body.get("q") or "").strip(), img or None)
    return jsonify(ok=True, model=MODEL["name"], answer=answer)


@app.post("/api/download")
def api_download():
    data = request.get_json(silent=True) or request.form or {}
    url = (data.get("url") or "").strip()
    kind = (data.get("kind") or "mp4").strip().lower()
    if kind not in ("mp4", "mp3"):
        kind = "mp4"
    if not find_url(url):
        return jsonify(ok=False, error="ابعت لينك صحيح."), 400
    job = new_job(find_url(url), kind)
    start_job(job)
    return jsonify(ok=True, job=job_public(job))


@app.get("/api/job/<jid>")
def api_job(jid):
    job = JOBS.get(jid)
    if not job:
        return jsonify(ok=False, error="مش لاقي الطلب ده."), 404
    return jsonify(ok=True, job=job_public(job))


@app.get("/f/<jid>")
def serve_file(jid):
    job = JOBS.get(jid)
    if not job or not job.get("path") or not Path(job["path"]).exists():
        return Response("الملف مش موجود أو انتهت مدته.", status=404, mimetype="text/plain")
    p = Path(job["path"])
    name = (job.get("title") or "video").strip() or "video"
    name = re.sub(r"[^\w\-. \u0600-\u06FF]+", "_", name)[:80]
    ext = p.suffix.lstrip(".") or ("mp3" if job["kind"] == "mp3" else "mp4")
    return send_file(p, as_attachment=True, download_name=f"{name}.{ext}")


@app.get("/")
def index():
    return Response(PAGE, mimetype="text/html; charset=utf-8")


PAGE = r"""<!doctype html>
<html lang="ar" dir="rtl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>تحميل فيديوهاتي</title>
<style>
  :root{--bg:#0a0d14;--card:#121826;--line:#1f2937;--txt:#e8edf7;--dim:#8b98ad;--acc:#3b82f6;--acc2:#22d3ee;--ok:#22c55e;--err:#ef4444}
  *{box-sizing:border-box}
  body{margin:0;background:radial-gradient(1200px 600px at 80% -10%,#16233d 0%,transparent 60%),radial-gradient(900px 500px at 0% 110%,#101a2e 0%,transparent 55%),var(--bg);color:var(--txt);font-family:system-ui,-apple-system,"Segoe UI",Tahoma,sans-serif;min-height:100vh;display:flex;align-items:center;justify-content:center;padding:20px}
  .wrap{width:100%;max-width:560px}
  .brand{display:flex;align-items:center;gap:10px;margin-bottom:18px}
  .dot{width:10px;height:10px;border-radius:50%;background:var(--acc2);box-shadow:0 0 14px var(--acc2)}
  h1{font-size:20px;margin:0;font-weight:700;letter-spacing:.2px}
  .sub{color:var(--dim);font-size:13px;margin:2px 0 0}
  .card{background:linear-gradient(180deg,rgba(255,255,255,.04),rgba(255,255,255,.015));border:1px solid var(--line);border-radius:18px;padding:18px;backdrop-filter:blur(8px)}
  label{display:block;font-size:13px;color:var(--dim);margin:0 0 8px}
  input[type=url]{width:100%;padding:14px 16px;border-radius:12px;border:1px solid var(--line);background:#0b1120;color:var(--txt);font-size:15px;outline:none;direction:ltr;text-align:left}
  input[type=url]:focus{border-color:var(--acc)}
  .seg{display:flex;gap:8px;margin:14px 0}
  .seg button{flex:1;padding:11px;border-radius:12px;border:1px solid var(--line);background:#0b1120;color:var(--dim);font-size:14px;font-weight:600;cursor:pointer;transition:.15s}
  .seg button.on{background:linear-gradient(135deg,var(--acc),#2563eb);border-color:transparent;color:#fff}
  .go{width:100%;padding:15px;border:0;border-radius:12px;background:linear-gradient(135deg,var(--acc2),var(--acc));color:#04121f;font-size:16px;font-weight:800;cursor:pointer}
  .go:disabled{opacity:.55;cursor:default}
  .bar{height:6px;border-radius:99px;background:#0b1120;overflow:hidden;margin-top:16px;display:none}
  .bar i{display:block;height:100%;width:35%;background:linear-gradient(90deg,var(--acc2),var(--acc));animation:slide 1.1s infinite ease-in-out}
  @keyframes slide{0%{margin-right:-35%}100%{margin-right:100%}}
  .msg{margin-top:14px;font-size:14px;line-height:1.6;display:none;padding:12px 14px;border-radius:12px}
  .msg.ok{display:block;background:rgba(34,197,94,.1);border:1px solid rgba(34,197,94,.35)}
  .msg.err{display:block;background:rgba(239,68,68,.1);border:1px solid rgba(239,68,68,.35)}
  .dl{display:none;margin-top:12px;text-align:center;text-decoration:none;padding:14px;border-radius:12px;background:linear-gradient(135deg,#22c55e,#16a34a);color:#04140a;font-weight:800}
  .foot{margin-top:14px;color:var(--dim);font-size:12px;line-height:1.7}
  .pills{display:flex;gap:8px;flex-wrap:wrap;margin-top:10px}
  .pill{font-size:12px;color:var(--dim);border:1px solid var(--line);border-radius:99px;padding:5px 10px;background:#0b1120}
</style>
</head>
<body>
<div class="wrap">
  <div class="brand">
    <span class="dot"></span>
    <div>
      <h1>تحميل فيديوهاتي</h1>
      <p class="sub">تيك توك · فيسبوك · يوتيوب — mp4 أو mp3</p>
    </div>
  </div>

  <div class="card">
    <label for="u">الصق لينك الفيديو</label>
    <input id="u" type="url" placeholder="https://www.tiktok.com/@.../video/..." autocomplete="off">
    <div class="seg">
      <button id="bmp4" class="on" type="button">فيديو MP4</button>
      <button id="bmp3" type="button">صوت MP3</button>
    </div>
    <button id="go" class="go" type="button">حمّل</button>
    <div class="bar" id="bar"><i></i></div>
    <div class="msg" id="msg"></div>
    <a class="dl" id="dl" href="#">اضغط هنا لحفظ الملف</a>
    <div class="pills"><span class="pill">مجاني بالكامل</span><span class="pill">بدون تسجيل</span><span class="pill">حتى ٤٠٠ ميجا</span></div>
  </div>

  <p class="foot">بيشتغل بـ yt-dlp المفتوح المصدر. حمّل بس الفيديوهات اللي ليك أو المسموح بتحميلها.</p>
</div>

<script>
let kind = "mp4";
const $ = id => document.getElementById(id);
$("bmp4").onclick = () => { kind = "mp4"; $("bmp4").classList.add("on"); $("bmp3").classList.remove("on"); };
$("bmp3").onclick = () => { kind = "mp3"; $("bmp3").classList.add("on"); $("bmp4").classList.remove("on"); };

function show(cls, text){ const m = $("msg"); m.className = "msg " + cls; m.textContent = text; }

$("go").onclick = async () => {
  const url = $("u").value.trim();
  if (!url) { show("err", "الصق اللينك الأول."); return; }
  $("go").disabled = true; $("bar").style.display = "block"; $("dl").style.display = "none";
  show("", "");
  try {
    const r = await fetch("api/download", {method:"POST", headers:{"Content-Type":"application/json"}, body: JSON.stringify({url, kind})});
    const d = await r.json();
    if (!d.ok) { throw new Error(d.error || "حصل خطأ"); }
    const id = d.job.id;
    for (let i = 0; i < 400; i++) {
      await new Promise(res => setTimeout(res, 1500));
      const s = await (await fetch("api/job/" + id)).json();
      if (s.job.status === "done") {
        $("bar").style.display = "none";
        show("ok", "تم التحميل (" + s.job.size_text + ").");
        const a = $("dl"); a.href = s.job.url; a.style.display = "block";
        a.setAttribute("download", "");
        $("go").disabled = false;
        return;
      }
      if (s.job.status === "error") {
        $("bar").style.display = "none"; show("err", s.job.error || "حصل خطأ"); $("go").disabled = false; return;
      }
    }
    $("bar").style.display = "none"; show("err", "خد وقت أطول من المتوقع، جرّب تاني."); $("go").disabled = false;
  } catch (e) {
    $("bar").style.display = "none"; show("err", e.message || "حصل خطأ"); $("go").disabled = false;
  }
};
</script>
</body>
</html>
"""


# --------------------------------------------------------------------------
# PES Mobile squad coach (Gemini free tier, vision)
# --------------------------------------------------------------------------

GEMINI_MODELS = ["gemini-3.8-flash", "gemini-3.6-flash",
                 "gemini-3.5-flash-lite", "gemini-2.5-flash"]
MODEL = {"name": None}
PES = {"last": None, "error": None, "calls": 0}
SESSIONS = {}
SESS_LOCK = threading.Lock()

PES_SYSTEM = """أنت مدرب خبير في eFootball PES Mobile (نسخة الموبايل).
المستخدم بيبعتلك صورة شاشة تشكيلته ويسألك سؤال.

قواعد الرد:
- اقرأ من الصورة أسماء اللاعبين والتشكيلة والمراكز والتقييمات اللي شايفها فعلاً.
- رد بالمصري زي ما شاب بيتكلم مع مدرب: بسيط، مباشر، من غير مقدمات ولا كلام منمنم.
- إبدأ بالتشخيص في سطر واحد، وبعدها نقاط قصيرة: مين يتبدل بمين، التشكيلة الأحسن، وإيه اللي يتغير.
- إدي أسباب قصيرة (سرعة، عرضيات، وسط، دفاع، تكيز).
- متخترعش أسماء لاعبين مش موجودة في الصورة. لو الصورة ناقصة أو مش واضحة، قول إيه اللي محتاج تشوفه.
- لو السؤال مش عن PES، رجّعه للموضوع بلطف.
- أقصى طول: ١٠ سطور قصيرة."""


def pes_session(chat_id):
    with SESS_LOCK:
        s = SESSIONS.get(chat_id)
        today = time.strftime("%Y-%m-%d")
        if not s or s.get("day") != today:
            s = {"day": today, "vision": 0, "text": 0, "history": [], "squad": ""}
            SESSIONS[chat_id] = s
        return s


def gemini(payload, model=None):
    """One generateContent call. Returns (text, error)."""
    if not GEMINI_KEY:
        return None, "no key"
    models = [model] if model else ([MODEL["name"]] if MODEL["name"] else GEMINI_MODELS)
    last_err = ""
    for m in models:
        url = (f"https://generativelanguage.googleapis.com/v1beta/models/{m}"
               f":generateContent?key={GEMINI_KEY}")
        try:
            r = requests.post(url, json=payload, timeout=90)
        except Exception as exc:                               # noqa: BLE001
            return None, f"network: {exc}"
        if r.status_code == 200:
            MODEL["name"] = m
            PES["calls"] += 1
            try:
                d = r.json()
                cand = (d.get("candidates") or [{}])[0]
                parts = (cand.get("content") or {}).get("parts") or []
                txt = "".join(p.get("text", "") for p in parts).strip()
                if txt:
                    return txt, None
                last_err = f"empty ({cand.get('finishReason')})"
            except Exception as exc:                           # noqa: BLE001
                return None, f"parse: {exc}"
        elif r.status_code in (400, 404):
            last_err = f"{r.status_code} {r.text[:160]}"
            continue                                           # try the next model name
        else:
            try:
                j = r.json()
                msg = (j.get("error") or {}).get("message") or r.text[:160]
            except Exception:                                  # noqa: BLE001
                msg = r.text[:160]
            return None, f"{r.status_code} {msg}"
    PES["error"] = last_err
    return None, last_err


def tg_download_file(file_id):
    """Fetch a Telegram file's bytes (photos are well under the 20 MB cap)."""
    r = tg("getFile", file_id=file_id)
    if not r.get("ok"):
        return None
    path = r["result"]["file_path"]
    url = f"https://api.telegram.org/file/bot{TOKEN}/{path}"
    try:
        resp = requests.get(url, timeout=90)
        if resp.status_code == 200:
            return resp.content
    except Exception as exc:                                   # noqa: BLE001
        print("file fetch error", exc, flush=True)
    return None


def pes_answer(chat_id, question, image_bytes=None, mime="image/jpeg"):
    """Advice for one turn: vision when there is a new screenshot, else chat."""
    s = pes_session(chat_id)
    if image_bytes:
        if s["vision"] >= 12:
            return "وصلت حد الصور النهاردة (١٢ صورة). كلمني تاني بكرة وأنا تحت أمرك 🙏"
        s["vision"] += 1
    else:
        if s["text"] >= 40:
            return "كفاية كلام النهاردة 😅 كلمني تاني بكرة."
        s["text"] += 1

    contents = []
    for role, text in s["history"][-8:]:
        contents.append({"role": role, "parts": [{"text": text}]})

    parts = []
    if image_bytes:
        import base64
        parts.append({"inlineData": {"mimeType": mime,
                                       "data": base64.b64encode(image_bytes).decode()}})
        ask = question.strip() or "رأيك في التشكيلة دي؟ إيه اللي أغيره؟"
        parts.append({"text": ask})
    else:
        if s["squad"]:
            parts.append({"text": "سياق التشكيلة اللي بعتهالي قبل كده:\n" + s["squad"][:1500]})
        parts.append({"text": question})
    contents.append({"role": "user", "parts": parts})

    payload = {
        "systemInstruction": {"parts": [{"text": PES_SYSTEM}]},
        "contents": contents,
        "generationConfig": {"temperature": 0.7, "maxOutputTokens": 900},
    }
    txt, err = gemini(payload)
    if not txt:
        PES["last"] = {"chat_id": chat_id, "ok": False, "err": err, "at": time.time()}
        low = (err or "").lower()
        if "429" in low or "quota" in low or "exhausted" in low:
            return "الخدمة مشغولة شوية دلوقتي (حد الاستخدام المجاني). جرّب بعد دقيقة 🙏"
        if "no key" in low:
            return "المفتاح مش متسطب عندي لسه، قول لأحمد يظبطه."
        return "حصلت مشكلة وأنا بقرا الصورة. ابعت الصورة تاني 🙏"

    s["history"].append(("user", question or "[صورة تشكيلة]"))
    s["history"].append(("model", txt))
    if image_bytes:
        s["squad"] = txt
    PES["last"] = {"chat_id": chat_id, "ok": True, "model": MODEL["name"],
                   "len": len(txt), "at": time.time()}
    return txt


# --------------------------------------------------------------------------
# telegram
# --------------------------------------------------------------------------

TG = f"https://api.telegram.org/bot{TOKEN}"
SEEN = set()
SEEN_ORDER = []


def tg(method, **params):
    try:
        r = requests.post(f"{TG}/{method}", data=params, timeout=30)
        return r.json()
    except Exception as exc:                                   # noqa: BLE001
        print("tg error", method, exc, flush=True)
        return {"ok": False}


def tg_file(method, params, field, path, filename):
    try:
        with open(path, "rb") as fh:
            r = requests.post(f"{TG}/{method}", data=params,
                              files={field: (filename, fh)}, timeout=900)
        return r.json()
    except Exception as exc:                                   # noqa: BLE001
        print("tg file error", method, exc, flush=True)
        return {"ok": False}


def mark_seen(uid):
    if uid in SEEN:
        return False
    SEEN.add(uid)
    SEEN_ORDER.append(uid)
    if len(SEEN_ORDER) > 500:
        SEEN.discard(SEEN_ORDER.pop(0))
    return True


def tg_send_text(chat_id, text, reply_markup=None, reply_to=None):
    p = {"chat_id": chat_id, "text": text, "disable_web_page_preview": "true"}
    if reply_markup:
        p["reply_markup"] = json.dumps(reply_markup)
    if reply_to:
        p["reply_to_message_id"] = reply_to
    return tg("sendMessage", **p)


def kb_for(job):
    return {"inline_keyboard": [[
        {"text": "🎬 فيديو MP4", "callback_data": f"mp4|{job['id']}"},
        {"text": "🎧 صوت MP3", "callback_data": f"mp3|{job['id']}"},
    ]]}


def card_caption(info, url):
    bits = []
    title = info.get("title") or "فيديو"
    bits.append(f"<b>{escape(title)}</b>")
    meta = []
    if info.get("uploader"):
        meta.append(escape(info["uploader"][:40]))
    if info.get("duration"):
        meta.append(human_time(info["duration"]))
    if info.get("size"):
        meta.append(human(info["size"]))
    if meta:
        bits.append(" · ".join(meta))
    bits.append("اختار تحمّله إزاي:")
    return "\n".join(bits)


def escape(s):
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


WELCOME = (
    "أهلًا 👋 أنا بوتين في واحد:\n\n"
    "🎬 <b>تنزيل فيديوهات</b> — ابعت لينك من تيك توك أو فيسبوك أو يوتيوب "
    "وأنا أرجّعلك الفيديو MP4 أو الصوت MP3.\n\n"
    "⚽ <b>مدرب PES</b> — ابعت صورة شاشة التشكيلة وأنا أقولك مين يتبدل، "
    "وأحسن تشكيلة، وإيه اللي يتغير. وبعدها اسألني أي حاجة في نفس الشات."
)


def tg_deliver(chat_id, job):
    """Send the finished file, or explain why we can't."""
    if job["status"] != "done":
        return job.get("error") or "مقدرتش أحمّل الفيديو ده."
    p = Path(job["path"])
    size = p.stat().st_size
    title = (job.get("title") or "video")[:150]

    if size > TG_MAX_UPLOAD:
        link = f"{PUBLIC_URL}/f/{job['id']}" if PUBLIC_URL else ""
        txt = (f"الملف حجمه {human(size)}، وتلجرام بيسمح للبوتات بـ٥٠ ميجا بس.\n"
               f"حمّله من هنا: {link}" if link else
               f"الملف حجمه {human(size)}، وتلجرام بيسمح للبوتات بـ٥٠ ميجا بس.")
        tg_send_text(chat_id, txt)
        return None

    if job["kind"] == "mp3":
        res = tg_file("sendAudio", {"chat_id": chat_id, "title": title}, "audio", str(p), p.name)
    else:
        res = tg_file("sendVideo",
                      {"chat_id": chat_id, "caption": escape(title), "parse_mode": "HTML",
                       "supports_streaming": "true"},
                      "video", str(p), p.name)
        if not res.get("ok"):
            res = tg_file("sendDocument", {"chat_id": chat_id, "caption": escape(title),
                                           "parse_mode": "HTML"},
                          "document", str(p), p.name)
    print("deliver", job["id"], job["kind"], size, "ok=" + str(res.get("ok")),
          res.get("description") or "", flush=True)
    LAST["deliver"] = {"id": job["id"], "kind": job["kind"], "size": size,
                       "ok": bool(res.get("ok")), "desc": res.get("description"),
                       "at": time.time()}
    if not res.get("ok"):
        desc = (res.get("description") or "").lower()
        if "too big" in desc or "large" in desc:
            link = f"{PUBLIC_URL}/f/{job['id']}" if PUBLIC_URL else ""
            tg_send_text(chat_id, f"تلجرام رفض الملف (حجمه {human(size)}). حمّله من هنا: {link}")
        else:
            tg_send_text(chat_id, "تلجرام رفض استلام الملف. جرّب تاني.")
        return None
    return None


def edit_caption(chat_id, message_id, text, reply_markup=None):
    p = {"chat_id": chat_id, "message_id": message_id, "caption": text, "parse_mode": "HTML"}
    if reply_markup:
        p["reply_markup"] = json.dumps(reply_markup)
    r = tg("editMessageCaption", **p)
    if not r.get("ok"):
        # message may have been sent as text, not photo
        p2 = {"chat_id": chat_id, "message_id": message_id, "text": text, "parse_mode": "HTML"}
        if reply_markup:
            p2["reply_markup"] = json.dumps(reply_markup)
        r = tg("editMessageText", **p2)
    return r


def handle_update(upd):
    try:
        if "message" in upd:
            msg = upd["message"]
            chat_id = msg["chat"]["id"]
            text = msg.get("text") or msg.get("caption") or ""

            # --- a squad screenshot: PES advice ---
            if msg.get("photo"):
                tg("sendChatAction", chat_id=chat_id, action="typing")
                file_id = msg["photo"][-1]["file_id"]
                img = tg_download_file(file_id)
                if not img:
                    tg_send_text(chat_id, "مقدرتش أستلم الصورة. ابعتها تاني 🙏")
                    return
                question = (msg.get("caption") or "").strip()
                answer = pes_answer(chat_id, question, img, "image/jpeg")
                tg_send_text(chat_id, escape(answer)[:3900])
                return

            url = find_url(text)
            if text.strip().startswith(("/start", "/help", "/start@")):
                tg_send_text(chat_id, WELCOME)
                return

            # --- a link: download ---
            if url:
                LAST["incoming"] = {"chat_id": chat_id, "url": url, "at": time.time()}
                print("incoming", chat_id, url, flush=True)

                job = new_job(url, "mp4")
                info = probe(url)
                if not info:
                    tg_send_text(chat_id, "مقدرتش أقرا اللينك ده. اتأكد إنه فيديو عام وشغّال وجرّب تاني.")
                    return
                job["title"] = info.get("title")
                job["duration"] = info.get("duration")
                job["thumb"] = info.get("thumb")
                caption = card_caption(info, url)
                sent = None
                if info.get("thumb"):
                    sent = tg("sendPhoto", chat_id=chat_id, photo=info["thumb"],
                              caption=caption, parse_mode="HTML",
                              reply_markup=json.dumps(kb_for(job)))
                if not sent or not sent.get("ok"):
                    sent = tg_send_text(chat_id, caption, reply_markup=kb_for(job))
                if sent and sent.get("ok"):
                    job["chat_id"] = chat_id
                    job["message_id"] = sent["result"]["message_id"]
                return

            # --- plain text: talk to the coach ---
            if text.strip():
                s = pes_session(chat_id)
                if s["history"] or s["squad"]:
                    tg("sendChatAction", chat_id=chat_id, action="typing")
                    answer = pes_answer(chat_id, text.strip())
                    tg_send_text(chat_id, escape(answer)[:3900])
                else:
                    tg_send_text(chat_id, WELCOME)
                return

            tg_send_text(chat_id, WELCOME)
            return

        if "callback_query" in upd:
            cb = upd["callback_query"]
            chat_id = cb["message"]["chat"]["id"]
            message_id = cb["message"]["message_id"]
            data = cb.get("data") or ""
            tg("answerCallbackQuery", callback_query_id=cb["id"])
            if "|" not in data:
                return
            kind, jid = data.split("|", 1)
            job = JOBS.get(jid)
            if not job:
                tg_send_text(chat_id, "الطلب ده انتهت مدته، ابعت اللينك تاني.")
                return
            job["kind"] = "mp3" if kind == "mp3" else "mp4"
            job["chat_id"] = chat_id
            job["message_id"] = message_id
            label = "الصوت" if job["kind"] == "mp3" else "الفيديو"

            last = {"t": 0.0, "pct": -1}

            def on_progress(pct):
                now = time.time()
                if now - last["t"] < 3.5 or int(pct) == last["pct"]:
                    return
                last["t"] = now
                last["pct"] = int(pct)
                edit_caption(chat_id, message_id,
                             f"⏳ بجيب {label}… <b>{int(pct)}%</b>")

            edit_caption(chat_id, message_id, f"⏳ بجيب {label}…")
            start_job(job, on_progress)
            for _ in range(900):
                time.sleep(0.5)
                if job["status"] in ("done", "error"):
                    break

            if job["status"] == "done":
                tg("deleteMessage", chat_id=chat_id, message_id=message_id)
            else:
                edit_caption(chat_id, message_id, "❌ " + (job.get("error") or "حصل خطأ"))
            tg_deliver(chat_id, job)
            return
    except Exception as exc:                                   # noqa: BLE001
        print("handle_update error", exc, flush=True)


@app.post(f"/tg/{WEBHOOK_SECRET}")
def tg_webhook():
    sent = request.headers.get("X-Telegram-Bot-Api-Secret-Token")
    if sent and sent != WEBHOOK_SECRET:
        return Response("forbidden", status=403)
    upd = request.get_json(silent=True) or {}
    uid = upd.get("update_id")
    if uid is not None and not mark_seen(uid):
        return jsonify(ok=True, dup=True)
    threading.Thread(target=handle_update, args=(upd,), daemon=True).start()
    return jsonify(ok=True)


def tg_poll_loop():
    offset = 0
    print("telegram polling started", flush=True)
    while True:
        try:
            r = requests.get(f"{TG}/getUpdates",
                             params={"offset": offset, "timeout": 30,
                                     "allowed_updates": '["message","callback_query"]'},
                             timeout=60).json()
            for upd in r.get("result", []):
                offset = upd["update_id"] + 1
                if mark_seen(upd["update_id"]):
                    handle_update(upd)
        except Exception as exc:                               # noqa: BLE001
            print("poll error", exc, flush=True)
            time.sleep(5)


def tg_start():
    if not TOKEN:
        print("no TELEGRAM_TOKEN: web page only", flush=True)
        return
    me = tg("getMe")
    print("bot:", me.get("result", {}).get("username"), flush=True)
    if PUBLIC_URL:
        hook = f"{PUBLIC_URL}/tg/{WEBHOOK_SECRET}"
        res = tg("setWebhook", url=hook, secret_token=WEBHOOK_SECRET,
                 allowed_updates=json.dumps(["message", "callback_query"]))
        print("webhook:", hook, res.get("ok"), res.get("description"), flush=True)
    else:
        threading.Thread(target=tg_poll_loop, daemon=True).start()


# --------------------------------------------------------------------------

def keepwarm_loop():
    """Ping ourselves through the public URL so the free instance does not sleep
    while he is likely to be using it (08:00-02:00 Cairo, = UTC+2)."""
    if not PUBLIC_URL:
        return
    while True:
        try:
            hour = int((((time.time() % 86400) // 3600) + 2) % 24)
            if hour >= 8 or hour < 2:
                requests.get(f"{PUBLIC_URL}/health", timeout=30)
        except Exception:                                  # noqa: BLE001
            pass
        time.sleep(360)


def pes_probe():
    if not GEMINI_KEY:
        print("no GEMINI_API_KEY: coach off", flush=True)
        return
    txt, err = gemini({"contents": [{"role": "user", "parts": [{"text": "قول تمام وبس"}]}],
                       "generationConfig": {"maxOutputTokens": 16}})
    print("gemini model:", MODEL["name"], "err:", err, flush=True)


threading.Thread(target=cleanup_loop, daemon=True).start()
threading.Thread(target=pes_probe, daemon=True).start()
threading.Thread(target=keepwarm_loop, daemon=True).start()
tg_start()

if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8000"))
    app.run(host="0.0.0.0", port=port, threaded=True)
