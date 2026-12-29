import os
import re
import csv
import json
import time
import base64
import zipfile
import random
import asyncio
import threading
import requests
from functools import wraps
from flask import Flask, request, render_template_string, redirect, url_for, session, send_file, jsonify
from telethon import TelegramClient
from telethon.errors import (
    PeerFloodError, UserPrivacyRestrictedError, UserNotMutualContactError,
    FloodWaitError, UserChannelsTooMuchError, SessionPasswordNeededError,
    UserAlreadyParticipantError
)
from telethon.tl.functions.channels import InviteToChannelRequest, JoinChannelRequest
from telethon.tl.functions.messages import (
    ImportChatInviteRequest, CheckChatInviteRequest, AddChatUserRequest
)
from telethon.tl.types import (
    UserStatusOnline, UserStatusRecently, UserStatusLastWeek, UserStatusLastMonth,
    InputPeerUser, Chat, Channel
)

# ================= CONFIGURATION =================
API_ID = int(os.environ.get("API_ID", 1234567))
API_HASH = os.environ.get("API_HASH", "your_api_hash")
PANEL_PASSWORD = os.environ.get("PANEL_PASSWORD", "1234")
SECRET_KEY = os.environ.get("SECRET_KEY", "tg_secret_key_99")

# GitHub Auto-Sync Config (Private Repo Recommended)
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "").strip()
GITHUB_REPO = os.environ.get("GITHUB_REPO", "").strip()      # e.g. username/repo-name
GITHUB_BRANCH = os.environ.get("GITHUB_BRANCH", "main").strip()
# =================================================

SESSIONS_DIR = "sessions"
CSV_DIR = "csv_files"
STATE_FILE = "system_state.json"

os.makedirs(SESSIONS_DIR, exist_ok=True)
os.makedirs(CSV_DIR, exist_ok=True)

app = Flask(__name__)
app.secret_key = SECRET_KEY
state_lock = threading.Lock()
gh_lock = threading.Lock()
last_gh_sync = 0

runtime = {
    "running": False,
    "logs": ["System ready! Panel password se login karein."],
    "added": 0,
    "skipped": 0,
    "session_health": {},
    "pending_login": {}
}

def add_log(msg):
    ts = time.strftime("%H:%M:%S")
    line = f"[{ts}] {msg}"
    runtime["logs"].append(line)
    if len(runtime["logs"]) > 200:
        runtime["logs"].pop(0)
    print(line)

# ---------------- GITHUB SYNC HELPERS ----------------
def gh_enabled():
    return bool(GITHUB_TOKEN and GITHUB_REPO)

def gh_headers():
    return {
        "Authorization": f"token {GITHUB_TOKEN}",
        "Accept": "application/vnd.github+json"
    }

def gh_push_file(local_path, repo_path=None):
    if not gh_enabled() or not os.path.exists(local_path):
        return False
    repo_path = (repo_path or local_path).replace("\\", "/")
    url = f"https://api.github.com/repos/{GITHUB_REPO}/contents/{repo_path}"
    with gh_lock:
        try:
            with open(local_path, "rb") as f:
                content_b64 = base64.b64encode(f.read()).decode("utf-8")

            sha = None
            r_get = requests.get(url, headers=gh_headers(), params={"ref": GITHUB_BRANCH}, timeout=15)
            if r_get.status_code == 200:
                sha = r_get.json().get("sha")

            payload = {
                "message": f"Auto-backup {repo_path}",
                "content": content_b64,
                "branch": GITHUB_BRANCH
            }
            if sha:
                payload["sha"] = sha

            r_put = requests.put(url, headers=gh_headers(), json=payload, timeout=20)
            if r_put.status_code in (200, 201):
                return True
            add_log(f"⚠️ GitHub push fail ({repo_path}): {r_put.status_code}")
        except Exception as e:
            add_log(f"⚠️ GitHub push error ({repo_path}): {str(e)[:40]}")
    return False

