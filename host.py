# sirrolex_host.py — SIR ROLEX BOT HOST · FINAL PUBLIC EDITION
# requirements.txt:
# flask
# requests

import os
import re
import io
import sys
import json
import time
import shutil
import sqlite3
import zipfile
import threading
import subprocess
import secrets
import requests
from datetime import datetime, timezone
from functools import wraps
from flask import (
    Flask, render_template_string, request, jsonify, session,
    redirect, url_for, send_file
)

# ===================== CONFIG =====================
BASE_DIR = os.environ.get("DATA_DIR", os.path.abspath(os.path.dirname(__file__)))
os.makedirs(BASE_DIR, exist_ok=True)

DB_PATH = os.path.join(BASE_DIR, "sirrolex_host.db")
UPLOAD_ROOT = os.path.join(BASE_DIR, "uploads")
os.makedirs(UPLOAD_ROOT, exist_ok=True)

ADMIN_USER = os.environ.get("ADMIN_USER", "SIR ROLEX")
ADMIN_PASS = os.environ.get("ADMIN_PASS", "ROLEX PAPA")
SECRET_KEY = os.environ.get("SECRET_KEY") or secrets.token_hex(32)

SELF_URL = os.environ.get("SELF_URL", "")
ENABLE_SELF_PING = os.environ.get("ENABLE_SELF_PING", "0") == "1"

# Firebase Realtime DB (public REST — no service account needed)
FIREBASE_DB_URL = os.environ.get(
    "FIREBASE_DB_URL",
    "https://hosting-39f8b-default-rtdb.firebaseio.com"
).rstrip("/")
USE_FIREBASE = os.environ.get("USE_FIREBASE", "1") == "1"

BOT_REGISTRY = {}
BOT_LOGS = {}
REGISTRY_LOCK = threading.Lock()

DEFAULT_SETTINGS = {
    "site_title": "SIR ROLEX BOT HOST",
    "tagline": "Royal Hosting · Premium Cluster",
    "logo_url": "https://i.ibb.co/ZzbyFdvm/809ec186-b3c4-480f-b8dd-78058a66dbf2.png",
    "bg_video_url": "https://files.catbox.moe/ewhmez.mp4",
    "bg_image_url": "https://i.ibb.co/NntWVhjy/68ee774286cd1c5536ef8615e1c7ad95.jpg",
    "bg_song_url": "",
    "contact_tg": "@ETROLEX",
    "contact_site": "sirrolex.site.je",
    "maintenance": "0",
    "key_gate": "1",
}

# ===================== DB =====================
def db():
    c = sqlite3.connect(DB_PATH, check_same_thread=False, timeout=20)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA synchronous=NORMAL")
    return c

def init_db():
    c = db()
    c.executescript("""
        CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE IF NOT EXISTS upload_keys (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            key_text TEXT UNIQUE,
            status TEXT DEFAULT 'active',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            expires_at TIMESTAMP,
            used_by TEXT,
            used_at TIMESTAMP,
            uses INTEGER DEFAULT 0,
            max_uses INTEGER DEFAULT 1,
            note TEXT
        );
        CREATE TABLE IF NOT EXISTS uploaded_files (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            bot_id TEXT,
            filename TEXT,
            file_size INTEGER,
            uploaded_by TEXT,
            owner_key TEXT,
            file_type TEXT,
            local_path TEXT,
            uploaded_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            status TEXT DEFAULT 'pending',
            notes TEXT
        );
    """)
    for k, v in DEFAULT_SETTINGS.items():
        c.execute("INSERT OR IGNORE INTO settings(key, value) VALUES(?,?)", (k, v))
    c.commit(); c.close()

init_db()

def get_setting(k, default=""):
    c = db()
    r = c.execute("SELECT value FROM settings WHERE key=?", (k,)).fetchone()
    c.close()
    return r["value"] if r else default

def set_setting(k, v):
    c = db()
    c.execute("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)", (k, v))
    c.commit(); c.close()
    # firebase sync (non-blocking best-effort)
    if USE_FIREBASE:
        threading.Thread(target=_fb_put, args=(f"settings/{k}", v), daemon=True).start()

def get_all_settings():
    c = db()
    rows = c.execute("SELECT key, value FROM settings").fetchall()
    c.close()
    return {r["key"]: r["value"] for r in rows}

def get_all_files():
    c = db()
    rows = c.execute(
        "SELECT id, bot_id, filename, file_size, uploaded_by, owner_key, file_type, "
        "local_path, uploaded_at, status, notes FROM uploaded_files ORDER BY id DESC"
    ).fetchall()
    c.close()
    return [dict(r) for r in rows]

def get_files_for_owner(owner_key):
    c = db()
    rows = c.execute(
        "SELECT id, bot_id, filename, file_size, uploaded_by, owner_key, file_type, "
        "local_path, uploaded_at, status, notes FROM uploaded_files "
        "WHERE owner_key=? ORDER BY id DESC",
        (owner_key,)
    ).fetchall()
    c.close()
    return [dict(r) for r in rows]

def add_file_record(bot_id, filename, size, uploaded_by, owner_key, file_type, local_path):
    c = db()
    c.execute(
        "INSERT INTO uploaded_files(bot_id,filename,file_size,uploaded_by,owner_key,file_type,local_path) "
        "VALUES(?,?,?,?,?,?,?)",
        (bot_id, filename, size, uploaded_by, owner_key, file_type, local_path)
    )
    c.commit(); c.close()

def set_file_status(bot_id, status, notes=""):
    c = db()
    c.execute("UPDATE uploaded_files SET status=?, notes=? WHERE bot_id=?", (status, notes, bot_id))
    c.commit(); c.close()

def delete_file_record(bot_id):
    c = db()
    c.execute("DELETE FROM uploaded_files WHERE bot_id=?", (bot_id,))
    c.commit(); c.close()

def get_file_by_bot(bot_id):
    c = db()
    r = c.execute("SELECT * FROM uploaded_files WHERE bot_id=?", (bot_id,)).fetchone()
    c.close()
    return dict(r) if r else None

# ===================== FIREBASE REST SYNC =====================
def _fb_put(path, value):
    if not FIREBASE_DB_URL:
        return
    try:
        requests.put(f"{FIREBASE_DB_URL}/{path}.json", json=value, timeout=8)
    except Exception:
        pass

def _fb_patch(path, value):
    if not FIREBASE_DB_URL:
        return
    try:
        requests.patch(f"{FIREBASE_DB_URL}/{path}.json", json=value, timeout=8)
    except Exception:
        pass

def _fb_get(path):
    if not FIREBASE_DB_URL:
        return None
    try:
        r = requests.get(f"{FIREBASE_DB_URL}/{path}.json", timeout=8)
        return r.json()
    except Exception:
        return None

def _fb_delete(path):
    if not FIREBASE_DB_URL:
        return
    try:
        requests.delete(f"{FIREBASE_DB_URL}/{path}.json", timeout=8)
    except Exception:
        pass

# ===================== KEY HELPERS =====================
def _gen_key():
    parts = [secrets.token_hex(2).upper() for _ in range(4)]
    return "SR-" + "-".join(parts)

def create_key(note="", max_uses=1, expires_days=None):
    k = _gen_key()
    expires_at = None
    if expires_days:
        expires_at = datetime.now(timezone.utc).timestamp() + expires_days * 86400
    c = db()
    c.execute(
        "INSERT INTO upload_keys(key_text, status, expires_at, max_uses, note) VALUES(?,?,?,?,?)",
        (k, "active", expires_at, max_uses, note)
    )
    c.commit(); c.close()
    if USE_FIREBASE:
        _fb_put(f"keys/{k}", {"status": "active", "max_uses": max_uses, "uses": 0, "note": note})
    return k

def list_keys():
    c = db()
    rows = c.execute("SELECT * FROM upload_keys ORDER BY id DESC").fetchall()
    c.close()
    return [dict(r) for r in rows]

def validate_key(key_text):
    c = db()
    r = c.execute("SELECT * FROM upload_keys WHERE key_text=?", (key_text,)).fetchone()
    c.close()
    if not r:
        return False, "Invalid key"
    if r["status"] != "active":
        return False, f"Key {r['status']}"
    if r["expires_at"] and time.time() > r["expires_at"]:
        return False, "Key expired"
    if (r["uses"] or 0) >= (r["max_uses"] or 1):
        return False, "Key limit reached"
    return True, dict(r)

def use_key(key_text, by="anon"):
    c = db()
    r = c.execute("SELECT * FROM upload_keys WHERE key_text=?", (key_text,)).fetchone()
    if r:
        uses = (r["uses"] or 0) + 1
        c.execute(
            "UPDATE upload_keys SET uses=?, used_by=?, used_at=CURRENT_TIMESTAMP WHERE key_text=?",
            (uses, by, key_text)
        )
        if uses >= (r["max_uses"] or 1):
            c.execute("UPDATE upload_keys SET status='used' WHERE key_text=?", (key_text,))
        c.commit()
    c.close()
    if USE_FIREBASE:
        _fb_patch(f"keys/{key_text}", {"uses": uses, "used_by": by})

