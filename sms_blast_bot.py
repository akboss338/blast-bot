# SMS Blast Bot — single file, aiogram 3.x
# pip install aiogram aiohttp

import asyncio, json, os, time, logging, random, string
from datetime import datetime

import aiohttp
from aiogram import Bot, Dispatcher, F, Router
from aiogram.types import (
    Message, CallbackQuery,
    InlineKeyboardMarkup, InlineKeyboardButton,
    FSInputFile
)
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.exceptions import TelegramBadRequest
from aiohttp import web

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s — %(message)s",
    datefmt="%H:%M:%S"
)
log = logging.getLogger("BlastBot")

# ================= CONFIG =================
MAIN_OWNER = 8375426977
SUPER_ADMINS = [8375426977]
BOT_TOKEN = "9100662586:AAF-rNmDR7MsbQOsD9kZtZrAwzgIi5pi9r4"

_DATA_FILE = "blast_data.json"
_VERSION = "v3.1"

SPEED_FAST, SPEED_MEDIUM, SPEED_SLOW = 0.05, 0.2, 0.5
SPEED_DEFAULT = SPEED_MEDIUM
_PROGRESS_UPDATE_INTERVAL = 1.0
_BACKGROUND_SCAN_INTERVAL = 60.0

# ================= GLOBALS =================
USER_SESSIONS = {}
SESSIONS_LOCK = asyncio.Lock()
CACHED_DEVICES = []
LAST_SCAN_TIME = 0.0
SCANNING_IN_PROGRESS = False
SCAN_STATUS = "⏳ Not started"
SCAN_LOCK = asyncio.Lock()
FB_DEVICE_COUNTS = {}
PROTECTED_NUMBERS = {}

# ================= STATES =================
class S(StatesGroup):
    send_number = State()
    send_message = State()
    send_speed = State()
    send_count = State()
    redeem_code = State()
    add_firebase = State()
    add_owner = State()
    add_admin = State()
    ban_user = State()
    broadcast = State()
    fj_add_channel = State()
    fj_add_link = State()
    add_credits_uid = State()
    add_credits_amount = State()
    deduct_credits_uid = State()
    deduct_credits_amount = State()
    gen_redeem_credits = State()
    gen_redeem_uses = State()
    protect_number = State()
    track_number = State()
    transfer_credits_uid = State()
    transfer_credits_amount = State()
    add_all_credits_amount = State()

# ================= PERSISTENCE =================
def _default_data() -> dict:
    return {
        "owners": [MAIN_OWNER], "admins": [], "banned": [], "approved": [],
        "free_mode": False, "firebases": [], "users": {},
        "stats": {"total_sent": 0, "total_failed": 0, "api_usage": {}},
        "settings": {"ref_credits": 3, "max_owners": 6},
        "force_join": {"enabled": False, "channels": []},
        "redeem_codes": {},
        "sms_history": {},
        "activity_log": [],
        "protected_numbers": {},
    }

def load() -> dict:
    if os.path.exists(_DATA_FILE):
        try:
            with open(_DATA_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            for k, v in _default_data().items():
                data.setdefault(k, v)
            if MAIN_OWNER not in data["owners"]:
                data["owners"].insert(0, MAIN_OWNER)
            for u in data["users"].values():
                u.setdefault("credits", 0)
                u.setdefault("sms_history", [])
            return data
        except Exception as e:
            log.error(f"load: {e}")
    d = _default_data()
    save(d)
    return d

def save(d: dict):
    with open(_DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(d, f, indent=2, ensure_ascii=False)

def reg_user(uid: int, name: str, d: dict):
    k = str(uid)
    if k not in d["users"]:
        d["users"][k] = {
            "name": name, "uses": 0, "credits": 0,
            "joined_at": int(time.time()),
            "refer_code": None, "referred_by": None, "sms_history": []
        }

def log_activity(d: dict, action: str, uid: int, details: str = ""):
    d.setdefault("activity_log", []).append({
        "timestamp": int(time.time()), "uid": uid,
        "action": action, "details": details
    })
    d["activity_log"] = d["activity_log"][-1000:]

# ================= PERMISSIONS =================
def is_main_owner(uid): return uid == MAIN_OWNER
def is_owner(uid, d): return uid in d.get("owners", [MAIN_OWNER]) or uid in SUPER_ADMINS
def is_admin(uid, d): return is_owner(uid, d) or uid in d.get("admins", [])
def is_banned(uid, d): return uid in d.get("banned", [])
def can_use(uid, d):
    if is_banned(uid, d): return False
    if is_admin(uid, d): return True
    if d.get("free_mode"): return True
    return uid in d.get("approved", [])

def role_tag(uid, d):
    if is_main_owner(uid): return "👑 Main Owner"
    if is_owner(uid, d): return "🔱 Owner"
    if uid in d.get("admins", []): return "🛡 Admin"
    if uid in d.get("approved", []): return "✅ Approved"
    if d.get("free_mode"): return "🆓 Free User"
    return "❌ No Access"

# ================= CREDITS =================
def get_user_credits(uid, d): return d.get("users", {}).get(str(uid), {}).get("credits", 0)

def add_credits(uid, amount, d):
    k = str(uid)
    d["users"].setdefault(k, {"credits": 0})
    d["users"][k]["credits"] = d["users"][k].get("credits", 0) + amount

def deduct_credits(uid, amount, d) -> bool:
    k = str(uid)
    if k in d["users"] and d["users"][k].get("credits", 0) >= amount:
        d["users"][k]["credits"] -= amount
        return True
    return False

# ================= UI HELPERS =================
def kb(*rows) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t, callback_data=c) for t, c in row]
        for row in rows
    ])

def speed_kb(prefix):
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="🚀 FAST", callback_data=f"{prefix}:speed:fast"),
            InlineKeyboardButton(text="⚡ MEDIUM", callback_data=f"{prefix}:speed:medium"),
            InlineKeyboardButton(text="🐢 SLOW", callback_data=f"{prefix}:speed:slow"),
        ],
        [InlineKeyboardButton(text="❌ Cancel", callback_data=f"{prefix}:home")],
    ])

def progress_bar(cur, total, width=20):
    if total <= 0: return "░" * width
    filled = min(width, int(width * cur / total))
    return "█" * filled + "░" * (width - filled)

def progress_text(sent, failed, total, credits=None, speed_label="⚡ MEDIUM"):
    bar = progress_bar(sent + failed, total)
    pct = int(((sent + failed) / total) * 100) if total > 0 else 0
    lines = [
        "⏳ <b>Sending SMS...</b>\n",
        f"{bar} <b>{pct}%</b>\n",
        f"✅ Sent: <b>{sent}</b>",
        f"❌ Failed: <b>{failed}</b>",
        f"📊 Progress: <b>{sent + failed}</b> / <b>{total}</b>",
        f"⚡ Speed: <b>{speed_label}</b>\n",
    ]
    if credits is not None:
        lines.append(f"💳 Credits Left: <b>{credits}</b>")
    lines.append("\n<i>🛑 Stop dabayein rokne ke liye.</i>")
    return "\n".join(lines)

def stop_send_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🛑 STOP SENDING", callback_data="user:stop_send")]
    ])

def mask_number(n):
    return n if len(n) <= 4 else n[:2] + "******" + n[-4:]

def fmt_time(ts): return datetime.fromtimestamp(ts).strftime("%d/%m/%Y %H:%M")

def fmt_duration(sec):
    return f"{sec}s" if sec < 60 else f"{sec // 60}m {sec % 60}s"

# ================= SCAN STATUS =================
def get_scan_status():
    if SCANNING_IN_PROGRESS: return "⏳ Scanning..."
    if not CACHED_DEVICES: return "🔴 No devices"
    n = len(CACHED_DEVICES)
    diff = time.time() - LAST_SCAN_TIME
    if diff < 60: return f"🟢 {n} devices"
    if diff < 300: return f"🟡 {n} devices ({int(diff/60)}m old)"
    return f"🔴 {n} devices ({int(diff/60)}m old)"

# ================= FIREBASE LAYER =================
async def fb_get(base_url, path):
    url = base_url.rstrip("/") + path
    try:
        async with aiohttp.ClientSession() as s:
            async with s.get(url, timeout=aiohttp.ClientTimeout(total=8)) as r:
                if r.status == 200:
                    txt = (await r.text()).strip()
                    if txt in ("null", ""): return {}
                    return json.loads(txt)
    except Exception as e:
        log.warning(f"fb_get {url}: {e}")
    return {}

async def fb_put(base_url, path, payload) -> bool:
    url = base_url.rstrip("/") + path
    for attempt in range(3):
        try:
            async with aiohttp.ClientSession() as s:
                async with s.put(url, json=payload,
                                 timeout=aiohttp.ClientTimeout(total=6)) as r:
                    if 200 <= r.status < 300:
                        return True
        except Exception as e:
            log.warning(f"fb_put attempt {attempt+1}: {e}")
        await asyncio.sleep(0.5 * (attempt + 1))
    return False

def device_is_online(dv):
    return any([dv.get("isOnline"), dv.get("online"),
                dv.get("connected"),
                dv.get("status") in ("online", "active", True, 1)])

