import os
import re
import csv
import json
import time
import zipfile
import random
import asyncio
import threading
from functools import wraps
from flask import Flask, request, render_template_string, redirect, url_for, session, send_file
from telethon import TelegramClient
from telethon.errors import (
    PeerFloodError, UserPrivacyRestrictedError, UserNotMutualContactError,
    FloodWaitError, UserChannelsTooMuchError, SessionPasswordNeededError,
    UserAlreadyParticipantError
)
from telethon.tl.functions.channels import InviteToChannelRequest, JoinChannelRequest
from telethon.tl.functions.messages import ImportChatInviteRequest
from telethon.tl.types import (
    InputPeerUser,
    UserStatusOnline, UserStatusRecently, UserStatusLastWeek, UserStatusLastMonth
)

# ================= CONFIGURATION =================
API_ID = int(os.environ.get("API_ID", 1234567))           # Apna my.telegram.org API_ID
API_HASH = os.environ.get("API_HASH", "your_api_hash")    # Apna my.telegram.org API_HASH
PANEL_PASSWORD = os.environ.get("PANEL_PASSWORD", "1234") # Web panel login password
SECRET_KEY = os.environ.get("SECRET_KEY", "tg_secret_key_99")
# =================================================

SESSIONS_DIR = "sessions"
CSV_DIR = "csv_files"
STATE_FILE = "system_state.json"

os.makedirs(SESSIONS_DIR, exist_ok=True)
os.makedirs(CSV_DIR, exist_ok=True)

app = Flask(__name__)
app.secret_key = SECRET_KEY
state_lock = threading.Lock()

def load_state():
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r") as f:
                return json.load(f)
        except Exception:
            pass
    return {"progress": {}, "cooldowns": {}, "proxies": {}}

def save_state(st):
    with state_lock:
        with open(STATE_FILE, "w") as f:
            json.dump(st, f, indent=2)

state = load_state()

runtime = {
    "running": False,
    "logs": ["System ready! Panel password se login karein aur kaam shuru karein."],
    "added": 0,
    "skipped": 0,
    "session_health": {},
    "pending_login": {}
}

def add_log(msg):
    ts = time.strftime("%H:%M:%S")
    line = f"[{ts}] {msg}"
    runtime["logs"].append(line)
    if len(runtime["logs"]) > 150:
        runtime["logs"].pop(0)
    print(line)

def get_sessions():
    return sorted([f for f in os.listdir(SESSIONS_DIR) if f.endswith(".session")])

def get_csv_files():
    return sorted([f for f in os.listdir(CSV_DIR) if f.endswith(".csv")])

def parse_proxy(proxy_str):
    if not proxy_str:
        return None
    parts = proxy_str.strip().split(":")
    if len(parts) < 3:
        return None
    ptype = parts[0].lower()
    host = parts[1]
    try:
        port = int(parts[2])
    except ValueError:
        return None
    user = parts[3] if len(parts) > 3 else None
    pwd = parts[4] if len(parts) > 4 else None
    return (ptype, host, port, True, user, pwd)

def get_client(session_filename):
    path = os.path.join(SESSIONS_DIR, session_filename)
    proxy_str = state["proxies"].get(session_filename, "")
    proxy = parse_proxy(proxy_str)
    return TelegramClient(path, API_ID, API_HASH, proxy=proxy)

# Helper: Public link, @username, ya Private Invite Link (+hash) dono ko handle karega
async def resolve_and_join(client, group_input):
    group_input = group_input.strip()
    invite_match = re.search(r"(?:t\.me/\+|t\.me/joinchat/)([a-zA-Z0-9_-]+)", group_input)
    if invite_match:
        invite_hash = invite_match.group(1)
        try:
            updates = await client(ImportChatInviteRequest(invite_hash))
            await asyncio.sleep(3)
            if hasattr(updates, "chats") and updates.chats:
                return updates.chats[0]
        except UserAlreadyParticipantError:
            pass
        # Agar pehle se joined hai to dialogs me dhundho
        async for dialog in client.iter_dialogs(limit=50):
            if dialog.is_group or dialog.is_channel:
                # Fallback: user ko private link ki jagah group ID/username bhi de sakte ho agar joined ho
                pass
        raise Exception("Private link already joined hai—ab is group ka @username ya numeric ID (-100...) daalo.")
    else:
        entity = await client.get_entity(group_input)
        try:
            await client(JoinChannelRequest(entity))
            await asyncio.sleep(3)
        except Exception:
            pass
        return entity