def set_key_status(key_text, status):
    c = db()
    c.execute("UPDATE upload_keys SET status=? WHERE key_text=?", (status, key_text))
    c.commit(); c.close()
    if USE_FIREBASE:
        _fb_put(f"keys/{key_text}/status", status)

def delete_key(key_text):
    c = db()
    c.execute("DELETE FROM upload_keys WHERE key_text=?", (key_text,))
    c.commit(); c.close()
    if USE_FIREBASE:
        _fb_delete(f"keys/{key_text}")

# ===================== AUTH =====================
def _admin_authed():
    return session.get("auth") is True and session.get("user") == ADMIN_USER

def _key_still_valid():
    k = session.get("key_text")
    if not k:
        return False
    ok, _ = validate_key(k)
    return ok

def login_required(f):
    @wraps(f)
    def wrapper(*a, **kw):
        if not _admin_authed():
            return redirect(url_for("login", next=request.path))
        return f(*a, **kw)
    return wrapper

def site_authed(f):
    @wraps(f)
    def wrapper(*a, **kw):
        if _admin_authed():
            return f(*a, **kw)
        if get_setting("key_gate", "1") == "1":
            if not session.get("key_ok") or not _key_still_valid():
                session.pop("key_ok", None)
                return jsonify({"status": "error", "message": "Key invalid/blocked"}), 403
        return f(*a, **kw)
    return wrapper

# ===================== AUTO-INSTALL =====================
PKG_MAP = {
    "telegram": "python-telegram-bot", "telebot": "pyTelegramBotAPI",
    "pyrogram": "pyrogram", "aiogram": "aiogram", "requests": "requests",
    "bs4": "beautifulsoup4", "aiohttp": "aiohttp", "motor": "motor",
    "pymongo": "pymongo", "yt_dlp": "yt-dlp", "PIL": "Pillow",
    "openai": "openai", "gtts": "gtts", "psutil": "psutil",
    "httpx": "httpx", "flask": "flask", "qrcode": "qrcode[pil]",
    "dotenv": "python-dotenv", "telethon": "telethon",
    "cryptography": "cryptography", "Crypto": "pycryptodome",
    "cv2": "opencv-python-headless", "numpy": "numpy", "pandas": "pandas",
    "uvicorn": "uvicorn", "fastapi": "fastapi", "wget": "wget",
    "sqlalchemy": "SQLAlchemy", "redis": "redis", "paramiko": "paramiko",
    "colorama": "colorama", "pytz": "pytz", "dateutil": "python-dateutil",
    "magic": "python-magic", "rarfile": "rarfile", "json5": "json5",
    "emoji": "emoji", "faker": "Faker", "pydantic": "pydantic",
    "jwt": "PyJWT", "bcrypt": "bcrypt", "jinja2": "Jinja2",
    "markdown": "Markdown", "discord": "discord.py", "selenium": "selenium",
    "playwright": "playwright", "cloudscraper": "cloudscraper",
    "pyfiglet": "pyfiglet", "requests_html": "requests-html",
}

MISSING_RE = re.compile(r"No module named ['\"]([^'\"]+)['\"]")
_PIP_LOCK = threading.Lock()
_PIP_INSTALLED = False

def _ensure_pip():
    global _PIP_INSTALLED
    with _PIP_LOCK:
        if _PIP_INSTALLED:
            return
        try:
            subprocess.run([sys.executable, "-m", "pip", "install", "--upgrade", "pip"],
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=120)
        except Exception:
            pass
        _PIP_INSTALLED = True

def _pip_install(pkgs, log_fn):
    if not pkgs:
        return
    _ensure_pip()
    log_fn(f"Installing: {', '.join(pkgs)}...")
    try:
        subprocess.run([sys.executable, "-m", "pip", "install", "--prefer-binary", "--quiet"] + pkgs,
                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=300)
    except Exception as e:
        log_fn(f"pip fail: {e}")

def _scan_imports(code):
    mods = set()
    for m in re.finditer(r"^\s*(?:from\s+([a-zA-Z0-9_\.]+)\s+import|import\s+([a-zA-Z0-9_\.]+))", code, re.M):
        mod = m.group(1) or m.group(2)
        if mod:
            mods.add(mod.split(".")[0])
    return mods

# ===================== RUNNER =====================
def _safe_name(name):
    name = os.path.basename(name or "upload")
    name = re.sub(r"[^\w\-.]", "_", name)
    return name or "upload"

