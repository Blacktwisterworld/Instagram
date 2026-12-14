import os
import time
import asyncio
import apsw
import psycopg2
import secrets
import hashlib
import requests
import httpx
import json
import traceback
from fastapi import FastAPI, Request, Form, Depends, HTTPException, status, Query
from fastapi.responses import JSONResponse, HTMLResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Optional
from vfs import HTTPRangeVFS
import bot as bot_module

app = FastAPI()
security = HTTPBasic()

DB_URL = os.environ.get("DB_URL", "").strip()
HF_TOKEN = os.environ.get("HF_TOKEN", "").strip() or None
DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()

REMOTE_TABLE = "users"
db_conn = None

# Remote SQLite DB me ye columns hone chahiye
REMOTE_COLUMNS = (
    "id, username, name, phone, email, address, biography, "
    "nbFollowers, nbFollowings, nbPosts, pro, private, langue, "
    "city, genre, localisation, scriptGenrePasse, usedScript4, "
    "age, grande_ville_id, lastUpdate, source"
)

DEFAULT_CREDITS = {"developer": "Cyber_insight_309", "name": "Devid", "telegram": "@cyber_insight_309"}

def hash_pass(pwd):
    return hashlib.sha256(pwd.encode()).hexdigest()

def get_admin_db():
    return psycopg2.connect(DATABASE_URL)

# ==========================================
# 🗄️ DATABASE SETUP
# ==========================================
def init_db():
    if not DATABASE_URL: return
    try:
        conn = get_admin_db(); c = conn.cursor()

        c.execute('''CREATE TABLE IF NOT EXISTS admins (username TEXT PRIMARY KEY, password TEXT)''')
        c.execute("SELECT count(*) FROM admins")
        if c.fetchone()[0] == 0:
            c.execute("INSERT INTO admins (username, password) VALUES (%s, %s)", ("admin", hash_pass("CyberAdmin123")))
        conn.commit()

        c.execute('''CREATE TABLE IF NOT EXISTS api_keys (
            api_key TEXT PRIMARY KEY, owner_name TEXT, expiry_date TEXT, max_limit INTEGER,
            used_count INTEGER DEFAULT 0, is_active INTEGER DEFAULT 1, created_date TEXT,
            rate_limit_seconds INTEGER DEFAULT 1, last_request_time TEXT, allowed_ip TEXT,
            key_type TEXT DEFAULT 'universal', expiry_alert_sent INTEGER DEFAULT 0
        )''')
        c.execute("ALTER TABLE api_keys ADD COLUMN IF NOT EXISTS key_type TEXT DEFAULT 'universal'")
        c.execute("ALTER TABLE api_keys ADD COLUMN IF NOT EXISTS expiry_alert_sent INTEGER DEFAULT 0")
        # Migrate legacy key_type and set new default
        c.execute("UPDATE api_keys SET key_type = 'phone' WHERE key_type = 'mobile'")
        c.execute("ALTER TABLE api_keys ALTER COLUMN key_type SET DEFAULT 'universal'")
        conn.commit()

        c.execute('''CREATE TABLE IF NOT EXISTS bots (
            bot_id SERIAL PRIMARY KEY, bot_name TEXT, bot_token TEXT UNIQUE, is_active INTEGER DEFAULT 1, created_at TEXT
        )''')
        conn.commit()

        c.execute('''CREATE TABLE IF NOT EXISTS bot_users (
            telegram_id TEXT, bot_token TEXT, api_key TEXT, username TEXT, is_blocked INTEGER DEFAULT 0, joined_date TEXT,
            PRIMARY KEY (telegram_id, bot_token)
        )''')
        c.execute("ALTER TABLE bot_users ADD COLUMN IF NOT EXISTS search_mode TEXT DEFAULT NULL")
        conn.commit()

        c.execute('''CREATE TABLE IF NOT EXISTS search_logs (id SERIAL PRIMARY KEY, api_key TEXT, number TEXT, status TEXT, timestamp TEXT, ip_address TEXT)''')
        c.execute('''CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT)''')
        conn.commit()

        default_credits_json = json.dumps(DEFAULT_CREDITS)
        for k, v in [("maintenance", "0"), ("global_rate_limit", "1"), ("admin_chat_id", ""),
                     ("api_credits", default_credits_json), ("bot_credits", default_credits_json)]:
            c.execute(f"INSERT INTO settings (key, value) VALUES ('{k}', '{v}') ON CONFLICT (key) DO NOTHING")
        conn.commit()

        c.close(); conn.close()
        print("✅ Admin DB Initialized Successfully!")
    except Exception as e:
        print(f"❌ DB Init Error: {e}")
        traceback.print_exc()

init_db()

def get_setting(key):
    conn = get_admin_db(); c = conn.cursor()
    c.execute("SELECT value FROM settings WHERE key = %s", (key,))
    row = c.fetchone()
    c.close(); conn.close()
    return row[0] if row else None

def set_setting(key, value):
    conn = get_admin_db(); c = conn.cursor()
    c.execute("UPDATE settings SET value = %s WHERE key = %s", (value, key))
    conn.commit(); c.close(); conn.close()

def get_credits(credit_type="api"):
    val = get_setting(f"{credit_type}_credits")
    if val:
        try: return json.loads(val)
        except: pass
    return DEFAULT_CREDITS

# ==========================================
# 🤖 TELEGRAM SEND HELPERS
# ==========================================
async def send_tg_msg_async(bot_token, chat_id, text):
    if not bot_token or not chat_id: return
    bot_token = str(bot_token).strip()
    try:
        async with httpx.AsyncClient() as client:
            r = await client.post(
                f"https://api.telegram.org/bot{bot_token}/sendMessage",
                json={"chat_id": chat_id, "text": text, "parse_mode": "HTML"},
                timeout=60.0
            )
            print(f"✅ TG SEND [{chat_id}]: {r.status_code}")
    except Exception as e:
        print(f"❌ TG SEND ERROR: {e}")

def send_tg_msg_sync(bot_token, chat_id, text):
    if not bot_token or not chat_id: return
    bot_token = str(bot_token).strip()
    try:
        requests.post(
            f"https://api.telegram.org/bot{bot_token}/sendMessage",
            json={"chat_id": chat_id, "text": text, "parse_mode": "HTML"},
            timeout=60
        )
    except Exception as e:
        print(f"❌ TG SEND ERROR: {e}")

# ==========================================
# 🕒 EXPIRY ALERTS
# ==========================================
async def check_expiry_alerts():
    while True:
        await asyncio.sleep(3600)
        try:
            def task():
                conn = get_admin_db(); c = conn.cursor()
                target_date = (datetime.now() + timedelta(days=3)).strftime("%Y-%m-%d")
                c.execute("SELECT api_key, owner_name, expiry_date FROM api_keys WHERE expiry_date = %s AND expiry_alert_sent = 0", (target_date,))
                rows = c.fetchall()
                admin_chat = get_setting("admin_chat_id")
                for row in rows:
                    key, owner, exp = row
                    c.execute("SELECT bot_token FROM bots WHERE is_active = 1 LIMIT 1")
                    admin_bot = c.fetchone()
                    if admin_chat and admin_bot:
                        send_tg_msg_sync(admin_bot[0], admin_chat, f"⚠️ <b>Key Expiring Soon!</b>\n\nClient: {owner}\nKey: <code>{key}</code>\nExpiry: {exp}")
                    c.execute("SELECT telegram_id, bot_token FROM bot_users WHERE api_key = %s", (key,))
                    for user in c.fetchall():
                        send_tg_msg_sync(user[1], user[0], f"⚠️ <b>Your API Key is expiring in 3 days!</b>\n\nKey: <code>{key}</code>\nExpiry: {exp}")
                    c.execute("UPDATE api_keys SET expiry_alert_sent = 1 WHERE api_key = %s", (key,))
                    conn.commit()
                c.close(); conn.close()
            await asyncio.to_thread(task)
        except Exception as e: print(f"Expiry Task Error: {e}")

# ==========================================
# 🚀 LIFESPAN
# ==========================================
@asynccontextmanager
async def lifespan(app: FastAPI):
    global db_conn, REMOTE_TABLE
    print("⏳ Remote Database se connect ho raha hai...")
    try:
        vfs = HTTPRangeVFS("httpvfs", url=DB_URL, token=HF_TOKEN)
        db_conn = apsw.Connection("remote_db.sqlite", flags=apsw.SQLITE_OPEN_READONLY, vfs="httpvfs")
        db_conn.execute("PRAGMA query_only = ON;")
        db_conn.execute("PRAGMA cache_size = -20000;")
        db_conn.execute("PRAGMA temp_store = MEMORY;")

        try:
            cursor = db_conn.cursor()
            cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' LIMIT 1;")
            row = cursor.fetchone()
            if row:
                REMOTE_TABLE = row[0]
                print(f"🎯 Auto-detected Table Name: {REMOTE_TABLE}")
        except Exception as e:
            print(f"⚠️ Table auto-detect error: {e}")

        print("✅ Remote DB ready!")
    except Exception as e:
        print(f"❌ Remote DB Error: {e}")
        raise e

    bot_module.init_bot(
        get_admin_db=get_admin_db,
        get_db_conn=lambda: db_conn,
        get_setting=get_setting,
        get_credits=get_credits,
        send_tg_msg_async=send_tg_msg_async,
        get_remote_table=lambda: REMOTE_TABLE
    )
    print("✅ Bot Module Initialized!")

    alert_task = asyncio.create_task(check_expiry_alerts())
    yield
    alert_task.cancel()
    if db_conn: db_conn.close()

app.router.lifespan_context = lifespan

# ==========================================
# 🤖 WEBHOOK -> bot.py
# ==========================================
@app.post("/webhook/{bot_token}")
async def telegram_webhook(bot_token: str, request: Request):
    try:
        data = await request.json()
    except:
        return {"ok": True}
    return await bot_module.handle_webhook(bot_token, data)

# ==========================================
# 🔐 AUTH
# ==========================================
def verify_admin(credentials: HTTPBasicCredentials = Depends(security)):
    conn = get_admin_db(); c = conn.cursor()
    c.execute("SELECT password FROM admins WHERE username = %s", (credentials.username,))
    row = c.fetchone()
    c.close(); conn.close()
    if not row or not secrets.compare_digest(hash_pass(credentials.password), row[0]):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid Credentials", headers={"WWW-Authenticate": "Basic"})
    return {"username": credentials.username}

# ==========================================
# 🌐 STATUS & CLIENT PORTAL
# ==========================================
@app.get("/status", response_class=HTMLResponse)
async def status_page():
    is_maint = get_setting("maintenance") == "1"
    status_color = "#ff477e" if is_maint else "#00ffad"
    status_text = "MAINTENANCE MODE" if is_maint else "SYSTEM ONLINE"
    return f"""<html><head><title>API Status</title><style>body{{background:#02080b;color:#e2faff;font-family:sans-serif;display:flex;justify-content:center;align-items:center;height:100vh;margin:0;text-align:center;}} .box{{border:1px solid #10474a;padding:40px;border-radius:16px;background:#061318;}} h1{{color:{status_color};}}</style></head><body><div class="box"><h1>{status_text}</h1><p>API is currently {status_text.lower()}.</p></div></body></html>"""

@app.get("/client-portal", response_class=HTMLResponse)
async def client_portal():
    return """<!DOCTYPE html><html><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0"><title>Client Portal</title><style>body{background:#0f172a;color:#e2e8f0;font-family:sans-serif;display:flex;justify-content:center;padding:40px;} .box{background:#1e293b;padding:30px;border-radius:12px;width:100%;max-width:600px;} input{width:100%;padding:12px;margin:10px 0;border-radius:6px;border:1px solid #334155;background:#0f172a;color:white;} button{width:100%;padding:12px;background:#3b82f6;color:white;border:none;border-radius:6px;cursor:pointer;font-weight:bold;} .stat{display:flex;justify-content:space-between;border-bottom:1px solid #334155;padding:8px 0;} table{width:100%;margin-top:20px;border-collapse:collapse;font-size:12px;} th,td{padding:8px;border-bottom:1px solid #334155;text-align:left;}</style></head><body><div class="box" id="loginBox"><h2>Client Login</h2><input type="text" id="apiKeyInput" placeholder="Enter your API Key (e.g. HTK-XXXX)"><button onclick="login()">Login</button></div><div class="box" id="dashboardBox" style="display:none;"><h2>My Dashboard</h2><div id="info"></div><h3>Recent Searches</h3><table><thead><tr><th>Time</th><th>Query</th><th>Status</th></tr></thead><tbody id="logs"></tbody></table><button onclick="logout()" style="margin-top:20px;background:#ef4444;">Logout</button></div><script>const apiKey = () => localStorage.getItem("client_key");async function login() {const k = document.getElementById("apiKeyInput").value.trim();if(!k) return alert("Key daalo");const res = await fetch(`/api/client/dashboard?key=${k}`);if(res.ok) { localStorage.setItem("client_key", k); loadDashboard(); } else { alert("Invalid API Key"); }}function logout() { localStorage.removeItem("client_key"); location.reload(); }async function loadDashboard() {const k = apiKey(); if(!k) return;const res = await fetch(`/api/client/dashboard?key=${k}`);if(!res.ok) { logout(); return; }const data = await res.json();document.getElementById("loginBox").style.display = "none";document.getElementById("dashboardBox").style.display = "block";document.getElementById("info").innerHTML = `<div class="stat"><span>Key</span><strong>${data.key}</strong></div><div class="stat"><span>Type</span><strong>${data.type.toUpperCase()}</strong></div><div class="stat"><span>Expiry</span><strong>${data.expiry}</strong></div><div class="stat"><span>Used / Limit</span><strong>${data.used} / ${data.limit}</strong></div>`;document.getElementById("logs").innerHTML = data.logs.map(l => `<tr><td>${l.time}</td><td>${l.number}</td><td>${l.status}</td></tr>`).join("") || "<tr><td colspan='3'>No logs yet.</td></tr>";}if(apiKey()) loadDashboard();</script></body></html>"""

@app.get("/api/client/dashboard")
async def client_dashboard(key: str = Query(...)):
    conn = get_admin_db(); c = conn.cursor()
    c.execute("SELECT expiry_date, max_limit, used_count, key_type FROM api_keys WHERE api_key = %s AND is_active = 1", (key,))
    row = c.fetchone()
    if not row: c.close(); conn.close(); raise HTTPException(status_code=404, detail="Invalid or blocked key")
    c.execute("SELECT number, status, timestamp FROM search_logs WHERE api_key = %s ORDER BY id DESC LIMIT 10", (key,))
    logs = [{"number": l[0], "status": l[1], "time": l[2]} for l in c.fetchall()]
    c.close(); conn.close()
    return {"key": key, "expiry": row[0], "limit": row[1], "used": row[2], "type": row[3], "logs": logs}

# ==========================================
# 📊 ADMIN API
# ==========================================
@app.get("/api/admin/dashboard")
async def get_dashboard_data(admin: dict = Depends(verify_admin)):
    conn = get_admin_db(); c = conn.cursor()
    c.execute("SELECT * FROM api_keys ORDER BY created_date DESC")
    rows = c.fetchall()
    c.execute("SELECT * FROM search_logs ORDER BY id DESC LIMIT 100")
    logs_rows = c.fetchall()
    c.execute("SELECT * FROM bots ORDER BY bot_id DESC")
    bots_rows = c.fetchall()
    c.execute("SELECT telegram_id, bot_token, api_key, username, is_blocked, joined_date FROM bot_users ORDER BY joined_date DESC")
    bot_users_rows = c.fetchall()
    c.execute("SELECT timestamp FROM search_logs")
    all_logs = c.fetchall()
    c.close(); conn.close()

    keys_list = []
    for r in rows:
        key, owner, expiry, limit, used, active, created, rate_limit, last_req, allowed_ip, key_type = r[:11]
        status_str = "active" if active else "blocked"
        try:
            if datetime.strptime(expiry, "%Y-%m-%d").date() < datetime.now().date(): status_str = "expired"
        except: pass
        keys_list.append({"id": key, "key": key, "owner": owner, "expiry": expiry, "limit": limit, "used": used, "status": status_str, "created": created, "rate_limit": rate_limit, "allowed_ip": allowed_ip, "key_type": key_type})

    logs_list = [{"id": l[0], "key": l[1], "number": l[2], "status": l[3], "time": l[4], "ip": l[5]} for l in logs_rows]
    bots_list = [{"id": b[0], "name": b[1], "token": b[2], "is_active": b[3], "created": b[4]} for b in bots_rows]
    bot_users_list = [{"tg_id": u[0], "bot_token": u[1], "api_key": u[2], "username": u[3], "is_blocked": u[4], "joined": u[5]} for u in bot_users_rows]

    chart_data = [0]*7
    today = datetime.now().date()
    for log in all_logs:
        try:
            diff = (today - datetime.strptime(log[0][:10], "%Y-%m-%d").date()).days
            if 0 <= diff < 7: chart_data[6 - diff] += 1
        except: pass

    return {
        "stats": {"total": len(keys_list), "active": sum(1 for k in keys_list if k["status"] == "active"), "requests": sum(k["used"] for k in keys_list), "blocked": sum(1 for k in keys_list if k["status"] != "active")},
        "keys": keys_list, "logs": logs_list, "bots": bots_list, "bot_users": bot_users_list, "chart_data": chart_data,
        "settings": {"maintenance": get_setting("maintenance"), "global_rate_limit": get_setting("global_rate_limit"), "admin_chat_id": get_setting("admin_chat_id"), "api_credits": get_credits("api"), "bot_credits": get_credits("bot")}
    }