def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if not session.get("logged_in"):
            return redirect(url_for("login"))
        return f(*args, **kwargs)
    return decorated

# ---------------- ASYNC TASKS ----------------
async def task_check_health():
    sessions = get_sessions()
    add_log(f"🩺 {len(sessions)} sessions ki health check ho rahi hai...")
    for s in sessions:
        if not runtime["running"]:
            break
        client = get_client(s)
        try:
            await client.connect()
            if await client.is_user_authorized():
                me = await client.get_me()
                runtime["session_health"][s] = f"🟢 Active ({me.first_name})"
            else:
                runtime["session_health"][s] = "🔴 Expired / Unauthorized"
        except Exception as e:
            runtime["session_health"][s] = f"⚠️ Error: {str(e)[:25]}"
        finally:
            await client.disconnect()
    runtime["running"] = False
    add_log("✅ Health check complete!")

async def task_warmup():
    sessions = get_sessions()
    public_channels = ["telegram", "durov", "bbchindi"]
    add_log("🔥 Warmup mode start! Accounts activity kar rahe hain...")
    for s in sessions:
        if not runtime["running"]:
            break
        client = get_client(s)
        try:
            await client.connect()
            if not await client.is_user_authorized():
                continue
            ch = random.choice(public_channels)
            entity = await client.get_entity(ch)
            await client(JoinChannelRequest(entity))
            async for _ in client.iter_messages(entity, limit=5):
                await asyncio.sleep(1)
            add_log(f"🔥 [{s}] Warmup done on @{ch}")
            await asyncio.sleep(random.randint(4, 8))
        except Exception as e:
            add_log(f"⚠️ [{s}] Warmup skip: {str(e)[:30]}")
        finally:
            await client.disconnect()
    runtime["running"] = False
    add_log("🏁 Warmup complete!")