async def get_all_online_devices(d) -> list:
    fbs = d.get("firebases", [])
    if not fbs: return []
    results = []
    current_ids = {fb["id"] for fb in fbs}
    global CACHED_DEVICES
    CACHED_DEVICES = [x for x in CACHED_DEVICES if x.get("fb_id") in current_ids]
    sem = asyncio.Semaphore(15)

    async def fetch_one(fb):
        shallow = fb["url"].rstrip("/") + "/clients.json?shallow=true"
        try:
            async with aiohttp.ClientSession() as s:
                async with s.get(shallow, timeout=aiohttp.ClientTimeout(total=10)) as r:
                    if r.status != 200: return
                    txt = (await r.text()).strip()
                    if txt in ("null", ""): return
                    ids = json.loads(txt)
                    if not isinstance(ids, dict): return

                    async def fetch_dev(dev_id):
                        try:
                            url = fb["url"].rstrip("/") + f"/clients/{dev_id}.json"
                            async with sem:
                                async with s.get(url, timeout=aiohttp.ClientTimeout(total=8)) as r2:
                                    if r2.status != 200: return None
                                    t = (await r2.text()).strip()
                                    if t in ("null", ""): return None
                                    dd = json.loads(t)
                                    if isinstance(dd, dict) and device_is_online(dd):
                                        return {
                                            "fb_id": fb["id"], "fb_url": fb["url"],
                                            "fb_label": fb.get("label", fb["url"][:30]),
                                            "dev_id": dev_id,
                                            "dev_name": dd.get("deviceName") or dd.get("name") or dev_id[:16],
                                            "sims": dd.get("sims", []),
                                        }
                        except Exception as e:
                            log.warning(f"dev fetch {dev_id}: {e}")
                        return None

                    dev_ids = list(ids.keys())
                    for i in range(0, len(dev_ids), 20):
                        batch = [fetch_dev(x) for x in dev_ids[i:i+20]]
                        for res in await asyncio.gather(*batch):
                            if res: results.append(res)
        except Exception as e:
            log.warning(f"shallow {fb['url']}: {e}")

    await asyncio.gather(*(fetch_one(fb) for fb in fbs))
    return results

async def send_sms_via_device(fb_url, dev_id, sim_slot, to, message) -> bool:
    return await fb_put(
        fb_url, f"/clients/{dev_id}/webhookEvent/sendSms.json",
        {"from": sim_slot, "to": to.strip(), "message": message.strip(),
         "isSended": False, "timestamp": int(time.time())}
    )

# ================= BACKGROUND SCANNER =================
async def background_firebase_scanner(bot: Bot):
    global CACHED_DEVICES, LAST_SCAN_TIME, SCANNING_IN_PROGRESS, SCAN_STATUS
    log.info("🔄 Background scanner started")
    first = False
    while True:
        async with SCAN_LOCK:
            if SCANNING_IN_PROGRESS:
                await asyncio.sleep(5); continue
            SCANNING_IN_PROGRESS = True
        SCAN_STATUS = "🔍 Scanning..."
        start = time.time()
        try:
            d = load()
            fbs = d.get("firebases", [])
            if not fbs:
                SCAN_STATUS = "⚠️ No Firebase configured"
                CACHED_DEVICES = []
                continue
            devs = await get_all_online_devices(d)
            CACHED_DEVICES = devs
            for fb in fbs:
                cnt = sum(1 for x in devs if x["fb_id"] == fb["id"])
                FB_DEVICE_COUNTS[fb["id"]] = {
                    "label": fb.get("label", fb["url"][:20]),
                    "online": cnt, "last_update": int(time.time())
                }
            LAST_SCAN_TIME = time.time()
            if devs:
                SCAN_STATUS = f"🟢 {len(devs)} devices | {fmt_time(int(time.time()))}"
                log.info(f"[SCAN] {len(devs)} online in {time.time()-start:.1f}s")
                if not first:
                    try:
                        await bot.send_message(MAIN_OWNER,
                            f"🚀 <b>Scanner Active</b>\n📱 Devices: <b>{len(devs)}</b>\n🔥 DBs: <b>{len(fbs)}</b>",
                            parse_mode="HTML")
                    except: pass
                    first = True
            else:
                SCAN_STATUS = f"🔴 No devices | {fmt_time(int(time.time()))}"
        except Exception as e:
            SCAN_STATUS = f"❌ Error: {str(e)[:30]}"
            log.error(f"[SCAN] {e}")
        finally:
            async with SCAN_LOCK:
                SCANNING_IN_PROGRESS = False
        await asyncio.sleep(_BACKGROUND_SCAN_INTERVAL)

def get_cached_devices(): return CACHED_DEVICES

# ================= FORCE JOIN =================
async def check_membership(bot, uid, channel_id):
    try:
        m = await bot.get_chat_member(int(channel_id), uid)
        return m.status in ("member", "administrator", "creator")
    except: return False

async def user_joined_all(bot, uid, d):
    fj = d.get("force_join", {})
    if not fj.get("enabled"): return True, []
    missing = []
    for ch in fj.get("channels", []):
        if ch.get("required", True) and not await check_membership(bot, uid, ch["id"]):
            missing.append(ch)
    return len(missing) == 0, missing

def force_join_text(missing):
    lines = ["⛔ <b>Pehle join karein!</b>\n"]
    for ch in missing:
        lines.append(f"• <a href='{ch['link']}'>{ch.get('title','Channel')}</a>")
    lines.append("\n<i>Join ke baad /start karein.</i>")
    return "\n".join(lines)

def force_join_kb(missing):
    rows = [[InlineKeyboardButton(text=f"🔔 {ch.get('title','Join')}", url=ch["link"])] for ch in missing]
    rows.append([InlineKeyboardButton(text="🔄 Check", callback_data="fj:check")])
    return InlineKeyboardMarkup(inline_keyboard=rows)

# ================= PANELS =================
def owner_panel_text(d):
    fj = d.get("force_join", {})
    active = len([s for s in USER_SESSIONS.values() if s.task and not s.task.done()])
    return (
        f"👑 <b>Owner Panel</b> — {_VERSION}\n\n"
        f"━━━━━━━━━━━━━━━\n"
        f"🔥 Firebase DBs : <b>{len(d.get('firebases', []))}</b>\n"
        f"👑 Owners       : <b>{len(d.get('owners', []))}</b>/6\n"
        f"🛡 Admins       : <b>{len(d.get('admins', []))}</b>\n"
        f"👥 Users        : <b>{len(d.get('users', {}))}</b>\n"
        f"📤 Sent         : <b>{d['stats'].get('total_sent', 0)}</b>\n"
        f"❌ Failed       : <b>{d['stats'].get('total_failed', 0)}</b>\n"
        f"🚀 Active Sends : <b>{active}</b>\n"
        f"🔓 Mode         : {'🟢 FREE' if d.get('free_mode') else '🔴 Approval'}\n"
        f"📢 Force Join   : {'🟢 ON' if fj.get('enabled') else '🔴 OFF'}\n"
        f"🔒 Protected    : <b>{len(PROTECTED_NUMBERS)}</b>\n"
        f"🔄 Scanner      : {get_scan_status()}\n"
        f"━━━━━━━━━━━━━━━"
    )

def admin_panel_text(d):
    active = len([s for s in USER_SESSIONS.values() if s.task and not s.task.done()])
    return (
        f"🛡 <b>Admin Panel</b> — {_VERSION}\n\n"
        f"👥 Users        : <b>{len(d.get('users', {}))}</b>\n"
        f"🚫 Banned       : <b>{len(d.get('banned', []))}</b>\n"
        f"📤 Sent         : <b>{d['stats'].get('total_sent', 0)}</b>\n"
        f"🚀 Active Sends : <b>{active}</b>\n"
        f"🔄 Scanner      : {get_scan_status()}"
    )

def user_home_text(uid, d):
    u = d["users"].get(str(uid), {})
    return (
        f"📱 <b>SMS Blast Bot {_VERSION}</b>\n\n"
        f"👤 Role    : {role_tag(uid, d)}\n"
        f"💰 Credits : <b>{u.get('credits', 0)}</b>\n"
        f"🔢 Uses    : <b>{u.get('uses', 0)}</b>\n"
        f"🔥 APIs    : <b>{len(d.get('firebases', []))}</b>\n"
        f"🔄 Scanner : {get_scan_status()}\n\n"
        f"<b>Send SMS</b> dabayein 🚀"
    )

def owner_kb(d):
    mode = ("🔴 Disable Free", "owner:free:off") if d.get("free_mode") else ("🟢 Enable Free", "owner:free:on")
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📤 Send SMS", callback_data="owner:send"),
         InlineKeyboardButton(text="🔥 Firebase", callback_data="owner:fb:menu")],
        [InlineKeyboardButton(text="👑 Owners", callback_data="owner:owners:menu"),
         InlineKeyboardButton(text="🛡 Admins", callback_data="owner:admins:menu")],
        [InlineKeyboardButton(text="👥 Users", callback_data="owner:users:list"),
         InlineKeyboardButton(text="🚫 Ban", callback_data="owner:ban")],
        [InlineKeyboardButton(text="✅ Unban", callback_data="owner:unban:menu"),
         InlineKeyboardButton(text="📢 Broadcast", callback_data="owner:broadcast")],
        [InlineKeyboardButton(text="📊 Stats", callback_data="owner:stats"),
         InlineKeyboardButton(text="📜 Activity", callback_data="owner:activity")],
        [InlineKeyboardButton(text="💰 Add Credits", callback_data="owner:credits:add"),
         InlineKeyboardButton(text="💰 Deduct", callback_data="owner:credits:deduct")],
        [InlineKeyboardButton(text="🔗 Force Join", callback_data="owner:fj:menu"),
         InlineKeyboardButton(text="🎁 Redeem", callback_data="owner:redeem:menu")],
        [InlineKeyboardButton(text="🔒 Protect", callback_data="owner:protect"),
         InlineKeyboardButton(text="🔐 Protected", callback_data="owner:protected_list")],
        [InlineKeyboardButton(text="📊 Track", callback_data="owner:track"),
         InlineKeyboardButton(text="💰 Add All", callback_data="owner:add_all_credits")],
        [InlineKeyboardButton(text=mode[0], callback_data=mode[1])],
        [InlineKeyboardButton(text="🔄 Refresh", callback_data="owner:refresh")],
    ])