def _run_bot_thread(bot_id, bot_dir, filename, file_type, retry=0, max_retries=8):
    def log(msg):
        BOT_LOGS.setdefault(bot_id, []).append(msg)
        if len(BOT_LOGS[bot_id]) > 800:
            BOT_LOGS[bot_id] = BOT_LOGS[bot_id][-600:]

    log(f"[{filename}] runtime init...")
    try:
        with REGISTRY_LOCK:
            old = BOT_REGISTRY.get(bot_id, {}).get("process")
        if old and old.poll() is None:
            try: old.terminate(); old.wait(timeout=2)
            except Exception:
                try: old.kill()
                except Exception: pass

        target_dir = bot_dir
        if filename.lower().endswith(".zip"):
            log("Extracting ZIP...")
            zip_path = os.path.join(bot_dir, filename)
            extract_dir = os.path.join(bot_dir, "extracted_" + bot_id)
            os.makedirs(extract_dir, exist_ok=True)
            try:
                with zipfile.ZipFile(zip_path, "r") as zf:
                    zf.extractall(extract_dir)
            except Exception as e:
                log(f"ZIP extract fail: {e}")
                set_file_status(bot_id, "error", "zip fail")
                return
            target_dir = extract_dir
            files = os.listdir(target_dir)
            py = "main.py" if "main.py" in files else next((f for f in files if f.endswith(".py")), None)
            php = "index.php" if "index.php" in files else next((f for f in files if f.endswith(".php")), None)
            js = "server.js" if "server.js" in files else next((f for f in files if f.endswith(".js")), None)
            if py: filename, file_type = py, "py"
            elif php: filename, file_type = php, "php"
            elif js: filename, file_type = js, "js"
            else:
                log("No runnable file in ZIP")
                set_file_status(bot_id, "error", "no runnable")
                return

        file_path = os.path.join(target_dir, filename)
        if not os.path.exists(file_path):
            log(f"Error: {filename} missing")
            set_file_status(bot_id, "error", "missing")
            return

        # PYTHON
        if file_type == "py":
            with open(file_path, "r", encoding="utf-8", errors="ignore") as f:
                code = f.read()
            req = os.path.join(target_dir, "requirements.txt")
            if os.path.exists(req):
                log("Installing requirements.txt...")
                try:
                    subprocess.run([sys.executable, "-m", "pip", "install", "-r", req, "--prefer-binary", "--quiet"],
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=300)
                except Exception as e:
                    log(f"req warn: {e}")
            mods = _scan_imports(code)
            to_install = list(dict.fromkeys([PKG_MAP[m] for m in mods if m in PKG_MAP]))
            if to_install:
                _pip_install(to_install, log)
            log(f"Launching Python {filename}...")
            proc = subprocess.Popen([sys.executable, "-u", file_path], cwd=target_dir,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
        # PHP
        elif file_type == "php":
            php_bin = shutil.which("php")
            if not php_bin:
                log("PHP binary not found. Install php-cli.")
                set_file_status(bot_id, "error", "php missing")
                return
            port = 8100 + (abs(hash(bot_id)) % 800)
            log(f"Launching PHP server on port {port}...")
            proc = subprocess.Popen([php_bin, "-S", f"0.0.0.0:{port}", "-t", target_dir],
                                    cwd=target_dir, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
        # JS
        elif file_type == "js":
            node_bin = shutil.which("node")
            if not node_bin:
                log("Node binary not found. Install node.")
                set_file_status(bot_id, "error", "node missing")
                return
            log(f"Launching Node {filename}...")
            proc = subprocess.Popen([node_bin, file_path], cwd=target_dir,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
        else:
            log(f"Unsupported type: {file_type}")
            set_file_status(bot_id, "error", "unsupported")
            return

        with REGISTRY_LOCK:
            BOT_REGISTRY[bot_id]["process"] = proc
            BOT_REGISTRY[bot_id]["status"] = "running"
        set_file_status(bot_id, "live", "running")

        missing_mod = None
        for line in proc.stdout:
            line = line.rstrip()
            if not line:
                continue
            log(line)
            m = MISSING_RE.search(line)
            if m:
                missing_mod = m.group(1).split(".")[0]

        rc = proc.wait()
        log(f"Process exited with code {rc}")

        if missing_mod and file_type == "py" and retry < max_retries:
            pkg = PKG_MAP.get(missing_mod, missing_mod)
            log(f"Missing '{missing_mod}' → installing '{pkg}'...")
            _pip_install([pkg], log)
            log(f"Restarting (retry {retry + 1}/{max_retries})...")
            return _run_bot_thread(bot_id, target_dir, filename, file_type, retry + 1, max_retries)

        set_file_status(bot_id, "stopped" if rc != 0 else "live", f"exit {rc}")
        with REGISTRY_LOCK:
            BOT_REGISTRY[bot_id]["status"] = "stopped"
    except Exception as e:
        log(f"Runner error: {e}")
        set_file_status(bot_id, "error", str(e)[:200])
        with REGISTRY_LOCK:
            info = BOT_REGISTRY.get(bot_id)
            if info: info["status"] = "stopped"
    finally:
        with REGISTRY_LOCK:
            info = BOT_REGISTRY.get(bot_id)
            if info and info.get("process") and info["process"].poll() is not None:
                info["status"] = "stopped"

# ===================== SELF PING =====================
def _self_ping_loop():
    time.sleep(15)
    while True:
        try:
            if SELF_URL:
                requests.get(f"{SELF_URL.rstrip('/')}/health", timeout=10)
        except Exception:
            pass
        time.sleep(600)

if ENABLE_SELF_PING:
    threading.Thread(target=_self_ping_loop, daemon=True).start()

# ===================== FLASK =====================
app = Flask(__name__)
app.secret_key = SECRET_KEY
app.config["MAX_CONTENT_LENGTH"] = 100 * 1024 * 1024

# ---- Templates (condensed, matching Frosted Video Glass design) ----
BASE_CSS = """<style>
*{margin:0;padding:0;box-sizing:border-box;-webkit-tap-highlight-color:transparent}
:root{--cyan:#38bdf8;--amber:#fbbf24;--mint:#34d399;--rose:#fb7185;--lilac:#c084fc;--ink:#fff;--dim:#cbd5e1;--card:rgba(5,9,18,.18);--rim:rgba(255,255,255,.28)}
html,body{height:100%}
body{font-family:'Plus Jakarta Sans',system-ui,sans-serif;background:#02040a;color:var(--ink);overflow-x:hidden;padding:22px 12px 90px}
a{color:var(--cyan);text-decoration:none}
.bg{position:fixed;inset:0;z-index:-3;overflow:hidden;background:#02040a}
.bg video,.bg img{width:100%;height:100%;object-fit:cover;object-position:center;display:block;filter:contrast(1.08) saturate(1.15) brightness(.96)}
.bg-vignette{position:fixed;inset:0;z-index:-2;pointer-events:none;background:linear-gradient(180deg,rgba(2,4,10,.35),rgba(2,4,10,0) 14%,rgba(2,4,10,0) 86%,rgba(2,4,10,.5))}
.wrap{max-width:580px;margin:0 auto;display:flex;flex-direction:column;gap:26px}
.sec{font-family:'Sora',sans-serif;font-size:.62rem;font-weight:800;letter-spacing:5px;color:#fff;text-transform:uppercase;text-align:center;display:flex;align-items:center;gap:12px;text-shadow:0 2px 10px rgba(0,0,0,.95)}
.sec::before,.sec::after{content:'';flex:1;height:1px;background:linear-gradient(90deg,transparent,rgba(255,255,255,.55),transparent)}
.card{background:var(--card);border:1.5px solid var(--rim);border-radius:20px;backdrop-filter:blur(3px) saturate(130%);-webkit-backdrop-filter:blur(3px) saturate(130%);box-shadow:0 20px 60px rgba(0,0,0,.60),inset 0 1.5px 0 rgba(255,255,255,.45),inset 0 -1px 0 rgba(0,0,0,.35);position:relative;overflow:hidden}
.card::after{content:'';position:absolute;inset:0;pointer-events:none;background:linear-gradient(155deg,rgba(255,255,255,.12) 0%,rgba(255,255,255,0) 24%,rgba(255,255,255,0) 78%,rgba(56,189,248,.06) 100%)}
.login{max-width:420px;margin:0 auto;padding:34px 26px 26px;text-align:center;width:100%}
.logo{width:94px;height:94px;margin:0 auto 16px;border-radius:22px;padding:3px;background:linear-gradient(135deg,var(--cyan),#fff 50%,var(--amber));box-shadow:0 0 32px rgba(56,189,248,.75),0 0 60px rgba(251,191,36,.35)}
.logo img{width:100%;height:100%;border-radius:19px;object-fit:cover;display:block;border:2px solid #02040a}
.title{font-family:'Sora',sans-serif;font-size:1.5rem;font-weight:800;letter-spacing:3px;color:#fff;text-shadow:0 2px 16px rgba(0,0,0,.95)}
.title span{background:linear-gradient(90deg,var(--cyan),var(--amber));-webkit-background-clip:text;background-clip:text;color:transparent;filter:drop-shadow(0 0 10px rgba(56,189,248,.6))}
.sub{font-family:'JetBrains Mono',monospace;font-size:.62rem;letter-spacing:4.5px;text-transform:uppercase;color:#fde68a;margin:6px 0 22px;font-weight:700;text-shadow:0 2px 10px rgba(0,0,0,.9)}
.tabs{display:grid;grid-template-columns:1fr 1fr;gap:4px;background:rgba(0,0,0,.25);border:1.5px solid var(--rim);border-radius:14px;padding:4px;margin-bottom:16px;box-shadow:inset 0 1px 0 rgba(255,255,255,.25)}
.tab{padding:11px 8px;border-radius:10px;border:1.5px solid transparent;background:transparent;color:#e2e8f0;font-family:'Sora',sans-serif;font-size:.66rem;font-weight:800;letter-spacing:1.2px;text-transform:uppercase;cursor:pointer;transition:.2s;text-shadow:0 1px 6px rgba(0,0,0,.8)}
.tab.active{background:rgba(56,189,248,.24);border-color:rgba(56,189,248,.75);color:#fff;box-shadow:0 0 22px rgba(56,189,248,.55),inset 0 1px 0 rgba(255,255,255,.45)}
.fg{text-align:left;margin-bottom:14px}
.fg label{display:block;font-family:'JetBrains Mono',monospace;font-size:.6rem;font-weight:700;letter-spacing:2px;text-transform:uppercase;color:#f1f5f9;margin-bottom:7px;text-shadow:0 1px 8px rgba(0,0,0,.95)}
.input{width:100%;padding:14px 15px;border-radius:12px;border:1.5px solid var(--rim);background:rgba(0,0,0,.28);color:#fff;font-family:'JetBrains Mono',monospace;font-size:.86rem;outline:none;transition:.22s;box-shadow:inset 0 1px 0 rgba(255,255,255,.25),0 4px 14px rgba(0,0,0,.4);text-shadow:0 1px 4px rgba(0,0,0,.6)}
.input::placeholder{color:rgba(255,255,255,.45)}
.input:focus{border-color:var(--cyan);background:rgba(0,0,0,.38);box-shadow:0 0 0 3px rgba(56,189,248,.25),0 0 28px rgba(56,189,248,.5),inset 0 1px 0 rgba(255,255,255,.35)}
.btn{display:inline-flex;align-items:center;justify-content:center;gap:8px;padding:14px 22px;border-radius:13px;cursor:pointer;font-family:'Sora',sans-serif;font-size:.74rem;font-weight:800;letter-spacing:1.8px;text-transform:uppercase;transition:.22s;position:relative;overflow:hidden;background:rgba(255,255,255,.10);border:1.5px solid var(--rim);color:#fff;backdrop-filter:blur(4px);box-shadow:0 6px 20px rgba(0,0,0,.5),inset 0 1.5px 0 rgba(255,255,255,.5),inset 0 -1px 0 rgba(0,0,0,.35);text-shadow:0 1px 6px rgba(0,0,0,.85)}
.btn:hover{background:rgba(255,255,255,.18);transform:translateY(-1px);box-shadow:0 10px 28px rgba(0,0,0,.6),inset 0 1.5px 0 rgba(255,255,255,.65)}
.btn:active{transform:scale(.97)}
.btn.blue{border-color:rgba(56,189,248,.75);box-shadow:0 0 24px rgba(56,189,248,.55),0 6px 20px rgba(0,0,0,.5),inset 0 1.5px 0 rgba(255,255,255,.5);text-shadow:0 0 12px rgba(56,189,248,.85)}
.btn.amber{border-color:rgba(251,191,36,.75);box-shadow:0 0 24px rgba(251,191,36,.55),0 6px 20px rgba(0,0,0,.5),inset 0 1.5px 0 rgba(255,255,255,.5);text-shadow:0 0 12px rgba(251,191,36,.85)}
.foot{margin-top:20px;font-family:'JetBrains Mono',monospace;font-size:.6rem;letter-spacing:1.5px;color:#e2e8f0;text-shadow:0 1px 8px rgba(0,0,0,.95)}
.hdr{padding:15px 17px;display:flex;align-items:center;justify-content:space-between;border-bottom:1px solid rgba(255,255,255,.16);background:rgba(0,0,0,.28)}
.brand{display:flex;align-items:center;gap:12px}
.bico{width:44px;height:44px;border-radius:12px;padding:2px;background:linear-gradient(135deg,var(--cyan),var(--amber));box-shadow:0 0 18px rgba(56,189,248,.6)}
.bico img{width:100%;height:100%;border-radius:10px;object-fit:cover;display:block;border:1px solid #02040a}
.bname{font-family:'Sora',sans-serif;font-size:.92rem;font-weight:800;letter-spacing:1.5px;text-shadow:0 1px 8px rgba(0,0,0,.9)}
.bname span{color:var(--cyan)}
.bdesc{font-family:'JetBrains Mono',monospace;font-size:.52rem;letter-spacing:2.2px;color:#fde68a;text-transform:uppercase;margin-top:3px;font-weight:700;text-shadow:0 1px 6px rgba(0,0,0,.9)}
.top-btns{display:flex;gap:7px}
.ico-btn{width:38px;height:38px;border-radius:11px;border:1.5px solid var(--rim);background:rgba(255,255,255,.10);color:#fff;display:grid;place-items:center;font-size:.95rem;cursor:pointer;text-decoration:none;transition:.18s;box-shadow:inset 0 1px 0 rgba(255,255,255,.4),0 4px 12px rgba(0,0,0,.4)}
.ico-btn:hover{border-color:var(--cyan);color:var(--cyan);box-shadow:0 0 20px rgba(56,189,248,.65);background:rgba(56,189,248,.22)}
.body{padding:17px;display:flex;flex-direction:column;gap:14px}
.bento{display:grid;grid-template-columns:repeat(4,1fr);gap:8px}
.stat{background:rgba(0,0,0,.28);border:1.5px solid var(--rim);border-radius:14px;padding:13px 8px;text-align:center;position:relative;overflow:hidden;box-shadow:inset 0 1px 0 rgba(255,255,255,.3),0 4px 14px rgba(0,0,0,.4)}
.stat::before{content:'';position:absolute;top:0;left:0;right:0;height:2px;background:var(--cyan);box-shadow:0 0 14px var(--cyan)}
.stat.live::before{background:var(--mint);box-shadow:0 0 14px var(--mint)}
.stat.off::before{background:var(--rose);box-shadow:0 0 14px var(--rose)}
.stat.key::before{background:var(--amber);box-shadow:0 0 14px var(--amber)}
.stat-l{font-family:'JetBrains Mono',monospace;font-size:.52rem;letter-spacing:1.5px;text-transform:uppercase;color:#f1f5f9;margin-bottom:5px;text-shadow:0 1px 6px rgba(0,0,0,.9)}
.stat-n{font-family:'Sora',sans-serif;font-size:1.34rem;font-weight:800;color:var(--cyan);text-shadow:0 0 18px rgba(56,189,248,.8),0 1px 6px rgba(0,0,0,.8)}
.stat.live .stat-n{color:var(--mint);text-shadow:0 0 18px rgba(52,211,153,.8)}
.stat.off .stat-n{color:var(--rose);text-shadow:0 0 18px rgba(251,113,133,.8)}
.stat.key .stat-n{color:var(--amber);text-shadow:0 0 18px rgba(251,191,36,.8)}
.box{background:rgba(0,0,0,.25);border:1.5px solid var(--rim);border-radius:15px;overflow:hidden;box-shadow:inset 0 1px 0 rgba(255,255,255,.25),0 4px 14px rgba(0,0,0,.4)}
.box-hd{padding:11px 15px;font-family:'Sora',sans-serif;font-size:.7rem;font-weight:800;letter-spacing:1.8px;text-transform:uppercase;color:#fff;border-bottom:1px solid rgba(255,255,255,.16);background:rgba(255,255,255,.05);display:flex;align-items:center;justify-content:space-between;text-shadow:0 1px 6px rgba(0,0,0,.85)}
.up-grid{display:grid;grid-template-columns:repeat(4,1fr);gap:8px;padding:12px}
.drop{border:1.5px solid rgba(56,189,248,.75);border-radius:12px;padding:16px 4px;text-align:center;cursor:pointer;background:rgba(56,189,248,.14);transition:.2s;box-shadow:0 6px 18px rgba(0,0,0,.45),inset 0 1.5px 0 rgba(255,255,255,.4),0 0 16px rgba(56,189,248,.3)}
.drop:hover{background:rgba(56,189,248,.26);transform:translateY(-1px);box-shadow:0 0 26px rgba(56,189,248,.7),inset 0 1.5px 0 rgba(255,255,255,.5)}
.drop.zip{border-color:rgba(251,191,36,.75);background:rgba(251,191,36,.14)}
.drop.php{border-color:rgba(192,132,252,.75);background:rgba(192,132,252,.14)}
.drop.js{border-color:rgba(253,224,71,.75);background:rgba(253,224,71,.14)}
.drop-ico{font-size:22px;margin-bottom:4px}
.drop-txt{font-family:'Sora',sans-serif;font-size:.58rem;font-weight:800;letter-spacing:1px;color:#fff;text-shadow:0 1px 5px rgba(0,0,0,.85)}
.bot{padding:13px 15px;border-bottom:1px solid rgba(255,255,255,.14);display:flex;flex-direction:column;gap:10px}
.bot:last-child{border-bottom:none}
.bot-top{display:flex;align-items:center;justify-content:space-between;gap:10px}
.bot-left{display:flex;align-items:center;gap:10px}
.bava{width:36px;height:36px;border-radius:10px;background:rgba(56,189,248,.2);border:1.5px solid rgba(56,189,248,.75);display:grid;place-items:center;font-family:'Sora',sans-serif;font-weight:800;color:#fff;box-shadow:inset 0 1px 0 rgba(255,255,255,.4),0 0 14px rgba(56,189,248,.4);text-shadow:0 1px 5px rgba(0,0,0,.8)}
.bava.php{background:rgba(192,132,252,.2);border-color:rgba(192,132,252,.75)}
.bava.js{background:rgba(253,224,71,.2);border-color:rgba(253,224,71,.75)}
.bfile{font-family:'JetBrains Mono',monospace;font-size:.76rem;font-weight:600;color:#fff;text-shadow:0 1px 5px rgba(0,0,0,.85)}
.spill{font-family:'JetBrains Mono',monospace;font-size:.52rem;font-weight:800;padding:4px 9px;border-radius:7px;text-transform:uppercase;letter-spacing:1px;text-shadow:0 1px 5px rgba(0,0,0,.8)}
.spill.run{background:rgba(52,211,153,.2);color:#6ee7b7;border:1.5px solid rgba(52,211,153,.75)}
.spill.stop{background:rgba(251,113,133,.2);color:#fda4af;border:1.5px solid rgba(251,113,133,.75)}
.bacts{display:grid;grid-template-columns:repeat(4,1fr);gap:6px}
.bact{padding:9px 4px;border-radius:9px;font-family:'JetBrains Mono',monospace;font-size:.58rem;font-weight:800;text-transform:uppercase;letter-spacing:.5px;cursor:pointer;background:rgba(255,255,255,.10);border:1.5px solid var(--rim);color:#fff;transition:.15s;box-shadow:inset 0 1px 0 rgba(255,255,255,.4),0 4px 12px rgba(0,0,0,.4);text-shadow:0 1px 5px rgba(0,0,0,.85)}
.bact:hover{background:rgba(255,255,255,.2);transform:translateY(-1px)}
.bact.start{color:#6ee7b7;border-color:rgba(52,211,153,.75)}
.bact.stop{color:#fde68a;border-color:rgba(251,191,36,.75)}
.bact.logs{color:#7dd3fc;border-color:rgba(56,189,248,.75)}
.bact.del{color:#fda4af;border-color:rgba(251,113,133,.75)}
.terminal{background:rgba(2,5,12,.78);border:1.5px solid var(--rim);border-radius:15px;overflow:hidden}
.term-hd{padding:10px 14px;background:rgba(255,255,255,.06);border-bottom:1px solid rgba(255,255,255,.16);display:flex;justify-content:space-between;align-items:center;font-family:'JetBrains Mono',monospace;font-size:.66rem;color:#7dd3fc}
.term-body{padding:13px;font-family:'JetBrains Mono',monospace;font-size:.68rem;line-height:1.7;color:#e2e8f0;height:160px;overflow-y:auto}
.term-body .ok{color:#6ee7b7}.term-body .info{color:#7dd3fc}.term-body .warn{color:#fde68a}.term-body .err{color:#fda4af}
.adm-hd{padding:16px;border-bottom:1px solid rgba(255,255,255,.16);display:flex;justify-content:space-between;align-items:center;background:rgba(0,0,0,.28)}
.adm-title{font-family:'Sora',sans-serif;font-size:.96rem;font-weight:800;letter-spacing:2px;text-shadow:0 1px 8px rgba(0,0,0,.9)}
.adm-title span{color:var(--amber);text-shadow:0 0 16px rgba(251,191,36,.75)}
.adm-body{padding:16px;display:flex;flex-direction:column;gap:14px}
.kgen-form{display:grid;grid-template-columns:2fr 1fr auto;gap:8px}
@media(max-width:520px){.kgen-form{grid-template-columns:1fr 1fr}.kgen-form .input:first-child{grid-column:span 2}}
.key-row{display:flex;align-items:center;justify-content:space-between;gap:10px;padding:12px 13px;border:1.5px solid var(--rim);border-radius:12px;background:rgba(0,0,0,.25);margin-bottom:8px;flex-wrap:wrap;box-shadow:inset 0 1px 0 rgba(255,255,255,.3)}
.key-row:last-child{margin-bottom:0}
.k-code{font-family:'JetBrains Mono',monospace;font-size:.78rem;color:#7dd3fc;font-weight:700;letter-spacing:1px;word-break:break-all}
.k-code.used{color:#94a3b8}.k-code.blocked{color:#fda4af}
.k-meta{font-size:.58rem;color:#e2e8f0;font-family:'JetBrains Mono',monospace;margin-top:4px}
.k-actions{display:flex;gap:6px}
.mini{padding:6px 10px;border-radius:8px;font-family:'JetBrains Mono',monospace;font-size:.6rem;font-weight:800;text-transform:uppercase;letter-spacing:.6px;cursor:pointer;background:rgba(255,255,255,.10);border:1.5px solid var(--rim);color:#fff;transition:.15s;box-shadow:inset 0 1px 0 rgba(255,255,255,.4)}
.mini:hover{background:rgba(255,255,255,.2)}
.mini.copy{color:#7dd3fc;border-color:rgba(56,189,248,.75)}
.mini.block{color:#fde68a;border-color:rgba(251,191,36,.75)}
.mini.del{color:#fda4af;border-color:rgba(251,113,133,.75)}
.tog-row{display:flex;align-items:center;justify-content:space-between;padding:13px;border:1.5px solid var(--rim);border-radius:12px;background:rgba(0,0,0,.25)}
.tog-lbl{font-family:'JetBrains Mono',monospace;font-size:.68rem;color:#fff}
.tog-lbl small{display:block;font-size:.54rem;color:#e2e8f0;margin-top:3px}
.tog{position:relative;width:50px;height:27px;flex-shrink:0}
.tog input{opacity:0;width:0;height:0}
.tog .sl{position:absolute;inset:0;border-radius:27px;background:rgba(251,113,133,.28);border:1.5px solid rgba(251,113,133,.75);cursor:pointer;transition:.3s}
.tog .sl::before{content:'';position:absolute;width:19px;height:19px;left:3px;top:3px;border-radius:50%;background:var(--rose);box-shadow:0 0 12px var(--rose);transition:.3s}
.tog input:checked+.sl{background:rgba(52,211,153,.28);border-color:rgba(52,211,153,.75)}
.tog input:checked+.sl::before{transform:translateX(23px);background:var(--mint);box-shadow:0 0 12px var(--mint)}
.ftable{width:100%;border-collapse:collapse;font-size:.72rem}
.ftable th{padding:10px 8px;text-align:left;color:#7dd3fc;font-family:'JetBrains Mono',monospace;font-size:.6rem;letter-spacing:1px;text-transform:uppercase;border-bottom:1px solid rgba(255,255,255,.18)}
.ftable td{padding:10px 8px;border-bottom:1px solid rgba(255,255,255,.09);color:#fff}
.badge-c{font-family:'JetBrains Mono',monospace;font-size:.52rem;font-weight:800;padding:4px 8px;border-radius:7px;text-transform:uppercase;letter-spacing:.8px}
.badge-c.live{background:rgba(52,211,153,.2);color:#6ee7b7;border:1.5px solid rgba(52,211,153,.75)}
.badge-c.pend{background:rgba(251,191,36,.2);color:#fde68a;border:1.5px solid rgba(251,191,36,.75)}
.badge-c.err{background:rgba(251,113,133,.2);color:#fda4af;border:1.5px solid rgba(251,113,133,.75)}
.cloud-grid{display:grid;grid-template-columns:1fr 1fr;gap:10px}
.cloud-card{padding:13px;border:1.5px solid rgba(52,211,153,.75);border-radius:12px;background:rgba(52,211,153,.1)}
.cloud-card.blue{background:rgba(56,189,248,.1);border-color:rgba(56,189,248,.75)}
.cloud-t{font-family:'JetBrains Mono',monospace;font-size:.56rem;letter-spacing:1px;color:#6ee7b7;text-transform:uppercase;margin-bottom:6px;font-weight:800}
.cloud-card.blue .cloud-t{color:#7dd3fc}
.cloud-v{font-family:'Sora',sans-serif;font-size:.86rem;font-weight:700;color:#fff}
.cloud-m{font-size:.56rem;color:#e2e8f0;font-family:'JetBrains Mono',monospace;margin-top:4px}
.brand-grid{display:grid;grid-template-columns:1fr 1fr;gap:10px}
.brand-grid .full{grid-column:span 2}
.flash{padding:12px;border-radius:11px;margin-bottom:12px;background:rgba(52,211,153,.15);border:1.5px solid rgba(52,211,153,.75);color:#6ee7b7;font-size:.82rem;font-weight:600}
.flash.err{background:rgba(251,113,133,.15);border-color:rgba(251,113,133,.75);color:#fda4af}
</style>"""

LOGIN_HTML = BASE_CSS + """
<!DOCTYPE html><html><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Access · SIR ROLEX</title>
<link href="https://fonts.googleapis.com/css2?family=Sora:wght@600;700;800&family=Plus+Jakarta+Sans:wght@400;500;600;700;800&family=JetBrains+Mono:wght@400;600;700&display=swap" rel="stylesheet">
</head><body>
<div class="bg">
  {% if bg_video %}<video autoplay muted loop playsinline preload="auto" poster="{{ bg_image }}"><source src="{{ bg_video }}" type="video/mp4"></video>
  {% else %}<img src="{{ bg_image }}" alt="bg">{% endif %}
</div>
<div class="bg-vignette"></div>
<div class="wrap">
  <div class="sec">01 · Access</div>
  <div class="login card">
    <div class="logo"><img src="{{ logo }}" alt="logo"></div>
    <div class="title">SIR <span>ROLEX</span></div>
    <div class="sub">Bot Hosting</div>
    {% if error %}<div class="flash err">❌ {{ error }}</div>{% endif %}
    <div class="tabs">
      <button type="button" class="tab active" id="tK" onclick="sw('k',event)">🔑 Key</button>
      <button type="button" class="tab" id="tA" onclick="sw('a',event)">🔒 Console</button>
    </div>
    <div id="pK">
      <form method="POST" action="/unlock-key">
        <div class="fg"><label>Access Key</label><input class="input" name="key_text" autocomplete="off" required autofocus></div>
        <button class="btn blue" style="width:100%">⚡ Unlock Host</button>
      </form>
    </div>
    <div id="pA" style="display:none">
      <form method="POST" action="/login">
        <div class="fg"><label>Operator</label><input class="input" name="username" autocomplete="off" required></div>
        <div class="fg"><label>Passphrase</label><input class="input" name="password" type="password" autocomplete="off" required></div>
        <button class="btn blue" style="width:100%">⚜ Enter Console</button>
      </form>
    </div>
    <div class="foot">TG <a href="https://t.me/{{ tg[1:] }}" target="_blank">{{ tg }}</a> · <a href="https://{{ site }}" target="_blank">{{ site }}</a></div>
  </div>
</div>
<script>
function sw(n,ev){
  document.querySelectorAll('.tab').forEach(t=>t.classList.remove('active'));
  ev.target.classList.add('active');
  document.getElementById('pK').style.display = n==='k'?'block':'none';
  document.getElementById('pA').style.display = n==='a'?'block':'none';
}
</script></body></html>"""

INDEX_HTML = BASE_CSS + """
<!DOCTYPE html><html><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{{ title }}</title>
<link href="https://fonts.googleapis.com/css2?family=Sora:wght@600;700;800&family=Plus+Jakarta+Sans:wght@400;500;600;700;800&family=JetBrains+Mono:wght@400;600;700&display=swap" rel="stylesheet">
</head><body>
<div class="bg">
  {% if bg_video %}<video autoplay muted loop playsinline preload="auto" poster="{{ bg_image }}"><source src="{{ bg_video }}" type="video/mp4"></video>
  {% else %}<img src="{{ bg_image }}" alt="bg">{% endif %}
</div>
<div class="bg-vignette"></div>
<div class="wrap">
  <div class="sec">02 · Host Panel</div>
  <div class="card">
    <div class="hdr">
      <div class="brand">
        <div class="bico"><img src="{{ logo }}" alt=""></div>
        <div>
          <div class="bname">SIR <span>ROLEX</span></div>
          <div class="bdesc">Royal Cluster</div>
        </div>
      </div>
      <div class="top-btns">
        <a class="ico-btn" href="/admin">⚙</a>
        <a class="ico-btn" href="/logout">⏻</a>
      </div>
    </div>
    <div class="body">
      <div class="bento">
        <div class="stat"><div class="stat-l">Total</div><div class="stat-n" id="sTotal">0</div></div>
        <div class="stat live"><div class="stat-l">Live</div><div class="stat-n" id="sLive">0</div></div>
        <div class="stat off"><div class="stat-l">Off</div><div class="stat-n" id="sOff">0</div></div>
        <div class="stat key"><div class="stat-l">Files</div><div class="stat-n" id="sFiles">0</div></div>
      </div>
      <div class="box">
        <div class="box-hd">⚜ Deployment</div>
        <div class="up-grid">
          <div class="drop" onclick="pick('.py')"><div class="drop-ico">🐍</div><div class="drop-txt">.PY</div></div>
          <div class="drop zip" onclick="pick('.zip')"><div class="drop-ico">📦</div><div class="drop-txt">.ZIP</div></div>
          <div class="drop php" onclick="pick('.php')"><div class="drop-ico">🐘</div><div class="drop-txt">.PHP</div></div>
          <div class="drop js" onclick="pick('.js')"><div class="drop-ico">⚡</div><div class="drop-txt">.JS</div></div>
        </div>
        <input type="file" id="fi" multiple hidden>
      </div>
      <div class="box">
        <div class="box-hd"><span>🤖 My Fleet</span><span style="font-size:.54rem;color:#6ee7b7">● isolated</span></div>
        <div id="fleet"><div style="padding:22px;text-align:center;color:#94a3b8;font-size:.76rem">No bots deployed yet.</div></div>
      </div>
      <div class="terminal">
        <div class="term-hd"><span id="logTitle">📡 Console: Ready</span><span style="cursor:pointer" onclick="clr()">CLEAR</span></div>
        <div class="term-body" id="logs"><div class="info">› Runtime ready.</div></div>
      </div>
    </div>
  </div>
</div>
<script>
let viewId=null; const fi=document.getElementById('fi');
function pick(ext){fi.accept=ext+',.txt';fi.click();}
fi.addEventListener('change',e=>{if(e.target.files.length){up(e.target.files);fi.value='';}});
async function up(files){
  const fd=new FormData(); for(const f of files) fd.append('files',f);
  const r=await fetch('/api/deploy',{method:'POST',body:fd});
  if(r.status===403){alert('Key invalid');location.href='/login';return;}
  const d=await r.json();
  if(d.status!=='success') alert('Error: '+d.message);
  refresh();
}
async function refresh(){
  const r=await fetch('/api/bots'); if(r.status===403){location.href='/login';return;}
  const d=await r.json(); const bots=d.bots||{};
  const entries=Object.entries(bots); const el=document.getElementById('fleet');
  let total=0,live=0,off=0,html='';
  for(const [id,b] of entries){
    total++; if(b.status==='running') live++; else off++;
    const typ=(b.name||'').split('.').pop().toLowerCase();
    const cls=typ==='php'?'php':(typ==='js'?'js':'');
    html+=`<div class="bot"><div class="bot-top"><div class="bot-left"><div class="bava ${cls}">${(b.name||'?').charAt(0).toUpperCase()}</div><div class="bfile">${b.name}</div></div><span class="spill ${b.status==='running'?'run':'stop'}">${b.status}</span></div><div class="bacts"><button class="bact start" onclick="ctrl('${id}','start')">Start</button><button class="bact stop" onclick="ctrl('${id}','stop')">Stop</button><button class="bact logs" onclick="viewLogs('${id}','${b.name}')">Logs</button><button class="bact del" onclick="ctrl('${id}','delete')">Delete</button></div></div>`;
  }
  if(!html) html='<div style="padding:22px;text-align:center;color:#94a3b8;font-size:.76rem">No bots deployed yet.</div>';
  el.innerHTML=html;
  document.getElementById('sTotal').textContent=total;
  document.getElementById('sLive').textContent=live;
  document.getElementById('sOff').textContent=off;
  document.getElementById('sFiles').textContent=d.files_count||total;
}
async function ctrl(id,act){
  await fetch(`/api/bot/${id}/${act}`,{method:'POST'});
  if(act==='delete'&&viewId===id){viewId=null;document.getElementById('logTitle').textContent='📡 Console: Ready';}
  refresh();
}
function viewLogs(id,name){viewId=id;document.getElementById('logTitle').textContent='📡 Logs: '+name;}
function clr(){document.getElementById('logs').innerHTML='<div class="info">› Console cleared.</div>';}
setInterval(async()=>{
  refresh();
  if(viewId){
    const r=await fetch(`/api/logs/${viewId}`); if(r.status===403){location.href='/login';return;}
    const d=await r.json();
    if(d.logs&&d.logs.length){const b=document.getElementById('logs');b.innerHTML=d.logs.map(l=>`<div>› ${l}</div>`).join('');b.scrollTop=b.scrollHeight;}
  }
},2500);
window.addEventListener('load',refresh);
</script></body></html>"""

ADMIN_HTML = BASE_CSS + """
<!DOCTYPE html><html><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Admin · SIR ROLEX</title>
<link href="https://fonts.googleapis.com/css2?family=Sora:wght@600;700;800&family=Plus+Jakarta+Sans:wght@400;500;600;700;800&family=JetBrains+Mono:wght@400;600;700&display=swap" rel="stylesheet">
</head><body>
<div class="bg">
  {% if bg_video %}<video autoplay muted loop playsinline preload="auto" poster="{{ bg_image }}"><source src="{{ bg_video }}" type="video/mp4"></video>
  {% else %}<img src="{{ bg_image }}" alt="bg">{% endif %}
</div>
<div class="bg-vignette"></div>
<div class="wrap" style="max-width:720px">
  <div class="sec">03 · Admin Console</div>
  <div class="card">
    <div class="adm-hd">
      <div class="adm-title">👑 ROYAL <span>CONSOLE</span></div>
      <div class="top-btns"><a class="ico-btn" href="/">🏠</a><a class="ico-btn" href="/logout">⏻</a></div>
    </div>
    <div class="adm-body">
      {% if flash %}<div class="flash {{ 'err' if flash_type=='err' else '' }}">{{ flash }}</div>{% endif %}

      <div class="box">
        <div class="box-hd"><span>🔑 Key Generator</span><span style="font-size:.54rem;color:#6ee7b7">● {{ 'Firebase synced' if fb else 'local only' }}</span></div>
        <div style="padding:13px">
          <form method="POST" action="/admin/keygen" class="kgen-form" style="margin-bottom:12px">
            <input class="input" name="note" placeholder="Note (user name)">
            <input class="input" name="max_uses" type="number" value="1" min="1" placeholder="Uses">
            <button class="btn amber" type="submit" style="padding:12px 18px">+ Gen</button>
          </form>
          {% if new_key %}
          <div class="key-row" style="border-color:rgba(52,211,153,.75);background:rgba(52,211,153,.1)">
            <div><div class="k-code" style="color:#6ee7b7">{{ new_key }}</div><div class="k-meta">newly generated</div></div>
            <div class="k-actions"><button class="mini copy" onclick="navigator.clipboard.writeText('{{ new_key }}');this.textContent='COPIED'">Copy</button></div>
          </div>
          {% endif %}
          {% for k in keys %}
          <div class="key-row">
            <div style="flex:1;min-width:200px">
              <div class="k-code {% if k.status=='used' %}used{% elif k.status=='blocked' %}blocked{% endif %}">{{ k.key_text }}</div>
              <div class="k-meta">
                {% if k.status=='active' %}<span class="badge-c live">● active</span>{% elif k.status=='blocked' %}<span class="badge-c err">🚫 blocked</span>{% else %}<span class="badge-c pend">✓ used</span>{% endif %}
                uses {{ k.uses }}/{{ k.max_uses }}{% if k.note %} · {{ k.note }}{% endif %}{% if k.used_by %} · by {{ k.used_by }}{% endif %}
              </div>
            </div>
            <div class="k-actions">
              <form method="POST" action="/admin/key/{{ k.key_text }}/action" style="display:inline"><input type="hidden" name="action" value="block"><button class="mini block" type="submit">Block</button></form>
              <form method="POST" action="/admin/key/{{ k.key_text }}/action" style="display:inline"><input type="hidden" name="action" value="unblock"><button class="mini copy" type="submit">Unblock</button></form>
              <form method="POST" action="/admin/key/{{ k.key_text }}/action" style="display:inline"><input type="hidden" name="action" value="delete"><button class="mini del" type="submit" onclick="return confirm('Delete key?')">Del</button></form>
            </div>
          </div>
          {% else %}
          <div style="padding:14px;color:#94a3b8;font-size:.78rem">No keys yet.</div>
          {% endfor %}
        </div>
      </div>

      <div class="box">
        <div class="box-hd">🚧 Controls</div>
        <div style="padding:13px;display:flex;flex-direction:column;gap:9px">
          <form method="POST" action="/admin/maintenance" class="tog-row">
            <div class="tog-lbl">Maintenance Mode<small>uploads paused when ON</small></div>
            <label class="tog"><input type="checkbox" name="maintenance" value="1" {% if s.maintenance=='1' %}checked{% endif %} onchange="this.form.submit()"><span class="sl"></span></label>
          </form>
          <form method="POST" action="/admin/keygate" class="tog-row">
            <div class="tog-lbl">Key Gate<small>require key before upload</small></div>
            <label class="tog"><input type="checkbox" name="key_gate" value="1" {% if s.key_gate=='1' %}checked{% endif %} onchange="this.form.submit()"><span class="sl"></span></label>
          </form>
        </div>
      </div>

      <div class="box">
        <div class="box-hd"><span>📤 All Uploaded Files</span><span style="font-size:.54rem;color:#7dd3fc">{{ files|length }} files</span></div>
        <div style="padding:0 13px 13px;overflow-x:auto">
          <table class="ftable">
            <thead><tr><th>File</th><th>Owner</th><th>By</th><th>Status</th><th>Action</th></tr></thead>
            <tbody>
            {% for f in files %}
              <tr>
                <td><b>{{ f.filename }}</b><div style="font-size:.56rem;color:#94a3b8;font-family:'JetBrains Mono',monospace">{{ (f.file_size/1024)|round(1) }} KB · {{ f.bot_id }}</div></td>
                <td style="font-size:.62rem;font-family:'JetBrains Mono',monospace">{{ (f.owner_key or 'admin')[:16] }}</td>
                <td style="font-size:.62rem">{{ f.uploaded_by }}</td>
                <td>{% if f.status=='live' %}<span class="badge-c live">● live</span>{% elif f.status=='error' %}<span class="badge-c err">✕ error</span>{% elif f.status=='flagged' %}<span class="badge-c err">🚩 flag</span>{% else %}<span class="badge-c pend">⏳</span>{% endif %}</td>
                <td style="white-space:nowrap">
                  <a class="mini copy" href="/admin/download/{{ f.bot_id }}">DL</a>
                  <form method="POST" action="/admin/file/{{ f.bot_id }}/action" style="display:inline"><input type="hidden" name="action" value="flag"><button class="mini del" type="submit">Flag</button></form>
                  <form method="POST" action="/admin/file/{{ f.bot_id }}/action" style="display:inline"><input type="hidden" name="action" value="delete"><button class="mini del" type="submit" onclick="return confirm('Delete file?')">Del</button></form>
                </td>
              </tr>
            {% else %}
              <tr><td colspan="5" style="text-align:center;color:#94a3b8;padding:20px">No files uploaded yet.</td></tr>
            {% endfor %}
            </tbody>
          </table>
        </div>
      </div>

      <div class="box">
        <div class="box-hd">☁ Cloud Sync</div>
        <div style="padding:13px">
          <div class="cloud-grid">
            <div class="cloud-card">
              <div class="cloud-t">● Realtime DB</div>
              <div class="cloud-v">hosting-39f8b</div>
              <div class="cloud-m">{{ 'connected' if fb else 'disabled' }} · {{ keys|length }} keys · {{ files|length }} files</div>
            </div>
            <div class="cloud-card blue">
              <div class="cloud-t">● Storage</div>
              <div class="cloud-v">hosting-39f8b</div>
              <div class="cloud-m">local disk · uploads/</div>
            </div>
          </div>
        </div>
      </div>

      <div class="box">
        <div class="box-hd">⚙ Branding</div>
        <div style="padding:13px">
          <form method="POST" action="/admin/settings">
            <div class="brand-grid">
              <div class="fg" style="margin:0"><label>Site Name</label><input class="input" name="site_title" value="{{ s.site_title }}"></div>
              <div class="fg" style="margin:0"><label>Tagline</label><input class="input" name="tagline" value="{{ s.tagline }}"></div>
              <div class="fg full" style="margin:0"><label>Logo URL</label><input class="input" name="logo_url" value="{{ s.logo_url }}"></div>
              <div class="fg full" style="margin:0"><label>Background Video URL</label><input class="input" name="bg_video_url" value="{{ s.bg_video_url }}"></div>
              <div class="fg full" style="margin:0"><label>Background Image URL (fallback)</label><input class="input" name="bg_image_url" value="{{ s.bg_image_url }}"></div>
              <div class="fg" style="margin:0"><label>Telegram</label><input class="input" name="contact_tg" value="{{ s.contact_tg }}"></div>
              <div class="fg" style="margin:0"><label>Website</label><input class="input" name="contact_site" value="{{ s.contact_site }}"></div>
              <button class="btn amber full" type="submit" style="width:100%">💾 Save Branding</button>
            </div>
          </form>
        </div>
      </div>

    </div>
  </div>
</div>
</body></html>"""

# ===================== CONTEXT / ROUTES =====================
@app.context_processor
def inject_common():
    return {
        "logo": get_setting("logo_url"),
        "title": get_setting("site_title"),
        "tagline": get_setting("tagline"),
        "tg": get_setting("contact_tg"),
        "site": get_setting("contact_site"),
        "bg_video": get_setting("bg_video_url"),
        "bg_image": get_setting("bg_image_url"),
        "maintenance": get_setting("maintenance") == "1",
        "key_gate": get_setting("key_gate", "1"),
    }

@app.route("/health")
def health():
    try:
        c = db(); c.execute("SELECT 1").fetchone(); c.close()
    except Exception:
        pass
    return jsonify({"status": "ok", "time": datetime.now(timezone.utc).isoformat()}), 200

@app.route("/login", methods=["GET", "POST"])
def login():
    error = None
    if request.method == "POST":
        u = (request.form.get("username") or "").strip()
        p = (request.form.get("password") or "").strip()
        if u == ADMIN_USER and p == ADMIN_PASS:
            session["auth"] = True
            session["user"] = u
            session["key_ok"] = True
            session["key_text"] = "__admin__"
            return redirect(request.args.get("next") or url_for("index"))
        error = "Invalid credentials"
    return render_template_string(LOGIN_HTML, error=error)

@app.route("/unlock-key", methods=["POST"])
def unlock_key():
    key_text = (request.form.get("key_text") or "").strip().upper()
    ok, info = validate_key(key_text)
    if not ok:
        return render_template_string(LOGIN_HTML, error=info)
    use_key(key_text, by="web_" + secrets.token_hex(2))
    session["key_ok"] = True
    session["key_text"] = key_text
    session.pop("auth", None)
    session.pop("user", None)
    return redirect(url_for("index"))

@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))

@app.route("/")
def index():
    if _admin_authed():
        return render_template_string(INDEX_HTML)
    if get_setting("key_gate", "1") == "1":
        if not session.get("key_ok") or not _key_still_valid():
            session.pop("key_ok", None)
            return redirect(url_for("login"))
    else:
        session.setdefault("key_ok", True)
        session.setdefault("key_text", "open")
    return render_template_string(INDEX_HTML)

@app.route("/admin")
@login_required
def admin_panel():
    return render_template_string(
        ADMIN_HTML,
        s=get_all_settings(),
        files=get_all_files(),
        keys=list_keys(),
        new_key=session.pop("new_key", None),
        flash=session.pop("flash", None),
        flash_type=session.pop("flash_type", "ok"),
        fb=USE_FIREBASE,
    )

@app.route("/admin/settings", methods=["POST"])
@login_required
def admin_settings():
    for k in ("site_title", "tagline", "logo_url", "bg_video_url", "bg_image_url",
              "contact_tg", "contact_site"):
        v = (request.form.get(k) or "").strip()
        if v or k in ("bg_video_url", "bg_image_url"):
            set_setting(k, v)
    session["flash"] = "✅ Settings saved."; session["flash_type"] = "ok"
    return redirect(url_for("admin_panel"))

@app.route("/admin/maintenance", methods=["POST"])
@login_required
def admin_maintenance():
    v = "1" if request.form.get("maintenance") == "1" else "0"
    set_setting("maintenance", v)
    session["flash"] = f"🚧 Maintenance: {'ON' if v=='1' else 'OFF'}"; session["flash_type"] = "ok"
    return redirect(url_for("admin_panel"))

@app.route("/admin/keygate", methods=["POST"])
@login_required
def admin_keygate():
    v = "1" if request.form.get("key_gate") == "1" else "0"
    set_setting("key_gate", v)
    session["flash"] = f"🔒 Key Gate: {'ON' if v=='1' else 'OFF'}"; session["flash_type"] = "ok"
    return redirect(url_for("admin_panel"))

@app.route("/admin/keygen", methods=["POST"])
@login_required
def admin_keygen():
    note = (request.form.get("note") or "").strip()
    try:
        max_uses = int(request.form.get("max_uses") or 1)
    except ValueError:
        max_uses = 1
    if max_uses < 1: max_uses = 1
    k = create_key(note=note, max_uses=max_uses)
    session["new_key"] = k
    session["flash"] = f"🔑 Key generated: {k}"; session["flash_type"] = "ok"
    return redirect(url_for("admin_panel"))

@app.route("/admin/key/<key_text>/action", methods=["POST"])
@login_required
def admin_key_action(key_text):
    action = request.form.get("action")
    if action == "block":
        set_key_status(key_text, "blocked")
        session["flash"] = f"🚫 Key {key_text} blocked."
    elif action == "unblock":
        set_key_status(key_text, "active")
        session["flash"] = f"✅ Key {key_text} unblocked."
    elif action == "delete":
        delete_key(key_text)
        session["flash"] = f"🗑 Key {key_text} deleted."
    session["flash_type"] = "ok"
    return redirect(url_for("admin_panel"))

@app.route("/admin/file/<bot_id>/action", methods=["POST"])
@login_required
def admin_file_action(bot_id):
    action = request.form.get("action")
    info = get_file_by_bot(bot_id)
    if action == "flag":
        set_file_status(bot_id, "flagged", "flagged by admin")
        session["flash"] = f"🚩 File {bot_id} flagged."
    elif action == "delete":
        with REGISTRY_LOCK:
            reg = BOT_REGISTRY.get(bot_id)
        if reg and reg.get("process"):
            try: reg["process"].terminate()
            except Exception: pass
        with REGISTRY_LOCK: BOT_REGISTRY.pop(bot_id, None)
        BOT_LOGS.pop(bot_id, None)
        if info and info.get("local_path") and os.path.exists(info["local_path"]):
            try: os.remove(info["local_path"])
            except Exception: pass
        delete_file_record(bot_id)
        if USE_FIREBASE:
            _fb_delete(f"files/{bot_id}")
        session["flash"] = f"🗑 File {bot_id} deleted."
    session["flash_type"] = "ok"
    return redirect(url_for("admin_panel"))

@app.route("/admin/download/<bot_id>")
@login_required
def admin_download(bot_id):
    info = get_file_by_bot(bot_id)
    if not info or not info.get("local_path") or not os.path.exists(info["local_path"]):
        return "File not found", 404
    return send_file(info["local_path"], as_attachment=True, download_name=info["filename"])

@app.route("/api/site/visuals")
def api_visuals():
    return jsonify({
        "logo_url": get_setting("logo_url"),
        "bg_video_url": get_setting("bg_video_url"),
        "bg_image_url": get_setting("bg_image_url"),
        "bg_song_url": get_setting("bg_song_url"),
    })

@app.route("/api/deploy", methods=["POST"])
@site_authed
def api_deploy():
    if get_setting("maintenance") == "1":
        return jsonify({"status": "error", "message": "Maintenance mode on. Try later."})
    files = request.files.getlist("files")
    if not files:
        return jsonify({"status": "error", "message": "No files uploaded"})

    owner_key = "__admin__" if _admin_authed() else (session.get("key_text") or "open")
    session_dir = os.path.join(UPLOAD_ROOT, "sess_" + os.urandom(4).hex())
    os.makedirs(session_dir, exist_ok=True)

    saved = []
    for f in files:
        if f.filename:
            safe = _safe_name(f.filename)
            path = os.path.join(session_dir, safe)
            f.save(path)
            saved.append((safe, path, os.path.getsize(path)))

    exec_files = [s for s in saved if s[0].lower().endswith((".py", ".zip", ".php", ".js"))]
    if not exec_files:
        return jsonify({"status": "error", "message": "Upload .py / .zip / .php / .js"})

    spawned = []
    for filename, filepath, size in exec_files:
        bot_id = "bot_" + os.urandom(4).hex()
        ext = os.path.splitext(filename)[1].lower().lstrip(".")
        file_type = ext
        with REGISTRY_LOCK:
            BOT_REGISTRY[bot_id] = {
                "name": filename, "status": "running", "process": None,
                "file_path": filepath, "dir_path": session_dir,
                "owner_key": owner_key, "file_type": file_type,
            }
        BOT_LOGS[bot_id] = [f"Queued: {filename}"]
        add_file_record(bot_id, filename, size, session.get("user") or "key-user",
                        owner_key, file_type, filepath)
        if USE_FIREBASE:
            _fb_put(f"files/{bot_id}", {
                "filename": filename, "owner_key": owner_key,
                "size": size, "type": file_type,
            })
        t = threading.Thread(target=_run_bot_thread,
                             args=(bot_id, session_dir, filename, file_type), daemon=True)
        t.start()
        spawned.append(bot_id)
    return jsonify({"status": "success", "bots": spawned})

@app.route("/api/bots")
@site_authed
def api_bots():
    if _admin_authed():
        allowed = None  # all
    else:
        allowed = session.get("key_text") or "open"

    summary = {}
    with REGISTRY_LOCK: items = list(BOT_REGISTRY.items())
    for bid, info in items:
        if allowed is not None and info.get("owner_key") != allowed:
            continue
        status = info["status"]
        proc = info.get("process")
        if proc and proc.poll() is not None:
            status = "stopped"; info["status"] = "stopped"
        summary[bid] = {"name": info["name"], "status": status}

    # file count for owner
    if allowed is None:
        files_count = len(get_all_files())
    else:
        files_count = len(get_files_for_owner(allowed))
    return jsonify({"bots": summary, "files_count": files_count})

@app.route("/api/bot/<bot_id>/<action>", methods=["POST"])
@site_authed
def api_bot_action(bot_id, action):
    with REGISTRY_LOCK:
        info = BOT_REGISTRY.get(bot_id)
    if not info:
        return jsonify({"status": "error", "message": "Bot not found"}), 404

    # isolation check
    if not _admin_authed():
        owner = session.get("key_text") or "open"
        if info.get("owner_key") != owner:
            return jsonify({"status": "error", "message": "Forbidden"}), 403

    if action == "stop":
        if info.get("process"):
            try: info["process"].terminate(); info["process"].wait(timeout=1)
            except Exception:
                try: info["process"].kill()
                except Exception: pass
        info["process"] = None
        info["status"] = "stopped"
        BOT_LOGS.setdefault(bot_id, []).append("Bot stopped manually ⏹")
    elif action == "start":
        if info["status"] != "running":
            t = threading.Thread(
                target=_run_bot_thread,
                args=(bot_id, info["dir_path"], info["name"], info.get("file_type", "py")),
                daemon=True,
            )
            t.start()
    elif action == "delete":
        if info.get("process"):
            try: info["process"].terminate()
            except Exception: pass
        rec = get_file_by_bot(bot_id)
        if rec and rec.get("local_path") and os.path.exists(rec["local_path"]):
            try: os.remove(rec["local_path"])
            except Exception: pass
        with REGISTRY_LOCK: BOT_REGISTRY.pop(bot_id, None)
        BOT_LOGS.pop(bot_id, None)
        delete_file_record(bot_id)
        if USE_FIREBASE:
            _fb_delete(f"files/{bot_id}")
    return jsonify({"status": "success"})

@app.route("/api/logs/<bot_id>")
@site_authed
def api_logs(bot_id):
    with REGISTRY_LOCK:
        info = BOT_REGISTRY.get(bot_id)
    if info and not _admin_authed():
        owner = session.get("key_text") or "open"
        if info.get("owner_key") != owner:
            return jsonify({"status": "error", "message": "Forbidden"}), 403
    return jsonify({"logs": BOT_LOGS.get(bot_id, ["No logs yet..."])})

# ===================== MAIN =====================
if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    print(f"👑 SIR ROLEX BOT HOST on 0.0.0.0:{port}")
    print(f"   Firebase: {'ON' if USE_FIREBASE else 'OFF'} → {FIREBASE_DB_URL}")
    app.run(host="0.0.0.0", port=port, threaded=True)