def gh_delete_file(repo_path):
    if not gh_enabled():
        return
    repo_path = repo_path.replace("\\", "/")
    url = f"https://api.github.com/repos/{GITHUB_REPO}/contents/{repo_path}"
    with gh_lock:
        try:
            r_get = requests.get(url, headers=gh_headers(), params={"ref": GITHUB_BRANCH}, timeout=15)
            if r_get.status_code != 200:
                return
            sha = r_get.json().get("sha")
            requests.delete(
                url,
                headers=gh_headers(),
                json={"message": f"Delete {repo_path}", "sha": sha, "branch": GITHUB_BRANCH},
                timeout=15
            )
        except Exception as e:
            add_log(f"⚠️ GitHub delete error: {str(e)[:40]}")

def gh_pull_folder(folder_name):
    if not gh_enabled():
        return 0
    url = f"https://api.github.com/repos/{GITHUB_REPO}/contents/{folder_name}"
    count = 0
    try:
        r = requests.get(url, headers=gh_headers(), params={"ref": GITHUB_BRANCH}, timeout=15)
        if r.status_code != 200:
            return 0
        for item in r.json():
            if item.get("type") == "file" and item.get("download_url"):
                local_path = os.path.join(folder_name, item["name"])
                fr = requests.get(item["download_url"], headers=gh_headers(), timeout=20)
                if fr.status_code == 200:
                    with open(local_path, "wb") as f:
                        f.write(fr.content)
                    count += 1
    except Exception as e:
        add_log(f"⚠️ GitHub pull error ({folder_name}): {str(e)[:40]}")
    return count

def gh_pull_all():
    if not gh_enabled():
        return
    add_log("☁️ GitHub se saved files restore ho rahi hain...")
    url = f"https://api.github.com/repos/{GITHUB_REPO}/contents/{STATE_FILE}"
    try:
        r = requests.get(url, headers=gh_headers(), params={"ref": GITHUB_BRANCH}, timeout=15)
        if r.status_code == 200 and r.json().get("download_url"):
            fr = requests.get(r.json()["download_url"], headers=gh_headers(), timeout=15)
            if fr.status_code == 200:
                with open(STATE_FILE, "wb") as f:
                    f.write(fr.content)
    except Exception:
        pass
    s_cnt = gh_pull_folder(SESSIONS_DIR)
    c_cnt = gh_pull_folder(CSV_DIR)
    add_log(f"✅ GitHub Restore Done: {s_cnt} sessions, {c_cnt} CSV files loaded!")

def gh_push_all_async():
    if not gh_enabled():
        add_log("⚠️ GITHUB_TOKEN ya GITHUB_REPO set nahi hai!")
        return
    def _sync():
        add_log("☁️ Saari files GitHub par backup ho rahi hain...")
        done = 0
        if os.path.exists(STATE_FILE) and gh_push_file(STATE_FILE):
            done += 1
        for folder in (SESSIONS_DIR, CSV_DIR):
            for fname in os.listdir(folder):
                if fname.endswith((".session", ".csv")):
                    fpath = os.path.join(folder, fname)
                    if gh_push_file(fpath, f"{folder}/{fname}"):
                        done += 1
        add_log(f"✅ GitHub Sync Complete! {done} files save ho gayin.")
    threading.Thread(target=_sync, daemon=True).start()

# ---------------- STATE & HELPERS ----------------
def load_state():
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r") as f:
                return json.load(f)
        except Exception:
            pass
    return {"progress": {}, "cooldowns": {}, "proxies": {}}

def save_state(st, sync_gh=False, force_gh=False):
    global last_gh_sync
    with state_lock:
        with open(STATE_FILE, "w") as f:
            json.dump(st, f, indent=2)
    if sync_gh and gh_enabled():
        now = time.time()
        # Rate-limit safe: min 20s gap unless force_gh=True
        if force_gh or (now - last_gh_sync > 20):
            last_gh_sync = now
            threading.Thread(target=gh_push_file, args=(STATE_FILE, STATE_FILE), daemon=True).start()

# Startup par GitHub se files restore karo
gh_pull_all()
state = load_state()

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
    try:
        ptype = parts[0].lower()
        host = parts[1]
        port = int(parts[2])
        user = parts[3] if len(parts) > 3 else None
        pwd = parts[4] if len(parts) > 4 else None
        return (ptype, host, port, True, user, pwd)
    except Exception:
        return None