def admin_kb(d):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📤 Send SMS", callback_data="admin:send")],
        [InlineKeyboardButton(text="👥 Users", callback_data="admin:users:list"),
         InlineKeyboardButton(text="📊 Stats", callback_data="admin:stats")],
        [InlineKeyboardButton(text="🚫 Ban", callback_data="admin:ban"),
         InlineKeyboardButton(text="✅ Unban", callback_data="admin:unban:menu")],
        [InlineKeyboardButton(text="📢 Broadcast", callback_data="admin:broadcast")],
        [InlineKeyboardButton(text="🔄 Refresh", callback_data="admin:refresh")],
    ])

def user_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📤 Send SMS", callback_data="user:send")],
        [InlineKeyboardButton(text="💳 Credits", callback_data="user:credits"),
         InlineKeyboardButton(text="🎁 Redeem", callback_data="user:redeem")],
        [InlineKeyboardButton(text="📊 Stats", callback_data="user:stats")],
        [InlineKeyboardButton(text="📜 History", callback_data="user:sms_history")],
        [InlineKeyboardButton(text="💸 Transfer", callback_data="user:transfer")],
        [InlineKeyboardButton(text="ℹ️ Info", callback_data="user:info")],
    ])

def fb_menu_kb(d):
    rows = [[InlineKeyboardButton(text="➕ Add Firebase", callback_data="owner:fb:add")]]
    for fb in d.get("firebases", []):
        label = fb.get("label", fb["url"][:28])
        rows.append([
            InlineKeyboardButton(text=f"🔥 {label[:28]}", callback_data="noop"),
            InlineKeyboardButton(text="🗑", callback_data=f"owner:fb:del:{fb['id']}"),
        ])
    rows.append([InlineKeyboardButton(text="🔙 Back", callback_data="owner:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)

def owners_menu_kb(d):
    rows = []
    if len(d.get("owners", [])) < 6:
        rows.append([InlineKeyboardButton(text="➕ Add", callback_data="owner:owners:add")])
    for oid in d.get("owners", []):
        if oid == MAIN_OWNER:
            rows.append([InlineKeyboardButton(text=f"👑 {oid} (Main)", callback_data="noop")])
        else:
            rows.append([
                InlineKeyboardButton(text=f"🔱 {oid}", callback_data="noop"),
                InlineKeyboardButton(text="🗑", callback_data=f"owner:owners:del:{oid}"),
            ])
    rows.append([InlineKeyboardButton(text="🔙 Back", callback_data="owner:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)

def admins_menu_kb(d):
    rows = [[InlineKeyboardButton(text="➕ Add", callback_data="owner:admins:add")]]
    for aid in d.get("admins", []):
        rows.append([
            InlineKeyboardButton(text=f"🛡 {aid}", callback_data="noop"),
            InlineKeyboardButton(text="🗑", callback_data=f"owner:admins:del:{aid}"),
        ])
    rows.append([InlineKeyboardButton(text="🔙 Back", callback_data="owner:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)

def unban_menu_kb(d, prefix):
    rows = [[InlineKeyboardButton(text=f"🔓 {b}", callback_data=f"{prefix}:unban:do:{b}")]
            for b in d.get("banned", [])]
    rows.append([InlineKeyboardButton(text="🔙 Back", callback_data=f"{prefix}:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)

def users_list_kb(d, prefix, page=0):
    items = list(d.get("users", {}).items())
    per = 10
    start = page * per
    chunk = items[start:start+per]
    lines = [f"👥 <b>Users ({len(items)})</b>\n"]
    for uid_s, u in chunk:
        uid = int(uid_s)
        st = ("🚫" if uid in d.get("banned", []) else
              "👑" if is_owner(uid, d) else
              "🛡" if uid in d.get("admins", []) else "👤")
        lines.append(f"{st} <code>{uid}</code> — {u.get('name','?')[:16]} | 💰{u.get('credits',0)}")
    rows = []
    nav = []
    if page > 0: nav.append(InlineKeyboardButton(text="◀️", callback_data=f"{prefix}:users:pg:{page-1}"))
    if start + per < len(items): nav.append(InlineKeyboardButton(text="▶️", callback_data=f"{prefix}:users:pg:{page+1}"))
    if nav: rows.append(nav)
    rows.append([InlineKeyboardButton(text="🔙 Back", callback_data=f"{prefix}:home")])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)

# ================= ROUTER + HANDLERS =================
R = Router()

@R.message(CommandStart())
async def cmd_start(msg: Message, state: FSMContext):
    await state.clear()
    uid, name = msg.from_user.id, msg.from_user.full_name or "User"
    d = load()
    reg_user(uid, name, d); save(d)
    joined, missing = await user_joined_all(msg.bot, uid, d)
    if not joined:
        return await msg.answer(force_join_text(missing), reply_markup=force_join_kb(missing),
                                parse_mode="HTML", disable_web_page_preview=True)
    if is_owner(uid, d):
        return await msg.answer(owner_panel_text(d), reply_markup=owner_kb(d), parse_mode="HTML")
    if is_admin(uid, d):
        return await msg.answer(admin_panel_text(d), reply_markup=admin_kb(d), parse_mode="HTML")
    if is_banned(uid, d):
        return await msg.answer("🚫 <b>Banned.</b>", parse_mode="HTML")
    if not can_use(uid, d):
        return await msg.answer("⛔ <b>Access nahi hai.</b> Owner se approval lein.", parse_mode="HTML")
    await msg.answer(user_home_text(uid, d), reply_markup=user_kb(), parse_mode="HTML")

@R.callback_query(F.data == "fj:check")
async def fj_check(cq: CallbackQuery, state: FSMContext):
    uid = cq.from_user.id; d = load()
    ok, missing = await user_joined_all(cq.bot, uid, d)
    if not ok:
        await cq.answer("❌ Abhi join nahi kiya!", show_alert=True)
        try: await cq.message.edit_text(force_join_text(missing), reply_markup=force_join_kb(missing), parse_mode="HTML")
        except: pass
        return
    await cq.answer("✅ Verified!")
    if is_owner(uid, d):
        await cq.message.edit_text(owner_panel_text(d), reply_markup=owner_kb(d), parse_mode="HTML")
    elif is_admin(uid, d):
        await cq.message.edit_text(admin_panel_text(d), reply_markup=admin_kb(d), parse_mode="HTML")
    else:
        await cq.message.edit_text(user_home_text(uid, d), reply_markup=user_kb(), parse_mode="HTML")

# ---- USER SEND FLOW ----
@R.callback_query(F.data == "user:send")
async def user_send_start(cq: CallbackQuery, state: FSMContext):
    d = load(); uid = cq.from_user.id
    if not can_use(uid, d):
        return await cq.answer("🚫 Access denied!", show_alert=True)
    await state.set_state(S.send_number)
    await cq.message.edit_text(
        "📞 <b>Step 1/4 — Number</b>\n\nTarget number (e.g. +919876543210):",
        reply_markup=kb([("❌ Cancel", "user:home")]), parse_mode="HTML")

@R.message(S.send_number)
async def user_got_number(msg: Message, state: FSMContext):
    number = msg.text.strip()
    if not number.replace("+", "").replace(" ", "").isdigit() or len(number) < 7:
        return await msg.answer("❌ Invalid number. Dobara:")
    if number in PROTECTED_NUMBERS:
        return await msg.answer("🔒 Ye number protected hai! Sirf Owner bhej sakte hain.", parse_mode="HTML")
    await state.update_data(number=number)
    await state.set_state(S.send_message)
    await msg.answer(f"✅ {mask_number(number)}\n\n💬 <b>Step 2/4 — Message</b>:",
                     reply_markup=kb([("❌ Cancel", "user:home")]), parse_mode="HTML")

@R.message(S.send_message)
async def user_got_message(msg: Message, state: FSMContext):
    await state.update_data(message=msg.text.strip())
    await state.set_state(S.send_speed)
    await msg.answer("⚡ <b>Step 3/4 — Speed</b>:", reply_markup=speed_kb("user"), parse_mode="HTML")

@R.callback_query(F.data.in_({"user:speed:fast", "user:speed:medium", "user:speed:slow"}))
async def user_speed(cq: CallbackQuery, state: FSMContext):
    sp = {"user:speed:fast": SPEED_FAST, "user:speed:medium": SPEED_MEDIUM, "user:speed:slow": SPEED_SLOW}[cq.data]
    lbl = "🚀 FAST" if sp == SPEED_FAST else "⚡ MEDIUM" if sp == SPEED_MEDIUM else "🐢 SLOW"
    await state.update_data(speed=sp)
    await state.set_state(S.send_count)
    devs = get_cached_devices() or await get_all_online_devices(load())
    await cq.message.edit_text(
        f"{lbl} <b>selected</b>\n\n📊 <b>Step 4/4 — Count</b>\n\n🔥 Online: <b>{len(devs)}</b>\n\nKitne SMS bhejne hain?",
        reply_markup=kb([("❌ Cancel", "user:home")]), parse_mode="HTML")

@R.message(S.send_count)
async def user_got_count(msg: Message, state: FSMContext):
    d = load(); uid = msg.from_user.id
    try:
        count = int(msg.text.strip())
        if count < 1: raise ValueError
    except:
        return await msg.answer("❌ Sirf number bhejo:")
    fsmd = await state.get_data(); await state.clear()
    number, message, sp = fsmd.get("number", ""), fsmd.get("message", ""), fsmd.get("speed", SPEED_DEFAULT)
    if not is_admin(uid, d):
        cred = get_user_credits(uid, d)
        if cred <= 0:
            return await msg.answer("❌ Credits nahi hain! Owner se contact karein.",
                                    reply_markup=kb([("🏠 Home", "user:home")]))
        if count > cred:
            count = cred
            await msg.answer(f"⚠️ Sirf {cred} credits. {cred} bhej raha hoon...")
    devs = get_cached_devices() or await get_all_online_devices(d)
    if not devs:
        return await msg.answer("😴 Koi API online nahi!", reply_markup=kb([("🏠 Home", "user:home")]))
    await run_sms_blast(msg.bot, msg, uid, number, message, count, devs, sp)

# ---- OWNER / ADMIN SEND ----
@R.callback_query(F.data == "owner:send")
async def owner_send(cq: CallbackQuery, state: FSMContext):
    if not is_owner(cq.from_user.id, load()):
        return await cq.answer("🚫 Owner only!", show_alert=True)
    await state.set_state(S.send_number)
    await cq.message.edit_text("📞 <b>Number</b>:", reply_markup=kb([("❌ Cancel", "owner:home")]), parse_mode="HTML")

@R.callback_query(F.data == "admin:send")
async def admin_send(cq: CallbackQuery, state: FSMContext):
    if not is_admin(cq.from_user.id, load()):
        return await cq.answer("🚫 Admin only!", show_alert=True)
    await state.set_state(S.send_number)
    await cq.message.edit_text("📞 <b>Number</b>:", reply_markup=kb([("❌ Cancel", "admin:home")]), parse_mode="HTML")

# ---- THE ACTUAL SENDER ----
class UserSession:
    def __init__(self, uid):
        self.uid = uid; self.cancelled = False
        self.sent = 0; self.failed = 0
        self.task = None; self.lock = asyncio.Lock()

async def run_sms_blast(bot: Bot, msg: Message, uid, number, message, count, devices, speed):
    async with SESSIONS_LOCK:
        if uid in USER_SESSIONS and USER_SESSIONS[uid].task and not USER_SESSIONS[uid].task.done():
            return await msg.answer("⚠️ Pehle wali sending chal rahi hai. Stop karein ya wait karein.")
        session = UserSession(uid)
        USER_SESSIONS[uid] = session

    d0 = load()
    is_regular = not is_admin(uid, d0)
    speed_lbl = "🚀 FAST" if speed == SPEED_FAST else "⚡ MEDIUM" if speed == SPEED_MEDIUM else "🐢 SLOW"

    try:
        pm = await msg.answer(progress_text(0, 0, count, get_user_credits(uid, d0) if is_regular else None, speed_lbl),
                              reply_markup=stop_send_kb(), parse_mode="HTML")
    except Exception as e:
        log.error(f"progress msg: {e}")
        async with SESSIONS_LOCK: USER_SESSIONS.pop(uid, None)
        return

    sent_ok = sent_fail = 0
    left = count
    usage = {}
    last_upd = time.time()
    start = time.time()

    async def do_send():
        nonlocal sent_ok, sent_fail, left, last_upd
        try:
            for dev in devices:
                if left <= 0: break
                async with session.lock:
                    if session.cancelled: break
                fb_id, fb_url, dev_id = dev["fb_id"], dev["fb_url"], dev["dev_id"]
                slots = [s.get("simSlotIndex", 0) for s in dev["sims"]] if dev["sims"] else [0]
                quota = min(3, left); dev_sent = 0
                for slot in slots:
                    async with session.lock:
                        if dev_sent >= quota or left <= 0 or session.cancelled: break
                    ok = await send_sms_via_device(fb_url, dev_id, slot, number, message)
                    async with session.lock:
                        if ok:
                            sent_ok += 1; dev_sent += 1; left -= 1
                            if is_regular:
                                dd = load()
                                deduct_credits(uid, 1, dd)
                                dd["stats"]["total_sent"] = dd["stats"].get("total_sent", 0) + 1
                                dd["users"].setdefault(str(uid), {}).setdefault("sms_history", []).append(
                                    {"number": number, "message": message[:100],
                                     "timestamp": int(time.time()), "status": "sent"})
                                save(dd)
                        else:
                            sent_fail += 1; left -= 1
                        usage.setdefault(fb_id, {"sent": 0, "failed": 0})
                        usage[fb_id]["sent" if ok else "failed"] += 1
                        now = time.time()
                        if now - last_upd >= _PROGRESS_UPDATE_INTERVAL or (sent_ok + sent_fail) == count or session.cancelled:
                            cred = get_user_credits(uid, load()) if is_regular else None
                            try:
                                await pm.edit_text(progress_text(sent_ok, sent_fail, count, cred, speed_lbl),
                                                   reply_markup=None if session.cancelled else stop_send_kb(),
                                                   parse_mode="HTML")
                            except TelegramBadRequest: pass
                            last_upd = now
                    await asyncio.sleep(speed)
        except Exception as e:
            log.error(f"send loop {uid}: {e}")
        finally:
            async with session.lock:
                session.sent, session.failed = sent_ok, sent_fail

    session.task = asyncio.create_task(do_send())
    await session.task
    was_cancelled = session.cancelled
    async with SESSIONS_LOCK: USER_SESSIONS.pop(uid, None)

    df = load()
    df["stats"]["total_sent"] = df["stats"].get("total_sent", 0) + sent_ok
    df["stats"]["total_failed"] = df["stats"].get("total_failed", 0) + sent_fail
    for fid, u in usage.items():
        df["stats"].setdefault("api_usage", {}).setdefault(fid, {"sent": 0, "failed": 0})
        df["stats"]["api_usage"][fid]["sent"] += u["sent"]
        df["stats"]["api_usage"][fid]["failed"] += u["failed"]
    df["users"].setdefault(str(uid), {}).setdefault("sms_history", []).append(
        {"number": number, "message": message[:100], "timestamp": int(time.time()),
         "status": "stopped" if was_cancelled else "completed"})
    save(df)
    log_activity(df, "sms_blast", uid, f"sent={sent_ok} failed={sent_fail} total={count} cancelled={was_cancelled}")
    save(df)

    icon = "✅" if sent_fail == 0 and sent_ok > 0 else "⚠️" if sent_ok else "❌"
    dur = fmt_duration(int(time.time() - start))
    cred_line = f"\n💳 Remaining: <b>{get_user_credits(uid, load())}</b>" if is_regular else ""
    stop_line = "\n🛑 <b>Stopped</b>" if was_cancelled else ""
    back = ("owner:home" if is_owner(uid, load()) else
            "admin:home" if is_admin(uid, load()) else "user:home")
    try:
        await pm.edit_text(
            f"{icon} <b>Result</b>{stop_line}\n\n📞 {mask_number(number)}\n✅ {sent_ok}\n❌ {sent_fail}\n🔥 APIs: {len(usage)}\n⏱ {dur}{cred_line}",
            reply_markup=kb([("🔙 Back", back)]), parse_mode="HTML")
    except Exception as e:
        log.error(f"final edit: {e}")

@R.callback_query(F.data == "user:stop_send")
async def user_stop(cq: CallbackQuery, state: FSMContext):
    uid = cq.from_user.id
    async with SESSIONS_LOCK:
        s = USER_SESSIONS.get(uid)
        if not s or (s.task and s.task.done()):
            return await cq.answer("✅ Koi active sending nahi!", show_alert=True)
        s.cancelled = True
    await cq.answer("🛑 Stop signal bheja!", show_alert=True)

# ---- HOME / REFRESH ----
@R.callback_query(F.data.in_({"owner:home", "owner:refresh"}))
async def owner_home(cq: CallbackQuery, state: FSMContext):
    await state.clear(); d = load()
    if not is_owner(cq.from_user.id, d): return await cq.answer("🚫", show_alert=True)
    try: await cq.message.edit_text(owner_panel_text(d), reply_markup=owner_kb(d), parse_mode="HTML")
    except TelegramBadRequest: pass

@R.callback_query(F.data.in_({"admin:home", "admin:refresh"}))
async def admin_home(cq: CallbackQuery, state: FSMContext):
    await state.clear(); d = load()
    if not is_admin(cq.from_user.id, d): return await cq.answer("🚫", show_alert=True)
    try: await cq.message.edit_text(admin_panel_text(d), reply_markup=admin_kb(d), parse_mode="HTML")
    except TelegramBadRequest: pass

@R.callback_query(F.data == "user:home")
async def user_home(cq: CallbackQuery, state: FSMContext):
    await state.clear(); d = load()
    if not can_use(cq.from_user.id, d): return await cq.answer("🚫", show_alert=True)
    try: await cq.message.edit_text(user_home_text(cq.from_user.id, d), reply_markup=user_kb(), parse_mode="HTML")
    except TelegramBadRequest: pass

# ---- FIREBASE MGMT ----
@R.callback_query(F.data == "owner:fb:menu")
async def fb_menu(cq: CallbackQuery, state: FSMContext):
    d = load()
    if not is_owner(cq.from_user.id, d): return await cq.answer("🚫", show_alert=True)
    await state.clear()
    await cq.message.edit_text(f"🔥 <b>Firebase</b>\nTotal: <b>{len(d.get('firebases', []))}</b>",
                               reply_markup=fb_menu_kb(d), parse_mode="HTML")

@R.callback_query(F.data == "owner:fb:add")
async def fb_add_start(cq: CallbackQuery, state: FSMContext):
    if not is_owner(cq.from_user.id, load()): return await cq.answer("🚫", show_alert=True)
    await state.set_state(S.add_firebase)
    await cq.message.edit_text("🔥 <b>Add Firebase</b>\nFormat: <code>Label | https://x.firebaseio.com</code>",
                               reply_markup=kb([("❌ Cancel", "owner:fb:menu")]), parse_mode="HTML")

@R.message(S.add_firebase)
async def fb_add_done(msg: Message, state: FSMContext):
    d = load()
    if not is_owner(msg.from_user.id, d): await state.clear(); return
    t = msg.text.strip()
    if "|" in t:
        label, url = [x.strip() for x in t.split("|", 1)]
    else:
        url, label = t, t.replace("https://", "").split(".")[0][:20]
    if not url.startswith("http"):
        return await msg.answer("❌ URL https:// se shuru hona chahiye:")
    url = url.rstrip("/")
    if any(fb["url"] == url for fb in d.get("firebases", [])):
        await state.clear(); return await msg.answer("⚠️ Already added!", reply_markup=fb_menu_kb(d))
    d.setdefault("firebases", []).append({"id": str(int(time.time())), "url": url,
                                          "label": label, "added_at": int(time.time())})
    save(d); await state.clear()
    await msg.answer(f"✅ <b>Added</b>\n🏷 {label}\n🔗 <code>{url}</code>",
                     reply_markup=fb_menu_kb(load()), parse_mode="HTML")

@R.callback_query(F.data.startswith("owner:fb:del:"))
async def fb_del(cq: CallbackQuery, state: FSMContext):
    d = load()
    if not is_owner(cq.from_user.id, d): return await cq.answer("🚫", show_alert=True)
    fid = cq.data.split("owner:fb:del:", 1)[1]
    d["firebases"] = [x for x in d.get("firebases", []) if x["id"] != fid]
    save(d); FB_DEVICE_COUNTS.pop(fid, None)
    global CACHED_DEVICES
    CACHED_DEVICES = [x for x in CACHED_DEVICES if x["fb_id"] != fid]
    await cq.answer("🗑 Removed!")
    await cq.message.edit_text(f"🔥 <b>Firebase</b>\nTotal: <b>{len(d['firebases'])}</b>",
                               reply_markup=fb_menu_kb(load()), parse_mode="HTML")

# ---- OWNERS / ADMINS ----
@R.callback_query(F.data == "owner:owners:menu")
async def owners_menu(cq: CallbackQuery, state: FSMContext):
    d = load()
    if not is_owner(cq.from_user.id, d): return await cq.answer("🚫", show_alert=True)
    await cq.message.edit_text(f"👑 <b>Owners</b> {len(d['owners'])}/6",
                               reply_markup=owners_menu_kb(d), parse_mode="HTML")

@R.callback_query(F.data == "owner:owners:add")
async def owners_add_start(cq: CallbackQuery, state: FSMContext):
    d = load()
    if not is_owner(cq.from_user.id, d): return await cq.answer("🚫", show_alert=True)
    if len(d.get("owners", [])) >= 6: return await cq.answer("❌ Max 6!", show_alert=True)
    await state.set_state(S.add_owner)
    await cq.message.edit_text("👑 Super Admin Chat ID bhejo:",
                               reply_markup=kb([("❌ Cancel", "owner:owners:menu")]), parse_mode="HTML")

@R.message(S.add_owner)
async def owners_add_done(msg: Message, state: FSMContext):
    d = load()
    if not is_owner(msg.from_user.id, d): await state.clear(); return
    try: nid = int(msg.text.strip())
    except: return await msg.answer("❌ Valid ID:")
    if is_owner(nid, d):
        await state.clear(); return await msg.answer("⚠️ Already owner!", reply_markup=owners_menu_kb(d))
    if len(d["owners"]) >= 6:
        await state.clear(); return await msg.answer("❌ Max 6!", reply_markup=owners_menu_kb(d))
    d["owners"].append(nid); save(d); await state.clear()
    await msg.answer(f"✅ <b>Owner added</b> <code>{nid}</code>", reply_markup=owners_menu_kb(load()), parse_mode="HTML")
    try: await msg.bot.send_message(nid, "🔱 Aapko Owner banaya gaya. /start")
    except: pass

@R.callback_query(F.data.startswith("owner:owners:del:"))
async def owners_del(cq: CallbackQuery, state: FSMContext):
    d = load(); uid = cq.from_user.id
    if not is_owner(uid, d): return await cq.answer("🚫", show_alert=True)
    did = int(cq.data.split(":", 3)[-1])
    if did == MAIN_OWNER or did in SUPER_ADMINS:
        return await cq.answer("❌ Main owner remove nahi ho sakta!", show_alert=True)
    if did in d["owners"]:
        d["owners"].remove(did); save(d); await cq.answer("🗑 Removed!")
    await cq.message.edit_text(f"👑 <b>Owners</b> {len(d['owners'])}/6",
                               reply_markup=owners_menu_kb(load()), parse_mode="HTML")

@R.callback_query(F.data == "owner:admins:menu")
async def admins_menu(cq: CallbackQuery, state: FSMContext):
    d = load()
    if not is_owner(cq.from_user.id, d): return await cq.answer("🚫", show_alert=True)
    await cq.message.edit_text(f"🛡 <b>Admins</b> {len(d['admins'])}",
                               reply_markup=admins_menu_kb(d), parse_mode="HTML")

@R.callback_query(F.data == "owner:admins:add")
async def admins_add_start(cq: CallbackQuery, state: FSMContext):
    if not is_owner(cq.from_user.id, load()): return await cq.answer("🚫", show_alert=True)
    await state.set_state(S.add_admin)
    await cq.message.edit_text("🛡 Admin User ID:",
                               reply_markup=kb([("❌ Cancel", "owner:admins:menu")]), parse_mode="HTML")

@R.message(S.add_admin)
async def admins_add_done(msg: Message, state: FSMContext):
    d = load()
    if not is_owner(msg.from_user.id, d): await state.clear(); return
    try: nid = int(msg.text.strip())
    except: return await msg.answer("❌ Valid ID:")
    if nid in d["admins"] or is_owner(nid, d):
        await state.clear(); return await msg.answer("⚠️ Already!", reply_markup=admins_menu_kb(d))
    d["admins"].append(nid); save(d); await state.clear()
    await msg.answer(f"✅ <b>Admin added</b> <code>{nid}</code>", reply_markup=admins_menu_kb(load()), parse_mode="HTML")
    try: await msg.bot.send_message(nid, "🛡 Aapko Admin banaya gaya. /start")
    except: pass

@R.callback_query(F.data.startswith("owner:admins:del:"))
async def admins_del(cq: CallbackQuery, state: FSMContext):
    d = load()
    if not is_owner(cq.from_user.id, d): return await cq.answer("🚫", show_alert=True)
    did = int(cq.data.split(":", 3)[-1])
    if did in d["admins"]:
        d["admins"].remove(did); save(d); await cq.answer("🗑 Removed!")
    await cq.message.edit_text(f"🛡 <b>Admins</b> {len(d['admins'])}",
                               reply_markup=admins_menu_kb(load()), parse_mode="HTML")

# ---- FREE MODE / USERS / BAN ----
@R.callback_query(F.data.in_({"owner:free:on", "owner:free:off"}))
async def free_toggle(cq: CallbackQuery, state: FSMContext):
    d = load()
    if not is_owner(cq.from_user.id, d): return await cq.answer("🚫", show_alert=True)
    d["free_mode"] = cq.data == "owner:free:on"; save(d)
    await cq.answer("✅ Done")
    try: await cq.message.edit_text(owner_panel_text(load()), reply_markup=owner_kb(load()), parse_mode="HTML")
    except TelegramBadRequest: pass

@R.callback_query(F.data.in_({"owner:users:list", "admin:users:list"}))
async def users_list(cq: CallbackQuery, state: FSMContext):
    d = load(); uid = cq.from_user.id
    if not is_admin(uid, d): return await cq.answer("🚫", show_alert=True)
    prefix = "owner" if is_owner(uid, d) else "admin"
    text, markup = users_list_kb(d, prefix, 0)
    await cq.message.edit_text(text, reply_markup=markup, parse_mode="HTML")

@R.callback_query(F.data.regexp(r"^(owner|admin):users:pg:(\d+)$"))
async def users_page(cq: CallbackQuery, state: FSMContext):
    d = load(); uid = cq.from_user.id
    if not is_admin(uid, d): return await cq.answer("🚫", show_alert=True)
    parts = cq.data.split(":"); prefix = parts[0]; page = int(parts[3])
    text, markup = users_list_kb(d, prefix, page)
    await cq.message.edit_text(text, reply_markup=markup, parse_mode="HTML")

@R.callback_query(F.data.in_({"owner:ban", "admin:ban"}))
async def ban_start(cq: CallbackQuery, state: FSMContext):
    d = load()
    if not is_admin(cq.from_user.id, d): return await cq.answer("🚫", show_alert=True)
    await state.set_state(S.ban_user)
    back = "owner:home" if is_owner(cq.from_user.id, d) else "admin:home"
    await cq.message.edit_text("🚫 User ID:", reply_markup=kb([("❌ Cancel", back)]), parse_mode="HTML")

@R.message(S.ban_user)
async def ban_done(msg: Message, state: FSMContext):
    d = load(); uid = msg.from_user.id
    if not is_admin(uid, d): await state.clear(); return
    try: bid = int(msg.text.strip())
    except: return await msg.answer("❌ Valid ID:")
    if is_owner(bid, d) or is_admin(bid, d):
        await state.clear(); return await msg.answer("❌ Admin/Owner ko ban nahi kar sakte!")
    if bid not in d["banned"]: d["banned"].append(bid); save(d)
    await state.clear()
    await msg.answer(f"🚫 <b>Banned</b> <code>{bid}</code>",
                     reply_markup=owner_kb(d) if is_owner(uid, d) else admin_kb(d), parse_mode="HTML")
    try: await msg.bot.send_message(bid, "🚫 Banned.")
    except: pass

@R.callback_query(F.data.in_({"owner:unban:menu", "admin:unban:menu"}))
async def unban_menu(cq: CallbackQuery, state: FSMContext):
    d = load(); uid = cq.from_user.id
    if not is_admin(uid, d): return await cq.answer("🚫", show_alert=True)
    if not d.get("banned"): return await cq.answer("✅ Koi banned nahi!", show_alert=True)
    prefix = "owner" if is_owner(uid, d) else "admin"
    await cq.message.edit_text(f"🔓 <b>Unban</b> — {len(d['banned'])}",
                               reply_markup=unban_menu_kb(d, prefix), parse_mode="HTML")

@R.callback_query(F.data.regexp(r"^(owner|admin):unban:do:(\d+)$"))
async def unban_do(cq: CallbackQuery, state: FSMContext):
    d = load(); uid = cq.from_user.id
    if not is_admin(uid, d): return await cq.answer("🚫", show_alert=True)
    bid = int(cq.data.split(":")[-1])
    if bid in d["banned"]: d["banned"].remove(bid); save(d)
    await cq.answer(f"✅ {bid} unbanned!")
    try: await cq.bot.send_message(bid, "✅ Unbanned. /start")
    except: pass
    await cq.message.edit_text(admin_panel_text(d) if not is_owner(uid, d) else owner_panel_text(d),
                               reply_markup=admin_kb(d) if not is_owner(uid, d) else owner_kb(d), parse_mode="HTML")

# ---- BROADCAST ----
@R.callback_query(F.data.in_({"owner:broadcast", "admin:broadcast"}))
async def bc_start(cq: CallbackQuery, state: FSMContext):
    d = load()
    if not is_admin(cq.from_user.id, d): return await cq.answer("🚫", show_alert=True)
    await state.set_state(S.broadcast)
    back = "owner:home" if is_owner(cq.from_user.id, d) else "admin:home"
    await cq.message.edit_text("📢 Broadcast message:", reply_markup=kb([("❌ Cancel", back)]), parse_mode="HTML")

@R.message(S.broadcast)
async def bc_done(msg: Message, state: FSMContext):
    d = load(); uid = msg.from_user.id
    if not is_admin(uid, d): await state.clear(); return
    await state.clear()
    users = d.get("users", {})
    wait = await msg.answer(f"📤 Broadcasting to {len(users)}...")
    ok = fail = 0
    for us in users:
        try:
            await msg.bot.send_message(int(us), f"📢 <b>Broadcast</b>\n\n{msg.text}", parse_mode="HTML")
            ok += 1
        except: fail += 1
        await asyncio.sleep(0.05)
    await wait.delete()
    await msg.answer(f"✅ Done. Delivered: {ok}, Failed: {fail}",
                     reply_markup=owner_kb(d) if is_owner(uid, d) else admin_kb(d), parse_mode="HTML")

# ---- STATS ----
@R.callback_query(F.data.in_({"owner:stats", "admin:stats"}))
async def stats_cb(cq: CallbackQuery, state: FSMContext):
    d = load(); uid = cq.from_user.id
    if not is_admin(uid, d): return await cq.answer("🚫", show_alert=True)
    await cq.answer("⏳")
    devs = get_cached_devices() or await get_all_online_devices(d)
    st = d.get("stats", {})
    lines = [f"📊 <b>Stats</b>\n📤 Sent: {st.get('total_sent', 0)}\n❌ Failed: {st.get('total_failed', 0)}\n",
             f"🟢 <b>Devices ({len(devs)})</b>\n"]
    for dv in devs:
        lines.append(f"📱 {dv['dev_name'][:18]} — 🔥 {dv['fb_label'][:18]}")
    text = "\n".join(lines)[:4000]
    prefix = "owner" if is_owner(uid, d) else "admin"
    await cq.message.edit_text(text, reply_markup=kb([("🔄", f"{prefix}:stats"), ("🔙", f"{prefix}:home")]), parse_mode="HTML")

# ---- CREDITS ----
@R.callback_query(F.data == "owner:credits:add")
async def credits_add_start(cq: CallbackQuery, state: FSMContext):
    if not is_owner(cq.from_user.id, load()): return await cq.answer("🚫", show_alert=True)
    await state.set_state(S.add_credits_uid)
    await cq.message.edit_text("💰 User ID:", reply_markup=kb([("❌ Cancel", "owner:home")]), parse_mode="HTML")

@R.message(S.add_credits_uid)
async def credits_add_uid(msg: Message, state: FSMContext):
    try: tid = int(msg.text.strip())
    except: return await msg.answer("❌ Valid ID:")
    await state.update_data(target=tid); await state.set_state(S.add_credits_amount)
    await msg.answer(f"💰 Amount for <code>{tid}</code>:", parse_mode="HTML")

@R.message(S.add_credits_amount)
async def credits_add_amount(msg: Message, state: FSMContext):
    try: amt = int(msg.text.strip())
    except: return await msg.answer("❌ Valid number:")
    fsmd = await state.get_data(); tid = fsmd["target"]; await state.clear()
    d = load(); add_credits(tid, amt, d); save(d)
    await msg.answer(f"✅ Added {amt} credits to {tid}", reply_markup=owner_kb(d), parse_mode="HTML")
    try: await msg.bot.send_message(tid, f"💰 Aapko {amt} credits mile!")
    except: pass

@R.callback_query(F.data == "owner:credits:deduct")
async def credits_ded_start(cq: CallbackQuery, state: FSMContext):
    if not is_owner(cq.from_user.id, load()): return await cq.answer("🚫", show_alert=True)
    await state.set_state(S.deduct_credits_uid)
    await cq.message.edit_text("💰 User ID:", reply_markup=kb([("❌ Cancel", "owner:home")]), parse_mode="HTML")

@R.message(S.deduct_credits_uid)
async def credits_ded_uid(msg: Message, state: FSMContext):
    try: tid = int(msg.text.strip())
    except: return await msg.answer("❌ Valid ID:")
    await state.update_data(target=tid); await state.set_state(S.deduct_credits_amount)
    await msg.answer(f"💰 Amount to deduct from <code>{tid}</code>:", parse_mode="HTML")

@R.message(S.deduct_credits_amount)
async def credits_ded_amount(msg: Message, state: FSMContext):
    try: amt = int(msg.text.strip())
    except: return await msg.answer("❌ Valid number:")
    fsmd = await state.get_data(); tid = fsmd["target"]; await state.clear()
    d = load()
    if not deduct_credits(tid, amt, d):
        return await msg.answer("❌ Insufficient credits!", reply_markup=owner_kb(d))
    save(d)
    await msg.answer(f"✅ Deducted {amt} from {tid}", reply_markup=owner_kb(d), parse_mode="HTML")

# ---- PROTECTED NUMBERS ----
@R.callback_query(F.data == "owner:protect")
async def protect_start(cq: CallbackQuery, state: FSMContext):
    if not is_owner(cq.from_user.id, load()): return await cq.answer("🚫", show_alert=True)
    await state.set_state(S.protect_number)
    await cq.message.edit_text("🔒 Number to protect:", reply_markup=kb([("❌ Cancel", "owner:home")]), parse_mode="HTML")

@R.message(S.protect_number)
async def protect_done(msg: Message, state: FSMContext):
    d = load(); uid = msg.from_user.id
    if not is_owner(uid, d): await state.clear(); return
    num = msg.text.strip()
    if not num.replace("+", "").isdigit() or len(num) < 7:
        return await msg.answer("❌ Invalid number:")
    PROTECTED_NUMBERS[num] = uid
    d["protected_numbers"] = PROTECTED_NUMBERS; save(d); await state.clear()
    await msg.answer(f"🔒 <b>Protected</b>: <code>{num}</code>",
                     reply_markup=kb([("🔙 Back", "owner:home")]), parse_mode="HTML")
    log_activity(d, "protect_number", uid, num); save(d)

@R.callback_query(F.data == "owner:protected_list")
async def protected_list(cq: CallbackQuery, state: FSMContext):
    d = load(); uid = cq.from_user.id
    if not is_admin(uid, d): return await cq.answer("🚫", show_alert=True)
    prot = d.get("protected_numbers", {})
    if not prot:
        return await cq.message.edit_text("🔐 Koi protected number nahi.",
                                          reply_markup=kb([("🔙 Back", "owner:home")]), parse_mode="HTML")
    owner_view = is_owner(uid, d)
    lines = ["🔐 <b>Protected</b>\n"]
    for num, puid in prot.items():
        disp = num if owner_view else mask_number(num)
        pname = d["users"].get(str(puid), {}).get("name", "?")
        lines.append(f"📞 <code>{disp}</code> — by {puid} ({pname})")
    rows = []
    if owner_view:
        rows.append([InlineKeyboardButton(text="🗑 Remove", callback_data="owner:protected_remove")])
    rows.append([InlineKeyboardButton(text="🔙 Back", callback_data="owner:home")])
    await cq.message.edit_text("\n".join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=rows), parse_mode="HTML")

@R.callback_query(F.data == "owner:protected_remove")
async def protected_remove_menu(cq: CallbackQuery, state: FSMContext):
    d = load(); uid = cq.from_user.id
    if not is_owner(uid, d): return await cq.answer("🚫", show_alert=True)
    prot = d.get("protected_numbers", {})
    if not prot: return await cq.answer("❌ None!", show_alert=True)
    rows = [[InlineKeyboardButton(text=f"🗑 {n}", callback_data=f"owner:protected_del:{n}")] for n in prot]
    rows.append([InlineKeyboardButton(text="🔙 Back", callback_data="owner:protected_list")])
    await cq.message.edit_text("🗑 Kaunsa remove karein?",
                               reply_markup=InlineKeyboardMarkup(inline_keyboard=rows), parse_mode="HTML")

@R.callback_query(F.data.startswith("owner:protected_del:"))
async def protected_del(cq: CallbackQuery, state: FSMContext):
    d = load(); uid = cq.from_user.id
    if not is_owner(uid, d): return await cq.answer("🚫", show_alert=True)
    num = cq.data.split("owner:protected_del:", 1)[1]
    if num in d.get("protected_numbers", {}):
        del d["protected_numbers"][num]; save(d)
        global PROTECTED_NUMBERS
        PROTECTED_NUMBERS = d["protected_numbers"]
        await cq.answer(f"✅ Removed {num}")
    await protected_list(cq, state)

# ---- TRACK ----
@R.callback_query(F.data == "owner:track")
async def track_start(cq: CallbackQuery, state: FSMContext):
    if not is_owner(cq.from_user.id, load()): return await cq.answer("🚫", show_alert=True)
    await state.set_state(S.track_number)
    await cq.message.edit_text("📊 Number to track:", reply_markup=kb([("❌ Cancel", "owner:home")]), parse_mode="HTML")

@R.message(S.track_number)
async def track_done(msg: Message, state: FSMContext):
    d = load(); uid = msg.from_user.id
    if not is_owner(uid, d): await state.clear(); return
    num = msg.text.strip(); await state.clear()
    found = []
    for uid_s, u in d.get("users", {}).items():
        for e in u.get("sms_history", []):
            if e.get("number") == num:
                found.append((uid_s, u.get("name", "?"), e.get("timestamp", 0)))
                break
    if not found:
        return await msg.answer(f"📞 <code>{num}</code>\n\n❌ Kisi ne nahi bheja.",
                                reply_markup=kb([("🔙 Back", "owner:home")]), parse_mode="HTML")
    lines = [f"📊 <b>Track</b> <code>{num}</code>\n"]
    for uids, name, ts in found:
        lines.append(f"• <code>{uids}</code> — {name[:18]} — {fmt_time(ts)}")
    await msg.answer("\n".join(lines), reply_markup=kb([("🔙 Back", "owner:home")]), parse_mode="HTML")

# ---- ADD ALL CREDITS ----
@R.callback_query(F.data == "owner:add_all_credits")
async def add_all_start(cq: CallbackQuery, state: FSMContext):
    if not is_owner(cq.from_user.id, load()): return await cq.answer("🚫", show_alert=True)
    await state.set_state(S.add_all_credits_amount)
    await cq.message.edit_text("💰 Credits sabhi users ko:", reply_markup=kb([("❌ Cancel", "owner:home")]), parse_mode="HTML")

@R.message(S.add_all_credits_amount)
async def add_all_done(msg: Message, state: FSMContext):
    d = load(); uid = msg.from_user.id
    if not is_owner(uid, d): await state.clear(); return
    try:
        amt = int(msg.text.strip())
        if amt <= 0: raise ValueError
    except: return await msg.answer("❌ Positive number:")
    await state.clear()
    users = d.get("users", {})
    for us in users: add_credits(int(us), amt, d)
    save(d)
    ok = 0
    for us in users:
        try:
            await msg.bot.send_message(int(us), f"🎉 Aapko <b>{amt}</b> credits mile!", parse_mode="HTML")
            ok += 1; await asyncio.sleep(0.05)
        except: pass
    await msg.answer(f"✅ Added {amt} to {len(users)} users (notified {ok})",
                     reply_markup=owner_kb(d), parse_mode="HTML")

# ---- USER: TRANSFER / CREDITS / REDEEM / INFO / HISTORY ----
@R.callback_query(F.data == "user:credits")
async def user_credits(cq: CallbackQuery, state: FSMContext):
    d = load(); uid = cq.from_user.id
    await cq.message.edit_text(f"💳 <b>Credits</b>: <b>{get_user_credits(uid, d)}</b>",
                               reply_markup=kb([("🔙", "user:home")]), parse_mode="HTML")

@R.callback_query(F.data == "user:stats")
async def user_stats(cq: CallbackQuery, state: FSMContext):
    d = load(); uid = cq.from_user.id
    u = d["users"].get(str(uid), {})
    await cq.message.edit_text(
        f"📊 <b>Your Stats</b>\n\n💰 Credits: {u.get('credits', 0)}\n📤 Uses: {u.get('uses', 0)}",
        reply_markup=kb([("🔙", "user:home")]), parse_mode="HTML")

@R.callback_query(F.data == "user:info")
async def user_info(cq: CallbackQuery, state: FSMContext):
    await cq.message.edit_text(
        f"ℹ️ <b>SMS Blast Bot {_VERSION}</b>\n\nSend SMS via online devices.",
        reply_markup=kb([("🔙", "user:home")]), parse_mode="HTML")

@R.callback_query(F.data == "user:sms_history")
async def user_history(cq: CallbackQuery, state: FSMContext):
    d = load(); uid = cq.from_user.id
    hist = d.get("users", {}).get(str(uid), {}).get("sms_history", [])[-10:]
    if not hist:
        return await cq.message.edit_text("📜 Koi history nahi.",
                                          reply_markup=kb([("🔙", "user:home")]), parse_mode="HTML")
    lines = ["📜 <b>Your Last 10</b>\n"]
    for h in hist:
        lines.append(f"• {mask_number(h['number'])} — {h['status']} — {fmt_time(h['timestamp'])}")
    await cq.message.edit_text("\n".join(lines), reply_markup=kb([("🔙", "user:home")]), parse_mode="HTML")

@R.callback_query(F.data == "user:transfer")
async def transfer_start(cq: CallbackQuery, state: FSMContext):
    d = load(); uid = cq.from_user.id
    cred = get_user_credits(uid, d)
    if cred < 2: return await cq.answer("❌ Min 2 credits chahiye!", show_alert=True)
    await state.set_state(S.transfer_credits_uid)
    await cq.message.edit_text(
        f"💸 <b>Transfer</b>\n\nYour credits: <b>{cred}</b>\nMax transfer (half): <b>{cred // 2}</b>\n\nTarget User ID:",
        reply_markup=kb([("❌", "user:home")]), parse_mode="HTML")

@R.message(S.transfer_credits_uid)
async def transfer_uid(msg: Message, state: FSMContext):
    d = load(); uid = msg.from_user.id
    try: tid = int(msg.text.strip())
    except: return await msg.answer("❌ Valid ID:")
    if tid == uid: return await msg.answer("❌ Khud ko nahi!")
    if str(tid) not in d.get("users", {}): return await msg.answer("❌ User exist nahi!")
    cred = get_user_credits(uid, d)
    if cred < 2: return await msg.answer("❌ Min 2 credits!")
    await state.update_data(target=tid); await state.set_state(S.transfer_credits_amount)
    await msg.answer(f"Amount (max {cred // 2}):", reply_markup=kb([("❌", "user:home")]))

@R.message(S.transfer_credits_amount)
async def transfer_amount(msg: Message, state: FSMContext):
    d = load(); uid = msg.from_user.id
    try:
        amt = int(msg.text.strip())
        if amt <= 0: raise ValueError
    except: return await msg.answer("❌ Positive number:")
    fsmd = await state.get_data(); tid = fsmd["target"]; await state.clear()
    cred = get_user_credits(uid, d)
    if amt > cred // 2:
        return await msg.answer(f"❌ Max {cred // 2}!")
    if not deduct_credits(uid, amt, d): return await msg.answer("❌ Insufficient!")
    add_credits(tid, amt, d); save(d)
    await msg.answer(f"✅ Transferred {amt} to {tid}. Balance: {get_user_credits(uid, load())}",
                     reply_markup=kb([("🏠", "user:home")]), parse_mode="HTML")
    try: await msg.bot.send_message(tid, f"💸 Received {amt} credits!")
    except: pass

# ---- REDEEM ----
@R.callback_query(F.data == "user:redeem")
async def redeem_start(cq: CallbackQuery, state: FSMContext):
    await state.set_state(S.redeem_code)
    await cq.message.edit_text("🎁 Redeem code:", reply_markup=kb([("❌", "user:home")]), parse_mode="HTML")

@R.message(S.redeem_code)
async def redeem_done(msg: Message, state: FSMContext):
    d = load(); uid = msg.from_user.id; code = msg.text.strip().upper()
    await state.clear()
    rc = d.get("redeem_codes", {})
    if code not in rc:
        return await msg.answer("❌ Invalid code!", reply_markup=kb([("🏠", "user:home")]))
    info = rc[code]
    if info.get("uses_left", 0) <= 0:
        return await msg.answer("❌ Code expired!", reply_markup=kb([("🏠", "user:home")]))
    amt = info.get("credits", 0)
    add_credits(uid, amt, d)
    info["uses_left"] -= 1
    d["redeem_codes"] = rc; save(d)
    await msg.answer(f"🎉 +{amt} credits!", reply_markup=kb([("🏠", "user:home")]), parse_mode="HTML")

@R.callback_query(F.data == "owner:redeem:menu")
async def redeem_menu(cq: CallbackQuery, state: FSMContext):
    d = load()
    if not is_owner(cq.from_user.id, d): return await cq.answer("🚫", show_alert=True)
    rc = d.get("redeem_codes", {})
    lines = [f"🎁 <b>Redeem Codes</b> ({len(rc)})\n"]
    for code, info in list(rc.items())[:15]:
        lines.append(f"<code>{code}</code> — {info.get('credits',0)}cr, {info.get('uses_left',0)} uses")
    await cq.message.edit_text("\n".join(lines),
                               reply_markup=kb([("➕ Generate", "owner:redeem:gen"), ("🔙", "owner:home")]), parse_mode="HTML")

@R.callback_query(F.data == "owner:redeem:gen")
async def redeem_gen_start(cq: CallbackQuery, state: FSMContext):
    if not is_owner(cq.from_user.id, load()): return await cq.answer("🚫", show_alert=True)
    await state.set_state(S.gen_redeem_credits)
    await cq.message.edit_text("Credits per redeem:", reply_markup=kb([("❌", "owner:redeem:menu")]), parse_mode="HTML")

@R.message(S.gen_redeem_credits)
async def redeem_gen_credits(msg: Message, state: FSMContext):
    try: cr = int(msg.text.strip())
    except: return await msg.answer("❌ Number:")
    await state.update_data(credits=cr); await state.set_state(S.gen_redeem_uses)
    await msg.answer("How many uses:")

@R.message(S.gen_redeem_uses)
async def redeem_gen_uses(msg: Message, state: FSMContext):
    try: uses = int(msg.text.strip())
    except: return await msg.answer("❌ Number:")
    fsmd = await state.get_data(); cr = fsmd["credits"]; await state.clear()
    d = load()
    code = "REDEEM" + "".join(random.choices(string.ascii_uppercase + string.digits, k=8))
    d.setdefault("redeem_codes", {})[code] = {"credits": cr, "uses_left": uses}
    save(d)
    await msg.answer(f"🎁 Code: <code>{code}</code>\n💰 {cr} credits × {uses}",
                     reply_markup=owner_kb(d), parse_mode="HTML")

# ---- FORCE JOIN ----
@R.callback_query(F.data == "owner:fj:menu")
async def fj_menu(cq: CallbackQuery, state: FSMContext):
    d = load()
    if not is_owner(cq.from_user.id, d): return await cq.answer("🚫", show_alert=True)
    fj = d.get("force_join", {})
    text = f"🔗 <b>Force Join</b>\nStatus: {'🟢 ON' if fj.get('enabled') else '🔴 OFF'}\n\n"
    for ch in fj.get("channels", []):
        text += f"• {ch.get('title','?')} (<code>{ch['id']}</code>)\n"
    rows = [
        [InlineKeyboardButton(text="➕ Add", callback_data="owner:fj:add")],
        [InlineKeyboardButton(text="🗑 Remove", callback_data="owner:fj:remove")],
        [InlineKeyboardButton(text="🟢 Enable" if not fj.get("enabled") else "🔴 Disable", callback_data="owner:fj:toggle")],
        [InlineKeyboardButton(text="🔙 Back", callback_data="owner:home")],
    ]
    await cq.message.edit_text(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows), parse_mode="HTML")

@R.callback_query(F.data == "owner:fj:add")
async def fj_add_start(cq: CallbackQuery, state: FSMContext):
    if not is_owner(cq.from_user.id, load()): return await cq.answer("🚫", show_alert=True)
    await state.set_state(S.fj_add_channel)
    await cq.message.edit_text("Channel ID (e.g. -1001234567890):",
                               reply_markup=kb([("❌", "owner:fj:menu")]), parse_mode="HTML")

@R.message(S.fj_add_channel)
async def fj_add_channel(msg: Message, state: FSMContext):
    try: ch = int(msg.text.strip())
    except: return await msg.answer("❌ Valid ID:")
    await state.update_data(ch=ch); await state.set_state(S.fj_add_link)
    await msg.answer("Channel link (https://t.me/...):")

@R.message(S.fj_add_link)
async def fj_add_link(msg: Message, state: FSMContext):
    fsmd = await state.get_data(); ch = fsmd["ch"]; link = msg.text.strip()
    d = load()
    d.setdefault("force_join", {}).setdefault("channels", []).append(
        {"id": ch, "link": link, "title": str(ch), "required": True})
    save(d); await state.clear()
    await msg.answer("✅ Channel added.", reply_markup=owner_kb(d), parse_mode="HTML")

@R.callback_query(F.data == "owner:fj:toggle")
async def fj_toggle(cq: CallbackQuery, state: FSMContext):
    d = load()
    if not is_owner(cq.from_user.id, d): return await cq.answer("🚫", show_alert=True)
    d.setdefault("force_join", {})["enabled"] = not d["force_join"].get("enabled", False)
    save(d); await cq.answer("✅ Done")
    await fj_menu(cq, state)

@R.callback_query(F.data == "owner:fj:remove")
async def fj_remove(cq: CallbackQuery, state: FSMContext):
    d = load()
    if not is_owner(cq.from_user.id, d): return await cq.answer("🚫", show_alert=True)
    chs = d.get("force_join", {}).get("channels", [])
    if not chs: return await cq.answer("❌ None!", show_alert=True)
    rows = [[InlineKeyboardButton(text=f"🗑 {c.get('title','?')}", callback_data=f"owner:fj:del:{c['id']}")] for c in chs]
    rows.append([InlineKeyboardButton(text="🔙", callback_data="owner:fj:menu")])
    await cq.message.edit_text("🗑 Kaunsa remove?", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))

@R.callback_query(F.data.startswith("owner:fj:del:"))
async def fj_del(cq: CallbackQuery, state: FSMContext):
    d = load()
    if not is_owner(cq.from_user.id, d): return await cq.answer("🚫", show_alert=True)
    cid = int(cq.data.split(":")[-1])
    d["force_join"]["channels"] = [c for c in d["force_join"].get("channels", []) if c["id"] != cid]
    save(d); await cq.answer("🗑 Removed")
    await fj_menu(cq, state)

# ---- ACTIVITY ----
@R.callback_query(F.data == "owner:activity")
async def activity_log_cb(cq: CallbackQuery, state: FSMContext):
    d = load()
    if not is_owner(cq.from_user.id, d): return await cq.answer("🚫", show_alert=True)
    logs = d.get("activity_log", [])[-20:]
    lines = ["📜 <b>Last 20 Activity</b>\n"]
    for l in reversed(logs):
        lines.append(f"• {fmt_time(l['timestamp'])} — {l['action']} — {l['uid']}")
    await cq.message.edit_text("\n".join(lines)[:4000],
                               reply_markup=kb([("🔙", "owner:home")]), parse_mode="HTML")

# ---- EXPORT ----
@R.callback_query(F.data == "owner:export_script")
async def export_script(cq: CallbackQuery, state: FSMContext):
    d = load()
    if not is_owner(cq.from_user.id, d): return await cq.answer("🚫", show_alert=True)
    await cq.answer("📤")
    try:
        path = os.path.abspath(__file__)
        await cq.message.reply_document(FSInputFile(path), caption=f"📤 {_VERSION}")
    except Exception as e:
        await cq.answer(f"❌ {str(e)[:40]}", show_alert=True)

# ---- NOOP ----
@R.callback_query(F.data == "noop")
async def noop(cq: CallbackQuery, state: FSMContext):
    await cq.answer()

# ================= WEB SERVER (For Render) =================
async def handle_ping(request):
    return web.Response(text="Bot is alive!")

async def start_web_server():
    app = web.Application()
    app.router.add_get('/', handle_ping)
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.environ.get("PORT", 8080))
    site = web.TCPSite(runner, '0.0.0.0', port)
    await site.start()
    log.info(f"🌐 Web server running on port {port}")

# ================= BOOT =================
async def main():
    asyncio.create_task(start_web_server())
    bot = Bot(token=BOT_TOKEN)
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(R)
    asyncio.create_task(background_firebase_scanner(bot))
    log.info(f"🤖 Bot starting — {_VERSION}")
    await dp.start_polling(bot)

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        log.info("Bot stopped.")