async def task_scrape(session_file, source_group, mode, status_filter, only_username, only_photo, csv_name):
    client = get_client(session_file)
    try:
        await client.connect()
        if not await client.is_user_authorized():
            add_log(f"❌ {session_file} authorized nahi hai!")
            return

        entity = await resolve_and_join(client, source_group)
        users_dict = {}

        if mode == "members":
            add_log(f"📥 Group members fetch ho rahe hain: {source_group}")
            participants = await client.get_participants(entity, aggressive=False)
            for u in participants:
                users_dict[u.id] = u
        else:
            add_log(f"💬 Messages/Comments se active users nikal rahe hain (last 500 msgs)...")
            async for msg in client.iter_messages(entity, limit=500):
                if msg.sender and hasattr(msg.sender, "id"):
                    users_dict[msg.sender.id] = msg.sender

        saved_count = 0
        csv_path = os.path.join(CSV_DIR, csv_name)
        with open(csv_path, "w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow(["user_id", "access_hash", "username", "name"])

            for uid, u in users_dict.items():
                if getattr(u, "bot", False) or getattr(u, "deleted", False):
                    continue
                if only_username and not getattr(u, "username", None):
                    continue
                if only_photo and not getattr(u, "photo", None):
                    continue

                st = getattr(u, "status", None)
                if status_filter == "online_recent":
                    if not isinstance(st, (UserStatusOnline, UserStatusRecently)):
                        continue
                elif status_filter == "last_week":
                    if not isinstance(st, (UserStatusOnline, UserStatusRecently, UserStatusLastWeek)):
                        continue
                elif status_filter == "last_month":
                    if not isinstance(st, (UserStatusOnline, UserStatusRecently, UserStatusLastWeek, UserStatusLastMonth)):
                        continue

                uname = getattr(u, "username", "") or ""
                name = f"{getattr(u, 'first_name', '') or ''} {getattr(u, 'last_name', '') or ''}".strip()
                writer.writerow([u.id, getattr(u, "access_hash", 0), uname, name])
                saved_count += 1

        state["progress"][csv_name] = 0
        save_state(state)
        add_log(f"✅ Scraping Done! {saved_count} filtered users '{csv_name}' me save ho gaye.")
    except Exception as e:
        add_log(f"❌ Scrape Error: {str(e)}")
    finally:
        runtime["running"] = False
        await client.disconnect()

async def task_add_members(target_group, csv_name, limit_per_acc, min_delay, max_delay, cooldown_hours, skip_existing):
    sessions = get_sessions()
    csv_path = os.path.join(CSV_DIR, csv_name)

    if not sessions or not os.path.exists(csv_path):
        add_log("❌ Sessions ya selected CSV file missing hai!")
        runtime["running"] = False
        return

    if min_delay > max_delay:
        min_delay, max_delay = max_delay, min_delay

    with open(csv_path, "r", encoding="utf-8") as f:
        members = list(csv.DictReader(f))

    start_idx = state["progress"].get(csv_name, 0)
    if start_idx >= len(members):
        add_log("ℹ️ Is CSV ke saare members process ho chuke hain! (Reset karke dubara chalayein)")
        runtime["running"] = False
        return

    existing_ids = set()
    if skip_existing:
        try:
            chk_client = get_client(sessions[0])
            await chk_client.connect()
            t_ent = await resolve_and_join(chk_client, target_group)
            async for p in chk_client.iter_participants(t_ent):
                existing_ids.add(str(p.id))
            await chk_client.disconnect()
            add_log(f"🛡️ Duplicate Filter: Target group ke {len(existing_ids)} purane members skip honge.")
        except Exception as e:
            add_log(f"⚠️ Existing members list nahi mil payi (continuing): {str(e)[:35]}")

    now_ts = time.time()
    idx = start_idx
    add_log(f"🚀 Adding shuru! Index #{idx} se start ({len(members) - idx} bache hain).")

    for s in sessions:
        if not runtime["running"] or idx >= len(members):
            break

        cd_until = state["cooldowns"].get(s, 0)
        if now_ts < cd_until:
            rem_mins = int((cd_until - now_ts) / 60)
            add_log(f"⏳ [{s}] Cooldown me hai ({rem_mins} min bache hain), skip...")
            continue

        client = get_client(s)
        await client.connect()
        if not await client.is_user_authorized():
            add_log(f"⚠️ [{s}] Unauthorized, skip...")
            await client.disconnect()
            continue

        try:
            target_entity = await resolve_and_join(client, target_group)
            added_acc = 0
            add_log(f"🔄 Account Active: {s}")

            while idx < len(members) and added_acc < limit_per_acc and runtime["running"]:
                user = members[idx]
                idx += 1
                state["progress"][csv_name] = idx
                save_state(state)

                if skip_existing and str(user["user_id"]) in existing_ids:
                    runtime["skipped"] += 1
                    continue

                try:
                    if user["username"]:
                        peer = await client.get_input_entity(user["username"])
                    else:
                        # Bina username wale user ko add karne ke liye ID try karega
                        peer = await client.get_input_entity(int(user["user_id"]))

                    await client(InviteToChannelRequest(target_entity, [peer]))
                    runtime["added"] += 1
                    added_acc += 1
                    existing_ids.add(str(user["user_id"]))
                    wait_t = random.randint(min_delay, max_delay)
                    add_log(f"✅ [{s}] Added: {user['name']} | Total: {runtime['added']} (Next in {wait_t}s)")
                    await asyncio.sleep(wait_t)

                except PeerFloodError:
                    add_log(f"🛑 [{s}] PeerFloodError! {cooldown_hours}h cooldown laga kar switch kar rahe hain...")
                    state["cooldowns"][s] = time.time() + (cooldown_hours * 3600)
                    save_state(state)
                    break
                except FloodWaitError as e:
                    add_log(f"⏳ [{s}] FloodWait {e.seconds}s! Cooldown set & switching...")
                    state["cooldowns"][s] = time.time() + max(e.seconds, cooldown_hours * 3600)
                    save_state(state)
                    break
                except (UserPrivacyRestrictedError, UserNotMutualContactError, UserChannelsTooMuchError):
                    runtime["skipped"] += 1
                    await asyncio.sleep(2)
                except Exception as e:
                    runtime["skipped"] += 1
                    add_log(f"⚠️ Skip {user['name']}: {str(e)[:40]}")
                    await asyncio.sleep(2)

            if added_acc >= limit_per_acc:
                state["cooldowns"][s] = time.time() + (cooldown_hours * 3600)
                save_state(state)
                add_log(f"💤 [{s}] Limit ({limit_per_acc}) poori! {cooldown_hours}h cooldown set.")

        except Exception as e:
            add_log(f"❌ [{s}] Group error: {str(e)[:45]}")
        finally:
            await client.disconnect()

    runtime["running"] = False
    add_log(f"🏁 Task Complete! Added: {runtime['added']} | Skipped: {runtime['skipped']}")

def run_async(coro):
    def runner():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        loop.run_until_complete(coro)
        loop.close()
    threading.Thread(target=runner, daemon=True).start()

# ---------------- WEB ROUTES ----------------
LOGIN_HTML = """
<!DOCTYPE html><html><head><title>Login</title><meta name="viewport" content="width=device-width, initial-scale=1">
<style>body{background:#111;color:#fff;font-family:sans-serif;display:flex;justify-content:center;align-items:center;height:100vh;margin:0;}
.box{background:#1e1e1e;padding:25px;border-radius:10px;width:300px;text-align:center;}
input,button{width:100%;padding:10px;margin:8px 0;border-radius:5px;border:none;box-sizing:border-box;}
button{background:#00d4ff;font-weight:bold;}</style></head>
<body><div class="box"><h3>🔐 TG Panel Login</h3><form method="post">
<input type="password" name="password" placeholder="Enter Panel Password" required>
<button type="submit">Login</button></form></div></body></html>
"""

DASHBOARD_HTML = """
<!DOCTYPE html>
<html>
<head>
    <title>TG Pro Panel (14-in-1)</title>
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <style>
        body { font-family: Arial, sans-serif; background: #0f0f0f; color: #eee; padding: 12px; max-width: 650px; margin: auto; }
        .card { background: #1a1a1a; padding: 14px; border-radius: 10px; margin-bottom: 14px; border: 1px solid #2c2c2c; }
        h2, h3 { margin: 0 0 10px 0; color: #00d4ff; font-size: 18px; }
        input, select, button { width: 100%; padding: 9px; margin: 5px 0; border-radius: 6px; border: 1px solid #333; box-sizing: border-box; font-size: 14px; background: #252525; color: #fff; }
        button { background: #00d4ff; color: #000; font-weight: bold; border: none; cursor: pointer; }
        button:disabled { background: #444; color: #888; cursor: not-allowed; }
        button.danger { background: #ff4444; color: #fff; }
        button.sec { background: #333; color: #fff; }
        .row { display: flex; gap: 8px; }
        .row > * { flex: 1; }
        .logs { background: #000; color: #00ff88; padding: 10px; border-radius: 6px; height: 210px; overflow-y: scroll; font-family: monospace; font-size: 12px; }
        .badge { background: #292929; padding: 4px 8px; border-radius: 4px; font-size: 12px; display: inline-block; margin-bottom: 6px; }
        .sess-item { display: flex; justify-content: space-between; align-items: center; background: #222; padding: 6px 10px; border-radius: 5px; margin: 4px 0; font-size: 13px; }
        label { font-size: 13px; color: #bbb; display: block; margin-top: 4px; }
    </style>
    {% if running %}<meta http-equiv="refresh" content="5">{% endif %}
</head>
<body>
    <h2>⚡ TG Automation Pro</h2>
    <div style="margin-bottom:8px;">
        <span class="badge">📱 Accounts: {{ sessions|length }}</span>
        <span class="badge">✅ Added: {{ added }}</span>
        <span class="badge">⏭️ Skipped: {{ skipped }}</span>
        {% if running %}<span class="badge" style="background:#005533; color:#00ff88;">🟢 Task Running...</span>{% endif %}
    </div>

    <!-- 1. WEB OTP LOGIN -->
    <div class="card">
        <h3>📲 1. Direct OTP Login (.session Generator)</h3>
        {% if not otp_step %}
        <form action="/send_otp" method="post" class="row">
            <input type="text" name="phone" placeholder="+919876543210" required>
            <button type="submit">Send OTP</button>
        </form>
        {% else %}
        <form action="/verify_otp" method="post">
            <input type="text" name="code" placeholder="Telegram OTP Code" required>
            <input type="password" name="twofa" placeholder="2FA Password (agar laga ho to)">
            <button type="submit">Verify & Save Session</button>
        </form>
        {% endif %}
    </div>

    <!-- 2. BULK ZIP UPLOAD & SESSIONS MANAGER -->
    <div class="card">
        <h3>🗂️ 2. Sessions, Bulk ZIP & Proxies</h3>
        <form action="/upload" method="post" enctype="multipart/form-data" class="row">
            <input type="file" name="file" accept=".session,.zip" required>
            <button type="submit">Upload .session / .zip</button>
        </form>
        <div class="row">
            <form action="/check_health" method="post"><button type="submit" class="sec" {% if running %}disabled{% endif %}>🩺 Check Health</button></form>
            <form action="/warmup" method="post"><button type="submit" class="sec" {% if running %}disabled{% endif %}>🔥 Warmup Accounts</button></form>
        </div>

        <form action="/save_proxy" method="post" class="row" style="margin-top:6px;">
            <select name="sess_name">
                {% for s in sessions %}<option value="{{ s }}">{{ s }}</option>{% endfor %}
            </select>
            <input type="text" name="proxy" placeholder="socks5:ip:port:user:pass">
            <button type="submit" class="sec">Set Proxy</button>
        </form>

        <div style="max-height:130px; overflow-y:auto; margin-top:6px;">
            {% for s in sessions %}
            <div class="sess-item">
                <span>{{ s }} — <small>{{ health.get(s, 'Unchecked') }}</small></span>
                <a href="/delete_session/{{ s }}" style="color:#ff5555; text-decoration:none; font-weight:bold;">✖</a>
            </div>
            {% endfor %}
        </div>
    </div>

    <!-- 3. ADVANCED SCRAPER -->
    <div class="card">
        <h3>🔍 3. Multi-Client Scraper (More Filters)</h3>
        <form action="/scrape" method="post">
            <input type="text" name="source_group" placeholder="Source Group (@username, link, ya -100...)" required>
            <input type="text" name="csv_name" value="client_members.csv" placeholder="Save CSV as (e.g. indore_gc.csv)" required>
            <div class="row">
                <select name="mode">
                    <option value="members">Member List Se Nikalo</option>
                    <option value="messages">Chat/Comments Se Nikalo (Hidden List)</option>
                </select>
                <select name="status_filter">
                    <option value="all">Filter: All Active Users</option>
                    <option value="online_recent">Sirf Online / Recently Seen</option>
                    <option value="last_week">Last 7 Days Active</option>
                    <option value="last_month">Last 30 Days Active</option>
                </select>
            </div>
            <div class="row">
                <label><input type="checkbox" name="only_username" style="width:auto;"> Sirf Username Wale</label>
                <label><input type="checkbox" name="only_photo" style="width:auto;"> Sirf Profile Photo Wale</label>
            </div>
            <button type="submit" {% if running %}disabled{% endif %}>📥 Start Scraping</button>
        </form>
    </div>

    <!-- 4. SMART ADDER -->
    <div class="card">
        <h3>🚀 4. Smart Member Adder</h3>
        <form action="/add" method="post">
            <label>Select Client CSV File:</label>
            <div class="row">
                <select name="csv_name">
                    {% for c in csv_files %}<option value="{{ c }}">{{ c }} (Resume #{{ progress.get(c, 0) }})</option>{% endfor %}
                </select>
            </div>
            <input type="text" name="target_group" placeholder="Target Group (@username, link, ya -100...)" required>
            <div class="row">
                <div><label>Limit/Acc:</label><input type="number" name="limit" value="35"></div>
                <div><label>Cooldown (Hrs):</label><input type="number" name="cooldown" value="12" min="1" max="48"></div>
            </div>
            <div class="row">
                <div><label>Min Delay (s):</label><input type="number" name="min_delay" value="12"></div>
                <div><label>Max Delay (s):</label><input type="number" name="max_delay" value="25"></div>
            </div>
            <label><input type="checkbox" name="skip_existing" checked style="width:auto;"> Auto-Skip Already Added Members</label>
            {% if not running %}
            <button type="submit">▶️ Start / Resume Adding</button>
            {% endif %}
        </form>
        {% if running %}
        <form action="/stop" method="post"><button type="submit" class="danger">🛑 Stop Process</button></form>
        {% endif %}

        {% if csv_files %}
        <form action="/csv_action" method="post" class="row" style="margin-top:6px;">
            <select name="csv_name">{% for c in csv_files %}<option value="{{ c }}">{{ c }}</option>{% endfor %}</select>
            <button type="submit" name="act" value="download" class="sec">⬇️ Download CSV</button>
            <button type="submit" name="act" value="reset" class="sec">🔄 Reset Resume</button>
        </form>
        {% endif %}
    </div>

    <!-- 5. LOGS -->
    <div class="card">
        <h3>📜 Live Logs</h3>
        <div class="logs">{% for l in logs %}<div>{{ l }}</div>{% endfor %}</div>
        <form action="/" method="get"><button type="submit" class="sec" style="margin-top:6px;">Refresh Logs</button></form>
    </div>
</body>
</html>
"""

@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        if request.form.get("password") == PANEL_PASSWORD:
            session["logged_in"] = True
            return redirect(url_for("index"))
    return render_template_string(LOGIN_HTML)

@app.route("/")
@login_required
def index():
    return render_template_string(
        DASHBOARD_HTML,
        sessions=get_sessions(),
        csv_files=get_csv_files(),
        added=runtime["added"],
        skipped=runtime["skipped"],
        logs=runtime["logs"][::-1],
        running=runtime["running"],
        health=runtime["session_health"],
        progress=state["progress"],
        otp_step=bool(runtime["pending_login"])
    )

@app.route("/send_otp", methods=["POST"])
@login_required
def send_otp():
    phone = request.form.get("phone").strip()
    clean_name = f"session_{phone.replace('+', '')}.session"
    path = os.path.join(SESSIONS_DIR, clean_name)

    async def _send():
        client = TelegramClient(path, API_ID, API_HASH)
        await client.connect()
        try:
            res = await client.send_code_request(phone)
            runtime["pending_login"] = {"phone": phone, "path": path, "hash": res.phone_code_hash}
            add_log(f"📩 OTP bhej diya gaya hai {phone} par!")
        except Exception as e:
            add_log(f"❌ OTP Send Error: {str(e)}")
        finally:
            await client.disconnect()

    run_async(_send())
    time.sleep(2)
    return redirect(url_for("index"))

@app.route("/verify_otp", methods=["POST"])
@login_required
def verify_otp():
    code = request.form.get("code").strip()
    twofa = request.form.get("twofa", "").strip()
    info = runtime["pending_login"]
    if not info:
        return redirect(url_for("index"))

    async def _verify():
        client = TelegramClient(info["path"], API_ID, API_HASH)
        await client.connect()
        try:
            await client.sign_in(info["phone"], code, phone_code_hash=info["hash"])
            add_log(f"✅ Login Success! Session save ho gayi: {os.path.basename(info['path'])}")
        except SessionPasswordNeededError:
            await client.sign_in(password=twofa)
            add_log("✅ 2FA Login Success! Session save ho gayi.")
        except Exception as e:
            add_log(f"❌ OTP Verify Error: {str(e)}")
        finally:
            runtime["pending_login"] = {}
            await client.disconnect()

    run_async(_verify())
    time.sleep(2)
    return redirect(url_for("index"))

@app.route("/upload", methods=["POST"])
@login_required
def upload():
    f = request.files.get("file")
    if not f:
        return redirect(url_for("index"))
    if f.filename.endswith(".session"):
        f.save(os.path.join(SESSIONS_DIR, os.path.basename(f.filename)))
        add_log(f"📁 Uploaded: {f.filename}")
    elif f.filename.endswith(".zip"):
        zip_path = os.path.join(SESSIONS_DIR, "temp.zip")
        f.save(zip_path)
        count = 0
        with zipfile.ZipFile(zip_path, "r") as z:
            for item in z.namelist():
                if item.endswith(".session") and not item.startswith("__MACOSX"):
                    base = os.path.basename(item)
                    if base:
                        with open(os.path.join(SESSIONS_DIR, base), "wb") as out:
                            out.write(z.read(item))
                        count += 1
        os.remove(zip_path)
        add_log(f"📦 Bulk ZIP Extract: {count} .session files load ho gayin!")
    return redirect(url_for("index"))

@app.route("/delete_session/<name>")
@login_required
def delete_session(name):
    p = os.path.join(SESSIONS_DIR, os.path.basename(name))
    if os.path.exists(p):
        os.remove(p)
        add_log(f"🗑️ Deleted session: {name}")
    return redirect(url_for("index"))

@app.route("/save_proxy", methods=["POST"])
@login_required
def save_proxy():
    s = request.form.get("sess_name")
    px = request.form.get("proxy").strip()
    if s:
        state["proxies"][s] = px
        save_state(state)
        add_log(f"🌐 Proxy updated for {s}")
    return redirect(url_for("index"))

@app.route("/check_health", methods=["POST"])
@login_required
def check_health():
    if not runtime["running"]:
        runtime["running"] = True
        run_async(task_check_health())
    return redirect(url_for("index"))

@app.route("/warmup", methods=["POST"])
@login_required
def warmup():
    if not runtime["running"]:
        runtime["running"] = True
        run_async(task_warmup())
    return redirect(url_for("index"))

@app.route("/scrape", methods=["POST"])
@login_required
def scrape():
    if runtime["running"]:
        return redirect(url_for("index"))
    sessions = get_sessions()
    if not sessions:
        add_log("❌ Pehle kam se kam ek session add karein!")
        return redirect(url_for("index"))
    csv_name = os.path.basename(request.form.get("csv_name").strip())
    if not csv_name.endswith(".csv"):
        csv_name += ".csv"
    runtime["running"] = True
    run_async(task_scrape(
        sessions[0],
        request.form.get("source_group").strip(),
        request.form.get("mode"),
        request.form.get("status_filter"),
        "only_username" in request.form,
        "only_photo" in request.form,
        csv_name
    ))
    return redirect(url_for("index"))

@app.route("/add", methods=["POST"])
@login_required
def add():
    if not runtime["running"]:
        runtime["running"] = True
        runtime["added"] = 0
        runtime["skipped"] = 0
        run_async(task_add_members(
            request.form.get("target_group").strip(),
            request.form.get("csv_name"),
            int(request.form.get("limit", 35)),
            int(request.form.get("min_delay", 12)),
            int(request.form.get("max_delay", 25)),
            int(request.form.get("cooldown", 12)),
            "skip_existing" in request.form
        ))
    return redirect(url_for("index"))

@app.route("/stop", methods=["POST"])
@login_required
def stop():
    runtime["running"] = False
    add_log("🛑 Stop signal bhej diya gaya hai...")
    return redirect(url_for("index"))

@app.route("/csv_action", methods=["POST"])
@login_required
def csv_action():
    c = os.path.basename(request.form.get("csv_name", ""))
    act = request.form.get("act")
    if act == "download" and c:
        return send_file(os.path.join(CSV_DIR, c), as_attachment=True)
    elif act == "reset" and c:
        state["progress"][c] = 0
        save_state(state)
        add_log(f"🔄 {c} ka resume counter 0 par reset kar diya gaya.")
    return redirect(url_for("index"))

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)
