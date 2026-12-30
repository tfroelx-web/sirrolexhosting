# sirrolex_host.py — SIR ROLEX BOT HOST · FINAL PREMIUM
# requirements.txt:
# flask
# requests

import os
import re
import io
import json
import time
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
    redirect, url_for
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

BOT_REGISTRY = {}
BOT_LOGS = {}
REGISTRY_LOCK = threading.Lock()

DEFAULT_SETTINGS = {
    "site_title": "SIR ROLEX BOT HOST",
    "tagline": "Royal Hosting · Premium Bot Cluster",
    "logo_url": "https://files.catbox.moe/tdk0l9.png",
    "bg_video_url": "",
    "bg_image_url": "https://files.catbox.moe/zrvv38.jpg",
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
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE,
            password TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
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
            uploaded_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            status TEXT DEFAULT 'pending',
            notes TEXT
        );
    """)
    for k, v in DEFAULT_SETTINGS.items():
        c.execute("INSERT OR IGNORE INTO settings(key, value) VALUES(?,?)", (k, v))
    c.execute("INSERT OR IGNORE INTO users(username, password) VALUES(?,?)", (ADMIN_USER, ADMIN_PASS))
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

def get_all_settings():
    c = db()
    rows = c.execute("SELECT key, value FROM settings").fetchall()
    c.close()
    return {r["key"]: r["value"] for r in rows}

def get_all_files():
    c = db()
    rows = c.execute(
        "SELECT id, bot_id, filename, file_size, uploaded_by, uploaded_at, status, notes "
        "FROM uploaded_files ORDER BY id DESC"
    ).fetchall()
    c.close()
    return [dict(r) for r in rows]

def add_file_record(bot_id, filename, size, uploaded_by):
    c = db()
    c.execute(
        "INSERT INTO uploaded_files(bot_id, filename, file_size, uploaded_by) VALUES(?,?,?,?)",
        (bot_id, filename, size, uploaded_by)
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

# ---------- KEY HELPERS ----------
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
    return k

def list_keys():
    c = db()
    rows = c.execute("SELECT * FROM upload_keys ORDER BY id DESC").fetchall()
    c.close()
    return [dict(r) for r in rows]

def get_key_row(key_text):
    c = db()
    r = c.execute("SELECT * FROM upload_keys WHERE key_text=?", (key_text,)).fetchone()
    c.close()
    return dict(r) if r else None

def validate_key(key_text):
    """Returns (ok, row_or_reason). Checks status, expiry, uses live."""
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
    c.commit(); c.close()

def set_key_status(key_text, status):
    c = db()
    c.execute("UPDATE upload_keys SET status=? WHERE key_text=?", (status, key_text))
    c.commit(); c.close()

def delete_key(key_text):
    c = db()
    c.execute("DELETE FROM upload_keys WHERE key_text=?", (key_text,))
    c.commit(); c.close()

# ===================== AUTH DECORATORS =====================
def _admin_authed():
    return session.get("auth") is True and session.get("user") == ADMIN_USER

def _key_still_valid():
    """Live check — blocked/deleted key kills session instantly."""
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

def admin_api_required(f):
    @wraps(f)
    def wrapper(*a, **kw):
        if not _admin_authed():
            return jsonify({"status": "error", "message": "Admin auth required"}), 401
        return f(*a, **kw)
    return wrapper

def site_authed(f):
    """Allows admin OR valid key session. Re-validates key live."""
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

# ===================== RUNNER =====================
def _safe_name(name):
    name = os.path.basename(name or "upload")
    name = re.sub(r"[^\w\-.]", "_", name)
    return name or "upload"

def _run_bot_thread(bot_id, bot_dir, filename):
    BOT_LOGS.setdefault(bot_id, []).append(f"[{filename}] runtime init...")
    try:
        with REGISTRY_LOCK:
            old = BOT_REGISTRY.get(bot_id, {}).get("process")
        if old and old.poll() is None:
            try: old.terminate(); old.wait(timeout=2)
            except Exception:
                try: old.kill()
                except Exception: pass

        ext = os.path.splitext(filename)[1].lower()
        target_dir = bot_dir

        if ext == ".zip":
            BOT_LOGS[bot_id].append("Extracting ZIP...")
            zip_path = os.path.join(bot_dir, filename)
            extract_dir = os.path.join(bot_dir, "extracted_" + bot_id)
            os.makedirs(extract_dir, exist_ok=True)
            with zipfile.ZipFile(zip_path, "r") as zf:
                zf.extractall(extract_dir)
            target_dir = extract_dir
            files = os.listdir(target_dir)
            if "main.py" in files:
                filename = "main.py"
            else:
                py = next((f for f in files if f.endswith(".py")), None)
                if not py:
                    BOT_LOGS[bot_id].append("Error: no .py inside ZIP")
                    with REGISTRY_LOCK:
                        BOT_REGISTRY[bot_id]["status"] = "stopped"
                    set_file_status(bot_id, "error", "no .py found in zip")
                    return
                filename = py

        file_path = os.path.join(target_dir, filename)
        if not os.path.exists(file_path):
            BOT_LOGS[bot_id].append(f"Error: {filename} missing")
            with REGISTRY_LOCK:
                BOT_REGISTRY[bot_id]["status"] = "stopped"
            set_file_status(bot_id, "error", "extracted file missing")
            return

        with open(file_path, "r", encoding="utf-8", errors="ignore") as f:
            code = f.read()

        pkg_map = {
            "telegram": "python-telegram-bot", "telebot": "pyTelegramBotAPI",
            "pyrogram": "pyrogram", "aiogram": "aiogram", "requests": "requests",
            "bs4": "beautifulsoup4", "aiohttp": "aiohttp", "motor": "motor",
            "pymongo": "pymongo", "yt_dlp": "yt-dlp", "PIL": "Pillow",
            "openai": "openai", "gtts": "gtts", "psutil": "psutil",
            "httpx": "httpx", "flask": "flask",
        }
        detected = [pkg for mod, pkg in pkg_map.items()
                    if re.search(r"\b(import|from)\s+" + re.escape(mod) + r"\b", code)]
        if "pyrogram" in detected and "tgcrypto" not in [d.lower() for d in detected]:
            detected.append("tgcrypto")

        req = os.path.join(target_dir, "requirements.txt")
        if os.path.exists(req):
            BOT_LOGS[bot_id].append("Installing requirements.txt...")
            try:
                subprocess.run(["pip", "install", "-r", req],
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=300)
            except Exception as e:
                BOT_LOGS[bot_id].append(f"pip req warn: {e}")

        if detected:
            BOT_LOGS[bot_id].append(f"Auto-installing: {', '.join(detected)}...")
            try:
                subprocess.run(["pip", "install", "--prefer-binary"] + detected,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=300)
            except Exception as e:
                BOT_LOGS[bot_id].append(f"pip warn: {e}")

        BOT_LOGS[bot_id].append(f"Launching {filename}...")
        proc = subprocess.Popen(
            ["python", "-u", file_path], cwd=target_dir,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, bufsize=1
        )

        with REGISTRY_LOCK:
            BOT_REGISTRY[bot_id]["process"] = proc
            BOT_REGISTRY[bot_id]["status"] = "running"
        BOT_LOGS[bot_id].append("Bot LIVE ✓")
        set_file_status(bot_id, "live", "bot is running")

        for line in proc.stdout:
            line = line.rstrip()
            if line:
                BOT_LOGS[bot_id].append(line)
                if len(BOT_LOGS[bot_id]) > 500:
                    BOT_LOGS[bot_id].pop(0)
    except Exception as e:
        BOT_LOGS.setdefault(bot_id, []).append(f"Runner error: {e}")
        set_file_status(bot_id, "error", str(e)[:200])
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
                res = requests.get(f"{SELF_URL.rstrip('/')}/health", timeout=10)
                print(f"[self-ping] {res.status_code}")
        except Exception as e:
            print(f"[self-ping] fail: {e}")
        time.sleep(600)

if ENABLE_SELF_PING:
    threading.Thread(target=_self_ping_loop, daemon=True).start()

# ===================== FLASK APP =====================
app = Flask(__name__)
app.secret_key = SECRET_KEY
app.config["MAX_CONTENT_LENGTH"] = 100 * 1024 * 1024

BASE_CSS = """<style>
*{margin:0;padding:0;box-sizing:border-box;-webkit-tap-highlight-color:transparent}
:root{--gold:#ffd700;--gold-2:#ffc93c;--red:#ff003c;--crimson:#d90429;--bg:#0a0203;--card:rgba(28,8,12,.85);--border:rgba(255,215,0,.22);--text:#fff5e1;--muted:#b89a8e;--green:#00ff88}
body{font-family:'Inter',system-ui,sans-serif;background:var(--bg);color:var(--text);min-height:100vh;overflow-x:hidden;background-image:radial-gradient(circle at 20% 0%,rgba(139,0,0,.3) 0%,transparent 55%),radial-gradient(circle at 80% 100%,rgba(255,0,60,.15) 0%,transparent 55%);background-attachment:fixed}
a{color:var(--gold);text-decoration:none}::selection{background:var(--gold);color:#000}
::-webkit-scrollbar{width:6px}::-webkit-scrollbar-track{background:var(--bg)}
::-webkit-scrollbar-thumb{background:linear-gradient(180deg,var(--gold),var(--red));border-radius:10px}
.bg-media{position:fixed;inset:0;z-index:-3;overflow:hidden}
.bg-media video,.bg-media img{width:100%;height:100%;object-fit:cover;opacity:.22}
.bg-overlay{position:fixed;inset:0;z-index:-2;background:linear-gradient(180deg,rgba(10,2,3,.7),rgba(10,2,3,.92));pointer-events:none}
.orb{position:fixed;border-radius:50%;filter:blur(180px);pointer-events:none;z-index:-1}
.orb-1{width:440px;height:440px;background:var(--crimson);top:-160px;left:-140px;opacity:.35}
.orb-2{width:520px;height:520px;background:var(--gold);bottom:-180px;right:-160px;opacity:.12}
.glass{background:var(--card);border:1px solid var(--border);border-radius:16px;backdrop-filter:blur(20px);-webkit-backdrop-filter:blur(20px);box-shadow:0 20px 60px rgba(0,0,0,.7),inset 0 1px 0 rgba(255,215,0,.08)}
.input{width:100%;padding:14px 16px;border-radius:12px;border:1px solid var(--border);background:rgba(255,255,255,.03);color:var(--text);font-family:inherit;font-size:.92rem;transition:.2s}
.input:focus{outline:none;border-color:var(--gold);box-shadow:0 0 25px rgba(255,215,0,.35)}
.btn{display:inline-flex;align-items:center;justify-content:center;gap:8px;padding:13px 24px;border-radius:12px;border:none;cursor:pointer;font-family:inherit;font-weight:800;font-size:.9rem;letter-spacing:.5px;transition:all .2s;text-transform:uppercase}
.btn:active{transform:scale(.96)}
.btn-gold{background:linear-gradient(135deg,var(--gold),var(--gold-2));color:#0a0203;box-shadow:0 0 30px rgba(255,215,0,.5)}
.btn-gold:hover{box-shadow:0 0 45px rgba(255,215,0,.8)}
.btn-red{background:linear-gradient(135deg,var(--red),var(--crimson));color:#fff;box-shadow:0 0 30px rgba(255,0,60,.4)}
.btn-ghost{background:rgba(255,215,0,.06);color:var(--gold);border:1px solid var(--border)}
.badge{font-size:.6rem;font-weight:800;padding:5px 12px;border-radius:100px;font-family:'JetBrains Mono',monospace;text-transform:uppercase;letter-spacing:1px}
.badge.green{background:rgba(0,255,136,.15);color:var(--green);border:1px solid rgba(0,255,136,.5)}
.badge.red{background:rgba(255,0,60,.15);color:var(--red);border:1px solid rgba(255,0,60,.5)}
</style>"""

LOGIN_HTML = BASE_CSS + """
<!DOCTYPE html><html><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Login · SIR ROLEX BOT HOST</title>
<link href="https://fonts.googleapis.com/css2?family=Cinzel:wght@700;900&family=Inter:wght@400;500;700;800&family=JetBrains+Mono:wght@400;600;700&display=swap" rel="stylesheet">
<style>
body{display:grid;place-items:center;min-height:100vh;padding:20px}
.login-card{width:100%;max-width:420px;padding:38px 28px;text-align:center}
.logo-ring{width:120px;height:120px;margin:0 auto 22px;position:relative;display:grid;place-items:center;border-radius:50%}
.logo-ring::before{content:'';position:absolute;inset:0;border-radius:50%;background:conic-gradient(from 0deg,var(--gold),var(--red),var(--gold));filter:blur(14px);opacity:.85;animation:spin 6s linear infinite}
.logo-ring::after{content:'';position:absolute;inset:-6px;border-radius:50%;border:2px dashed rgba(255,215,0,.6);animation:spin 20s linear infinite reverse}
.logo-ring img{width:96px;height:96px;border-radius:50%;object-fit:cover;position:relative;z-index:2;border:3px solid var(--bg);box-shadow:0 0 30px rgba(255,215,0,.7)}
@keyframes spin{to{transform:rotate(360deg)}}
h1{font-family:'Cinzel',serif;font-size:1.4rem;font-weight:900;margin-bottom:6px;background:linear-gradient(90deg,var(--gold),#fff,var(--gold));-webkit-background-clip:text;background-clip:text;color:transparent;letter-spacing:2px}
.subtitle{color:var(--red);font-size:.72rem;letter-spacing:4px;font-family:'JetBrains Mono',monospace;margin-bottom:26px;text-transform:uppercase}
.form-group{text-align:left;margin-bottom:14px}
.form-group label{display:block;font-size:.7rem;color:var(--muted);margin-bottom:6px;font-weight:700;letter-spacing:2px;text-transform:uppercase}
.error-msg{background:rgba(255,0,60,.15);border:1px solid rgba(255,0,60,.4);color:var(--red);padding:10px;border-radius:10px;font-size:.82rem;margin-bottom:14px}
.footer{margin-top:24px;font-size:.65rem;color:var(--muted);letter-spacing:2px}.footer a{color:var(--gold);font-weight:700}
.tabs{display:flex;gap:8px;margin-bottom:20px}
.tab{flex:1;padding:10px;border-radius:10px;border:1px solid var(--border);background:rgba(255,255,255,.03);color:var(--muted);font-family:'JetBrains Mono',monospace;font-size:.75rem;font-weight:700;text-transform:uppercase;cursor:pointer;transition:.2s}
.tab.active{background:rgba(255,215,0,.15);color:var(--gold);border-color:var(--gold);box-shadow:0 0 20px rgba(255,215,0,.35)}
.tab-content{display:none}.tab-content.active{display:block}
</style></head><body>
<div class="bg-media" id="bgMedia"></div><div class="bg-overlay"></div>
<div class="orb orb-1"></div><div class="orb orb-2"></div>
<div class="login-card glass">
  <div class="logo-ring"><img src="{{ logo }}" alt="logo"></div>
  <h1>SIR ROLEX</h1><div class="subtitle">BOT HOSTING</div>
  {% if error %}<div class="error-msg">❌ {{ error }}</div>{% endif %}
  <div class="tabs">
    <div class="tab active" id="tabBtnKey" onclick="showTab('key', event)">🔑 Key</div>
    <div class="tab" id="tabBtnAdmin" onclick="showTab('admin', event)">👑 Admin</div>
  </div>
  <div class="tab-content active" id="tab-key">
    <form method="POST" action="/unlock-key">
      <div class="form-group"><label>Access Key</label><input class="input" name="key_text" placeholder="SR-XXXX-XXXX-XXXX-XXXX" required autofocus></div>
      <button class="btn btn-gold" style="width:100%;margin-top:10px" type="submit">⚜ UNLOCK HOST</button>
    </form>
  </div>
  <div class="tab-content" id="tab-admin">
    <form method="POST" action="/login">
      <div class="form-group"><label>Username</label><input class="input" name="username" placeholder="SIR ROLEX" required></div>
      <div class="form-group"><label>Password</label><input class="input" name="password" type="password" placeholder="••••••••" required></div>
      <button class="btn btn-gold" style="width:100%;margin-top:10px" type="submit">⚜ ENTER ROYAL HOST</button>
    </form>
  </div>
  <div class="footer">TG <a href="https://t.me/{{ tg[1:] }}" target="_blank">{{ tg }}</a> · <a href="https://{{ site }}" target="_blank">{{ site }}</a></div>
</div>
<script>
function showTab(name, ev){
  document.querySelectorAll('.tab').forEach(t=>t.classList.remove('active'));
  document.querySelectorAll('.tab-content').forEach(t=>t.classList.remove('active'));
  ev.target.classList.add('active');
  document.getElementById('tab-'+name).classList.add('active');
}
async function loadBg(){ try{ const r=await fetch('/api/site/visuals'); const d=await r.json(); const m=document.getElementById('bgMedia'); if(d.bg_video_url){ m.innerHTML='<video autoplay muted loop playsinline><source src="'+d.bg_video_url+'"></video>'; } else if(d.bg_image_url){ m.innerHTML='<img src="'+d.bg_image_url+'">'; } }catch(e){} }
loadBg();
</script>
</body></html>"""

INDEX_HTML = BASE_CSS + """
<!DOCTYPE html><html><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no">
<title>{{ title }}</title>
<link href="https://fonts.googleapis.com/css2?family=Cinzel:wght@700;900&family=Inter:wght@400;500;700;800&family=JetBrains+Mono:wght@400;600;700&display=swap" rel="stylesheet">
<style>
.app-header{position:sticky;top:0;z-index:100;padding:14px 16px;background:rgba(10,2,3,.94);backdrop-filter:blur(25px);border-bottom:1px solid var(--border);display:flex;align-items:center;justify-content:space-between;box-shadow:0 12px 40px rgba(0,0,0,.9)}
.brand{display:flex;align-items:center;gap:12px}
.brand-logo{width:52px;height:52px;border-radius:50%;position:relative;display:grid;place-items:center;flex-shrink:0}
.brand-logo::before{content:'';position:absolute;inset:0;border-radius:50%;background:conic-gradient(from 0deg,var(--gold),var(--red),var(--gold));filter:blur(8px);opacity:.85;animation:spin 6s linear infinite}
.brand-logo::after{content:'';position:absolute;inset:-4px;border-radius:50%;border:1.5px dashed rgba(255,215,0,.6);animation:spin 15s linear infinite reverse}
.brand-logo img{width:42px;height:42px;border-radius:50%;object-fit:cover;position:relative;z-index:2;border:2px solid var(--bg);box-shadow:0 0 20px rgba(255,215,0,.6)}
@keyframes spin{to{transform:rotate(360deg)}}
.brand-txt{font-family:'Cinzel',serif;line-height:1}
.brand-main{font-weight:900;font-size:1rem;letter-spacing:1px;background:linear-gradient(90deg,var(--gold),#fff,var(--gold));-webkit-background-clip:text;background-clip:text;color:transparent}
.brand-sub{font-size:.6rem;color:var(--red);letter-spacing:3px;font-family:'JetBrains Mono',monospace;margin-top:3px}
.top-actions{display:flex;gap:8px}
.icon-btn{width:38px;height:38px;border-radius:10px;border:1px solid var(--border);background:rgba(255,215,0,.05);color:var(--gold);display:grid;place-items:center;cursor:pointer;font-size:1rem;transition:.15s;text-decoration:none}
.icon-btn:active{transform:scale(.92);background:rgba(255,215,0,.2)}
.container{max-width:560px;margin:18px auto;padding:0 12px 60px}
.stats{display:grid;grid-template-columns:repeat(3,1fr);gap:10px;margin-bottom:16px}
.stat{padding:14px 8px;text-align:center;position:relative;overflow:hidden}
.stat::before{content:'';position:absolute;top:0;left:0;width:4px;height:100%;background:var(--gold);box-shadow:0 0 14px var(--gold)}
.stat.g::before{background:var(--green);box-shadow:0 0 14px var(--green)}
.stat.r::before{background:var(--red);box-shadow:0 0 14px var(--red)}
.stat-label{font-size:.6rem;color:var(--muted);text-transform:uppercase;font-family:'JetBrains Mono',monospace;letter-spacing:1px;margin-bottom:4px}
.stat-num{font-size:1.4rem;font-weight:800;font-family:'JetBrains Mono',monospace;color:var(--gold);text-shadow:0 0 14px rgba(255,215,0,.5)}
.stat.g .stat-num{color:var(--green);text-shadow:0 0 14px rgba(0,255,136,.6)}
.stat.r .stat-num{color:var(--red);text-shadow:0 0 14px rgba(255,0,60,.6)}
.panel{margin-bottom:16px;overflow:hidden}
.panel-head{padding:12px 16px;border-bottom:1px solid var(--border);display:flex;align-items:center;justify-content:space-between;font-family:'Cinzel',serif;font-weight:700;font-size:.85rem;color:var(--gold);background:rgba(255,215,0,.04);letter-spacing:.5px}
.upload-grid{display:grid;grid-template-columns:repeat(2,1fr);gap:10px;padding:14px}
.upload-card{border:2px dashed rgba(255,215,0,.5);border-radius:12px;padding:20px 8px;text-align:center;cursor:pointer;transition:.2s;background:rgba(255,215,0,.04)}
.upload-card:active{background:rgba(255,215,0,.2);transform:scale(.96);box-shadow:0 0 30px rgba(255,215,0,.7)}
.upload-card.zip{border-color:rgba(255,0,60,.5);background:rgba(255,0,60,.04)}
.upload-card.zip:active{background:rgba(255,0,60,.2);box-shadow:0 0 30px rgba(255,0,60,.7)}
.bot-item{padding:14px 16px;border-bottom:1px solid rgba(255,215,0,.06);display:flex;flex-direction:column;gap:12px}
.bot-item:hover{background:rgba(48,12,18,.5)}
.bot-top{display:flex;justify-content:space-between;align-items:center;gap:8px}
.bot-info{display:flex;align-items:center;gap:12px;min-width:0}
.bot-avatar{width:38px;height:38px;border-radius:10px;background:linear-gradient(135deg,rgba(255,215,0,.2),rgba(255,0,60,.2));border:1px solid rgba(255,215,0,.6);display:grid;place-items:center;color:var(--gold);font-family:'JetBrains Mono',monospace;font-weight:900;box-shadow:0 0 12px rgba(255,215,0,.4);flex-shrink:0}
.bot-name{font-weight:600;font-size:.85rem;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;max-width:160px}
.btn-bar{display:flex;gap:6px}
.act{flex:1;padding:9px 4px;border-radius:9px;font-size:.7rem;font-weight:700;cursor:pointer;border:1px solid var(--border);background:rgba(255,255,255,.03);color:var(--text);text-align:center;font-family:'JetBrains Mono',monospace;text-transform:uppercase;transition:.15s}
.act:active{transform:scale(.9)}
.act.start{border-color:rgba(0,255,136,.6);color:var(--green)}.act.start:active{background:rgba(0,255,136,.35);box-shadow:0 0 22px var(--green)}
.act.stop{border-color:rgba(255,183,3,.6);color:var(--gold-2)}.act.stop:active{background:rgba(255,183,3,.35);box-shadow:0 0 22px var(--gold-2)}
.act.logs{border-color:rgba(255,215,0,.6);color:var(--gold)}.act.logs:active{background:rgba(255,215,0,.35);box-shadow:0 0 22px var(--gold)}
.act.del{border-color:rgba(255,0,60,.6);color:var(--red)}.act.del:active{background:rgba(255,0,60,.35);box-shadow:0 0 22px var(--red)}
.terminal{background:#050102;border:1px solid var(--border);border-radius:16px;overflow:hidden;box-shadow:0 20px 60px rgba(0,0,0,.9)}
.terminal-head{padding:10px 16px;background:rgba(255,215,0,.04);border-bottom:1px solid var(--border);display:flex;justify-content:space-between;align-items:center;font-family:'JetBrains Mono',monospace;font-size:.75rem;color:var(--gold)}
.terminal-body{height:260px;overflow-y:auto;padding:14px;font-family:'JetBrains Mono',monospace;font-size:.7rem;line-height:1.6;color:#ffe8b0;text-shadow:0 0 6px rgba(255,215,0,.3)}
.t-line{word-break:break-word;margin-bottom:3px}
.footer{text-align:center;margin-top:22px;padding:14px;font-family:'Cinzel',serif;font-size:.7rem;letter-spacing:2px;color:var(--muted)}
.footer b{color:var(--gold)}.footer a{color:var(--gold);font-weight:700}
.music-btn{position:fixed;bottom:18px;right:18px;width:52px;height:52px;border-radius:50%;background:linear-gradient(135deg,var(--gold),var(--gold-2));color:#0a0203;border:none;font-size:1.3rem;cursor:pointer;z-index:200;box-shadow:0 0 30px rgba(255,215,0,.7);display:grid;place-items:center;transition:.2s}
.music-btn:active{transform:scale(.9)}
.maint-banner{background:linear-gradient(90deg,var(--red),var(--crimson));color:#fff;padding:10px;text-align:center;font-weight:800;letter-spacing:2px;font-size:.75rem;text-transform:uppercase}
</style></head><body>
<div class="bg-media" id="bgMedia"></div><div class="bg-overlay"></div>
<div class="orb orb-1"></div><div class="orb orb-2"></div>
{% if maintenance %}<div class="maint-banner">⚠️ MAINTENANCE MODE — uploads are paused</div>{% endif %}
<header class="app-header">
  <div class="brand">
    <div class="brand-logo"><img src="{{ logo }}" alt="logo"></div>
    <div class="brand-txt">
      <div class="brand-main">{{ title }}</div>
      <div class="brand-sub">{{ tagline }}</div>
    </div>
  </div>
  <div class="top-actions">
    <a class="icon-btn" href="/admin" title="Admin">⚙</a>
    <a class="icon-btn" href="/logout" title="Logout">⏻</a>
  </div>
</header>
<div class="container">
  <div class="stats">
    <div class="stat glass"><div class="stat-label">Total</div><div class="stat-num" id="sTotal">0</div></div>
    <div class="stat g glass"><div class="stat-label">Live</div><div class="stat-num" id="sLive">0</div></div>
    <div class="stat r glass"><div class="stat-label">Offline</div><div class="stat-num" id="sOff">0</div></div>
  </div>
  <div class="panel glass">
    <div class="panel-head">⚜ Deployment Center</div>
    <div class="upload-grid">
      <div class="upload-card" onclick="triggerUp('.py')"><div style="font-size:28px;margin-bottom:6px">🐍</div><div style="font-size:.78rem;font-weight:800;color:var(--gold)">Upload .PY</div></div>
      <div class="upload-card zip" onclick="triggerUp('.zip')"><div style="font-size:28px;margin-bottom:6px">📦</div><div style="font-size:.78rem;font-weight:800;color:var(--red)">Upload .ZIP</div></div>
    </div>
    <input type="file" id="fileInput" multiple hidden>
  </div>
  <div class="panel glass">
    <div class="panel-head"><span>🤖 Royal Fleet</span></div>
    <div id="botsList"><div style="padding:30px;text-align:center;color:var(--muted);font-size:.78rem">No bots active in royal cluster.</div></div>
  </div>
  <div class="terminal">
    <div class="terminal-head">
      <span id="logTitle" style="white-space:nowrap;overflow:hidden;text-overflow:ellipsis;max-width:230px">📡 Console: Ready</span>
      <button class="act stop" style="flex:none;padding:5px 12px" onclick="clearLogs()">Clear</button>
    </div>
    <div class="terminal-body" id="logsBody"><div class="t-line" style="color:var(--gold)">[sir-rolex] Runtime ready.</div></div>
  </div>
  <div class="footer">POWERED BY <b>SIR ROLEX</b> · TG <a href="https://t.me/{{ tg[1:] }}" target="_blank">{{ tg }}</a> · <a href="https://{{ site }}" target="_blank">{{ site }}</a></div>
</div>
{% if song %}<audio id="bgAudio" loop preload="none"><source src="{{ song }}"></audio><button class="music-btn" onclick="toggleMusic()" id="musicBtn">▶</button>{% endif %}
<script>
let viewingBotId = null; const fi = document.getElementById('fileInput');
function triggerUp(ext){ fi.accept = ext+',.txt'; fi.click(); }
fi.addEventListener('change', e=>{ if(e.target.files.length){ uploadFiles(e.target.files); fi.value=''; }});
async function uploadFiles(files){
  const fd = new FormData(); for(const f of files) fd.append('files', f);
  const r = await fetch('/api/deploy', {method:'POST', body:fd});
  if(r.status===403){ alert('Key invalid/blocked — login again'); location.href='/login'; return; }
  const d = await r.json();
  if(d.status==='success') fetchBots(); else alert('Upload error: '+d.message);
}
async function fetchBots(){
  const r = await fetch('/api/bots');
  if(r.status===403){ location.href='/login'; return; }
  const d = await r.json(); const bots = d.bots || {};
  const entries = Object.entries(bots); const list = document.getElementById('botsList');
  if(entries.length===0){
    list.innerHTML = '<div style="padding:30px;text-align:center;color:var(--muted);font-size:.78rem">No bots active.</div>';
    document.getElementById('sTotal').textContent=0; document.getElementById('sLive').textContent=0; document.getElementById('sOff').textContent=0; return;
  }
  let total=0, live=0, off=0, html='';
  for(const [id, b] of entries){
    total++; if(b.status==='running') live++; else off++;
    html += `<div class="bot-item"><div class="bot-top"><div class="bot-info"><div class="bot-avatar">${(b.name||'?').charAt(0).toUpperCase()}</div><div class="bot-name" title="${b.name}">${b.name}</div></div><span class="badge ${b.status==='running'?'green':'red'}">${b.status}</span></div><div class="btn-bar"><button class="act start" onclick="ctrl('${id}','start')">Start</button><button class="act stop" onclick="ctrl('${id}','stop')">Stop</button><button class="act logs" onclick="viewLogs('${id}','${b.name}')">Logs</button><button class="act del" onclick="ctrl('${id}','delete')">Delete</button></div></div>`;
  }
  list.innerHTML = html; document.getElementById('sTotal').textContent = total; document.getElementById('sLive').textContent = live; document.getElementById('sOff').textContent = off;
}
async function ctrl(id, action){
  await fetch(`/api/bot/${id}/${action}`, {method:'POST'});
  if(action==='delete' && viewingBotId===id){ viewingBotId=null; document.getElementById('logTitle').textContent='📡 Console: Ready'; document.getElementById('logsBody').innerHTML='<div class="t-line" style="color:var(--gold)">[host] Bot deleted.</div>'; }
  fetchBots();
}
function viewLogs(id, name){ viewingBotId=id; document.getElementById('logTitle').textContent='📡 Logs: '+name; document.getElementById('logsBody').innerHTML='<div class="t-line">Loading...</div>'; }
function clearLogs(){ document.getElementById('logsBody').innerHTML='<div class="t-line" style="color:var(--gold)">Console cleared.</div>'; }
setInterval(async () => {
  fetchBots();
  if(viewingBotId){ const r = await fetch(`/api/logs/${viewingBotId}`); if(r.status===403){ location.href='/login'; return; } const d = await r.json(); if(d.logs && d.logs.length){ const body = document.getElementById('logsBody'); body.innerHTML = d.logs.map(l=>`<div class="t-line">› ${l}</div>`).join(''); body.scrollTop = body.scrollHeight; } }
}, 2500);
async function loadVisuals(){ const r = await fetch('/api/site/visuals'); const d = await r.json(); const media = document.getElementById('bgMedia'); if(d.bg_video_url){ media.innerHTML = '<video autoplay muted loop playsinline><source src="'+d.bg_video_url+'"></video>'; } else if(d.bg_image_url){ media.innerHTML = '<img src="'+d.bg_image_url+'">'; } }
let musicPlaying = false;
function toggleMusic(){ const a = document.getElementById('bgAudio'); if(!a) return; if(musicPlaying){ a.pause(); document.getElementById('musicBtn').textContent='▶'; } else { a.play().catch(()=>{}); document.getElementById('musicBtn').textContent='⏸'; } musicPlaying = !musicPlaying; }
window.addEventListener('load', ()=>{ loadVisuals(); fetchBots(); });
</script></body></html>"""

ADMIN_HTML = BASE_CSS + """
<!DOCTYPE html><html><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Admin · SIR ROLEX</title>
<link href="https://fonts.googleapis.com/css2?family=Cinzel:wght@700;900&family=Inter:wght@400;500;700;800&family=JetBrains+Mono:wght@400;700&display=swap" rel="stylesheet">
<style>
.app-head{position:sticky;top:0;z-index:100;padding:14px 16px;background:rgba(10,2,3,.94);backdrop-filter:blur(20px);border-bottom:1px solid var(--border);display:flex;justify-content:space-between;align-items:center}
.title{font-family:'Cinzel',serif;font-weight:900;font-size:1rem;background:linear-gradient(90deg,var(--gold),#fff,var(--gold));-webkit-background-clip:text;background-clip:text;color:transparent}
.container{max-width:860px;margin:20px auto;padding:0 14px 60px}
.section{margin-bottom:18px;padding:20px}
.section h2{font-family:'Cinzel',serif;font-size:.95rem;color:var(--gold);letter-spacing:1px;margin-bottom:14px;border-bottom:1px solid var(--border);padding-bottom:8px}
.field{margin-bottom:12px}.field label{display:block;font-size:.7rem;color:var(--muted);margin-bottom:6px;font-weight:700;letter-spacing:1.5px;text-transform:uppercase}
.row{display:flex;gap:8px;flex-wrap:wrap}
.pill{display:inline-flex;align-items:center;gap:6px;padding:6px 12px;border-radius:100px;font-size:.72rem;font-weight:700;margin-right:6px;margin-bottom:6px}
.pill.g{background:rgba(0,255,136,.15);color:var(--green);border:1px solid rgba(0,255,136,.4)}
.pill.r{background:rgba(255,0,60,.15);color:var(--red);border:1px solid rgba(255,0,60,.4)}
.pill.gold{background:rgba(255,215,0,.15);color:var(--gold);border:1px solid rgba(255,215,0,.4)}
.pill.grey{background:rgba(255,255,255,.05);color:var(--muted);border:1px solid rgba(255,255,255,.15)}
.file-table{width:100%;border-collapse:collapse;font-size:.78rem}
.file-table th{padding:10px 8px;text-align:left;color:var(--gold);font-family:'JetBrains Mono',monospace;font-size:.7rem;letter-spacing:1px;text-transform:uppercase;border-bottom:1px solid var(--border)}
.file-table td{padding:10px 8px;border-bottom:1px solid rgba(255,215,0,.06);word-break:break-word;font-family:'Inter',sans-serif}
.file-table tr:hover td{background:rgba(255,215,0,.03)}
.mini-btn{font-size:.65rem;padding:4px 8px;border-radius:6px;border:1px solid var(--border);background:rgba(255,215,0,.05);color:var(--gold);cursor:pointer;font-family:'JetBrains Mono',monospace;text-transform:uppercase;font-weight:700}
.mini-btn:active{transform:scale(.94)}.mini-btn.danger{color:var(--red);border-color:rgba(255,0,60,.4)}
.flash{padding:12px;border-radius:10px;margin-bottom:14px;background:rgba(0,255,136,.12);border:1px solid rgba(0,255,136,.4);color:var(--green);font-size:.85rem}
.flash.err{background:rgba(255,0,60,.12);border-color:rgba(255,0,60,.4);color:var(--red)}
.toggle{position:relative;display:inline-block;width:52px;height:28px}
.toggle input{opacity:0;width:0;height:0}
.toggle .slider{position:absolute;cursor:pointer;inset:0;background:rgba(255,0,60,.3);border:1px solid var(--red);border-radius:28px;transition:.3s}
.toggle .slider:before{content:'';position:absolute;width:20px;height:20px;left:3px;top:3px;background:var(--red);border-radius:50%;transition:.3s;box-shadow:0 0 10px var(--red)}
.toggle input:checked+.slider{background:rgba(0,255,136,.3);border-color:var(--green)}
.toggle input:checked+.slider:before{transform:translateX(24px);background:var(--green);box-shadow:0 0 10px var(--green)}
.key-box{display:flex;align-items:center;gap:8px;padding:12px;border-radius:10px;background:rgba(255,215,0,.04);border:1px solid var(--border);margin-bottom:8px}
.key-text{flex:1;font-family:'JetBrains Mono',monospace;font-size:.82rem;color:var(--gold);font-weight:700;letter-spacing:1px;word-break:break-all}
</style></head><body>
<div class="app-head">
  <div class="title">👑 SIR ROLEX · ADMIN</div>
  <div class="row"><a class="btn btn-ghost" href="/" style="padding:8px 14px;font-size:.75rem">← Host</a><a class="btn btn-red" href="/logout" style="padding:8px 14px;font-size:.75rem">Logout</a></div>
</div>
<div class="container">
  {% if flash %}<div class="flash {{ 'err' if flash_type=='err' else '' }}">{{ flash }}</div>{% endif %}

  <div class="section glass">
    <h2>🔑 Key Generator</h2>
    <form method="POST" action="/admin/keygen" style="display:flex;gap:8px;flex-wrap:wrap;margin-bottom:14px">
      <input class="input" name="note" placeholder="Note (e.g. user name)" style="flex:2;min-width:180px">
      <input class="input" name="max_uses" type="number" value="1" min="1" placeholder="Uses" style="flex:1;min-width:80px">
      <button class="btn btn-gold" type="submit" style="padding:12px 20px">+ Generate</button>
    </form>
    {% if new_key %}
    <div class="key-box">
      <span class="key-text">{{ new_key }}</span>
      <button class="mini-btn" onclick="navigator.clipboard.writeText('{{ new_key }}');this.textContent='COPIED'">Copy</button>
    </div>
    {% endif %}
    <div style="margin-top:14px">
    {% for k in keys %}
      <div class="key-box">
        <div style="flex:1">
          <div class="key-text">{{ k.key_text }}</div>
          <div style="font-size:.65rem;color:var(--muted);margin-top:4px">
            {% if k.status=='active' %}<span class="pill g">● ACTIVE</span>{% elif k.status=='blocked' %}<span class="pill r">🚫 BLOCKED</span>{% elif k.status=='used' %}<span class="pill gold">✓ USED</span>{% else %}<span class="pill grey">{{ k.status }}</span>{% endif %}
            <span style="margin-left:8px">uses {{ k.uses }}/{{ k.max_uses }}</span>
            {% if k.note %}<span style="margin-left:8px">· {{ k.note }}</span>{% endif %}
            {% if k.used_by %}<span style="margin-left:8px">· by {{ k.used_by }}</span>{% endif %}
          </div>
        </div>
        {% if k.status=='active' %}
        <form method="POST" action="/admin/key/{{ k.key_text }}/action" style="display:inline"><input type="hidden" name="action" value="block"><button class="mini-btn danger" type="submit">Block</button></form>
        {% elif k.status=='blocked' %}
        <form method="POST" action="/admin/key/{{ k.key_text }}/action" style="display:inline"><input type="hidden" name="action" value="unblock"><button class="mini-btn" type="submit">Unblock</button></form>
        {% endif %}
        <form method="POST" action="/admin/key/{{ k.key_text }}/action" style="display:inline"><input type="hidden" name="action" value="delete"><button class="mini-btn danger" type="submit" onclick="return confirm('Delete key?')">Delete</button></form>
      </div>
    {% else %}
      <div style="padding:14px;color:var(--muted);font-size:.8rem">No keys yet. Generate one above.</div>
    {% endfor %}
    </div>
  </div>

  <div class="section glass">
    <h2>⚙ Branding & Media</h2>
    <form method="POST" action="/admin/settings">
      <div class="field"><label>Site Name</label><input class="input" name="site_title" value="{{ s.site_title }}"></div>
      <div class="field"><label>Tagline</label><input class="input" name="tagline" value="{{ s.tagline }}"></div>
      <div class="field"><label>Logo URL</label><input class="input" name="logo_url" value="{{ s.logo_url }}"></div>
      <div class="field"><label>Background Video URL (mp4, overrides image)</label><input class="input" name="bg_video_url" value="{{ s.bg_video_url }}" placeholder="https://... .mp4"></div>
      <div class="field"><label>Background Image URL (fallback)</label><input class="input" name="bg_image_url" value="{{ s.bg_image_url }}" placeholder="https://... .jpg"></div>
      <div class="field"><label>Background Song URL (mp3)</label><input class="input" name="bg_song_url" value="{{ s.bg_song_url }}" placeholder="https://... .mp3"></div>
      <div class="field"><label>Contact Telegram</label><input class="input" name="contact_tg" value="{{ s.contact_tg }}"></div>
      <div class="field"><label>Contact Website</label><input class="input" name="contact_site" value="{{ s.contact_site }}"></div>
      <div class="field"><label>Key Gate (require key before upload)</label>
        <select class="input" name="key_gate">
          <option value="1" {% if s.key_gate=='1' %}selected{% endif %}>ON — require key</option>
          <option value="0" {% if s.key_gate=='0' %}selected{% endif %}>OFF — open access</option>
        </select>
      </div>
      <button class="btn btn-gold" type="submit" style="width:100%">💾 SAVE SETTINGS</button>
    </form>
  </div>

  <div class="section glass">
    <h2>🚧 Maintenance Mode</h2>
    <form method="POST" action="/admin/maintenance">
      <label class="toggle"><input type="checkbox" name="maintenance" value="1" {% if s.maintenance=='1' %}checked{% endif %} onchange="this.form.submit()"><span class="slider"></span></label>
      <span style="margin-left:12px;font-size:.82rem;color:var(--muted)">{% if s.maintenance=='1' %}MAINTENANCE ON — uploads paused{% else %}NORMAL — accepting uploads{% endif %}</span>
    </form>
  </div>

  <div class="section glass">
    <h2>📤 Uploaded Files</h2>
    <div style="overflow-x:auto">
    <table class="file-table">
      <thead><tr><th>File</th><th>By</th><th>Time</th><th>Status</th><th>Action</th></tr></thead>
      <tbody>
      {% for f in files %}
        <tr>
          <td><b>{{ f.filename }}</b><div style="font-size:.65rem;color:var(--muted);font-family:'JetBrains Mono',monospace">{{ (f.file_size/1024) | round(1) }} KB · {{ f.bot_id }}</div></td>
          <td style="font-size:.72rem">{{ f.uploaded_by }}</td>
          <td style="font-size:.7rem;color:var(--muted)">{{ f.uploaded_at }}</td>
          <td>{% if f.status=='live' %}<span class="pill g">● LIVE</span>{% elif f.status=='error' %}<span class="pill r">✕ ERROR</span>{% elif f.status=='flagged' %}<span class="pill r">🚩 FLAGGED</span>{% else %}<span class="pill grey">⏳ PENDING</span>{% endif %}</td>
          <td style="white-space:nowrap">
            <form method="POST" action="/admin/file/{{ f.bot_id }}/action" style="display:inline"><input type="hidden" name="action" value="flag"><button class="mini-btn danger" type="submit">Flag</button></form>
            <form method="POST" action="/admin/file/{{ f.bot_id }}/action" style="display:inline"><input type="hidden" name="action" value="delete"><button class="mini-btn danger" type="submit" onclick="return confirm('Delete file and stop bot?')">Delete</button></form>
          </td>
        </tr>
      {% else %}
        <tr><td colspan="5" style="text-align:center;color:var(--muted);padding:20px">No files uploaded yet.</td></tr>
      {% endfor %}
      </tbody>
    </table>
    </div>
  </div>
</div></body></html>"""

# ===================== ROUTES =====================

@app.context_processor
def inject_common():
    return {
        "logo": get_setting("logo_url"), "title": get_setting("site_title"),
        "tagline": get_setting("tagline"), "tg": get_setting("contact_tg"),
        "site": get_setting("contact_site"), "song": get_setting("bg_song_url"),
        "maintenance": get_setting("maintenance") == "1",
        "key_gate": get_setting("key_gate", "1"),
    }

@app.route("/health")
def health():
    try:
        c = db(); c.execute("SELECT 1").fetchone(); c.close()
    except Exception: pass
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
            return redirect(request.args.get("next") or url_for("index"))
        error = "Invalid admin credentials"
    return render_template_string(
        LOGIN_HTML, logo=get_setting("logo_url"), tg=get_setting("contact_tg"),
        site=get_setting("contact_site"), error=error
    )

@app.route("/unlock-key", methods=["POST"])
def unlock_key():
    key_text = (request.form.get("key_text") or "").strip().upper()
    ok, info = validate_key(key_text)
    if not ok:
        return render_template_string(
            LOGIN_HTML, logo=get_setting("logo_url"), tg=get_setting("contact_tg"),
            site=get_setting("contact_site"), error=info
        )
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
        if not session.get("key_ok"):
            session["key_ok"] = True
    return render_template_string(INDEX_HTML)

@app.route("/admin")
@login_required
def admin_panel():
    return render_template_string(
        ADMIN_HTML, s=get_all_settings(), files=get_all_files(),
        keys=list_keys(), new_key=session.pop("new_key", None),
        flash=session.pop("flash", None), flash_type=session.pop("flash_type", "ok")
    )

@app.route("/admin/settings", methods=["POST"])
@login_required
def admin_settings():
    for k in ("site_title", "tagline", "logo_url", "bg_video_url", "bg_image_url",
              "bg_song_url", "contact_tg", "contact_site", "key_gate"):
        v = (request.form.get(k) or "").strip()
        if v or k in ("bg_video_url", "bg_song_url", "bg_image_url"):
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
        session["flash"] = f"🚫 Key {key_text} blocked — sessions killed instantly."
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
    if action == "flag":
        set_file_status(bot_id, "flagged", "flagged by admin")
        session["flash"] = f"🚩 File {bot_id} flagged."
    elif action == "delete":
        with REGISTRY_LOCK:
            info = BOT_REGISTRY.get(bot_id)
        if info and info.get("process"):
            try: info["process"].terminate()
            except: pass
        with REGISTRY_LOCK: BOT_REGISTRY.pop(bot_id, None)
        BOT_LOGS.pop(bot_id, None)
        delete_file_record(bot_id)
        session["flash"] = f"🗑 File {bot_id} deleted."
    session["flash_type"] = "ok"
    return redirect(url_for("admin_panel"))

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
    if not files: return jsonify({"status": "error", "message": "No files uploaded"})
    session_dir = os.path.join(UPLOAD_ROOT, "sess_" + os.urandom(4).hex())
    os.makedirs(session_dir, exist_ok=True)
    saved = []
    for f in files:
        if f.filename:
            safe = _safe_name(f.filename); path = os.path.join(session_dir, safe)
            f.save(path); size = os.path.getsize(path)
            saved.append((safe, path, size))
    exec_files = [s for s in saved if s[0].lower().endswith((".py", ".zip"))]
    if not exec_files: return jsonify({"status": "error", "message": "Upload .py or .zip"})
    spawned = []
    for filename, filepath, size in exec_files:
        bot_id = "bot_" + os.urandom(4).hex()
        with REGISTRY_LOCK:
            BOT_REGISTRY[bot_id] = {
                "name": filename, "status": "running", "process": None,
                "file_path": filepath, "dir_path": session_dir
            }
        BOT_LOGS[bot_id] = [f"Queued: {filename}"]
        up_by = session.get("user") or session.get("key_text") or "key-user"
        add_file_record(bot_id, filename, size, up_by)
        t = threading.Thread(target=_run_bot_thread, args=(bot_id, session_dir, filename), daemon=True)
        t.start()
        spawned.append(bot_id)
    return jsonify({"status": "success", "bots": spawned})

@app.route("/api/bots")
@site_authed
def api_bots():
    summary = {}
    with REGISTRY_LOCK: items = list(BOT_REGISTRY.items())
    for bid, info in items:
        status = info["status"]; proc = info.get("process")
        if proc and proc.poll() is not None:
            status = "stopped"; info["status"] = "stopped"
        summary[bid] = {"name": info["name"], "status": status}
    return jsonify({"bots": summary})

@app.route("/api/bot/<bot_id>/<action>", methods=["POST"])
@site_authed
def api_bot_action(bot_id, action):
    with REGISTRY_LOCK: info = BOT_REGISTRY.get(bot_id)
    if not info: return jsonify({"status": "error", "message": "Bot not found"})
    if action == "stop":
        if info.get("process"):
            try: info["process"].terminate(); info["process"].wait(timeout=1)
            except Exception:
                try: info["process"].kill()
                except: pass
        info["process"] = None; info["status"] = "stopped"
        BOT_LOGS.setdefault(bot_id, []).append("Bot stopped manually ⏹")
    elif action == "start":
        if info["status"] != "running":
            t = threading.Thread(
                target=_run_bot_thread,
                args=(bot_id, info["dir_path"], info["name"]), daemon=True
            )
            t.start()
    elif action == "delete":
        if info.get("process"):
            try: info["process"].terminate()
            except: pass
        with REGISTRY_LOCK: BOT_REGISTRY.pop(bot_id, None)
        BOT_LOGS.pop(bot_id, None); delete_file_record(bot_id)
    return jsonify({"status": "success"})

@app.route("/api/logs/<bot_id>")
@site_authed
def api_logs(bot_id):
    return jsonify({"logs": BOT_LOGS.get(bot_id, ["No logs yet..."])})

# ===================== MAIN =====================
if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    print(f"👑 SIR ROLEX BOT HOST starting on 0.0.0.0:{port}")
    print(f"   Admin: {ADMIN_USER} / {ADMIN_PASS}")
    app.run(host="0.0.0.0", port=port, threaded=True)