@app.post("/api/admin/generate")
async def generate_key(owner: str = Form(...), days: int = Form(...), limit: int = Form(...), key_type: str = Form("universal"), allowed_ip: str = Form(""), admin: dict = Depends(verify_admin)):
    try:
        new_key = f"HTK-{secrets.token_hex(4).upper()}"
        expiry_date = (datetime.now() + timedelta(days=days)).strftime("%Y-%m-%d")
        created_date = datetime.now().strftime("%Y-%m-%d")
        rate_limit = int(get_setting("global_rate_limit") or 1)
        clean_ip = allowed_ip.strip() if allowed_ip.strip() else None
        conn = get_admin_db(); c = conn.cursor()
        c.execute("INSERT INTO api_keys (api_key, owner_name, expiry_date, max_limit, created_date, rate_limit_seconds, allowed_ip, key_type) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)", (new_key, owner, expiry_date, limit, created_date, rate_limit, clean_ip, key_type))
        conn.commit()
        c.close(); conn.close()
        print(f"✅ Key generated & saved: {new_key} [{key_type}]")
        return {"success": True, "key": new_key}
    except Exception as e:
        print(f"❌ KEY SAVE ERROR: {e}")
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=str(e))

class ActionPayload(BaseModel):
    key: str
    action: str
    value: Optional[str] = None

@app.post("/api/admin/action")
async def admin_action(payload: ActionPayload, admin: dict = Depends(verify_admin)):
    conn = get_admin_db(); c = conn.cursor()
    if payload.action == "extend":
        c.execute("SELECT expiry_date FROM api_keys WHERE api_key = %s", (payload.key,))
        row = c.fetchone()
        if row:
            try: new_date = (datetime.strptime(row[0], "%Y-%m-%d") + timedelta(days=30)).strftime("%Y-%m-%d")
            except: new_date = (datetime.now() + timedelta(days=30)).strftime("%Y-%m-%d")
            c.execute("UPDATE api_keys SET expiry_date = %s, expiry_alert_sent = 0 WHERE api_key = %s", (new_date, payload.key))
    elif payload.action == "increase": c.execute("UPDATE api_keys SET max_limit = max_limit + 500 WHERE api_key = %s", (payload.key,))
    elif payload.action == "edit":
        try:
            new_limit, new_expiry, new_ip = payload.value.split("|")
            new_ip = new_ip.strip() if new_ip.strip() else None
            c.execute("UPDATE api_keys SET max_limit = %s, expiry_date = %s, allowed_ip = %s, expiry_alert_sent = 0 WHERE api_key = %s", (int(new_limit), new_expiry, new_ip, payload.key))
        except: pass
    elif payload.action == "block": c.execute("UPDATE api_keys SET is_active = 0 WHERE api_key = %s", (payload.key,))
    elif payload.action == "unblock": c.execute("UPDATE api_keys SET is_active = 1 WHERE api_key = %s", (payload.key,))
    elif payload.action == "delete": c.execute("DELETE FROM api_keys WHERE api_key = %s", (payload.key,))
    conn.commit(); c.close(); conn.close()
    return {"success": True}

class BotPayload(BaseModel):
    name: str
    token: str

@app.post("/api/admin/add_bot")
async def add_bot(payload: BotPayload, request: Request, admin: dict = Depends(verify_admin)):
    token = payload.token.strip()
    name = payload.name.strip()
    conn = get_admin_db(); c = conn.cursor()
    try:
        c.execute("INSERT INTO bots (bot_name, bot_token, created_at) VALUES (%s, %s, %s)", (name, token, datetime.now().strftime("%Y-%m-%d")))
        conn.commit()

        base_url = str(request.base_url).rstrip("/").replace("http://", "https://")
        webhook_url = f"{base_url}/webhook/{token}"

        res = requests.get(f"https://api.telegram.org/bot{token}/setWebhook?url={webhook_url}", timeout=20)
        res_data = res.json()

        if res_data.get("ok"):
            print(f"✅ Webhook set for {name}: {webhook_url}")
            success = True
        else:
            print(f"❌ Telegram rejected webhook: {res_data}")
            success = False
    except Exception as e:
        print(f"Add Bot Error: {e}")
        success = False
    c.close(); conn.close()
    return {"success": success}


# 🔄 NEW: Reset ALL webhooks (URL change hone pe use karo)
@app.post("/api/admin/reset_webhook")
async def reset_webhook(request: Request, admin: dict = Depends(verify_admin)):
    base_url = str(request.base_url).rstrip("/").replace("http://", "https://")
    conn = get_admin_db(); c = conn.cursor()
    c.execute("SELECT bot_name, bot_token FROM bots")
    bots = c.fetchall()
    c.close(); conn.close()

    results = []
    for name, token in bots:
        try:
            webhook_url = f"{base_url}/webhook/{token}"
            res = requests.get(f"https://api.telegram.org/bot{token}/setWebhook?url={webhook_url}", timeout=20)
            data = res.json()
            results.append({
                "bot": name,
                "url": webhook_url,
                "ok": data.get("ok", False),
                "error": data.get("description") if not data.get("ok") else None
            })
        except Exception as e:
            results.append({"bot": name, "ok": False, "error": str(e)})
    return {"success": True, "base_url": base_url, "results": results}

class BotActionPayload(BaseModel):
    token: str
    action: str

@app.post("/api/admin/bot_action")
async def bot_action(payload: BotActionPayload, admin: dict = Depends(verify_admin)):
    conn = get_admin_db(); c = conn.cursor()
    if payload.action == "toggle": c.execute("UPDATE bots SET is_active = 1 - is_active WHERE bot_token = %s", (payload.token,))
    elif payload.action == "delete":
        c.execute("DELETE FROM bots WHERE bot_token = %s", (payload.token,))
        c.execute("DELETE FROM bot_users WHERE bot_token = %s", (payload.token,))
    conn.commit(); c.close(); conn.close()
    return {"success": True}

class UserActionPayload(BaseModel):
    tg_id: str
    bot_token: str
    action: str

@app.post("/api/admin/bot_user_action")
async def bot_user_action(payload: UserActionPayload, admin: dict = Depends(verify_admin)):
    conn = get_admin_db(); c = conn.cursor()
    if payload.action == "block": c.execute("UPDATE bot_users SET is_blocked = 1 WHERE telegram_id = %s AND bot_token = %s", (payload.tg_id, payload.bot_token))
    elif payload.action == "unblock": c.execute("UPDATE bot_users SET is_blocked = 0 WHERE telegram_id = %s AND bot_token = %s", (payload.tg_id, payload.bot_token))
    elif payload.action == "remove_key": c.execute("UPDATE bot_users SET api_key = NULL, search_mode = NULL WHERE telegram_id = %s AND bot_token = %s", (payload.tg_id, payload.bot_token))
    conn.commit(); c.close(); conn.close()
    return {"success": True}

class MessagePayload(BaseModel):
    bot_token: str
    tg_id: Optional[str] = None
    message: str

@app.post("/api/admin/send_message")
async def send_message(payload: MessagePayload, admin: dict = Depends(verify_admin)):
    if payload.tg_id:
        await send_tg_msg_async(payload.bot_token, payload.tg_id, payload.message)
        return {"success": True, "sent": 1}
    else:
        conn = get_admin_db(); c = conn.cursor()
        c.execute("SELECT telegram_id FROM bot_users WHERE bot_token = %s AND is_blocked = 0", (payload.bot_token,))
        users = c.fetchall()
        c.close(); conn.close()
        for u in users: await send_tg_msg_async(payload.bot_token, u[0], payload.message)
        return {"success": True, "sent": len(users)}

class SettingsPayload(BaseModel):
    maintenance: str
    global_rate_limit: str
    admin_chat_id: str

@app.post("/api/admin/settings")
async def update_settings(payload: SettingsPayload, admin: dict = Depends(verify_admin)):
    for k, v in payload.dict().items(): set_setting(k, v)
    return {"success": True}

class CreditsPayload(BaseModel):
    type: str
    developer: str
    name: str
    telegram: str

@app.post("/api/admin/save_credits")
async def save_credits(payload: CreditsPayload, admin: dict = Depends(verify_admin)):
    new_credits = {"developer": payload.developer, "name": payload.name, "telegram": payload.telegram}
    set_setting(f"{payload.type}_credits", json.dumps(new_credits))
    return {"success": True}

# ==========================================
# 🖥️ ADMIN HTML (With Advanced Animations)
# ==========================================
ADMIN_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<meta name="theme-color" content="#070711">
<title>CYBER INSIGHT | Admin Command Center</title>
<script src="https://cdn.jsdelivr.net/npm/chart.js"></script>
<script src="https://cdn.jsdelivr.net/npm/three@0.160.0/build/three.min.js"></script>
<style>
@import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800&family=Orbitron:wght@500;600;700;800;900&family=Rajdhani:wght@500;600;700&family=Space+Grotesk:wght@400;500;600;700&family=Share+Tech+Mono&family=Audiowide&display=swap');