def clean_username(raw):
    if not raw:
        return None
    u = str(raw).strip()
    u = u.replace("https://t.me/", "").replace("http://t.me/", "").lstrip("@").strip()
    u = re.sub(r"[^a-zA-Z0-9_]", "", u)
    return u if len(u) >= 4 else None

def get_client(session_filename):
    path = os.path.join(SESSIONS_DIR, session_filename)
    proxy = parse_proxy(state["proxies"].get(session_filename, ""))
    return TelegramClient(path, API_ID, API_HASH, proxy=proxy, timeout=30)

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
            info = await client(CheckChatInviteRequest(invite_hash))
            if hasattr(info, "chat"):
                return info.chat
        raise Exception("Private link resolve nahi ho paya—group ka @username ya -100... ID daalo.")
    else:
        if group_input.lstrip("-").isdigit():
            group_input = int(group_input)
        entity = await client.get_entity(group_input)
        if isinstance(entity, Channel):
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
            err_msg = str(e)
            if "proxy" in err_msg.lower() or "connection" in err_msg.lower():
                runtime["session_health"][s] = "🌐 Proxy/Conn Error"
            else:
                runtime["session_health"][s] = f"⚠️ Error: {err_msg[:25]}"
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

async def task_scrape(source_group, mode, status_filter, only_username, only_photo, csv_name):
    sessions = get_sessions()
    if not sessions:
        add_log("❌ Koi session available nahi hai!")
        runtime["running"] = False
        return

    scraped_ok = False
    for session_file in sessions:
        if not runtime["running"]:
            break
        if time.time() < state["cooldowns"].get(session_file, 0):
            continue

        client = get_client(session_file)
        try:
            await client.connect()
            if not await client.is_user_authorized():
                add_log(f"⚠️ [{session_file}] Unauthorized, next session try ho raha hai...")
                runtime["session_health"][session_file] = "🔴 Expired / Unauthorized"
                continue

            add_log(f"🔍 [{session_file}] se scraping start: {source_group}")
            entity = await resolve_and_join(client, source_group)
            users_dict = {}

            if mode == "members":
                add_log(f"📥 Group members fetch ho rahe hain: {source_group}")
                participants = await client.get_participants(entity, aggressive=False)
                for u in participants:
                    users_dict[u.id] = u
            else:
                add_log("💬 Messages/Comments se active users nikal rahe hain (last 500 msgs)...")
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
                    if status_filter == "online_recent" and not isinstance(st, (UserStatusOnline, UserStatusRecently)):
                        continue
                    elif status_filter == "last_week" and not isinstance(st, (UserStatusOnline, UserStatusRecently, UserStatusLastWeek)):
                        continue
                    elif status_filter == "last_month" and not isinstance(st, (UserStatusOnline, UserStatusRecently, UserStatusLastWeek, UserStatusLastMonth)):
                        continue

                    uname = clean_username(getattr(u, "username", "") or "") or ""
                    name = f"{getattr(u, 'first_name', '') or ''} {getattr(u, 'last_name', '') or ''}".strip()
                    writer.writerow([u.id, getattr(u, "access_hash", 0), uname, name])
                    saved_count += 1

            state["progress"][csv_name] = 0
            save_state(state, sync_gh=True, force_gh=True)
            if gh_enabled():
                threading.Thread(target=gh_push_file, args=(csv_path, f"{CSV_DIR}/{csv_name}"), daemon=True).start()
            add_log(f"✅ Scraping Done! {saved_count} users '{csv_name}' me save (+ GitHub backup)!")
            scraped_ok = True
            break
        except Exception as e:
            add_log(f"⚠️ [{session_file}] Scrape fail: {type(e).__name__}: {str(e)[:60]}")
        finally:
            await client.disconnect()

    if not scraped_ok and runtime["running"]:
        add_log("❌ Saare sessions se scrape try fail ho gaya! Group link ya accounts check karein.")
    runtime["running"] = False

async def task_add_members(target_group, csv_name, limit_per_acc, min_delay, max_delay, cooldown_hours, skip_existing, auto_resume):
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

    idx = state["progress"].get(csv_name, 0)
    if idx >= len(members):
        add_log("ℹ️ Is CSV ke saare members process ho chuke hain!")
        runtime["running"] = False
        return

    existing_ids = set()
    added_per_session = {s: 0 for s in sessions}
    acc_idx = 0
    add_log(f"🚀 Round-Robin Adding shuru! Index #{idx} se start ({len(members) - idx} bache hain).")

    while idx < len(members) and runtime["running"]:
        now_ts = time.time()

        ready_sessions = [
            s for s in sessions
            if now_ts >= state["cooldowns"].get(s, 0) and added_per_session.get(s, 0) < limit_per_acc
        ]

        if not ready_sessions:
            if not auto_resume:
                add_log("⏸️ Saare accounts cooldown/limit me hain. Task ruk gaya.")
                break
            waits = [state["cooldowns"].get(s, 0) - now_ts for s in sessions if state["cooldowns"].get(s, 0) > now_ts]
            wait_secs = int(min(waits)) + 5 if waits else 60
            mins = max(1, wait_secs // 60)
            add_log(f"😴 Saare accounts cooldown me hain! ~{mins} min baad automatic dubara chalu hoga...")
            slept = 0
            while slept < wait_secs and runtime["running"]:
                await asyncio.sleep(min(10, wait_secs - slept))
                slept += 10
            for s in sessions:
                if time.time() >= state["cooldowns"].get(s, 0):
                    added_per_session[s] = 0
            continue

        # Round-Robin: Har 1 member ke baad next account
        s = ready_sessions[acc_idx % len(ready_sessions)]
        acc_idx += 1

        client = get_client(s)
        try:
            await client.connect()
        except Exception as e:
            add_log(f"🌐 [{s}] Connect/Proxy error: {str(e)[:40]} — 10m skip")
            runtime["session_health"][s] = "🌐 Proxy/Conn Error"
            state["cooldowns"][s] = time.time() + 600
            save_state(state, sync_gh=True)
            continue

        if not await client.is_user_authorized():
            add_log(f"⚠️ [{s}] Unauthorized, 24h skip...")
            runtime["session_health"][s] = "🔴 Expired / Unauthorized"
            state["cooldowns"][s] = time.time() + (24 * 3600)
            save_state(state, sync_gh=True, force_gh=True)
            await client.disconnect()
            continue

        try:
            target_entity = await resolve_and_join(client, target_group)

            if skip_existing and not existing_ids:
                try:
                    async for p in client.iter_participants(target_entity):
                        existing_ids.add(str(p.id))
                    add_log(f"🛡️ Duplicate Filter: {len(existing_ids)} purane members skip honge.")
                except Exception:
                    pass

            added_this_turn = False
            while idx < len(members) and not added_this_turn and runtime["running"]:
                user = members[idx]
                idx += 1
                state["progress"][csv_name] = idx
                save_state(state, sync_gh=(idx % 15 == 0))

                if skip_existing and str(user["user_id"]) in existing_ids:
                    runtime["skipped"] += 1
                    continue

                try:
                    peer = None
                    uname = clean_username(user.get("username", ""))

                    # 1. Pehle clean username se try karo
                    if uname:
                        try:
                            peer = await client.get_input_entity(uname)
                        except ValueError:
                            peer = None

                    # 2. Agar username expire/invalid ho, to access_hash / user_id se fallback try karo
                    if not peer and user.get("user_id") and user.get("access_hash"):
                        try:
                            ah = int(user["access_hash"])
                            if ah != 0:
                                peer = InputPeerUser(int(user["user_id"]), ah)
                        except Exception:
                            peer = None

                    if not peer and user.get("user_id"):
                        peer = await client.get_input_entity(int(user["user_id"]))

                    if not peer:
                        runtime["skipped"] += 1
                        add_log(f"⚠️ Skip {user.get('name', uname)}: Username expired/not found")
                        continue

                    # Class type check: Channel/Supergroup vs Basic Group
                    if isinstance(target_entity, Channel):
                        await client(InviteToChannelRequest(target_entity, [peer]))
                    elif isinstance(target_entity, Chat):
                        await client(AddChatUserRequest(target_entity.id, peer, fwd_limit=10))
                    else:
                        await client(InviteToChannelRequest(target_entity, [peer]))

                    runtime["added"] += 1
                    added_per_session[s] = added_per_session.get(s, 0) + 1
                    existing_ids.add(str(user["user_id"]))
                    added_this_turn = True

                    wait_t = random.randint(min_delay, max_delay)
                    add_log(f"✅ [{s}] Added: {user['name']} ({added_per_session[s]}/{limit_per_acc}) | Next acc in {wait_t}s")

                    if added_per_session[s] >= limit_per_acc:
                        state["cooldowns"][s] = time.time() + (cooldown_hours * 3600)
                        save_state(state, sync_gh=True, force_gh=True)
                        add_log(f"💤 [{s}] Limit ({limit_per_acc}) poori! {cooldown_hours}h cooldown set.")

                    await asyncio.sleep(wait_t)

                except PeerFloodError:
                    add_log(f"🛑 [{s}] PeerFloodError! {cooldown_hours}h cooldown set.")
                    state["cooldowns"][s] = time.time() + (cooldown_hours * 3600)
                    save_state(state, sync_gh=True, force_gh=True)
                    idx -= 1
                    state["progress"][csv_name] = idx
                    break
                except FloodWaitError as e:
                    add_log(f"⏳ [{s}] FloodWait {e.seconds}s! Cooldown set.")
                    state["cooldowns"][s] = time.time() + max(e.seconds, cooldown_hours * 3600)
                    save_state(state, sync_gh=True, force_gh=True)
                    idx -= 1
                    state["progress"][csv_name] = idx
                    break
                except (UserPrivacyRestrictedError, UserNotMutualContactError, UserChannelsTooMuchError) as pe:
                    runtime["skipped"] += 1
                    add_log(f"🔒 Skip {user['name']}: {type(pe).__name__}")
                    await asyncio.sleep(1)
                except Exception as e:
                    err_name = type(e).__name__
                    err_msg = str(e)
                    if "FrozenMethodInvalidError" in err_name or "frozen" in err_msg.lower():
                        runtime["session_health"][s] = "🧊 Frozen (Restricted)"
                        add_log(f"🧊 [{s}] Account FROZEN hai! 24h cooldown set, next session par switch...")
                        state["cooldowns"][s] = time.time() + (24 * 3600)
                        save_state(state, sync_gh=True, force_gh=True)
                        idx -= 1
                        state["progress"][csv_name] = idx
                        break
                    runtime["skipped"] += 1
                    add_log(f"⚠️ Skip {user['name']}: {err_name}: {err_msg[:120]}")
                    await asyncio.sleep(1)

        except Exception as e:
            add_log(f"❌ [{s}] Group error: {str(e)[:60]}")
        finally:
            await client.disconnect()

    save_state(state, sync_gh=True, force_gh=True)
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
    <title>TG Pro Panel (Round-Robin + GitHub Sync)</title>
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <style>
        body { font-family: Arial, sans-serif; background: #0f0f0f; color: #eee; padding: 12px; max-width: 650px; margin: auto; }
        .card { background: #1a1a1a; padding: 14px; border-radius: 10px; margin-bottom: 14px; border: 1px solid #2c2c2c; }
        h2, h3 { margin: 0 0 10px 0; color: #00d4ff; font-size: 18px; }
        input, select, button { width: 100%; padding: 9px; margin: 5px 0; border-radius: 6px; border: 1px solid #333; box-sizing: border-box; font-size: 14px; background: #252525; color: #fff; }
        button { background: #00d4ff; color: #000; font-weight: bold; border: none; cursor: pointer; }
        button:disabled { background: #444; color: #888; }
        button.danger { background: #ff4444; color: #fff; }
        button.sec { background: #333; color: #fff; }
        .row { display: flex; gap: 8px; }
        .row > * { flex: 1; }
        .logs { background: #000; color: #00ff88; padding: 10px; border-radius: 6px; height: 220px; overflow-y: scroll; font-family: monospace; font-size: 12px; }
        .badge { background: #292929; padding: 4px 8px; border-radius: 4px; font-size: 12px; display: inline-block; margin-bottom: 6px; }
        .sess-item { display: flex; justify-content: space-between; align-items: center; background: #222; padding: 7px 10px; border-radius: 5px; margin: 4px 0; font-size: 13px; }
        label { font-size: 13px; color: #bbb; display: block; margin-top: 4px; }
    </style>
</head>
<body>
    <h2>⚡ TG Automation Pro</h2>
    <div style="margin-bottom:8px;">
        <span class="badge">📱 Accounts: {{ sessions|length }}</span>
        <span class="badge" id="stat-added">✅ Added: {{ added }}</span>
        <span class="badge" id="stat-skipped">⏭️ Skipped: {{ skipped }}</span>
        <span class="badge">☁️ GitHub: {{ "ON" if gh_on else "OFF" }}</span>
        <span class="badge" id="stat-running" style="background:#005533; color:#00ff88; display:{{ 'inline-block' if running else 'none' }};">🟢 Running...</span>
    </div>

    <div class="card">
        <h3>📲 1. Direct OTP Login</h3>
        {% if not otp_step %}
        <form action="/send_otp" method="post" class="row">
            <input type="text" name="phone" placeholder="+919876543210" required>
            <button type="submit">Send OTP</button>
        </form>
        {% else %}
        <form action="/verify_otp" method="post">
            <input type="text" name="code" placeholder="Telegram OTP Code" required>
            <input type="password" name="twofa" placeholder="2FA Password (optional)">
            <button type="submit">Verify & Save Session</button>
        </form>
        {% endif %}
    </div>

    <div class="card">
        <h3>🗂️ 2. Sessions, Cooldown & GitHub Sync</h3>
        <form action="/upload" method="post" enctype="multipart/form-data" class="row">
            <input type="file" name="file" accept=".session,.zip" required>
            <button type="submit">Upload .session / .zip</button>
        </form>
        <div class="row">
            <form action="/check_health" method="post"><button type="submit" class="sec" {% if running %}disabled{% endif %}>🩺 Check Health</button></form>
            <form action="/warmup" method="post"><button type="submit" class="sec" {% if running %}disabled{% endif %}>🔥 Warmup</button></form>
            <form action="/sync_github" method="post"><button type="submit" class="sec">☁️ Sync Now</button></form>
        </div>

        <form action="/save_proxy" method="post" class="row" style="margin-top:6px;">
            <select name="sess_name">{% for s in sessions %}<option value="{{ s }}">{{ s }}</option>{% endfor %}</select>
            <input type="text" name="proxy" placeholder="socks5:ip:port:user:pass">
            <button type="submit" class="sec">Set Proxy</button>
        </form>

        <div class="row" style="margin-top:4px;">
            <form action="/reset_all_cooldowns" method="post"><button type="submit" class="sec">↺ Reset All Cooldowns</button></form>
        </div>

        <div style="max-height:160px; overflow-y:auto; margin-top:6px;">
            {% for s in sessions %}
            <div class="sess-item">
                <span>
                    {{ s }} — <small>{{ health.get(s, 'Unchecked') }}</small><br>
                    <small style="color:{% if 'Ready' in cooldown_info.get(s, '') %}#00ff88{% else %}#ffbb33{% endif %};">
                        {{ cooldown_info.get(s, '✅ Ready') }}
                    </small>
                </span>
                <span style="display:flex; gap:12px; align-items:center;">
                    {% if 'Ready' not in cooldown_info.get(s, '') %}
                    <a href="/reset_cooldown/{{ s }}" title="Clear Cooldown" style="color:#00d4ff; text-decoration:none; font-weight:bold;">↺</a>
                    {% endif %}
                    <a href="/delete_session/{{ s }}" style="color:#ff5555; text-decoration:none; font-weight:bold;">✖</a>
                </span>
            </div>
            {% endfor %}
        </div>
    </div>

    <div class="card">
        <h3>🔍 3. Multi-Client Scraper</h3>
        <form action="/scrape" method="post">
            <input type="text" name="source_group" placeholder="Source Group (@username, link, ya -100...)" required>
            <input type="text" name="csv_name" value="client_members.csv" placeholder="Save CSV as" required>
            <div class="row">
                <select name="mode">
                    <option value="members">Member List Se Nikalo</option>
                    <option value="messages">Chat/Comments Se Nikalo</option>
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

    <div class="card">
        <h3>🚀 4. Smart Round-Robin Adder</h3>
        <form action="/add" method="post">
            <label>Select Client CSV File:</label>
            <select name="csv_name">
                {% for c in csv_files %}<option value="{{ c }}">{{ c }} (Resume #{{ progress.get(c, 0) }})</option>{% endfor %}
            </select>
            <input type="text" name="target_group" placeholder="Target Group (@username, link, ya -100...)" required>
            <div class="row">
                <div><label>Limit/Acc:</label><input type="number" name="limit" value="15"></div>
                <div><label>Cooldown (Hrs):</label><input type="number" name="cooldown" value="1" min="1" max="48"></div>
            </div>
            <div class="row">
                <div><label>Min Delay (s):</label><input type="number" name="min_delay" value="20"></div>
                <div><label>Max Delay (s):</label><input type="number" name="max_delay" value="35"></div>
            </div>
            <label><input type="checkbox" name="skip_existing" checked style="width:auto;"> Auto-Skip Already Added Members</label>
            <label><input type="checkbox" name="auto_resume" checked style="width:auto;"> Auto Wait & Resume After Cooldown</label>
            {% if not running %}<button type="submit">▶️ Start / Resume Adding</button>{% endif %}
        </form>
        {% if running %}<form action="/stop" method="post"><button type="submit" class="danger">🛑 Stop Process</button></form>{% endif %}

        {% if csv_files %}
        <form action="/csv_action" method="post" class="row" style="margin-top:6px;">
            <select name="csv_name">{% for c in csv_files %}<option value="{{ c }}">{{ c }}</option>{% endfor %}</select>
            <button type="submit" name="act" value="download" class="sec">⬇️ Download CSV</button>
            <button type="submit" name="act" value="reset" class="sec">🔄 Reset Resume</button>
        </form>
        {% endif %}
    </div>

    <div class="card">
        <h3>📜 Live Logs</h3>
        <div class="logs" id="log-box">{% for l in logs %}<div>{{ l }}</div>{% endfor %}</div>
        <button type="button" class="sec" style="margin-top:6px;" onclick="fetchStatus()">Refresh Logs Now</button>
    </div>

    <script>
        function fetchStatus() {
            fetch('/api/status')
                .then(r => r.json())
                .then(data => {
                    document.getElementById('stat-added').innerText = '✅ Added: ' + data.added;
                    document.getElementById('stat-skipped').innerText = '⏭️ Skipped: ' + data.skipped;
                    document.getElementById('stat-running').style.display = data.running ? 'inline-block' : 'none';
                    const box = document.getElementById('log-box');
                    box.innerHTML = data.logs.map(l => '<div>' + l.replace(/</g, '&lt;') + '</div>').join('');
                })
                .catch(() => {});
        }
        setInterval(fetchStatus, 4000);
    </script>
</body>
</html>
"""

@app.route("/ping")
def ping():
    return "OK", 200

@app.route("/api/status")
@login_required
def api_status():
    return jsonify({
        "running": runtime["running"],
        "added": runtime["added"],
        "skipped": runtime["skipped"],
        "logs": runtime["logs"][::-1]
    })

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
    now_ts = time.time()
    cooldown_info = {}
    for s in get_sessions():
        cd_until = state["cooldowns"].get(s, 0)
        if cd_until > now_ts:
            rem_secs = int(cd_until - now_ts)
            hrs = rem_secs // 3600
            mins = (rem_secs % 3600) // 60
            secs = rem_secs % 60
            if hrs > 0:
                cooldown_info[s] = f"⏳ {hrs}h {mins}m"
            elif mins > 0:
                cooldown_info[s] = f"⏳ {mins}m {secs}s"
            else:
                cooldown_info[s] = f"⏳ {secs}s"
        else:
            cooldown_info[s] = "✅ Ready"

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
        cooldown_info=cooldown_info,
        otp_step=bool(runtime["pending_login"]),
        gh_on=gh_enabled()
    )

@app.route("/sync_github", methods=["POST"])
@login_required
def sync_github():
    gh_push_all_async()
    return redirect(url_for("index"))

@app.route("/send_otp", methods=["POST"])
@login_required
def send_otp():
    phone = request.form.get("phone").strip()
    clean_name = f"session_{phone.replace('+', '')}.session"
    path = os.path.join(SESSIONS_DIR, clean_name)

    async def _send():
        client = TelegramClient(path, API_ID, API_HASH, timeout=30)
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
        client = TelegramClient(info["path"], API_ID, API_HASH, timeout=30)
        await client.connect()
        try:
            await client.sign_in(info["phone"], code, phone_code_hash=info["hash"])
            add_log(f"✅ Login Success! Session saved: {os.path.basename(info['path'])}")
        except SessionPasswordNeededError:
            await client.sign_in(password=twofa)
            add_log("✅ 2FA Login Success! Session saved.")
        except Exception as e:
            add_log(f"❌ OTP Verify Error: {str(e)}")
        finally:
            runtime["pending_login"] = {}
            await client.disconnect()
        if os.path.exists(info["path"]) and gh_enabled():
            fname = os.path.basename(info["path"])
            gh_push_file(info["path"], f"{SESSIONS_DIR}/{fname}")
            add_log(f"☁️ Session GitHub par backup ho gayi: {fname}")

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
        fname = os.path.basename(f.filename)
        fpath = os.path.join(SESSIONS_DIR, fname)
        f.save(fpath)
        if gh_enabled():
            threading.Thread(target=gh_push_file, args=(fpath, f"{SESSIONS_DIR}/{fname}"), daemon=True).start()
        add_log(f"📁 Uploaded (+ GitHub sync): {fname}")
    elif f.filename.endswith(".zip"):
        zip_path = os.path.join(SESSIONS_DIR, "temp.zip")
        f.save(zip_path)
        count = 0
        with zipfile.ZipFile(zip_path, "r") as z:
            for item in z.namelist():
                if item.endswith(".session") and not item.startswith("__MACOSX"):
                    base = os.path.basename(item)
                    if base:
                        fpath = os.path.join(SESSIONS_DIR, base)
                        with open(fpath, "wb") as out:
                            out.write(z.read(item))
                        if gh_enabled():
                            threading.Thread(target=gh_push_file, args=(fpath, f"{SESSIONS_DIR}/{base}"), daemon=True).start()
                        count += 1
        os.remove(zip_path)
        add_log(f"📦 Bulk ZIP Extract: {count} sessions load (+ GitHub sync)!")
    return redirect(url_for("index"))

@app.route("/delete_session/<name>")
@login_required
def delete_session(name):
    base = os.path.basename(name)
    p = os.path.join(SESSIONS_DIR, base)
    if os.path.exists(p):
        os.remove(p)
        if gh_enabled():
            threading.Thread(target=gh_delete_file, args=(f"{SESSIONS_DIR}/{base}",), daemon=True).start()
        add_log(f"🗑️ Deleted session: {base}")
    return redirect(url_for("index"))

@app.route("/save_proxy", methods=["POST"])
@login_required
def save_proxy():
    s = request.form.get("sess_name")
    px = request.form.get("proxy").strip()
    if s:
        state["proxies"][s] = px
        save_state(state, sync_gh=True, force_gh=True)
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
    csv_name = os.path.basename(request.form.get("csv_name").strip())
    if not csv_name.endswith(".csv"):
        csv_name += ".csv"
    runtime["running"] = True
    run_async(task_scrape(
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
            int(request.form.get("limit", 15)),
            int(request.form.get("min_delay", 20)),
            int(request.form.get("max_delay", 35)),
            int(request.form.get("cooldown", 1)),
            "skip_existing" in request.form,
            "auto_resume" in request.form
        ))
    return redirect(url_for("index"))

@app.route("/stop", methods=["POST"])
@login_required
def stop():
    runtime["running"] = False
    add_log("🛑 Stop signal bhej diya gaya hai...")
    return redirect(url_for("index"))

@app.route("/reset_cooldown/<name>")
@login_required
def reset_cooldown(name):
    base = os.path.basename(name)
    state["cooldowns"].pop(base, None)
    save_state(state, sync_gh=True, force_gh=True)
    add_log(f"↺ Cooldown cleared for {base}")
    return redirect(url_for("index"))

@app.route("/reset_all_cooldowns", methods=["POST"])
@login_required
def reset_all_cooldowns():
    state["cooldowns"] = {}
    save_state(state, sync_gh=True, force_gh=True)
    add_log("↺ Saare accounts ka cooldown reset kar diya gaya!")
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
        save_state(state, sync_gh=True, force_gh=True)
        add_log(f"🔄 {c} ka resume counter 0 par reset kar diya gaya.")
    return redirect(url_for("index"))

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)