:root{
  --bg:#070711;--panel:#0c1020;--panel2:#10172a;--line:rgba(128,112,255,.22);
  --green:#00f5b8;--cyan:#32d9ff;--purple:#9b65ff;--pink:#ff4fa3;
  --text:#eff5ff;--muted:#91a0bd;--red:#ff557c;--radius:18px;
  --shadow:0 18px 55px rgba(0,0,0,.32);
  --motion-ease:cubic-bezier(.2,.8,.2,1);
  --font-display:'Orbitron',sans-serif;
  --font-ui:'Space Grotesk','Inter',sans-serif;
  --font-tech:'Rajdhani',sans-serif;
  --font-mono:'Share Tech Mono','Courier New',monospace;
  --font-hero:'Audiowide','Orbitron',sans-serif;
}
*{box-sizing:border-box}html{scroll-behavior:smooth}
body{margin:0;min-height:100vh;color:var(--text);font-family:var(--font-ui);
  background:radial-gradient(ellipse at 80% -10%,rgba(90,42,180,.22),transparent 38%),
             radial-gradient(ellipse at 10% 20%,rgba(0,210,190,.09),transparent 32%),
             radial-gradient(ellipse at 50% 100%,rgba(155,101,255,.10),transparent 45%),
             var(--bg);
  overflow-x:hidden;background-color:#060711}

/* Hacker grid */
body:before{content:"";position:fixed;inset:0;pointer-events:none;opacity:.17;
  background-image:linear-gradient(rgba(139,125,255,.08) 1px,transparent 1px),
                   linear-gradient(90deg,rgba(139,125,255,.08) 1px,transparent 1px);
  background-size:42px 42px;mask-image:linear-gradient(to bottom,black,transparent 80%);z-index:-1}

/* Scanline */
body:after{content:"";position:fixed;inset:0;pointer-events:none;z-index:5;
  background:repeating-linear-gradient(to bottom,transparent 0,transparent 3px,rgba(120,220,255,.025) 4px);
  opacity:.38;mix-blend-mode:screen}

button,input,select,textarea{font:inherit}
button{cursor:pointer}
.app{display:grid;grid-template-columns:258px minmax(0,1fr);min-height:100vh;position:relative;z-index:10}

/* === SIDEBAR === */
.sidebar{height:100vh;position:sticky;top:0;padding:24px 16px;
  background:rgba(8,10,22,.91);backdrop-filter:blur(22px);
  border-right:1px solid var(--line);display:flex;flex-direction:column;gap:22px;z-index:100;
  box-shadow:12px 0 45px #0005;animation:sidebarEnter .75s var(--motion-ease) both;
  overflow-y:auto;overflow-x:hidden}
.sidebar::-webkit-scrollbar{width:4px}
.sidebar::-webkit-scrollbar-thumb{background:var(--green);border-radius:4px}
@keyframes sidebarEnter{from{transform:translateX(-24px);opacity:0}to{transform:translateX(0);opacity:1}}

.brand{display:flex;align-items:center;gap:12px;padding:5px 9px 23px;border-bottom:1px solid var(--line)}
.logo{width:46px;height:46px;display:grid;place-items:center;border-radius:14px;color:#06121a;
  font-size:25px;font-weight:900;background:linear-gradient(135deg,var(--green),var(--cyan));
  box-shadow:0 0 25px #00f5b855,inset 0 1px #fff8;position:relative;isolation:isolate;
  animation:logoPulse 3s ease-in-out infinite;font-family:var(--font-hero)}
.logo:after{content:"";position:absolute;inset:-5px;border:1px solid var(--green);border-radius:17px;
  opacity:0;animation:logoRing 2.8s ease-out infinite;z-index:-1}
@keyframes logoPulse{50%{box-shadow:0 0 12px #00f5b855,0 0 35px #00f5b855}}
@keyframes logoRing{0%{transform:scale(.8);opacity:.7}100%{transform:scale(1.55);opacity:0}}
.brand strong{display:block;font:700 12px var(--font-display);letter-spacing:1.5px;color:var(--green);
  text-shadow:0 0 8px rgba(0,245,184,.5)}
.brand small{display:block;color:var(--muted);font-size:9px;letter-spacing:2px;margin-top:5px;
  font-family:var(--font-mono)}

/* === NAV === */
.nav{display:grid;gap:7px}
.nav button{display:flex;align-items:center;gap:13px;padding:13px 14px;
  border:1px solid transparent;border-radius:12px;background:transparent;color:#aab6d0;text-align:left;
  transition:transform .25s var(--motion-ease),border-color .25s,background .25s,box-shadow .25s;
  position:relative;overflow:hidden;font-family:var(--font-tech);font-weight:700;
  letter-spacing:.075em;text-transform:uppercase;font-size:12px}
.nav button:before{content:"";position:absolute;top:0;left:-130%;width:75%;height:100%;
  transform:skewX(-22deg);background:linear-gradient(90deg,transparent,#ffffff16,transparent);
  transition:left .65s}
.nav button:hover:before,.nav button.active:before{left:150%}
.nav button:hover,.nav button.active{color:white;border-color:#8064ff66;
  background:linear-gradient(100deg,#34205e88,#0c2630aa);
  box-shadow:inset 3px 0 var(--green),0 8px 25px #0004}
.nav button.active{color:var(--green);text-shadow:0 0 10px rgba(0,245,184,.6)}
.nav button:hover{transform:translateX(4px)}
.nav .ico{width:20px;text-align:center;font-size:17px}

.sidebar-foot{margin-top:auto;border:1px solid #00f5b844;border-radius:14px;padding:14px;
  background:linear-gradient(135deg,#062a28,#11132a);position:relative;overflow:hidden;
  display:flex;flex-direction:column;align-items:center;gap:10px}
.sidebar-foot:before{content:"";position:absolute;inset:0;
  background:radial-gradient(circle at 50% 0%,rgba(0,245,184,.15),transparent 60%);
  pointer-events:none}
.live-dot{display:inline-block;width:8px;height:8px;border-radius:50%;background:var(--green);
  box-shadow:0 0 12px var(--green);margin-right:8px;animation:dotBlink 1.5s ease-in-out infinite}
@keyframes dotBlink{50%{opacity:.35;box-shadow:0 0 2px var(--green)}}
.sidebar-foot strong{font-size:12px;color:var(--green);font-family:var(--font-tech);letter-spacing:1px}
.sidebar-foot small{display:block;color:var(--muted);font-size:10px;margin:7px 0 0 16px;
  font-family:var(--font-mono)}

/* === 3D CYBER CUBE (sidebar) === */
.cube-stage{width:80px;height:80px;perspective:400px;display:grid;place-items:center;margin:4px auto 2px}
.cube{width:44px;height:44px;position:relative;transform-style:preserve-3d;animation:cubeSpin 14s linear infinite}
.cube .face{position:absolute;width:44px;height:44px;border:1px solid rgba(0,245,184,.55);
  background:rgba(0,245,184,.04);box-shadow:inset 0 0 12px rgba(0,245,184,.25),0 0 8px rgba(0,245,184,.15)}
.cube .f1{transform:translateZ(22px)}.cube .f2{transform:rotateY(180deg) translateZ(22px)}
.cube .f3{transform:rotateY(90deg) translateZ(22px);border-color:rgba(155,101,255,.55);background:rgba(155,101,255,.05)}
.cube .f4{transform:rotateY(-90deg) translateZ(22px);border-color:rgba(155,101,255,.55);background:rgba(155,101,255,.05)}
.cube .f5{transform:rotateX(90deg) translateZ(22px);border-color:rgba(50,217,255,.55);background:rgba(50,217,255,.05)}
.cube .f6{transform:rotateX(-90deg) translateZ(22px);border-color:rgba(50,217,255,.55);background:rgba(50,217,255,.05)}
@keyframes cubeSpin{0%{transform:rotateX(-20deg) rotateY(0deg)}100%{transform:rotateX(-20deg) rotateY(360deg)}}

/* === MAIN === */
main{min-width:0;padding:26px clamp(16px,3vw,42px) 40px;position:relative;z-index:10}
.topbar{display:flex;align-items:center;justify-content:space-between;gap:15px;margin-bottom:24px}
.top-left{display:flex;align-items:center;gap:13px}
h1{font:700 clamp(17px,2vw,24px) var(--font-display);letter-spacing:.06em;margin:0;
  position:relative;display:inline-block;color:#f0f6ff;text-shadow:0 0 18px rgba(0,245,184,.25),0 0 4px rgba(255,255,255,.4)}
.subtitle{color:var(--muted);font-size:12px;margin:7px 0 0;font-family:var(--font-mono);letter-spacing:.5px;min-height:16px}

/* Glitch text */
.glitch{position:relative;display:inline-block}
.glitch::before,.glitch::after{content:attr(data-text);position:absolute;top:0;left:0;width:100%;height:100%;pointer-events:none;overflow:hidden}
.glitch::before{color:var(--cyan);z-index:-1;animation:glitch1 3.2s infinite linear alternate;clip-path:polygon(0 0,100% 0,100% 45%,0 45%)}
.glitch::after{color:var(--pink);z-index:-2;animation:glitch2 2.7s infinite linear alternate;clip-path:polygon(0 55%,100% 55%,100% 100%,0 100%)}
@keyframes glitch1{0%,85%,100%{transform:translate(0)}86%{transform:translate(-2px,-1px)}88%{transform:translate(2px,1px)}90%{transform:translate(-1px,1px)}92%{transform:translate(1px,-1px)}}
@keyframes glitch2{0%,80%,100%{transform:translate(0)}82%{transform:translate(2px,1px)}84%{transform:translate(-2px,-1px)}86%{transform:translate(1px,1px)}88%{transform:translate(-1px,-1px)}}

.top-actions{display:flex;gap:9px;align-items:center;flex-wrap:wrap}
.top-status{font-size:11px;color:var(--green);border:1px solid #00f5b844;background:#062b26;padding:9px 12px;border-radius:30px;font-family:var(--font-tech);letter-spacing:1.2px;text-transform:uppercase;animation:statusGlow 2.4s ease-in-out infinite}
@keyframes statusGlow{50%{box-shadow:0 0 18px #00f5b822;border-color:#00f5b899}}
.mobile-menu{display:none;background:#17152b;border:1px solid var(--line);border-radius:10px;color:white;padding:9px 12px;font-size:20px}

/* === STYLISH 3D BUTTONS === */
.btn,button.btn{
  --btn-h:11px 14px;border:1px solid rgba(50,217,255,.4);border-radius:11px;padding:var(--btn-h);
  font-weight:700;font-size:12px;color:#061511;
  background:linear-gradient(120deg,var(--green),#67ffd5);
  box-shadow:0 1px 0 rgba(255,255,255,.35) inset,0 -1px 0 rgba(0,0,0,.25) inset,0 4px 0 #033f31,0 7px 0 rgba(0,0,0,.35),0 12px 24px rgba(0,245,184,.25),0 0 24px rgba(0,245,184,.15);
  transition:all .22s cubic-bezier(.2,.8,.2,1);position:relative;isolation:isolate;overflow:hidden;
  font-family:var(--font-tech);letter-spacing:.075em;
  text-transform:uppercase;display:inline-flex;align-items:center;justify-content:center;gap:6px;
}
.btn:before{content:"";position:absolute;inset:-80% -35%;z-index:-1;pointer-events:none;background:linear-gradient(110deg,transparent 38%,rgba(255,255,255,.35) 49%,transparent 60%);transform:translateX(-75%) rotate(8deg);transition:transform .7s cubic-bezier(.2,.7,.2,1)}
.btn:hover:before{transform:translateX(75%) rotate(8deg)}
.btn:after{content:"";position:absolute;inset:0;border-radius:inherit;pointer-events:none;opacity:0;box-shadow:inset 0 0 22px rgba(255,255,255,.35);transition:opacity .25s}
.btn:hover:after{opacity:1}
.btn:hover{transform:translateY(-4px) scale(1.025);filter:brightness(1.13) saturate(1.15);box-shadow:0 1px 0 rgba(255,255,255,.45) inset,0 -1px 0 rgba(0,0,0,.25) inset,0 8px 0 #033f31,0 14px 0 rgba(0,0,0,.35),0 22px 40px rgba(0,245,184,.35),0 0 32px rgba(0,245,184,.35)}
.btn:active{transform:translateY(-1px) scale(.97);box-shadow:0 1px 0 rgba(255,255,255,.3) inset,0 3px 0 #033f31,0 5px 0 rgba(0,0,0,.35),0 8px 16px rgba(0,245,184,.3)}
.btn.secondary{color:#dce6ff;background:linear-gradient(135deg,#0e1730 0%,#1a2340 50%,#0e1730 100%);border-color:rgba(128,113,228,.5);box-shadow:0 1px 0 rgba(255,255,255,.12) inset,0 -1px 0 rgba(0,0,0,.4) inset,0 4px 0 #060814,0 7px 0 rgba(0,0,0,.4),0 12px 24px rgba(128,113,228,.2),0 0 0 1px rgba(155,101,255,.15)}
.btn.secondary:hover{filter:brightness(1.2);border-color:rgba(168,149,255,.9);box-shadow:0 1px 0 rgba(255,255,255,.2) inset,0 8px 0 #060814,0 14px 0 rgba(0,0,0,.4),0 22px 40px rgba(155,101,255,.35),0 0 32px rgba(155,101,255,.3)}
.btn.danger{color:#ffb8cc;background:linear-gradient(135deg,#3a1428 0%,#2a1836 50%,#3a1428 100%);border-color:rgba(255,79,140,.5);box-shadow:0 1px 0 rgba(255,255,255,.12) inset,0 -1px 0 rgba(0,0,0,.4) inset,0 4px 0 #150610,0 7px 0 rgba(0,0,0,.4),0 12px 24px rgba(255,79,140,.2)}
.btn.danger:hover{filter:brightness(1.2);border-color:rgba(255,79,140,.9);box-shadow:0 1px 0 rgba(255,255,255,.2) inset,0 8px 0 #150610,0 14px 0 rgba(0,0,0,.4),0 22px 40px rgba(255,79,140,.4),0 0 32px rgba(255,79,140,.3)}
.btn.full{width:100%}
.btn:focus-visible{outline:2px solid var(--green);outline-offset:3px;box-shadow:0 0 0 5px rgba(0,245,184,.12),0 0 24px rgba(0,245,184,.35)}

/* === STATS === */
.stats{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:14px;margin-bottom:18px}
.stat{position:relative;overflow:hidden;border:1px solid var(--line);border-radius:var(--radius);padding:18px;background:linear-gradient(145deg,rgba(22,25,49,.96),rgba(9,18,30,.96));box-shadow:var(--shadow);transition:transform .25s,border-color .25s;animation:panelArrive .65s var(--motion-ease) both}
.stats .stat:nth-child(2){animation-delay:.07s}.stats .stat:nth-child(3){animation-delay:.14s}.stats .stat:nth-child(4){animation-delay:.21s}
@keyframes panelArrive{from{opacity:0;transform:translateY(15px) scale(.985)}to{opacity:1;transform:translateY(0) scale(1)}}
.stat:hover{transform:translateY(-4px);border-color:#00f5b877}
.stat:after{content:"";position:absolute;inset:0;border-radius:inherit;pointer-events:none;background:linear-gradient(135deg,rgba(255,255,255,.055),transparent 28%,transparent 72%,rgba(50,217,255,.045));opacity:.7}
.stat:before{content:"";position:absolute;width:120px;height:120px;right:-45px;top:-55px;border-radius:50%;background:var(--glow,var(--green));filter:blur(55px);opacity:.22;pointer-events:none}
.stat .stat-icon{font-size:20px;color:var(--glow,var(--green));position:relative;z-index:1;filter:drop-shadow(0 0 10px currentColor)}
.stat label{color:var(--muted);font-size:11px;margin-top:15px;display:block;font-family:var(--font-mono);letter-spacing:1.5px;text-transform:uppercase}
.stat strong{display:block;font:700 29px var(--font-display);margin:6px 0 5px;letter-spacing:.5px;background:linear-gradient(100deg,#fff,#a5ffe8 50%,#b9a4ff);background-clip:text;-webkit-background-clip:text;color:transparent;filter:drop-shadow(0 0 12px rgba(0,245,184,.3))}
.stat small{font-size:10px;color:var(--glow,var(--green));font-family:var(--font-mono)}

/* === CARDS === */
.card{border:1px solid var(--line);border-radius:var(--radius);background:linear-gradient(145deg,rgba(17,21,42,.96),rgba(8,15,27,.98));margin-bottom:18px;box-shadow:var(--shadow);overflow:hidden;position:relative;transition:border-color .25s,box-shadow .25s,transform .25s;animation:panelArrive .65s var(--motion-ease) both}
.card:hover{border-color:#8a70ff66;box-shadow:0 18px 60px #0007,0 0 24px #7654ff12}
.card:after{content:"";position:absolute;inset:0;border-radius:inherit;pointer-events:none;background:linear-gradient(135deg,rgba(255,255,255,.055),transparent 28%,transparent 72%,rgba(50,217,255,.045));opacity:.7}
.card:before{content:"";position:absolute;inset:6px;pointer-events:none;z-index:2;border-radius:12px;
  background-image:linear-gradient(var(--green),var(--green)),linear-gradient(var(--green),var(--green)),linear-gradient(var(--cyan),var(--cyan)),linear-gradient(var(--cyan),var(--cyan)),linear-gradient(var(--purple),var(--purple)),linear-gradient(var(--purple),var(--purple)),linear-gradient(var(--pink),var(--pink)),linear-gradient(var(--pink),var(--pink));
  background-repeat:no-repeat;background-size:14px 1px,1px 14px,14px 1px,1px 14px,14px 1px,1px 14px,14px 1px,1px 14px;
  background-position:0 0,0 0,100% 0,100% 0,0 100%,0 100%,100% 100%,100% 100%;opacity:.35;transition:opacity .3s}
.card:hover:before{opacity:.85}

.card-head{padding:16px 19px;border-bottom:1px solid var(--line);display:flex;justify-content:space-between;align-items:center;gap:12px;background:linear-gradient(90deg,#ffffff05,transparent);position:relative;z-index:3}
.card-head h2{font-size:14px;margin:0;color:#e8eaff;font-weight:700;font-family:var(--font-display);letter-spacing:.08em}
.card-head h2 span{color:var(--green);margin-right:8px;display:inline-block;filter:drop-shadow(0 0 8px currentColor);animation:iconFloat 3s ease-in-out infinite}
@keyframes iconFloat{50%{transform:translateY(-2px)}}
.card-body{padding:18px;position:relative;z-index:3}

.content-grid{display:grid;grid-template-columns:1.08fr .92fr;gap:18px;align-items:start}
.hero-grid{display:grid;grid-template-columns:minmax(0,1.35fr) minmax(250px,.65fr);gap:16px;margin-bottom:18px}

/* === PAGE SECTIONS & BACKGROUNDS === */
.page-section{position:relative;overflow:hidden;display:none;animation:fade .25s ease;min-height:80vh}
.page-section.active{display:block}
.page-content{position:relative;z-index:2}

/* 3D Background Containers */
.bg-anim-container {
  position: absolute; inset: 0; width: 100%; height: 100%;
  pointer-events: none; z-index: 0; overflow: hidden;
}
.bg-anim-container canvas { width: 100% !important; height: 100% !important; display: block; }

/* === DASHBOARD & SETTINGS (Three.js) === */
#globe, #bg-settings { position: absolute; inset: 0; z-index: 0; pointer-events: none; }
#globe canvas, #bg-settings canvas { width:100%!important;height:100%!important; }

/* === API KEYS (Key Tunnel) === */
#keys-tunnel-stage { position: absolute; inset: 0; perspective: 600px; perspective-origin: 50% 50%; background: radial-gradient(ellipse at 50% 50%, rgba(10,20,35,0.6) 0%, rgba(0,0,0,1) 70%); overflow: hidden; z-index: 1; }
#keys-tunnel { position: absolute; inset: 0; transform-style: preserve-3d; width: 100%; height: 100%; }
.code-line { position: absolute; left: 50%; top: 50%; white-space: nowrap; font-family: "Share Tech Mono", monospace; font-weight: 600; letter-spacing: 0.5px; will-change: transform, opacity; text-shadow: 0 0 8px currentColor, 0 0 18px currentColor; transform-origin: center center; font-size: 16px; opacity: 0; }
.code-orange { color: #ff7a33; } .code-cyan { color: #4ad7ff; } .code-highlight { color: #4ad7ff; font-weight: 800; letter-spacing: 3px; text-transform: uppercase; }
#page-keys .page-content { z-index: 5; }
#page-keys .card { background: rgba(17,21,42,.75); backdrop-filter: blur(12px); -webkit-backdrop-filter: blur(12px); }

/* === GENERATE KEY (Credit.txt Code Scroll) === */
#bg-generate-scroll { position: absolute; inset: 0; z-index: 0; background: radial-gradient(ellipse at 50% 40%, rgba(20,35,55,0.9) 0%, rgba(4,7,12,1) 75%); overflow: hidden; }
.scroll-col { position: absolute; top: 0; white-space: pre; font-family: "Consolas", monospace; font-weight: 600; color: #e8f1ff; line-height: 1.9; will-change: transform; }
.scroll-col.back { color: #7f93ac; filter: blur(1.4px); opacity: 0.55; }
.scroll-col .hl { color: #fff; text-shadow: 0 0 6px rgba(255,255,255,0.6); font-weight: 800; letter-spacing: 1px; }
#page-generate .card { background: rgba(17,21,42,.8); backdrop-filter: blur(12px); -webkit-backdrop-filter: blur(12px); border-color: rgba(50,217,255,.3); }

/* === SEARCH LOGS (Server Network) === */
#bg-logs-network { position: absolute; inset: 0; z-index: 0; background: radial-gradient(ellipse at 50% 45%, rgba(20,45,65,0.9) 0%, rgba(3,8,14,1) 80%); overflow: hidden; }
#logs-rack { position: absolute; left: 50%; top: 52%; transform: translate(-50%,-50%); width: 62%; max-width: 520px; display: flex; flex-direction: column; gap: 14px; filter: saturate(1.1) brightness(0.9); opacity: 0.5; }
.unit { background: linear-gradient(180deg,#1b2a36,#0c151c); border: 1px solid rgba(140,200,230,0.25); border-radius: 4px; padding: 8px 10px; display: flex; gap: 5px; flex-wrap: wrap; box-shadow: inset 0 0 20px rgba(0,0,0,0.6); }
.bay { width: 9px; height: 22px; background: linear-gradient(180deg,#2a3d4a,#0a1116); border-radius: 1px; position: relative; }
.bay::after { content: ""; position: absolute; top: 3px; left: 50%; width: 3px; height: 3px; border-radius: 50%; background: #4ad7ff; box-shadow: 0 0 4px #4ad7ff; transform: translateX(-50%); animation: blink 2.4s infinite; animation-delay: calc(var(--d, 0) * 0.1s); }
@keyframes blink { 0%,100% { opacity: 1; } 50% { opacity: 0.15; } }
#logs-canvas { position: absolute; inset: 0; width: 100%; height: 100%; opacity: 0.6; }
.logs-codecol { position: absolute; top: 0; white-space: pre; font-family: "Consolas", monospace; font-weight: 600; line-height: 1.85; color: #8fe0ff; text-shadow: 0 0 6px rgba(143,224,255,0.55); mix-blend-mode: screen; will-change: transform; opacity: 0.4; }
#page-logs .card { background: rgba(17,21,42,.8); backdrop-filter: blur(12px); -webkit-backdrop-filter: blur(12px); }

/* === BOT MANAGER (Data Warp Lines) === */
#bg-bots-warp { position: absolute; inset: 0; z-index: 0; background: #000; overflow: hidden; }
#bots-canvas { position: absolute; inset: 0; width: 100%; height: 100%; }
#page-bots .card { background: rgba(17,21,42,.8); backdrop-filter: blur(12px); -webkit-backdrop-filter: blur(12px); }

/* === CREDITS (Earth Satellite Network) === */
#bg-credits-earth { position: absolute; inset: 0; z-index: 0; background: radial-gradient(ellipse at 50% 20%, rgba(10,30,60,0.9) 0%, rgba(1,4,10,1) 70%); overflow: hidden; }
#credits-stars, #credits-rings { position: absolute; inset: 0; width: 100%; height: 100%; }
#credits-earth { position: absolute; left: 50%; bottom: -55%; width: 140%; aspect-ratio: 1/1; transform: translateX(-50%); border-radius: 50%; background: radial-gradient(circle at 38% 30%, rgba(150,210,255,0.95) 0%, rgba(70,150,230,0.95) 10%, rgba(20,80,160,1) 32%, rgba(6,35,80,1) 58%, rgba(1,10,28,1) 82%, rgba(0,3,10,1) 100%); box-shadow: 0 0 110px 14px rgba(60,150,255,0.5), inset 25px -25px 100px rgba(0,0,0,0.7), inset -10px 10px 60px rgba(180,220,255,0.15); overflow: hidden; }
#credits-earth::before { content: ""; position: absolute; inset: 0; background-image: radial-gradient(ellipse 18% 10% at 28% 22%, rgba(70,160,90,0.55) 0%, rgba(70,160,90,0) 70%), radial-gradient(ellipse 12% 16% at 45% 16%, rgba(80,170,100,0.5) 0%, rgba(80,170,100,0) 70%), radial-gradient(ellipse 22% 9% at 62% 30%, rgba(60,150,85,0.5) 0%, rgba(60,150,85,0) 70%), radial-gradient(ellipse 10% 14% at 20% 42%, rgba(75,165,95,0.45) 0%, rgba(75,165,95,0) 70%), radial-gradient(ellipse 16% 8% at 75% 20%, rgba(65,155,90,0.45) 0%, rgba(65,155,90,0) 70%), radial-gradient(ellipse 14% 11% at 52% 42%, rgba(70,160,95,0.4) 0%, rgba(70,160,95,0) 70%), radial-gradient(circle at 34% 26%, rgba(255,230,150,0.35) 0 3px, transparent 4px), radial-gradient(circle at 48% 18%, rgba(255,230,150,0.3) 0 2px, transparent 3px), radial-gradient(circle at 63% 28%, rgba(255,230,150,0.35) 0 3px, transparent 4px), radial-gradient(circle at 24% 40%, rgba(255,230,150,0.3) 0 2px, transparent 3px), radial-gradient(circle at 70% 22%, rgba(255,230,150,0.3) 0 2px, transparent 3px), radial-gradient(circle at 55% 40%, rgba(255,230,150,0.25) 0 2px, transparent 3px); background-size: 200% 200%; background-position: center top; opacity: 0.9; mix-blend-mode: screen; animation: rotateMap 55s linear infinite; }
#credits-earth::after { content: ""; position: absolute; inset: 0; background-image: radial-gradient(ellipse 20% 6% at 30% 18%, rgba(255,255,255,0.35) 0%, transparent 70%), radial-gradient(ellipse 14% 5% at 55% 28%, rgba(255,255,255,0.3) 0%, transparent 70%), radial-gradient(ellipse 18% 5% at 70% 16%, rgba(255,255,255,0.3) 0%, transparent 70%), radial-gradient(ellipse 12% 4% at 40% 38%, rgba(255,255,255,0.25) 0%, transparent 70%); background-size: 230% 230%; background-position: center top; opacity: 0.6; mix-blend-mode: screen; animation: rotateMap 38s linear infinite reverse; }
@keyframes rotateMap { from { background-position: 0% top; } to { background-position: -100% top; } }
#credits-glow { position: absolute; left: 50%; bottom: -55%; width: 160%; aspect-ratio: 1/1; transform: translateX(-50%); border-radius: 50%; box-shadow: 0 0 160px 60px rgba(60,160,255,0.28); pointer-events: none; }
#credits-rim { position: absolute; left: 50%; bottom: -55%; width: 140%; aspect-ratio: 1/1; transform: translateX(-50%); border-radius: 50%; box-shadow: 0 0 0 1px rgba(150,210,255,0.25) inset, 0 0 40px 6px rgba(130,200,255,0.5); pointer-events: none; }
.credits-sat { position: absolute; width: 26px; height: 14px; pointer-events: none; transition: transform 0.1s linear; }
.credits-sat .body { position: absolute; left: 50%; top: 50%; width: 7px; height: 5px; background: linear-gradient(135deg,#f2f8ff,#b9cfe6); border-radius: 1px; transform: translate(-50%,-50%); box-shadow: 0 0 5px rgba(220,240,255,0.95); }
.credits-sat .antenna { position: absolute; left: 50%; top: -4px; width: 1px; height: 4px; background: rgba(220,240,255,0.8); transform: translateX(-50%); }
.credits-sat .antenna::after { content: ""; position: absolute; top: -2px; left: 50%; width: 3px; height: 3px; border-radius: 50%; background: rgba(220,240,255,0.9); transform: translateX(-50%); }
.credits-sat .panel { position: absolute; top: 50%; width: 9px; height: 4px; background: repeating-linear-gradient(90deg, #3a6fb0 0px, #3a6fb0 2px, #5a93d8 2px, #5a93d8 4px); border: 0.5px solid rgba(180,215,255,0.7); transform: translateY(-50%); box-shadow: 0 0 3px rgba(120,180,255,0.6); }
.credits-sat .panel.l { left: -11px; } .credits-sat .panel.r { right: -11px; }
#page-credits .card { background: rgba(17,21,42,.8); backdrop-filter: blur(12px); -webkit-backdrop-filter: blur(12px); }

/* === REALISTIC EARTH (Dashboard) === */
.globe-card{min-height:340px;position:relative;overflow:hidden;background:radial-gradient(ellipse at 72% 50%,#30216b88,transparent 45%),linear-gradient(130deg,#0b1d2c,#10112a 70%)}
.globe-card:after{content:"";position:absolute;inset:-80% -20%;pointer-events:none;background:conic-gradient(from 0deg,transparent 0 75%,#00f5b815 83%,transparent 90%);animation:globeSweep 14s linear infinite;z-index:1}
@keyframes globeSweep{to{transform:rotate(360deg)}}
.globe-copy{position:absolute;left:22px;top:24px;z-index:4;max-width:48%;pointer-events:none;animation:copyReveal .9s .15s both;text-shadow:0 2px 10px rgba(0,0,0,.8)}
@keyframes copyReveal{from{opacity:0;transform:translateX(-12px)}to{opacity:1;transform:translateX(0)}}
.eyebrow{font:600 10px var(--font-display);letter-spacing:2.5px;color:var(--green);text-shadow:0 0 10px rgba(0,245,184,.6);font-family:var(--font-mono)}
.globe-copy h2{font:700 clamp(19px,2.4vw,29px) var(--font-hero);line-height:1.35;margin:12px 0 8px;color:#f5f9ff;text-shadow:0 0 20px rgba(50,217,255,.5),0 0 40px rgba(155,101,255,.25);letter-spacing:.04em}
.globe-copy p{color:#b0c4de;font-size:12px;line-height:1.6;font-family:var(--font-mono)}
.globe-wrap{position:absolute;inset:0 0 0 30%;min-width:220px;z-index:2}

/* === MINI METRICS === */
.mini-metrics{display:grid;gap:14px}
.mini-panel{border:1px solid var(--line);border-radius:var(--radius);padding:17px;background:linear-gradient(145deg,#17132c,#0b1827);display:flex;align-items:center;justify-content:space-between;min-height:126px;position:relative;overflow:hidden;transition:transform .25s var(--motion-ease),border-color .25s}
.mini-panel:after{content:"";position:absolute;inset:0;border-radius:inherit;pointer-events:none;background:linear-gradient(135deg,rgba(255,255,255,.055),transparent 28%,transparent 72%,rgba(50,217,255,.045));opacity:.7}
.mini-panel:hover{transform:translateY(-3px);border-color:#00f5b855}
.mini-panel small{color:var(--muted);font-size:11px;font-family:var(--font-mono);letter-spacing:1px;text-transform:uppercase}
.mini-panel strong{display:block;font:700 25px var(--font-display);margin:8px 0;background:linear-gradient(100deg,#fff,#a5ffe8 50%,#b9a4ff);background-clip:text;-webkit-background-clip:text;color:transparent;filter:drop-shadow(0 0 12px rgba(0,245,184,.3))}
.mini-panel .mini-icon{font-size:30px;color:var(--purple);filter:drop-shadow(0 0 12px currentColor);animation:iconFloat 3s ease-in-out infinite}

/* === FORM === */
.form-grid{display:grid;grid-template-columns:1fr 1fr;gap:16px}
.field{display:grid;gap:8px}
.field.full{grid-column:1/-1}
.field label{font-size:11px;color:#b4c2dc;font-family:var(--font-mono);letter-spacing:1px;text-transform:uppercase}
.field input,.field select,.search,.field textarea{width:100%;padding:12px 13px;color:var(--text);background:#080d1b;border:1px solid #48416f;border-radius:10px;outline:none;transition:border-color .2s,box-shadow .2s;font-family:var(--font-mono);font-size:13px}
.field input:focus,.field select:focus,.search:focus,.field textarea:focus{border-color:var(--green);box-shadow:0 0 0 3px #00f5b817,0 0 18px #00f5b812}
.field select option{background:#10152a}

/* === KEY ROW === */
.key-row{display:grid;grid-template-columns:28px minmax(0,1fr) auto 30px;gap:10px;padding:13px 2px;border-bottom:1px solid #ffffff12;align-items:center;transition:background .2s,padding .2s}
.key-row:hover{background:#ffffff08;padding-left:8px;padding-right:8px}
.key-main{min-width:0}
.key-main strong{font:12px var(--font-mono);display:block;overflow-wrap:anywhere;color:#e8f0ff}
.key-main small{color:var(--muted);font-size:10px;font-family:var(--font-mono)}
.status{font-size:9px;padding:6px 9px;border-radius:20px;font-weight:800;letter-spacing:.5px;background:#063c30;color:var(--green);font-family:var(--font-tech);border:1px solid rgba(0,245,184,.3);box-shadow:0 0 12px rgba(0,245,184,.2)}
.status.expired,.status.blocked{background:#45152a;color:#ff8bab;border-color:rgba(255,79,140,.4);box-shadow:0 0 12px rgba(255,79,140,.2)}
.status.revoked{background:#2b2049;color:#c2a6ff;border-color:rgba(155,101,255,.4)}

/* === LOG TABLE === */
.log-table{width:100%;border-collapse:collapse;min-width:520px}
.log-table th{text-align:left;padding:11px;color:var(--muted);font-size:10px;letter-spacing:.7px;text-transform:uppercase;border-bottom:1px solid var(--line);font-family:var(--font-mono)}
.log-table td{padding:11px;font-size:11px;border-bottom:1px solid #ffffff10;font-family:var(--font-mono)}
.log-table tr:hover td{background:#ffffff05}

/* === SWITCH === */
.switch{position:relative;display:inline-block;width:46px;height:24px}
.switch input{opacity:0;width:0;height:0}
.slider{position:absolute;cursor:pointer;inset:0;background:#394257;transition:.3s;border-radius:24px}
.slider:before{position:absolute;content:"";height:18px;width:18px;left:3px;bottom:3px;background:white;transition:.3s;border-radius:50%}
.switch input:checked+.slider{background:var(--green);box-shadow:0 0 12px rgba(0,245,184,.5)}
.switch input:checked+.slider:before{transform:translateX(22px)}

/* === TOAST === */
.toast{position:fixed;right:20px;bottom:20px;padding:13px 17px;border:1px solid var(--green);border-radius:12px;background:#09251f;color:#d9fff2;display:none;z-index:1200;box-shadow:var(--shadow);max-width:min(90vw,440px);font-family:var(--font-mono);font-size:12px}
.toast.show{display:block;animation:toastIn .35s var(--motion-ease)}
@keyframes toastIn{from{opacity:0;transform:translateY(12px) scale(.97)}to{opacity:1;transform:none}}

/* === MODAL === */
.modal{display:none;position:fixed;inset:0;background:#02030bd9;backdrop-filter:blur(8px);z-index:1100;justify-content:center;align-items:center;padding:16px}
.modal .card{width:min(440px,100%);margin:0}
.modal[style*="flex"] .card{animation:modalPop .3s var(--motion-ease)}
@keyframes modalPop{from{opacity:0;transform:translateY(12px) scale(.96)}to{opacity:1;transform:none}}
.modal textarea{resize:vertical}

.detail-top{display:flex;justify-content:space-between;align-items:center;gap:10px}
.detail-top h3{font:12px var(--font-mono);overflow-wrap:anywhere;color:#dff6ff}
.actions{display:grid;gap:8px;margin-top:14px}

/* === TERMINAL === */
.cyber-row{display:grid;grid-template-columns:1.15fr .85fr;gap:18px;margin-bottom:18px}
.terminal{background:#04080f;border:1px solid #0f2a24;border-radius:12px;padding:14px;height:230px;overflow:hidden;position:relative;font-family:var(--font-mono);font-size:12px;line-height:1.7;box-shadow:inset 0 0 40px rgba(0,245,184,.06)}
.terminal:before{content:"";position:absolute;inset:0;pointer-events:none;background:repeating-linear-gradient(to bottom,transparent 0,transparent 2px,rgba(0,245,184,.03) 3px);z-index:1}
.term-line{white-space:nowrap;overflow:hidden;text-overflow:ellipsis;color:#7de8c5;opacity:0;animation:termIn .35s ease forwards}
.term-line .ts{color:#3a7c6c}.term-line .ok{color:var(--green);text-shadow:0 0 8px rgba(0,245,184,.7)}.term-line .warn{color:#ffb347}.term-line .err{color:var(--pink)}.term-line .hex{color:var(--cyan)}
@keyframes termIn{to{opacity:1}}
.terminal .cursor{display:inline-block;width:8px;height:14px;background:var(--green);vertical-align:middle;animation:cursorBlink 1s steps(2) infinite;margin-left:2px;box-shadow:0 0 8px var(--green)}
@keyframes cursorBlink{50%{opacity:0}}

/* === HEX TICKER === */
.hex-ticker{display:flex;align-items:center;gap:10px;padding:8px 14px;border:1px solid rgba(0,245,184,.2);border-radius:8px;background:rgba(4,8,15,.6);margin-bottom:14px;font-family:var(--font-mono);font-size:11px;overflow:hidden;position:relative;backdrop-filter:blur(6px);z-index:2}
.hex-ticker .label{color:var(--green);letter-spacing:2px;flex-shrink:0;text-shadow:0 0 8px rgba(0,245,184,.6);font-family:var(--font-tech);font-weight:700}
.hex-ticker .stream{flex:1;overflow:hidden;white-space:nowrap;color:var(--cyan);opacity:.8;text-shadow:0 0 6px rgba(50,217,255,.4)}
.hex-ticker .stream span{display:inline-block;animation:hexScroll 20s linear infinite;padding-left:100%}
@keyframes hexScroll{to{transform:translateX(-100%)}}

/* === RESIZE === */
@media(max-width:1050px){
  .stats{grid-template-columns:repeat(2,1fr)}
  .hero-grid{grid-template-columns:1fr}
  .mini-metrics{grid-template-columns:1fr 1fr}
  .content-grid{grid-template-columns:1fr}
  .cyber-row{grid-template-columns:1fr}
}
@media(max-width:900px){
  .app{display:block}
  .sidebar{position:fixed;left:-280px;width:258px;transition:left .28s;height:100vh}
  .sidebar.open{left:0;box-shadow:20px 0 60px #0009}
  main{padding:17px 14px 32px}
  .mobile-menu{display:block}
  .topbar{align-items:flex-start}
  .top-actions{flex-wrap:wrap;justify-content:flex-end}
  .top-status{display:none}
  body:after{opacity:.2}
}
@media(max-width:560px){
  .stats{gap:9px}
  .stat{padding:14px}
  .stat strong{font-size:22px}
  .card-body{padding:14px}
  .card-head{padding:14px}
  .form-grid{grid-template-columns:1fr}
  .field.full{grid-column:auto}
  .topbar{flex-wrap:wrap}
  .top-actions{width:100%;justify-content:flex-start}
  .globe-card{min-height:300px}
  .globe-copy{max-width:60%;left:15px;top:18px}
  .globe-copy h2{font-size:18px}
  .globe-wrap{left:35%}
  .mini-metrics{grid-template-columns:1fr 1fr}
  .mini-panel{padding:12px;min-height:105px}
  .mini-panel strong{font-size:19px}
}
@media(prefers-reduced-motion:reduce){
  *,*:before,*:after{animation-duration:.01ms!important;animation-iteration-count:1!important;scroll-behavior:auto!important;transition-duration:.01ms!important}
}
</style>
</head>
<body>

<div class="app">
<aside class="sidebar" id="sidebar">
  <div class="brand">
    <div class="logo">ϟ</div>
    <div>
      <strong>CYBER INSIGHT</strong>
      <small>SUPERADMIN CONSOLE</small>
    </div>
  </div>

  <nav class="nav">
    <button class="active" onclick="showPage('dashboard',this)"><span class="ico">⌂</span>Dashboard</button>
    <button onclick="showPage('keys',this)"><span class="ico">⚿</span>API Keys</button>
    <button onclick="showPage('generate',this)"><span class="ico">＋</span>Generate Key</button>
    <button onclick="showPage('logs',this)"><span class="ico">⌕</span>Search Logs</button>
    <button onclick="showPage('bots',this)"><span class="ico">🤖</span>Bot Manager</button>
    <button onclick="showPage('credits',this)"><span class="ico">◈</span>Credits</button>
    <button onclick="showPage('settings',this)"><span class="ico">⚙</span>Settings</button>
  </nav>

  <div class="sidebar-foot">
    <div class="cube-stage">
      <div class="cube">
        <div class="face f1"></div><div class="face f2"></div>
        <div class="face f3"></div><div class="face f4"></div>
        <div class="face f5"></div><div class="face f6"></div>
      </div>
    </div>
    <strong><i class="live-dot"></i> SYSTEM ONLINE</strong>
    <small>Control center connected</small>
  </div>
</aside>

<main>
<header class="topbar">
  <div class="top-left">
    <button class="mobile-menu" onclick="$('sidebar').classList.toggle('open')">☰</button>
    <div>
      <h1 class="glitch" data-text="PHONE NUMBER DATABASE 1">PHONE NUMBER DATABASE 1</h1>
      <p class="subtitle">Multi-Bot Control System · Command Center</p>
    </div>
  </div>
  <div class="top-actions">
    <span class="top-status"><i class="live-dot"></i> LIVE SYSTEM</span>
    <a href="/client-portal" target="_blank" rel="noopener" class="btn secondary" style="text-decoration:none">👤 Client Portal</a>
    <button class="btn secondary" onclick="loadData()">↻ Refresh</button>
  </div>
</header>

<!-- ===================== DASHBOARD ===================== -->
<section id="page-dashboard" class="page-section active">
  <div id="globe" class="bg-anim-container"></div>
  <div class="page-content">
    <div class="hex-ticker">
      <span class="label">◈ HEX</span>
      <div class="stream"><span id="hexStream">0x0000 0x0000 0x0000</span></div>
    </div>

    <div class="hero-grid">
      <article class="card globe-card" style="background:transparent;border:none;box-shadow:none;">
        <div class="globe-copy">
          <div class="eyebrow">CYBER INSIGHT / LIVE</div>
          <h2>Command<br>Center</h2>
          <p>Monitor your API ecosystem, bots and database activity from one place.</p>
        </div>
      </article>
      <div class="mini-metrics">
        <div class="mini-panel">
          <div>
            <small>API REQUESTS</small>
            <strong id="heroRequests">0</strong>
            <small style="color:var(--green)">All-time activity</small>
          </div>
          <span class="mini-icon">ϟ</span>
        </div>
        <div class="mini-panel">
          <div>
            <small>ACTIVE KEYS</small>
            <strong id="heroActive">0</strong>
            <small style="color:var(--cyan)">Currently enabled</small>
          </div>
          <span class="mini-icon" style="color:var(--cyan)">⚿</span>
        </div>
      </div>
    </div>

    <section class="stats">
      <article class="stat" style="--glow:var(--green)"><div class="stat-icon">⚿</div><label>Total Keys</label><strong id="totalStat">0</strong><small>↗ Created</small></article>
      <article class="stat" style="--glow:var(--cyan)"><div class="stat-icon">ϟ</div><label>Active</label><strong id="activeStat">0</strong><small>● Enabled</small></article>
      <article class="stat" style="--glow:var(--purple)"><div class="stat-icon">⇄</div><label>Requests</label><strong id="requestStat">0</strong><small>↗ All time</small></article>
      <article class="stat" style="--glow:var(--pink)"><div class="stat-icon">⊘</div><label>Blocked</label><strong id="blockedStat">0</strong><small style="color:var(--pink)">● Restricted</small></article>
    </section>

    <div class="cyber-row">
      <article class="card">
        <div class="card-head">
          <h2><span>▸</span>Live System Terminal</h2>
          <small style="color:var(--green);font-family:var(--font-mono);letter-spacing:1px"><i class="live-dot"></i> STREAMING</small>
        </div>
        <div class="card-body" style="padding:14px">
          <div class="terminal" id="terminal"></div>
        </div>
      </article>
      <article class="card">
        <div class="card-head">
          <h2><span>◉</span>Holographic Core</h2>
          <small style="color:var(--cyan);font-family:var(--font-mono);letter-spacing:1px">LIVE 3D</small>
        </div>
        <div class="card-body" style="position:relative;height:230px;padding:0;overflow:hidden">
          <div id="holoCore" style="position:absolute;inset:0"></div>
          <div style="position:absolute;inset:0;pointer-events:none;display:flex;justify-content:space-between;align-items:flex-end;padding:16px;z-index:2">
            <div style="background:rgba(4,8,15,.7);border:1px solid rgba(0,245,184,.25);border-radius:8px;padding:6px 10px;backdrop-filter:blur(6px)">
              <small style="display:block;color:var(--muted);font-size:9px;font-family:var(--font-mono);letter-spacing:1px">ENCRYPTION</small>
              <strong style="display:block;color:var(--green);font-size:13px;font-family:var(--font-tech);letter-spacing:1px;text-shadow:0 0 8px rgba(0,245,184,.6);margin-top:2px">AES-256</strong>
            </div>
            <div style="background:rgba(4,8,15,.7);border:1px solid rgba(0,245,184,.25);border-radius:8px;padding:6px 10px;backdrop-filter:blur(6px)">
              <small style="display:block;color:var(--muted);font-size:9px;font-family:var(--font-mono);letter-spacing:1px">NODES</small>
              <strong id="holoNodes" style="display:block;color:var(--green);font-size:13px;font-family:var(--font-tech);letter-spacing:1px;text-shadow:0 0 8px rgba(0,245,184,.6);margin-top:2px">0</strong>
            </div>
          </div>
        </div>
      </article>
    </div>

    <article class="card">
      <div class="card-head">
        <h2><span>▥</span>Last 7 Days Analytics</h2>
        <small style="color:var(--muted);font-family:var(--font-mono)">API usage overview</small>
      </div>
      <div class="card-body"><canvas id="usageChart" height="95"></canvas></div>
    </article>
  </div>
</section>

<!-- ===================== GENERATE KEY ===================== -->
<section id="page-generate" class="page-section">
  <div id="bg-generate-scroll"></div>
  <div class="page-content">
    <article class="card">
      <div class="card-head"><h2><span>＋</span>Generate New API Key</h2></div>
      <div class="card-body">
        <form id="keyForm" class="form-grid">
          <div class="field"><label>Owner name</label><input id="owner" placeholder="e.g. John Doe" required></div>
          <div class="field"><label>Search Type</label>
            <select id="key_type">
              <option value="universal">⭐ Universal (All)</option>
              <option value="id">ID Only</option>
              <option value="username">Username Only</option>
              <option value="phone">Phone Only</option>
              <option value="email">Email Only</option>
            </select>
          </div>
          <div class="field"><label>Valid days</label>
            <select id="expiry">
              <option value="1">1 day</option>
              <option value="7">7 days</option>
              <option value="30" selected>30 days</option>
              <option value="90">90 days</option>
              <option value="365">365 days</option>
            </select>
          </div>
          <div class="field"><label>Max requests</label>
            <select id="limit">
              <option value="50">50</option>
              <option value="100" selected>100</option>
              <option value="500">500</option>
              <option value="1000">1,000</option>
              <option value="5000">5,000</option>
            </select>
          </div>
          <div class="field full"><label>Allowed IP (Optional)</label><input id="allowed_ip" placeholder="e.g. 192.168.1.1"></div>
          <button class="btn full" type="submit" id="genBtn">ϟ GENERATE API KEY</button>
        </form>
      </div>
    </article>
  </div>
</section>

<!-- ===================== KEYS ===================== -->
<section id="page-keys" class="page-section">
  <div id="keys-tunnel-stage">
    <div id="keys-tunnel"></div>
  </div>
  
  <div class="page-content">
    <div class="content-grid">
      <article class="card">
        <div class="card-head">
          <h2><span>⌘</span>Managed Keys</h2>
          <input class="search" id="searchInput" placeholder="Search keys..." style="width:155px">
        </div>
        <div class="card-body" id="keyList"></div>
      </article>
      <article class="card">
        <div class="card-head"><h2><span>◈</span>Key Intelligence</h2></div>
        <div class="card-body" id="keyDetails">
          <div style="text-align:center;color:var(--muted)">Select a key to view details.</div>
        </div>
      </article>
    </div>
  </div>
</section>

<!-- ===================== LOGS ===================== -->
<section id="page-logs" class="page-section">
  <div id="bg-logs-network">
    <div id="logs-rack"></div>
    <canvas id="logs-canvas"></canvas>
  </div>
  <div class="page-content">
    <article class="card">
      <div class="card-head"><h2><span>▤</span>Search Logs</h2></div>
      <div class="card-body" style="overflow-x:auto">
        <table class="log-table">
          <thead><tr><th>Time</th><th>Key</th><th>Query</th><th>IP</th><th>Status</th></tr></thead>
          <tbody id="logsBody"></tbody>
        </table>
      </div>
    </article>
  </div>
</section>

<!-- ===================== BOTS ===================== -->
<section id="page-bots" class="page-section">
  <div id="bg-bots-warp">
    <canvas id="bots-canvas"></canvas>
  </div>
  <div class="page-content">
    <div class="content-grid">
      <section>
        <article class="card">
          <div class="card-head"><h2><span>＋</span>Add New Bot</h2></div>
          <div class="card-body">
            <form id="addBotForm" class="form-grid">
              <div class="field"><label>Bot Name</label><input id="botName" placeholder="e.g. My Telegram Bot" required></div>
              <div class="field"><label>Bot Token</label><input id="botToken" type="password" placeholder="Paste bot token" required autocomplete="off"></div>
              <button class="btn full" type="submit">ADD BOT</button>
            </form>
          </div>
        </article>
        <article class="card">
          <div class="card-head">
            <h2><span>🤖</span>Your Bots</h2>
            <button class="btn secondary" style="padding:7px 10px;font-size:10px" onclick="resetWebhooks()">↻ Reset Webhooks</button>
          </div>
          <div class="card-body" id="botList" style="max-height:420px;overflow:auto"></div>
        </article>
      </section>
      <section>
        <article class="card">
          <div class="card-head"><h2><span>♙</span>Bot Users</h2></div>
          <div class="card-body" style="max-height:700px;overflow:auto">
            <table class="log-table">
              <thead><tr><th>User</th><th>Key</th><th>Action</th></tr></thead>
              <tbody id="botUsersBody"></tbody>
            </table>
          </div>
        </article>
      </section>
    </div>
  </div>
</section>

<!-- ===================== CREDITS ===================== -->
<section id="page-credits" class="page-section">
  <div id="bg-credits-earth">
    <canvas id="credits-stars"></canvas>
    <canvas id="credits-rings"></canvas>
    <div id="credits-glow"></div>
    <div id="credits-earth"></div>
    <div id="credits-rim"></div>
    <div id="credits-sats"></div>
  </div>
  <div class="page-content">
    <div class="content-grid">
      <article class="card">
        <div class="card-head"><h2><span>◈</span>API Credits</h2></div>
        <div class="card-body">
          <form id="apiCreditsForm" class="form-grid">
            <div class="field full"><label>Developer Name</label><input id="apiDev" required></div>
            <div class="field full"><label>Your Name</label><input id="apiName" required></div>
            <div class="field full"><label>Telegram Username</label><input id="apiTg" required></div>
            <button class="btn full" type="submit">SAVE API CREDITS</button>
          </form>
        </div>
      </article>
      <article class="card">
        <div class="card-head"><h2><span>🤖</span>Bot Credits</h2></div>
        <div class="card-body">
          <form id="botCreditsForm" class="form-grid">
            <div class="field full"><label>Developer Name</label><input id="botDev" required></div>
            <div class="field full"><label>Your Name</label><input id="botNameInp" required></div>
            <div class="field full"><label>Telegram Username</label><input id="botTg" required></div>
            <button class="btn full" type="submit">SAVE BOT CREDITS</button>
          </form>
        </div>
      </article>
    </div>
  </div>
</section>

<!-- ===================== SETTINGS ===================== -->
<section id="page-settings" class="page-section">
  <div id="bg-settings" class="bg-anim-container"></div>
  <div class="page-content">
    <article class="card">
      <div class="card-head"><h2><span>⚙</span>Global Settings</h2></div>
      <div class="card-body">
        <form id="settingsForm">
          <div class="field" style="display:flex;flex-direction:row;justify-content:space-between;align-items:center;margin-bottom:20px">
            <label>API Maintenance Mode</label>
            <label class="switch"><input type="checkbox" id="setMaintenance"><span class="slider"></span></label>
          </div>
          <div class="field" style="margin-bottom:20px">
            <label>API Rate Limit (Secs)</label>
            <input type="number" min="1" id="setRateLimit" class="search" required>
          </div>
          <div style="border-top:1px solid var(--line);padding-top:18px">
            <h3 style="color:var(--green);font-size:14px;font-family:var(--font-display);letter-spacing:.08em">Admin Alerts</h3>
            <div class="field" style="margin-bottom:15px">
              <label>Admin Chat ID (Telegram)</label>
              <input id="setAdminChatId" class="search">
            </div>
          </div>
          <button type="submit" class="btn full">SAVE SETTINGS</button>
        </form>
      </div>
    </article>
  </div>
</section>
</main>
</div>

<!-- ===================== MODALS ===================== -->
<div class="modal" id="broadcastModal">
  <div class="card">
    <div class="card-head"><h2><span>▣</span>Broadcast Message</h2></div>
    <div class="card-body">
      <p style="font-size:12px;color:var(--muted);font-family:var(--font-mono)">
        Bot: <span id="bcBotName" style="color:var(--cyan)"></span>
      </p>
      <textarea id="bcMsg" class="search" rows="4" placeholder="Write your message..."></textarea>
      <div style="display:flex;gap:10px;margin-top:14px">
        <button class="btn full" onclick="sendBroadcast()">Send to All Users</button>
        <button class="btn secondary full" onclick="closeModal()">Cancel</button>
      </div>
    </div>
  </div>
</div>

<div class="modal" id="dmModal">
  <div class="card">
    <div class="card-head"><h2><span>✉</span>Send Direct Message</h2></div>
    <div class="card-body">
      <p style="font-size:12px;color:var(--muted);font-family:var(--font-mono)">
        To: <span id="dmUser" style="color:var(--cyan)"></span>
      </p>
      <textarea id="dmMsg" class="search" rows="4" placeholder="Write your message..."></textarea>
      <div style="display:flex;gap:10px;margin-top:14px">
        <button class="btn full" onclick="sendDirectMsg()">Send Message</button>
        <button class="btn secondary full" onclick="closeModal()">Cancel</button>
      </div>
    </div>
  </div>
</div>

<div class="toast" id="toast" role="status" aria-live="polite"></div>

<script>
/* =========================================================
   STATE & HELPERS
========================================================= */
let keys=[],logs=[],bots=[],bot_users=[],currentSettings={},chartInstance=null;
let selectedBotForBC=null,selectedUserForDM=null;
const $=id=>document.getElementById(id);
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const attr=s=>esc(s).replace(/`/g,'&#96;');

function toast(message){
  const t=$('toast');t.textContent=message;t.classList.add('show');
  clearTimeout(toast.timer);toast.timer=setTimeout(()=>t.classList.remove('show'),3500);
}

function showPage(id,btn){
  document.querySelectorAll('.page-section').forEach(p=>p.classList.remove('active'));
  $('page-'+id).classList.add('active');
  if(btn){
    document.querySelectorAll('.nav button').forEach(b=>b.classList.remove('active'));
    btn.classList.add('active');
  }
  if(id==='settings')loadSettingsUI();
  if(id==='credits')loadCreditsUI();
  if(innerWidth<=900)$('sidebar').classList.remove('open');
  
  activeAnimPage = id;
  
  // Resize Three.js engines if needed
  setTimeout(() => {
    if (id === 'dashboard' && threeEngines.dashboard) threeEngines.dashboard.resize();
    if (id === 'settings' && threeEngines.settings) threeEngines.settings.resize();
    if (id === 'logs') resizeCanvas('logs-canvas');
    if (id === 'bots') resizeCanvas('bots-canvas');
    if (id === 'credits') { resizeCanvas('credits-stars'); resizeCanvas('credits-rings'); }
  }, 50);
}

/* =========================================================
   LOAD DATA, RENDER UI, CHARTS
========================================================= */
function loadSettingsUI(){
  $('setMaintenance').checked=currentSettings.maintenance==='1';
  $('setRateLimit').value=currentSettings.global_rate_limit||'1';
  $('setAdminChatId').value=currentSettings.admin_chat_id||'';
}
function loadCreditsUI(){
  if(currentSettings.api_credits){
    $('apiDev').value=currentSettings.api_credits.developer||'';
    $('apiName').value=currentSettings.api_credits.name||'';
    $('apiTg').value=currentSettings.api_credits.telegram||'';
  }
  if(currentSettings.bot_credits){
    $('botDev').value=currentSettings.bot_credits.developer||'';
    $('botNameInp').value=currentSettings.bot_credits.name||'';
    $('botTg').value=currentSettings.bot_credits.telegram||'';
  }
}
function updateStats(s){
  $('totalStat').textContent=s.total??0;
  $('activeStat').textContent=s.active??0;
  $('blockedStat').textContent=s.blocked??0;
  $('requestStat').textContent=Number(s.requests||0).toLocaleString();
  $('heroRequests').textContent=Number(s.requests||0).toLocaleString();
  $('heroActive').textContent=s.active??0;
}
function renderChart(data){
  if(!window.Chart)return;
  if(chartInstance)chartInstance.destroy();
  const ctx=$('usageChart').getContext('2d');
  const grad=ctx.createLinearGradient(0,0,0,240);
  grad.addColorStop(0,'rgba(0,245,184,.28)');
  grad.addColorStop(1,'rgba(0,245,184,0)');
  chartInstance=new Chart(ctx,{
    type:'line',
    data:{labels:['6d','5d','4d','3d','2d','1d','Today'],
    datasets:[{data:Array.isArray(data)?data:[],borderColor:'#00f5b8',backgroundColor:grad,borderWidth:2,pointRadius:3,pointBackgroundColor:'#9b65ff',fill:true,tension:.42}]},
    options:{responsive:true,plugins:{legend:{display:false}},scales:{y:{beginAtZero:true,grid:{color:'rgba(145,160,189,.12)'},ticks:{color:'#91a0bd'}},x:{grid:{display:false},ticks:{color:'#91a0bd'}}}}
  });
}
function renderKeys(){
  const q=$('searchInput').value.trim().toLowerCase();
  const shown=keys.filter(k=>(`${k.key} ${k.owner} ${k.status}`.toLowerCase().includes(q)));
  $('keyList').innerHTML=shown.length
    ? shown.map(k=>`<div class="key-row">
        <div style="color:var(--green)">⚿</div>
        <div class="key-main">
          <strong>${esc(k.key)}</strong>
          <small>${esc(k.owner)} · ${esc(k.used)}/${esc(k.limit)} · ${esc((k.key_type||'universal').toUpperCase())}</small>
        </div>
        <span class="status ${attr(k.status)}">${esc(String(k.status||'unknown').toUpperCase())}</span>
        <button class="btn secondary" onclick="selectKey('${attr(k.key)}')" aria-label="View key">›</button>
      </div>`).join('')
    : '<p style="color:var(--muted)">No keys found.</p>';
}
function selectKey(id){
  const k=keys.find(x=>x.key===id);
  if(!k)return;
  const key=attr(k.key);
  const active=k.status==='active';
  $('keyDetails').innerHTML=`
    <div class="detail-top">
      <h3>${esc(k.key)}</h3>
      <span class="status ${attr(k.status)}">${esc(String(k.status||'unknown').toUpperCase())}</span>
    </div>
    <p><b>Owner:</b> ${esc(k.owner)}</p>
    <p><b>Type:</b> ${esc((k.key_type||'universal').toUpperCase())}</p>
    <p><b>Expiry:</b> ${esc(k.expiry)}</p>
    <p><b>Used:</b> ${esc(k.used)} / ${esc(k.limit)}</p>
    <div class="actions">
      <button class="btn" onclick="performAction('${key}','extend')">Extend 30 Days</button>
      <button class="btn secondary" onclick="performAction('${key}','increase')">Increase Limit</button>
      <button class="btn secondary" onclick="editKey('${key}',${Number(k.limit)||0},'${attr(k.expiry)}','${attr(k.allowed_ip||'')}')">Edit Settings</button>
      <button class="btn ${active?'danger':'secondary'}" onclick="performAction('${key}','${active?'block':'unblock'}')">${active?'Block':'Unblock'}</button>
      <button class="btn danger" onclick="deleteKey('${key}')">DELETE KEY</button>
    </div>`;
}
function editKey(key,limit,expiry,ip){
  const l=prompt('Enter new Max Request Limit:',limit);
  if(l===null)return;
  if(!/^[1-9]\d*$/.test(l))return toast('Enter a valid positive limit');
  const e=prompt('Enter new Expiry Date (YYYY-MM-DD):',expiry);
  if(e===null)return;
  const i=prompt('Enter Allowed IP (blank for any):',ip||'');
  if(i===null)return;
  performAction(key,'edit',l+'|'+e+'|'+i);
}
function deleteKey(key){
  if(confirm('Permanently delete this API key?')){
    performAction(key,'delete');
    $('keyDetails').textContent='Select a key.';
  }
}
async function performAction(key,action,value=null){
  try{
    const r=await fetch('/api/admin/action',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({key,action,value})});
    if(!r.ok)throw Error('Request failed ('+r.status+')');
    toast('Action completed');await loadData();
  }catch(e){toast('Action failed: '+e.message)}
}
function renderBots(){
  $('botList').innerHTML=bots.map(b=>`<div class="key-row" style="grid-template-columns:minmax(0,1fr) auto">
    <div class="key-main">
      <strong style="color:var(--cyan)">${esc(b.name)}</strong>
      <small>Token saved · ${b.is_active?'Active':'Inactive'}</small>
    </div>
    <div style="display:flex;gap:5px;flex-wrap:wrap;justify-content:flex-end">
      <button class="btn ${b.is_active?'danger':'secondary'}" style="padding:7px 9px;font-size:10px" onclick="toggleBot('${attr(b.token)}')">${b.is_active?'Turn OFF':'Turn ON'}</button>
      <button class="btn secondary" style="padding:7px 9px;font-size:10px" onclick="openBroadcast('${attr(b.token)}','${attr(b.name)}')">📢</button>
      <button class="btn danger" style="padding:7px 9px;font-size:10px" onclick="deleteBot('${attr(b.token)}')">✕</button>
    </div>
  </div>`).join('')||'<p style="color:var(--muted)">No bots added yet.</p>';
}
function renderBotUsers(){
  $('botUsersBody').innerHTML=bot_users.map(u=>{
    const bot=bots.find(b=>b.token===u.bot_token);
    return `<tr>
      <td><b>@${esc(u.username)}</b><br><small>${esc(u.tg_id)}</small><br><small style="color:var(--cyan)">Bot: ${esc(bot?bot.name:'Unknown')}</small></td>
      <td style="color:${u.api_key?'var(--green)':'var(--red)'}">${esc(u.api_key||'No Key')}</td>
      <td>
        <div style="display:flex;flex-direction:column;gap:4px">
          <button class="btn ${u.is_blocked?'secondary':'danger'}" style="padding:5px 7px;font-size:10px" onclick="botUserAction('${attr(u.tg_id)}','${attr(u.bot_token)}','${u.is_blocked?'unblock':'block'}')">${u.is_blocked?'Unblock':'Block'}</button>
          <button class="btn secondary" style="padding:5px 7px;font-size:10px" onclick="openDM('${attr(u.tg_id)}','${attr(u.bot_token)}','${attr(u.username)}')">💬 DM</button>
          <button class="btn danger" style="padding:5px 7px;font-size:10px" onclick="botUserAction('${attr(u.tg_id)}','${attr(u.bot_token)}','remove_key')">Remove Key</button>
        </div>
      </td>
    </tr>`;
  }).join('')||'<tr><td colspan="3">No bot users.</td></tr>';
}
async function postJSON(url,payload){
  const r=await fetch(url,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});
  if(!r.ok)throw Error('Request failed ('+r.status+')');
  return r;
}
async function toggleBot(token){try{await postJSON('/api/admin/bot_action',{token,action:'toggle'});toast('Bot status updated');await loadData()}catch(e){toast(e.message)}}
async function deleteBot(token){if(!confirm('Delete this bot permanently?'))return;try{await postJSON('/api/admin/bot_action',{token,action:'delete'});toast('Bot deleted');await loadData()}catch(e){toast(e.message)}}
async function botUserAction(tg_id,bot_token,action){if(!confirm('Are you sure?'))return;try{await postJSON('/api/admin/bot_user_action',{tg_id,bot_token,action});toast('Action completed');await loadData()}catch(e){toast(e.message)}}

function openBroadcast(token,name){selectedBotForBC=token;$('bcBotName').textContent=name;$('bcMsg').value='';$('broadcastModal').style.display='flex'}
async function sendBroadcast(){
  const message=$('bcMsg').value.trim();
  if(!message)return toast('Message is empty');
  try{toast('Sending...');const r=await postJSON('/api/admin/send_message',{bot_token:selectedBotForBC,message});const d=await r.json();if(d.success){toast(`Sent to ${d.sent} users`);closeModal()}else toast(d.detail||'Broadcast failed')}catch(e){toast(e.message)}
}
function openDM(tg_id,bot_token,username){selectedUserForDM={tg_id,bot_token};$('dmUser').textContent='@'+username;$('dmMsg').value='';$('dmModal').style.display='flex'}
async function sendDirectMsg(){
  const message=$('dmMsg').value.trim();
  if(!message)return toast('Message is empty');
  try{await postJSON('/api/admin/send_message',{bot_token:selectedUserForDM.bot_token,tg_id:selectedUserForDM.tg_id,message});toast('Message sent');closeModal()}catch(e){toast(e.message)}
}
function closeModal(){$('broadcastModal').style.display='none';$('dmModal').style.display='none'}
async function resetWebhooks(){
  if(!confirm('Reset all bot webhooks to the current domain?'))return;
  toast('Resetting webhooks...');
  try{const r=await fetch('/api/admin/reset_webhook');const d=await r.json();if(d.success){const ok=d.results.filter(x=>x.ok).length,fail=d.results.filter(x=>!x.ok).length;toast(`${ok} set, ${fail} failed`)}else toast('Webhook reset failed')}catch(e){toast('Error: '+e.message)}
}
async function loadData(){
  try{
    const r=await fetch('/api/admin/dashboard',{cache:'no-store'});
    if(!r.ok)throw Error('Dashboard request failed');
    const d=await r.json();
    keys=Array.isArray(d.keys)?d.keys:[];
    logs=Array.isArray(d.logs)?d.logs:[];
    bots=Array.isArray(d.bots)?d.bots:[];
    bot_users=Array.isArray(d.bot_users)?d.bot_users:[];
    currentSettings=d.settings||{};
    updateStats(d.stats||{});renderKeys();renderChart(d.chart_data||[]);renderBots();renderBotUsers();
    $('logsBody').innerHTML=logs.map(l=>`<tr><td style="color:var(--muted)">${esc(l.time)}</td><td style="color:var(--cyan)">${esc(l.key)}</td><td>${esc(l.number)}</td><td style="color:var(--muted)">${esc(l.ip)}</td><td style="color:${l.status==='Found'?'var(--green)':'var(--red)'}">${esc(l.status)}</td></tr>`).join('')||'<tr><td colspan="5">No search logs.</td></tr>';
    if($('page-settings').classList.contains('active'))loadSettingsUI();
    if($('page-credits').classList.contains('active'))loadCreditsUI();
  }catch(e){toast('Error loading data: '+e.message)}
}

/* =========================================================
   FORM HANDLERS
========================================================= */
$('addBotForm').addEventListener('submit',async e=>{e.preventDefault();try{const r=await postJSON('/api/admin/add_bot',{name:$('botName').value.trim(),token:$('botToken').value.trim()});const d=await r.json();if(d.success){toast('Bot added and webhook set');$('botName').value='';$('botToken').value='';await loadData()}else toast('Invalid token or duplicate bot')}catch(err){toast(err.message)}});
$('keyForm').addEventListener('submit',async e=>{e.preventDefault();const fd=new FormData();fd.append('owner',$('owner').value);fd.append('key_type',$('key_type').value);fd.append('days',$('expiry').value);fd.append('limit',$('limit').value);fd.append('allowed_ip',$('allowed_ip').value);try{const r=await fetch('/api/admin/generate',{method:'POST',body:fd});const d=await r.json();if(!r.ok)throw Error(d.detail||'Could not generate key');toast('New key: '+d.key);await loadData()}catch(err){toast('Error: '+err.message)}});
$('settingsForm').addEventListener('submit',async e=>{e.preventDefault();try{await postJSON('/api/admin/settings',{maintenance:$('setMaintenance').checked?'1':'0',global_rate_limit:$('setRateLimit').value,admin_chat_id:$('setAdminChatId').value});toast('Settings saved');await loadData()}catch(err){toast(err.message)}});
$('apiCreditsForm').addEventListener('submit',async e=>{e.preventDefault();try{await postJSON('/api/admin/save_credits',{type:'api',developer:$('apiDev').value,name:$('apiName').value,telegram:$('apiTg').value});toast('API credits saved');await loadData()}catch(err){toast(err.message)}});
$('botCreditsForm').addEventListener('submit',async e=>{e.preventDefault();try{await postJSON('/api/admin/save_credits',{type:'bot',developer:$('botDev').value,name:$('botNameInp').value,telegram:$('botTg').value});toast('Bot credits saved');await loadData()}catch(err){toast(err.message)}});
$('searchInput').addEventListener('input',renderKeys);
document.querySelectorAll('.modal').forEach(m=>m.addEventListener('click',e=>{if(e.target===m)closeModal()}));

/* =========================================================
   TERMINAL, HEX & SUBTITLE (Dashboard)
========================================================= */
(function initTerminal(){
  const el=$('terminal');if(!el)return;
  const actions=[{t:'AUTH',s:'GRANTED',c:'ok'},{t:'SCAN',s:'OK',c:'ok'},{t:'QUERY',s:'FOUND',c:'ok'},{t:'ENCRYPT',s:'AES-256',c:'ok'},{t:'DECRYPT',s:'SUCCESS',c:'ok'},{t:'HANDSHAKE',s:'ESTABLISHED',c:'ok'},{t:'FIREWALL',s:'STABLE',c:'ok'},{t:'THREAT',s:'BLOCKED',c:'warn'},{t:'ANOMALY',s:'DETECTED',c:'warn'},{t:'PING',s:'24ms',c:'ok'},{t:'BOT',s:'ONLINE',c:'ok'},{t:'NODE',s:'SYNCED',c:'ok'},{t:'INTRUSION',s:'DENIED',c:'err'},{t:'PROBE',s:'FILTERED',c:'warn'}];
  const targets=['192.168.','10.0.','172.16.','45.77.','103.86.','185.220.'];
  function hex(n){return Math.floor(Math.random()*Math.pow(16,n)).toString(16).padStart(n,'0')}
  function timeStamp(){return new Date().toTimeString().slice(0,8)}
  function randomIP(){return targets[Math.floor(Math.random()*targets.length)]+Math.floor(Math.random()*255)+'.'+Math.floor(Math.random()*255)}
  function pushLine(){
    const a=actions[Math.floor(Math.random()*actions.length)];
    const line=document.createElement('div');line.className='term-line';
    line.innerHTML=`<span class="ts">[${timeStamp()}]</span> <span class="hex">0x${hex(6)}</span> <span class="${a.c}">${a.t}</span> target=${randomIP()} <span class="${a.c}">→ ${a.s}</span>`;
    el.appendChild(line);
    while(el.children.length>14){el.removeChild(el.firstChild)}
    let cur=el.querySelector('.cursor');
    if(!cur){cur=document.createElement('span');cur.className='cursor'}
    el.appendChild(cur);
  }
  for(let i=0;i<6;i++)setTimeout(pushLine,i*120);
  setInterval(pushLine,1100+Math.random()*900);
})();

(function initHexTicker(){
  const el=$('hexStream');if(!el)return;
  function randHex(){return '0x'+Math.floor(Math.random()*0xFFFFFF).toString(16).padStart(6,'0')}
  function refresh(){let s='';for(let i=0;i<24;i++)s+=randHex()+' ';el.textContent=s}
  refresh();setInterval(refresh,8000);
})();

(function initSubtitleTicker(){
  const el=document.querySelector('.topbar .subtitle');if(!el)return;
  const messages=['Multi-Bot Control System · Command Center','Monitoring API activity · Secure admin session','CYBER INSIGHT · System telemetry nominal','Neural link established · All nodes online'];
  let idx=0;el.style.transition='opacity .25s ease';
  setInterval(()=>{idx=(idx+1)%messages.length;el.style.opacity='0';setTimeout(()=>{el.textContent=messages[idx];el.style.opacity='1'},250)},6500);
})();

(function initMatrixRain(){
  const reduce=window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  const canvas=document.createElement('canvas');
  canvas.id='matrixRain';canvas.style.cssText='position:fixed;inset:0;width:100%;height:100%;pointer-events:none;z-index:-1;opacity:.13';
  document.body.prepend(canvas);
  const ctx=canvas.getContext('2d');const glyphs='01アイウエオカキクケコサシスセソタチツテト<>/{}[]';
  let width=0,height=0,columns=[],fontSize=15,raf=0,last=0;
  function resize(){
    const dpr=Math.min(window.devicePixelRatio||1,1.5);width=window.innerWidth;height=window.innerHeight;
    canvas.width=Math.floor(width*dpr);canvas.height=Math.floor(height*dpr);
    canvas.style.width=width+'px';canvas.style.height=height+'px';ctx.setTransform(dpr,0,0,dpr,0,0);
    columns=Array.from({length:Math.ceil(width/fontSize)},()=>Math.random()*-height/fontSize);
  }
  function draw(now){
    raf=requestAnimationFrame(draw);if(now-last<55)return;last=now;
    ctx.fillStyle='rgba(5,7,17,.13)';ctx.fillRect(0,0,width,height);ctx.font=fontSize+'px monospace';
    for(let i=0;i<columns.length;i++){
      const y=columns[i]*fontSize;ctx.fillStyle=i%7===0?'rgba(155,101,255,.8)':'rgba(0,245,184,.72)';
      ctx.fillText(glyphs[Math.floor(Math.random()*glyphs.length)],i*fontSize,y);
      if(y>height&&Math.random()>.975)columns[i]=0;columns[i]+=.55+Math.random()*.45;
    }
  }
  resize();window.addEventListener('resize',resize,{passive:true});
  if(!reduce)raf=requestAnimationFrame(draw);
  document.addEventListener('visibilitychange',()=>{if(document.hidden)cancelAnimationFrame(raf);else if(!reduce)raf=requestAnimationFrame(draw)});
})();

/* =========================================================
   GLOBAL ANIMATION LOOP & STATE MANAGER
========================================================= */
let activeAnimPage = 'dashboard';
let lastAnimTime = performance.now();
const animState = {};
const threeEngines = {};

// Canvas Resize Helper
function resizeCanvas(id) {
  const c = $(id);
  if (!c) return;
  const dpr = Math.min(window.devicePixelRatio || 1, 2);
  const w = c.parentElement.clientWidth || window.innerWidth;
  const h = c.parentElement.clientHeight || window.innerHeight;
  c.width = w * dpr;
  c.height = h * dpr;
  c.style.width = w + 'px';
  c.style.height = h + 'px';
  const ctx = c.getContext('2d');
  if(ctx) ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  return { w, h };
}

// 1. INITIALIZE ALL ANIMATIONS (Runs Once)
function initGenerateAnim() {
  const container = $('bg-generate-scroll');
  if (!container || animState.generate) return;
  
  const codeLines = ["group_info->blocks[0] = group_info->small_block;", "else {", "  for (i = 0; i < nblocks; i++) {", "    gid_t *b;", "    b = (void *)__get_free_page(GFP_USER);", "    if (!b)", "      goto out_undo_partial_alloc;", "    group_info->blocks[i] = b;", "  }", "}", "return group_info;", "", "free_page((unsigned long)group_info->blocks[i]);", "kfree(group_info);", "return NULL;", "", "EXPORT_SYMBOL(groups_alloc);", "", "void groups_free(struct group_info *group_info)", "{", "  if (group_info->blocks[0] != group_info->small_block) {", "    int i;", "    for (i = 0; i < group_info->nblocks; i++)", "      free_page((unsigned long)group_info->blocks[i]);", "  }", "  kfree(group_info);", "}", "", "EXPORT_SYMBOL(groups_free);", "", "/* export the group_info to a user-space array */", "static int groups_to_user(gid_t __user *grouplist,", "                const struct group_info *group_info)", "{", "  int i;", "  unsigned int count = group_info->ngroups;", "", "  for (i = 0; i < count; i++) {", "    if (put_user(GROUP_AT(group_info, i), grouplist + i))", "      return -EFAULT;", "  }", "  return 0;", "}", "", "int in_group_p(gid_t grp)", "{", "  const struct cred *cred = current_cred();", "  int i;", "", "  if (grp == cred->fsgid)", "    return 1;", "", "  return groups_search(cred->group_info, grp);", "}", "", "struct task_struct *find_task_by_pid_ns(pid_t nr,", "                struct pid_namespace *ns)", "{", "  return pid_task(find_pid_ns(nr, ns), PIDTYPE_PID);", "}"];
  const highlights = ["CYBER INSIGHT", "Cyber insight 309", "Cyber Insight", "Devid", "cyber insight", "DEVID", "Cyber devid", "Insight devid", "Devid 309", "Cyber_insight_309", "309 cyber insight"];
  function esc(s){return s.replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;");}
  function buildHTML(repeat){
    let out = [];
    for(let r=0;r<repeat;r++){
      for(const line of codeLines){
        if(Math.random() < 0.05) out.push('<span class="hl">' + esc(highlights[Math.floor(Math.random()*highlights.length)]) + '</span>');
        else out.push(esc(line) === "" ? " " : esc(line));
      }
    }
    return out.join("\n");
  }
  function makeColumn(opts){
    const el = document.createElement('div');
    el.className = 'scroll-col' + (opts.back ? ' back' : '');
    el.style.left = opts.left; el.style.fontSize = opts.fontSize + 'px'; el.style.width = opts.width;
    el.innerHTML = buildHTML(opts.repeat); container.appendChild(el); return el;
  }

  container.innerHTML = '';
  const cols = [
    { el: makeColumn({ left:'4%',  fontSize:19, width:'46%', repeat:6, back:false }), speed:0.55, y:0 },
    { el: makeColumn({ left:'55%', fontSize:13, width:'44%', repeat:6, back:true  }), speed:0.35, y:-300 }
  ];
  cols.forEach(c => { c.y = -Math.random()*800; });
  animState.generate = { cols };
}

function initLogsAnim() {
  const container = $('bg-logs-network');
  const canvas = $('logs-canvas');
  const rack = $('logs-rack');
  if (!container || !canvas || animState.logs) return;

  rack.innerHTML = '';
  for(let u=0; u<4; u++){
    const unit = document.createElement('div'); unit.className = 'unit';
    for(let b=0; b<34; b++){
      const bay = document.createElement('div'); bay.className = 'bay';
      bay.style.setProperty('--d', (Math.random()*10)|0); unit.appendChild(bay);
    }
    rack.appendChild(unit);
  }

  const codeLines = ["this.internal_rise = function() {", "  this.duplicate_shift = this.underlay.capLock + this.underlay._diamond + this.name;", "};", "if (verge == 0) {", "  tempChart = tmpString.subterranean[0].toUpperCase();", "  postpastStringer", "}", "var landarray = [];", "function internal_domain() {", "  gradient_zone = 0;", "  while ((gradient==0 || gradient++==1).gradientOverlay)", "    Math.round(Math.random()*90-30)/2;", "  if (internet==0) inters", "  zone.innerHTML = grade + international;", "}", "tenfortwo.innerweb = 2*grade+international", "underthree.inters = 3", "minusfour.innercomm = 4*radial+intersect", "overfive.innernet = 5*gradient+internal.par;", "function realm() {", "var warps = document.createElement('table');", "table.information = table.archlight+table.framed", "if (verge == 0)", "var passtest = 'enter'", "password = 'enter'", "if (element) { grow = 'artificial'", "else {window.location = 'land.html'} // lander", "by <a href='register'><form> onClick='nonreal'", "technologicalSet"];
  const highlights = ["CYBER INSIGHT", "Cyber insight 309", "Cyber Insight", "Devid", "cyber insight", "DEVID", "Cyber devid", "Insight devid", "Devid 309", "Cyber_insight_309", "309 cyber insight"];
  function esc(s){return s.replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;");}
  function buildHTML(repeat){
    let out = [];
    for(let r=0;r<repeat;r++){
      for(const line of codeLines){
        if(Math.random() < 0.06) out.push('<span style="color:#fff;font-weight:800;letter-spacing:1px;text-shadow:0 0 8px rgba(255,255,255,0.8)">' + esc(highlights[Math.floor(Math.random()*highlights.length)]) + '</span>');
        else out.push(esc(line));
      }
    }
    return out.join("\n");
  }
  function makeCol(opts){
    const el = document.createElement('div'); el.className = 'logs-codecol';
    el.style.left = opts.left; el.style.fontSize = opts.fontSize + 'px'; el.style.width = opts.width;
    el.innerHTML = buildHTML(opts.repeat); container.appendChild(el); return el;
  }

  container.querySelectorAll('.logs-codecol').forEach(e => e.remove());
  const cols = [
    { el: makeCol({ left:'2%',  fontSize:13, width:'34%', repeat:5 }), speed:0.5, y:0 },
    { el: makeCol({ left:'64%', fontSize:12, width:'34%', repeat:5 }), speed:0.35, y:-200 }
  ];
  cols.forEach(c => { c.y = -Math.random()*900; });

  const nodes = [];
  for(let i=0;i<34;i++) nodes.push({ x: Math.random()*1000, y: Math.random()*1000, vx: (Math.random()-0.5)*0.2, vy: (Math.random()-0.5)*0.2, r: Math.random()*1.5+1 });

  animState.logs = { cols, nodes, w: 0, h: 0 };
  const dims = resizeCanvas('logs-canvas');
  animState.logs.w = dims.w; animState.logs.h = dims.h;
}

function initBotsAnim() {
  const canvas = $('bots-canvas');
  if (!canvas || animState.bots) return;
  const dims = resizeCanvas('bots-canvas');
  
  const lines = [];
  for(let i=0; i<140; i++){
    lines.push({
      angle: Math.random()*Math.PI*2,
      dist: Math.random()*Math.max(dims.w, dims.h)*0.6,
      z: 20+Math.random()*880,
      len: 18+Math.random()*72,
      w: 1+Math.random()*1.2
    });
  }
  animState.bots = { lines, w: dims.w, h: dims.h };
}

function initCreditsAnim() {
  const starsCanvas = $('credits-stars');
  const ringsCanvas = $('credits-rings');
  const satsLayer = $('credits-sats');
  if (!starsCanvas || !ringsCanvas || !satsLayer || animState.credits) return;

  const dimsS = resizeCanvas('credits-stars');
  const dimsR = resizeCanvas('credits-rings');
  const W = dimsS.w, H = dimsS.h, CX = W/2, CY = H;

  const stars = [];
  for(let i=0;i<160;i++) stars.push({ x: Math.random()*W, y: Math.random()*H*0.75, r: Math.random()*1.4+0.3, tw: Math.random()*Math.PI*2, speed: Math.random()*0.02+0.01, vx: (Math.random()-0.5)*0.12, vy: Math.random()*0.08+0.02 });

  satsLayer.innerHTML = '';
  const sats = [];
  for(let i=0;i<8;i++){
    const el = document.createElement('div'); el.className = 'credits-sat';
    el.innerHTML = '<div class="panel l"></div><div class="body"></div><div class="antenna"></div><div class="panel r"></div>';
    satsLayer.appendChild(el);
    sats.push({ el, ringIndex: i % 4, angle: Math.PI*1.08 + Math.random()*(Math.PI*0.84), speed: (Math.random()*0.0025+0.0012) * (Math.random()<0.5?1:-1) });
  }

  animState.credits = { stars, sats, w: W, h: H, cx: CX, cy: CY };
}

function initKeysAnim() {
  const container = $('keys-tunnel');
  if (!container || animState.keys) return;

  const snippets = ["float compute_participation(stream", "{ return number of rows }", "#include <stdio.h>", "int rows, coef = 1, space, i, j;", "printf(\"Enter number of rows: \");", "scanf(\"%d\", &rows);", "for(i=0;i<rows;++i){", "  for(space=1;space<=rows-i;++space)", "    printf(\"  \");", "  for(j=0;j<=i;++j){", "    if(j==0||i==0) coef=1;", "    else coef=coef*(i-j+1)/j;", "    printf(\"%4d\",coef);", "  }", "  printf(\"\\n\");", "}", "void* ptr = malloc(sizeof(int)*8);", "struct Node* head = NULL;", "0xFFULL >> 3", "while(current != NULL){", "  tests[i] = current->8;", "  current = current->next;", "}", "cout << x << endl;", "std::vector<int> v(10);", "cur_8-current%8", "float totalscore = 0;", "for(cnt=0; cnt<tests; cnt++)", "  totalscore += score[cnt];", "else{ printf(\"invalid\"); }", "fn compute() -> Result<(), E> {", "  Ok(())", "}", "const data = await fetch(url);", "if (!response.ok) throw err;", "class Stream { constructor(){} }", "SELECT * FROM tests WHERE id=?;", "git commit -m \"fix tunnel\"", "node.next = newNode;", "return (a + b) * coef;"];
  const colorClasses = ["code-orange","code-orange","code-orange","code-cyan"];
  const highlights = ["CYBER INSIGHT", "Cyber insight 309", "Cyber Insight", "Devid", "cyber insight", "DEVID", "Cyber devid", "Insight devid", "Devid 309", "Cyber_insight_309", "309 cyber insight"];

  container.innerHTML = '';
  const lines = [];
  for(let i=0; i<40; i++) {
    const el = document.createElement('div');
    const isHighlight = Math.random() < 0.08;
    const text = isHighlight ? highlights[Math.floor(Math.random()*highlights.length)] : snippets[Math.floor(Math.random()*snippets.length)];
    el.textContent = text;
    el.className = "code-line " + (isHighlight ? "code-highlight" : colorClasses[Math.floor(Math.random()*colorClasses.length)]);
    const angle = Math.random()*Math.PI*2;
    const radius = Math.random() * 60 + Math.min(window.innerWidth, window.innerHeight)*0.9;
    el._x = Math.cos(angle)*radius; el._y = Math.sin(angle)*radius; el._z = 20 + Math.random()*1380;
    el._fontBase = Math.random() * 8 + 14; el._rot = Math.random() * 16 - 8;
    container.appendChild(el);
    lines.push(el);
  }
  animState.keys = { lines };
}

function initThreeEarth() {
  if (threeEngines.dashboard) return;
  const host = $('globe');
  if (!host || !window.THREE) return;
  const scene = new THREE.Scene();
  const camera = new THREE.PerspectiveCamera(45, 1, 0.1, 100);
  camera.position.z = 4.5;
  const renderer = new THREE.WebGLRenderer({ alpha: true, antialias: true });
  renderer.setPixelRatio(Math.min(devicePixelRatio, 2)); host.appendChild(renderer.domElement);

  scene.add(new THREE.AmbientLight(0x9abaff, 1.2));
  const l1 = new THREE.PointLight(0x00f5b8, 5); l1.position.set(4, 4, 5); scene.add(l1);
  const l2 = new THREE.PointLight(0x9b65ff, 4); l2.position.set(-4, -3, 3); scene.add(l2);

  const earthGroup = new THREE.Group(); scene.add(earthGroup);
  const textureLoader = new THREE.TextureLoader();
  const earthMat = new THREE.MeshPhongMaterial({ map: textureLoader.load('https://unpkg.com/three-globe/example/img/earth-blue-marble.jpg'), bumpMap: textureLoader.load('https://unpkg.com/three-globe/example/img/earth-topology.png'), bumpScale: 0.02, specularMap: textureLoader.load('https://unpkg.com/three-globe/example/img/earth-water.png'), specular: new THREE.Color('grey'), shininess: 10 });
  const earthMesh = new THREE.Mesh(new THREE.SphereGeometry(1.3, 64, 64), earthMat); earthGroup.add(earthMesh);

  const cloudMat = new THREE.MeshPhongMaterial({ map: textureLoader.load('https://unpkg.com/three-globe/example/img/earth-clouds.png'), transparent: true, opacity: 0.6, blending: THREE.AdditiveBlending, side: THREE.DoubleSide });
  const cloudMesh = new THREE.Mesh(new THREE.SphereGeometry(1.305, 64, 64), cloudMat); earthGroup.add(cloudMesh);

  const atmosphereMat = new THREE.ShaderMaterial({ vertexShader: `varying vec3 vNormal; void main() { vNormal = normalize(normalMatrix * normal); gl_Position = projectionMatrix * modelViewMatrix * vec4(position, 1.0); }`, fragmentShader: `varying vec3 vNormal; void main() { float intensity = pow(0.6 - dot(vNormal, vec3(0.0, 0.0, 1.0)), 4.0); gl_FragColor = vec4(0.1, 0.8, 1.0, 1.0) * intensity; }`, blending: THREE.AdditiveBlending, side: THREE.BackSide, transparent: true });
  scene.add(new THREE.Mesh(new THREE.SphereGeometry(1.45, 64, 64), atmosphereMat));

  const ringGroup = new THREE.Group();
  for(let i=0;i<2;i++){
    const ring = new THREE.Mesh(new THREE.TorusGeometry(1.7+i*0.15, 0.005, 8, 100), new THREE.MeshBasicMaterial({color: 0x00f5b8, transparent:true, opacity:0.4}));
    ring.rotation.x = Math.PI/2 + (i-1)*0.3; ring.rotation.y = (i-1)*0.4; ringGroup.add(ring);
  }
  scene.add(ringGroup);

  const satellites = [];
  for(let i=0;i<5;i++){
    const sat = new THREE.Mesh(new THREE.SphereGeometry(0.02, 8, 8), new THREE.MeshBasicMaterial({color: 0x32d9ff}));
    scene.add(sat);
    satellites.push({mesh: sat, radius: 1.6 + i*0.12, speed: 0.4 + i*0.1, phase: Math.random()*Math.PI*2});
  }

  function resize() {
    const w = host.clientWidth, h = host.clientHeight; if (!w || !h) return;
    renderer.setSize(w, h, false); camera.aspect = w / h; camera.updateProjectionMatrix();
  }
  window.addEventListener('resize', resize); resize();

  threeEngines.dashboard = {
    update: () => {
      const t = Date.now() * 0.001;
      earthGroup.rotation.y = t * 0.1; cloudMesh.rotation.y = t * 0.12; ringGroup.rotation.y = -t * 0.15;
      satellites.forEach((s, i) => { const a = t * s.speed + s.phase; s.mesh.position.set(Math.cos(a)*s.radius, Math.sin(a*0.8)*s.radius*0.6, Math.sin(a)*s.radius); });
      renderer.render(scene, camera);
    },
    resize
  };
}

function initThreeSettings() {
  if (threeEngines.settings) return;
  const host = $('bg-settings');
  if (!host || !window.THREE) return;
  const scene = new THREE.Scene();
  const camera = new THREE.PerspectiveCamera(45, 1, 0.1, 100);
  camera.position.set(0, 2, 5); camera.lookAt(0, 0, 0);
  const renderer = new THREE.WebGLRenderer({ alpha: true, antialias: true });
  renderer.setPixelRatio(Math.min(devicePixelRatio, 2)); host.appendChild(renderer.domElement);
  
  scene.add(new THREE.AmbientLight(0x9abaff, 1.2));
  const l1 = new THREE.PointLight(0x00f5b8, 5); l1.position.set(4, 4, 5); scene.add(l1);
  const l2 = new THREE.PointLight(0x9b65ff, 4); l2.position.set(-4, -3, 3); scene.add(l2);
  const l3 = new THREE.PointLight(0x32d9ff, 3); l3.position.set(0, 5, -2); scene.add(l3);

  const group = new THREE.Group(); scene.add(group);
  const chipMat = new THREE.MeshStandardMaterial({ color: 0x222222, metalness: 0.8, roughness: 0.5 });
  group.add(new THREE.Mesh(new THREE.BoxGeometry(3, 0.4, 3), chipMat));
  const coreMat = new THREE.MeshBasicMaterial({ color: 0x00f5b8 });
  const core = new THREE.Mesh(new THREE.BoxGeometry(1.5, 0.5, 1.5), coreMat); core.position.y = 0.05; group.add(core);
  const pinMat = new THREE.MeshStandardMaterial({ color: 0xffd700, metalness: 1, roughness: 0.1 });
  const pinGeo = new THREE.BoxGeometry(0.1, 0.2, 0.3);
  for(let i=-1.2; i<=1.2; i+=0.3) {
    for(let j=-1.2; j<=1.2; j+=0.3) {
      if(Math.abs(i) > 1 || Math.abs(j) > 1) {
        const pin = new THREE.Mesh(pinGeo, pinMat); pin.position.set(i, -0.2, j); group.add(pin);
      }
    }
  }

  function resize() {
    const w = host.clientWidth, h = host.clientHeight; if (!w || !h) return;
    renderer.setSize(w, h, false); camera.aspect = w / h; camera.updateProjectionMatrix();
  }
  window.addEventListener('resize', resize); resize();

  threeEngines.settings = {
    update: () => {
      const t = Date.now() * 0.001;
      group.rotation.y = Math.sin(t * 0.4) * 0.6; group.rotation.x = Math.cos(t * 0.3) * 0.2; group.position.y = Math.sin(t * 1.5) * 0.1;
      core.scale.set(1 + Math.sin(t * 5) * 0.05, 1, 1 + Math.sin(t * 5) * 0.05);
      renderer.render(scene, camera);
    },
    resize
  };
}

// 2. GLOBAL ANIMATION LOOP (Runs continuously)
function globalAnimationLoop(now) {
  requestAnimationFrame(globalAnimationLoop);
  
  if (document.hidden) {
    lastAnimTime = now;
    return;
  }

  const dt = Math.min((now - lastAnimTime) / 16.66, 3); 
  lastAnimTime = now;

  if (activeAnimPage === 'dashboard' && threeEngines.dashboard) {
    threeEngines.dashboard.update();
  } 
  else if (activeAnimPage === 'settings' && threeEngines.settings) {
    threeEngines.settings.update();
  } 
  else if (activeAnimPage === 'generate' && animState.generate) {
    animState.generate.cols.forEach(c => {
      c.y -= c.speed * dt;
      if (Math.abs(c.y) > c.el.scrollHeight / 2) c.y = 0;
      c.el.style.transform = `translateY(${c.y}px)`;
    });
  } 
  else if (activeAnimPage === 'keys' && animState.keys) {
    animState.keys.lines.forEach(el => {
      el._z -= 5.0 * dt;
      if(el._z <= 5) {
        const isHighlight = Math.random() < 0.08;
        const text = isHighlight ? highlights[Math.floor(Math.random()*highlights.length)] : snippets[Math.floor(Math.random()*snippets.length)];
        el.textContent = text;
        el.className = "code-line " + (isHighlight ? "code-highlight" : colorClasses[Math.floor(Math.random()*colorClasses.length)]);
        const angle = Math.random()*Math.PI*2;
        const radius = Math.random() * 60 + Math.min(window.innerWidth, window.innerHeight)*0.9;
        el._x = Math.cos(angle)*radius; el._y = Math.sin(angle)*radius; el._z = 1400;
        el._fontBase = Math.random() * 8 + 14; el._rot = Math.random() * 16 - 8;
      }
      const scale = 500 / el._z;
      const x = el._x * scale, y = el._y * scale;
      const scaleFactor = (el._fontBase * scale) / 16; 
      const opacity = Math.max(0, Math.min(1, (1400 - el._z)/120)) * Math.min(1, scale*1.3);
      el.style.transform = `translate(-50%, -50%) translate3d(${x}px, ${y}px, 0) rotate(${el._rot}deg) scale(${scaleFactor})`;
      el.style.opacity = opacity.toFixed(3);
    });
  }
  else if (activeAnimPage === 'logs' && animState.logs) {
    const { cols, nodes, w: W, h: H } = animState.logs;
    const ctx = $('logs-canvas').getContext('2d');
    
    cols.forEach(c => {
      c.y -= c.speed * dt;
      if (Math.abs(c.y) > c.el.scrollHeight / 2) c.y = 0;
      c.el.style.transform = `translateY(${c.y}px)`;
    });

    ctx.clearRect(0,0,W,H);
    for(let i=0;i<nodes.length;i++){
      const n = nodes[i];
      n.x += n.vx * dt; n.y += n.vy * dt;
      if(n.x<0||n.x>W) n.vx*=-1; if(n.y<0||n.y>H) n.vy*=-1;
    }
    for(let i=0;i<nodes.length;i++){
      for(let j=i+1;j<nodes.length;j++){
        const a=nodes[i], b=nodes[j];
        const dx=a.x-b.x, dy=a.y-b.y; const dist = Math.sqrt(dx*dx+dy*dy);
        if(dist < 220){
          ctx.strokeStyle = `rgba(200,235,255,${(1 - dist/220) * 0.55})`;
          ctx.lineWidth = 0.6; ctx.beginPath(); ctx.moveTo(a.x,a.y); ctx.lineTo(b.x,b.y); ctx.stroke();
        }
      }
    }
    for(const n of nodes){
      ctx.beginPath(); ctx.arc(n.x,n.y,n.r,0,Math.PI*2);
      ctx.fillStyle = "rgba(220,245,255,0.9)"; ctx.shadowColor = "rgba(150,220,255,0.9)"; ctx.shadowBlur = 6; ctx.fill();
    }
  }
  else if (activeAnimPage === 'bots' && animState.bots) {
    const { lines, w: W, h: H } = animState.bots;
    const ctx = $('bots-canvas').getContext('2d');
    const CX = W/2, CY = H/2;

    ctx.fillStyle = "rgba(0,0,0,0.35)";
    ctx.fillRect(0,0,W,H);
    for(const l of lines){
      l.z -= 9 * dt;
      if(l.z <= 10) { l.angle = Math.random()*Math.PI*2; l.dist = Math.random()*Math.max(W,H)*0.6; l.z = 900; l.len = 18+Math.random()*72; l.w = 1+Math.random()*1.2; }
      const scale = 300/l.z;
      const scalePrev = 300/(l.z+l.len*0.6);
      const dx = Math.cos(l.angle), dy = Math.sin(l.angle);
      const x1 = CX + dx*l.dist*scale, y1 = CY + dy*l.dist*scale;
      const x2 = CX + dx*l.dist*scalePrev, y2 = CY + dy*l.dist*scalePrev;
      ctx.strokeStyle = `rgba(255,255,255,${Math.min(1, scale*0.8).toFixed(3)})`;
      ctx.lineWidth = l.w * Math.min(2.2, scale); ctx.lineCap = "round";
      ctx.beginPath(); ctx.moveTo(x1,y1); ctx.lineTo(x2,y2); ctx.stroke();
    }
  }
  else if (activeAnimPage === 'credits' && animState.credits) {
    const { stars, sats, w: W, h: H, cx: CX, cy: CY } = animState.credits;
    const sctx = $('credits-stars').getContext('2d');
    const rctx = $('credits-rings').getContext('2d');

    sctx.clearRect(0,0,W,H);
    for(const s of stars){
      s.x += s.vx * dt; s.y += s.vy * dt;
      if(s.y > H*0.75){ s.y = 0; s.x = Math.random()*W; }
      if(s.x < 0) s.x = W; if(s.x > W) s.x = 0;
      sctx.beginPath(); sctx.arc(s.x, s.y, s.r, 0, Math.PI*2);
      sctx.fillStyle = `rgba(190,220,255,${(0.3+0.7*(0.5+0.5*Math.sin(now*0.001*s.speed+s.tw))).toFixed(2)})`; sctx.fill();
    }
    
    rctx.clearRect(0,0,W,H);
    const baseR = Math.min(W,H*1.4)*0.72;
    [40, 95, 150, 205].forEach(gap => {
      const r = baseR + gap;
      rctx.beginPath(); rctx.arc(CX, H, r, Math.PI*1.08, Math.PI*1.92);
      const grad = rctx.createLinearGradient(CX-r, H-r, CX+r, H);
      grad.addColorStop(0, "rgba(70,220,255,0)"); grad.addColorStop(0.5, "rgba(70,220,255,0.85)"); grad.addColorStop(1, "rgba(70,220,255,0)");
      rctx.strokeStyle = grad; rctx.lineWidth = 2; rctx.shadowColor = "rgba(70,220,255,0.8)"; rctx.shadowBlur = 10; rctx.stroke();
    });

    sats.forEach(s => {
      s.angle += s.speed * dt;
      const min = Math.PI*1.08, max = Math.PI*1.92;
      if(s.angle > max) s.angle = min; if(s.angle < min) s.angle = max;
      const r = baseR + [40, 95, 150, 205][s.ringIndex];
      const x = CX + Math.cos(s.angle)*r; const y = H + Math.sin(s.angle)*r;
      s.el.style.transform = `translate(${x-13}px, ${y-7}px) rotate(${(s.angle*180/Math.PI)+90}deg)`;
    });
  }
}

// 3. BOOTSTRAP & INIT
window.addEventListener('resize', () => {
  if (threeEngines.dashboard) threeEngines.dashboard.resize();
  if (threeEngines.settings) threeEngines.settings.resize();
  if (activeAnimPage === 'logs') initLogsAnim(); // Recalculate sizes
  if (activeAnimPage === 'bots') initBotsAnim();
  if (activeAnimPage === 'credits') initCreditsAnim();
});

// Init all animations once
initGenerateAnim();
initLogsAnim();
initBotsAnim();
initCreditsAnim();
initKeysAnim();
initThreeEarth();
initThreeSettings();

// Start global loop
requestAnimationFrame(globalAnimationLoop);

// Initial Load
loadData();
</script>
</body>
</html>"""

@app.get("/admin", response_class=HTMLResponse)
async def admin_dashboard(admin: dict = Depends(verify_admin)):
    return HTMLResponse(content=ADMIN_HTML)

# ==========================================
# 🔍 SEARCH API
# ==========================================
@app.get("/search")
async def search_user_data(
    key: str = Query(...),
    id: str = Query(None),
    username: str = Query(None),
    phone: str = Query(None),
    mobile: str = Query(None),  # backwards-compat alias for phone
    email: str = Query(None),
    request: Request = None
):
    # Legacy alias
    if mobile and not phone:
        phone = mobile

    if get_setting("maintenance") == "1":
        return JSONResponse({"error": "Server is under maintenance."}, status_code=503)

    client_ip = request.headers.get("x-forwarded-for", request.client.host if request.client else "Unknown").split(",")[0].strip()

    conn = get_admin_db(); c = conn.cursor()
    c.execute("SELECT expiry_date, max_limit, used_count, is_active, rate_limit_seconds, last_request_time, allowed_ip, key_type FROM api_keys WHERE api_key = %s", (key,))
    row = c.fetchone()

    if not row:
        c.close(); conn.close()
        return JSONResponse({"error": "Invalid API Key", "credits": get_credits("api")}, status_code=401)

    expiry_str, max_limit, used_count, is_active, rate_limit, last_req_str, allowed_ip, key_type = row

    # Legacy: 'mobile' -> 'phone'
    if key_type == "mobile":
        key_type = "phone"

    if allowed_ip and allowed_ip.strip() != "" and client_ip != allowed_ip.strip():
        c.close(); conn.close()
        return JSONResponse({"error": "Access Denied. IP mismatch.", "credits": get_credits("api")}, status_code=403)
    if not is_active:
        c.close(); conn.close()
        return JSONResponse({"error": "API Key is blocked by Admin", "credits": get_credits("api")}, status_code=403)
    if datetime.strptime(expiry_str, "%Y-%m-%d").date() < datetime.now().date():
        c.close(); conn.close()
        return JSONResponse({"error": "API Key Expired", "credits": get_credits("api")}, status_code=403)
    if used_count >= max_limit:
        c.close(); conn.close()
        return JSONResponse({"error": "API Limit Exceeded", "credits": get_credits("api")}, status_code=429)

    if last_req_str:
        last_req_time = datetime.strptime(last_req_str, "%Y-%m-%d %H:%M:%S")
        if (datetime.now() - last_req_time).total_seconds() < rate_limit:
            c.close(); conn.close()
            return JSONResponse({"error": f"Rate limit exceeded. Wait {rate_limit}s.", "credits": get_credits("api")}, status_code=429)

    # Build provided-params dict
    provided = {"id": id, "username": username, "phone": phone, "email": email}
    provided = {k: v for k, v in provided.items() if v}

    # Key type restriction validation
    if key_type == "universal":
        if not provided:
            c.close(); conn.close()
            return JSONResponse({"error": "Provide at least one: id, username, phone, email.", "credits": get_credits("api")}, status_code=400)
    else:
        if key_type not in provided or len(provided) != 1:
            c.close(); conn.close()
            return JSONResponse({"error": f"This Key is restricted to '{key_type}' only. Send exactly one '{key_type}' param.", "credits": get_credits("api")}, status_code=400)

    cursor = db_conn.cursor()
    query = f"SELECT {REMOTE_COLUMNS} FROM {REMOTE_TABLE} WHERE 1=1"
    params = []
    search_term_for_log = "Unknown"

    if id:
        query += " AND id = ?"; params.append(str(id).strip()); search_term_for_log = id.strip()
    if username:
        uname = str(username).strip().lstrip("@")
        query += " AND username = ?"; params.append(uname); search_term_for_log = uname
    if phone:
        query += " AND phone = ?"; params.append(str(phone).strip()); search_term_for_log = phone.strip()
    if email:
        query += " AND email = ?"; params.append(str(email).strip()); search_term_for_log = email.strip()

    query += " LIMIT 10"
    start_time = time.time()
    try:
        cursor.execute(query, params)
        desc = cursor.getdescription()
        results = [{col[0]: row[i] for i, col in enumerate(desc)} for row in cursor]
        search_time = round((time.time() - start_time) * 1000, 2)
        found = len(results) > 0
        status_str = "Found" if found else "Not Found"
    except Exception as e:
        c.close(); conn.close()
        return JSONResponse({"error": f"Database error: {str(e)}", "credits": get_credits("api")}, status_code=500)

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    c.execute("UPDATE api_keys SET used_count = used_count + 1, last_request_time = %s WHERE api_key = %s", (now_str, key))
    c.execute("INSERT INTO search_logs (api_key, number, status, timestamp, ip_address) VALUES (%s, %s, %s, %s, %s)", (key, search_term_for_log, status_str, now_str, client_ip))
    conn.commit()

    if used_count + 1 >= int(max_limit * 0.9) and used_count < int(max_limit * 0.9):
        admin_chat = get_setting("admin_chat_id")
        c.execute("SELECT bot_token FROM bots WHERE is_active = 1 LIMIT 1")
        admin_bot = c.fetchone()
        if admin_chat and admin_bot:
            await send_tg_msg_async(admin_bot[0], admin_chat, f"⚠️ <b>API Limit Alert (90%)!</b>\n\nKey: <code>{key}</code>\nUsed: {used_count + 1}/{max_limit}")

    c.close(); conn.close()
    return JSONResponse({"status": "Success" if found else "Not Found", "time_taken_ms": search_time, "credits": get_credits("api"), "total_results": len(results), "data": results})

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("SERVER_PORT", 8080)))
