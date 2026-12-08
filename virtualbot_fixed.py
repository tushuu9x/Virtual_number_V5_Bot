import sys
try:
    sys.stdout.reconfigure(line_buffering=True)
except Exception:
    pass
import requests
import time
import json
import random
import sqlite3
import os
import re
import html
import threading
import calendar
import queue
import base64
import zipfile, tempfile, shutil, signal, traceback
from concurrent.futures import ThreadPoolExecutor
try:
    threading.stack_size(512 * 1024)   # RAM kom: proti thread e choto stack
except Exception:
    pass

# ===== LOW RAM MODE (free hosting, 8-10 user) =====
import gc
gc.set_threshold(300, 5, 5)          # kom RAM: garbage beshi bar porishkar

RAM_SOFT_LIMIT_MB = int(os.environ.get("RAM_SOFT_LIMIT_MB", "150"))   # 0 = off. Free host (256MB-er moto) e kom rakha bhalo

RAM_RESTART_MB = int(os.environ.get("RAM_RESTART_MB", "200"))   # 0 = off. Host nijer limit e pouchar AGE bot nijei graceful restart nibe (host hothat "Killed" kora thekabe)
_BOOT_T = time.time()

def _ram_mb():
    try:
        with open("/proc/self/status") as f:
            for ln in f:
                if ln.startswith("VmRSS:"):
                    return int(ln.split()[1]) // 1024
    except Exception:
        pass
    return 0

def _ram_trim_thread():
    """Proti 2 min e unused RAM OS ke ferot dey (glibc malloc_trim). 10 min e ekbar log e RAM dekhay."""
    try:
        import ctypes
        _libc = ctypes.CDLL("libc.so.6")
    except Exception:
        _libc = None
    n = 0
    while True:
        time.sleep(60)
        try:
            if RAM_SOFT_LIMIT_MB and _ram_mb() > RAM_SOFT_LIMIT_MB:
                # RAM beshi -> sab cache khali (data DB theke abar ashbe), host bondho korar age nijei halka hoy
                for _c in (user_cache, fj_cache, user_cooldowns, user_panel_choice, _cc_cache):
                    try: _c.clear()
                    except Exception: pass
                print(f"[RAM] high ({_ram_mb()} MB) -> cache cleared")
            gc.collect()
            if _libc: _libc.malloc_trim(0)
            if RAM_RESTART_MB and _ram_mb() > RAM_RESTART_MB and time.time() - _BOOT_T > 600:
                print(f"[RAM] {_ram_mb()} MB > {RAM_RESTART_MB} MB -> host kill korar age nijei restart")
                restart_bot()
            n += 1
            if n % 10 == 0:
                print(f"[RAM] {_ram_mb()} MB")
        except Exception:
            pass
firebase_admin = credentials = firestore = None   # firebase lazy-load (shudhu dorkar hole load hobe, RAM bachbe)

def _ensure_firebase():
    global firebase_admin, credentials, firestore
    if firebase_admin is None:
        import firebase_admin as _fa
        from firebase_admin import credentials as _cr, firestore as _fs
        firebase_admin, credentials, firestore = _fa, _cr, _fs
    return True

# ==========================================
# Speed: shared keep-alive HTTP session (TLS handshake bar bar hoy na) + default timeout
# ==========================================
TRANSPARENT_BUTTONS = True   # True = sob button transparent (style/color nai). False = purono rongin button

def _strip_style(x):
    if isinstance(x, dict):
        x.pop("style", None)
        for v in x.values():
            if isinstance(v, (dict, list)): _strip_style(v)
    elif isinstance(x, list):
        for v in x:
            if isinstance(v, (dict, list)): _strip_style(v)

def _transparent_kw(kw):
    try:
        j = kw.get("json")
        if isinstance(j, dict) and "reply_markup" in j:
            rm = j["reply_markup"]
            if isinstance(rm, (dict, list)): _strip_style(rm)
            elif isinstance(rm, str) and '"style"' in rm:
                import json as _j
                o = _j.loads(rm); _strip_style(o); j["reply_markup"] = _j.dumps(o)
        d = kw.get("data")
        if isinstance(d, dict) and isinstance(d.get("reply_markup"), str) and '"style"' in d["reply_markup"]:
            import json as _j
            o = _j.loads(d["reply_markup"]); _strip_style(o); d["reply_markup"] = _j.dumps(o)
    except Exception:
        pass

class _FastSession(requests.Session):
    def request(self, method, url, **kw):
        kw.setdefault("timeout", 10)
        if TRANSPARENT_BUTTONS: _transparent_kw(kw)
        # idle keep-alive connection Telegram bondho kore dile 1st request fail hoto -> ekbar abar chesta
        try:
            return super().request(method, url, **kw)
        except (requests.exceptions.ConnectionError, requests.exceptions.ChunkedEncodingError) as e:
            if isinstance(e, requests.exceptions.ConnectTimeout) and False:
                raise
            return super().request(method, url, **kw)

S = _FastSession()
_adapter = requests.adapters.HTTPAdapter(pool_connections=4, pool_maxsize=20, max_retries=0)
S.mount("https://", _adapter)
S.mount("http://", _adapter)

_pool = ThreadPoolExecutor(max_workers=2)      # panel poll / feed jobs
_num_pool = ThreadPoolExecutor(max_workers=3)   # number allocation (parallel)
_ui_pool = ThreadPoolExecutor(max_workers=6)    # user message/button handlers (8-10 user hole eituku-i jotheshto)
_cb_pool = ThreadPoolExecutor(max_workers=2)    # answerCallbackQuery

def _safe_run(fn, arg):
    try:
        fn(arg)
    except Exception as e:
        print(f"{getattr(fn, '__name__', 'handler')} error: {e}")

def _db():
    c = sqlite3.connect("bot_database.db", timeout=15)
    try:
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA synchronous=NORMAL")
        c.execute("PRAGMA busy_timeout=15000")
    except Exception:
        pass
    return c
_otp_lock = threading.Lock()
_feed_lock = threading.Lock()
_group_q = queue.Queue()                        # OTP group post queue (user er OTP ke slow kore na)
_dirty = False

# ==========================================
# Configuration
# ==========================================
# ==========================================================
# EKHANE NIJER TOKEN BOSHAN (shudhu "" er majhe likhben)
# BOT_TOKEN : BotFather theke notun token
# ADMIN_ID  : apnar Telegram numeric ID (sonkhya, "" er majhe)
# INLINE_PANELS : niche panel (voltx / zenex / mk / scarface) er key boshan.
# (ba bot chalu hole Owner Panel > PANELS theke add korun)
# ==========================================================
INLINE_BOT_TOKEN = "9077880566:AAEWuH87fX79rixJWfHfR_00nTz4Ls_-xlQ"
INLINE_ADMIN_ID = "6950168688"
INLINE_OTP_GROUP = "-1003026437592"        # OTP forward group ID (admin panel theke change korle seta-i thakbe)
INLINE_OTP_LINK = "https://t.me/likerhubBD"   # forwarded OTP er inline button link
INLINE_BOT_NAME = "VIRTUAL NUMBER V5 BOT"  # welcome message er upore bot er naam hishebe dekhabe (nijer naam likhun)
CURRENCY = " TK"  # OTP message e balance er pashe (jemon " TK" ba "$")
INLINE_PANELS = [
    # Dorkar moto # tule key boshan. Ek panel e ekadhik key thakle alada line e din.
    {"type": "voltx", "key": "MMGIC0Q31M9"},
    {"type": "zenex", "key": "ZNX_S7DY5R6IJ21R2N6M3W4GAFFV"},
    {"type": "mk", "key": "a8caeac56b8895f24cf1f9f019062ec21be24cd7ef6407dd7c4508256d0f2419"},
    {"type": "scarface", "key": "sk_VaPpifM"},
    {"type": "axnumber", "key": "a0bcca6f6171b0d69a752ca26260ba19", "base": "https://axnumberserver.shop/number/api"},
]

# Firebase key (base64). Hosting reset hole-o Firebase connect thakbe. Khali rakhle FIREBASE_JSON env / firebase_key.json use hobe.
INLINE_FIREBASE_B64 = "ewogICJ0eXBlIjogInNlcnZpY2VfYWNjb3VudCIsCiAgInByb2plY3RfaWQiOiAidmlydHVhbG51bWJlcmJvdC01ZWZlYyIsCiAgInByaXZhdGVfa2V5X2lkIjogImM2MTQ1OTFiNmU0ODIyNmIzNmVlYTRhMzdlOTNhYjQ3MTI4OWMxZmEiLAogICJwcml2YXRlX2tleSI6ICItLS0tLUJFR0lOIFBSSVZBVEUgS0VZLS0tLS1cbk1JSUV2Z0lCQURBTkJna3Foa2lHOXcwQkFRRUZBQVNDQktnd2dnU2tBZ0VBQW9JQkFRQ3V6SURkMGtQc1BNalpcbm9UMTBoUVBJNkdSUk9wVVZpUzNsalZwUHM2OGNSbWdlRWgvMjg5b2xDN0ZnSGNrdDcvSmtzV29jWW5vbG5ZQ0VcbmtWVXQ5U0tZQXVFWFBmSUswY0hZWGI5VllxcVk1TGtCRGpUNWVoSnBiNkJvOHgwQzdCbVhQK1NLTHMwMURGVWtcbkt4YlFpdTV0L0VqNWQyOEhjYUtBOTdzMEdHNFIvcXlMTHFmaEc2aUdURGxoaGxjVEl4YmI0b0VBUTRMeHN5WnRcbkRSVlZZSTdYM2ZBOHQ3dzVsb2duTTREMkcyby8zZkRxa0JFTkxEdGx1ZjFtV0trY1FGWkhUcUFZanhkZ2tHTEZcbnRUbStaV2Y1eStNU0h0alRFRVE4bHgyUk9DSUFlNlZlc293NUhkUUVkSFJuWWhLOWhsbXh3ejllVlFiUXVlM01cbnc2N0hEWUEzQWdNQkFBRUNnZ0VBRWZacDk3YmlkcVdqR05vbm1wQmdzZHRQdm02QUMzL1dwajdwc2tSZ3U2TWJcblBVYUNOUS9IWEZuZ2x3NmpNZGxLZ01FZjM3TFpvb0ZBOGw2TThQVnBOMU1mRm1oWWl5RnJBM1QreUhqUExIbTBcbm1VQ0FmbktRN3lJaXl5WWwxbVcwd05vMnFMYzVMSTVoTnNwR3hKVENVNjNDbDFXSCtnS0V2eTYxOU1YZDZjaWxcbkVpR0xvR20wMktBQkdGdDBsT1FTcmFMdXFQUGlkQnFtTjdaMzQyVitkNnBBU3Z2a1RmVU9mYnNVT3hOdG1KZldcbnkxZUk3bDRSL0gvQTZ5MVBCR3JmUEdUdVVoY2FWVjVTV2JrNVo2blRwQWdXU2tzU3FrVDhydHJZQWE0M045ZmlcbitzQ3g0QXJJMHdNQ1ZzRTNOWjlxS3VwQjg3VWdYSjdDc283M3hZTGNBUUtCZ1FEandUNlpENWdTeEFGNytkYmVcbjJZNWJ4aURCaFN1dElrVlhPYTF1LzFUaCtrbVlsOVhSSURvRHVpTGFSSjIxWjVGd3pxN2ZiNEh5dnEwR1p2YW9cblIrWmRwN2dBT0o1T0ozZmQwQzZBQlRSSnZ3MXFQa2xkdy91UWdJTlM3ckJ4MVl0ODlkUDQyaW1sQU9VaU1tYThcbjZqcWxMaFR1bmp2R1JSck1OUWk0N1djNnR3S0JnUURFZWdNekwyRUZvUS91enFjRlF6eVBCdkprZFY3ZFhNcnRcblhtQ2d2YVBPT0xzZDBZYjRKOXNPUjMvNlZ2dnVyR2RJeTA1MHY5QVVjK1ZnMEZDakRRdHMrQVlnRnVDbkdHNVdcbklGR2tqZ29FYVc3Mm9qYk9icUd4QVBrNTZqWjFzOTMwNnE1YUxDVDFYcVRDWngvTmxUWHJYY0Q4Q1BjVzBVc2ZcbjY3TVJESHhtZ1FLQmdRQ0RpSUkzY1hzWk0xdk1Gc0VTV01EUG5jQWpJMTdURVp6TVFFSTZmWG12UEpZdWExb1BcbitiV25tMk12ZlRzN25nR3dEWjJPNnQ0NHJBaFBUejJhZUZQQnVQQWFLSmk4ZUN6UXpMOWVMaU5CaC9ZZWFyU0NcblU0SkF0UWVpNkxpOE5XRG1uUzU3Wkx0eVVPOEQ3ZW5KcHRpUnR1aGQyc0tZd2lZMDAxZ2pQUEJHUndLQmdRREJcbkFVYkJja3B4MkMwcG56RnROd1ozVGhDdzVLZUM5dE9WWi8rdUIzeXhhUU5QSUhQZ3RHNDQwYjRETW8yYmdScVlcbjVMYTJjM0s1bEx3QVpjTEEyV0NlOCtvNGZhREVKSGpHL0VxWFJyektaclFOYlg0L1BXaHkwNHovK25iekd2VHZcbjBkWGlXTGtabkpabkxoeU12SVhTSnpBYnBjYnNVRDduSlllck9NTy9nUUtCZ0IxVEg4VmVZdXk0d2lhUDVhMlVcblpMdzgxNHpvdUp5TzRSbHVzZkRUcnZXSk1MTm9maGg5WWZFclAvZy9lbXB2TXBKb2psY1p2R2duaElOa3FVVCtcbkE5NWlvU1FTOTNUckw0a0FDS2NmLyt0SmxCY0svaWNBZUF2V1hPSXFiOG1mYXlIczhwTEFuTDBWR3pSbmxML0NcbnVlVTBhZEZOdVl4dGorbEFDVjBzbUFkbVxuLS0tLS1FTkQgUFJJVkFURSBLRVktLS0tLVxuIiwKICAiY2xpZW50X2VtYWlsIjogImZpcmViYXNlLWFkbWluc2RrLWZic3ZjQHZpcnR1YWxudW1iZXJib3QtNWVmZWMuaWFtLmdzZXJ2aWNlYWNjb3VudC5jb20iLAogICJjbGllbnRfaWQiOiAiMTAyNzQ5MDUyMzc0OTYwNzg1ODUwIiwKICAiYXV0aF91cmkiOiAiaHR0cHM6Ly9hY2NvdW50cy5nb29nbGUuY29tL28vb2F1dGgyL2F1dGgiLAogICJ0b2tlbl91cmkiOiAiaHR0cHM6Ly9vYXV0aDIuZ29vZ2xlYXBpcy5jb20vdG9rZW4iLAogICJhdXRoX3Byb3ZpZGVyX3g1MDlfY2VydF91cmwiOiAiaHR0cHM6Ly93d3cuZ29vZ2xlYXBpcy5jb20vb2F1dGgyL3YxL2NlcnRzIiwKICAiY2xpZW50X3g1MDlfY2VydF91cmwiOiAiaHR0cHM6Ly93d3cuZ29vZ2xlYXBpcy5jb20vcm9ib3QvdjEvbWV0YWRhdGEveDUwOS9maXJlYmFzZS1hZG1pbnNkay1mYnN2YyU0MHZpcnR1YWxudW1iZXJib3QtNWVmZWMuaWFtLmdzZXJ2aWNlYWNjb3VudC5jb20iLAogICJ1bml2ZXJzZV9kb21haW4iOiAiZ29vZ2xlYXBpcy5jb20iCn0K"

def _load_cfg():
    cfg = {k: v for k, v in (('BOT_TOKEN', INLINE_BOT_TOKEN), ('ADMIN_ID', INLINE_ADMIN_ID)) if v}
    cfg["PANELS"] = list(INLINE_PANELS)
    cfg["BOT_NAME"] = INLINE_BOT_NAME
    if os.path.exists("config.json"):
        try:
            with open("config.json", "r", encoding="utf-8") as f:
                cfg.update(json.load(f))
        except Exception as e:
            print(f"config.json read error: {e}")
    for k in ("BOT_TOKEN", "ADMIN_ID"):
        if os.environ.get(k):
            cfg[k] = os.environ[k]
    missing = [k for k in ("BOT_TOKEN", "ADMIN_ID") if not cfg.get(k)]
    if missing:
        raise SystemExit(f"ERROR: {missing} khali. bot.py er opore INLINE_BOT_TOKEN ar INLINE_ADMIN_ID e apnar token ar Telegram ID boshan, tarpor abar Deploy korun.")
    try:
        cfg["ADMIN_ID"] = int(str(cfg["ADMIN_ID"]).strip())
    except ValueError:
        raise SystemExit("ERROR: INLINE_ADMIN_ID shudhu sonkhya (number) hote hobe, jemon \"123456789\".")
    cfg["BOT_TOKEN"] = str(cfg["BOT_TOKEN"]).strip()
    return cfg

CFG = _load_cfg()
BOT_TOKEN = CFG["BOT_TOKEN"]
ADMIN_ID = CFG["ADMIN_ID"]
BOT_NAME = str(CFG.get("BOT_NAME") or "NUMBER BOT")
BASE_URL = f"https://api.telegram.org/bot{BOT_TOKEN}/"
BOT_USERNAME = ""


# Global states
current_db_mode = "sqlite"
db_firebase = None 
waiting_for_firebase = False
user_states = {}

# User & Cooldown States
user_cache = {} 
user_active_sessions = {} # format: {"number": user_id}
user_cooldowns = {} 

# Voltx Auto System States
voltx_auto_mode = True 
panels = []  # [{"name","type","key","enabled"}]
panel_pending = {}  # MK: request_id -> {"number","uid","exp"}
force_join_status = False
force_join_channels = []

# OTP Forwarding States
otp_forward_groups = []
otp_button_link = "https://t.me/your_default_bot"
recent_success_otps = set()

voltx_dynamic_data = {} 
recent_traffic = []
daily_stats = {"date": "", "numbers": 0, "otps": 0} # 🌟 Daily Stats Tracker
daily_user_otps = {"date": "", "users": {}}

# 🌟 Caching Variables for Rocket Speed!
cached_services_kb = {}   # view("auto" ba panel name) -> keyboard
user_panel_choice = {}    # user_id -> panel name (khali = AUTO)
cached_countries_kb = {}
cached_leaderboard_text = ""

def flag_to_iso(flag_emoji, fallback=""):
    """🇰🇭 -> KH (flag emoji = 2 regional indicator letters)"""
    letters = "".join(chr(ord(c) - 0x1F1E6 + 65) for c in str(flag_emoji) if 0x1F1E6 <= ord(c) <= 0x1F1FF)
    return letters if len(letters) == 2 else fallback

COLOR_LABELS = {"primary": "🔵 BLUE", "success": "🟢 GREEN", "danger": "🔴 RED", "default": "⚪ GREY", "mixed": "🌈 MIXED"}
COLOR_KINDS = {"service": "SERVICE BUTTONS", "country": "COUNTRY BUTTONS"}      # size menu er jonno

# Kon button er original (default) colour ki
DEFAULT_STYLE = {
    "mm_get": "danger", "mm_custom": "primary", "mm_profile": "primary", "mm_wallet": "success",
    "mm_traffic": "success", "mm_2fa": "primary", "mm_owner": "success",
    "service": "mixed", "country": "mixed", "panel": "primary", "refresh": "primary", "close": "danger", "back": "danger",
    "numbers": "primary", "remove_cc": "danger", "change": "danger", "otp_group": "success",
    "otp_code": "primary", "grp_channel": "primary", "grp_numbot": "success",
    "tfa_copy": "success", "tfa_refresh": "primary", "tfa_new": "danger", "tfa_close": "danger",
}
KIND_TITLES = {
    "mm_get": "GET NUMBER", "mm_custom": "CUSTOM RANGE", "mm_profile": "PROFILE", "mm_wallet": "WALLET",
    "mm_traffic": "TRAFFIC", "mm_2fa": "2FA ONLINE", "mm_owner": "OWNER PANEL",
    "service": "SERVICE BUTTONS", "country": "COUNTRY BUTTONS", "panel": "PANEL SELECTOR (AUTO/VOLTX..)",
    "refresh": "REFRESH", "close": "CLOSE", "back": "BACK",
    "numbers": "NUMBER (copy) BUTTONS", "remove_cc": "REMOVE / ADD CC", "change": "CHANGE NUMBER", "otp_group": "OTP GROUP",
    "otp_code": "OTP CODE (copy) BUTTON", "grp_channel": "GROUP POST: MAIN CHANNEL", "grp_numbot": "GROUP POST: NUMBER BOT",
    "tfa_copy": "2FA: CLICK TO COPY", "tfa_refresh": "2FA: REFRESH", "tfa_new": "2FA: NEW CODE", "tfa_close": "2FA: CLOSE",
}
COLOR_GROUPS = {
    "main": ("MAIN MENU (niche er button)", ["mm_get", "mm_custom", "mm_profile", "mm_wallet", "mm_traffic", "mm_2fa", "mm_owner"]),
    "menu": ("SERVICE / COUNTRY MENU", ["service", "country", "panel", "refresh", "close", "back"]),
    "numb": ("NUMBER MESSAGE (number gulo)", ["numbers", "remove_cc", "change", "otp_group"]),
    "othr": ("OTP / GROUP POST / 2FA", ["otp_code", "grp_channel", "grp_numbot", "tfa_copy", "tfa_refresh", "tfa_new", "tfa_close"]),
}
MIXABLE = {"service", "country", "numbers"}

SIZE_NAMES = {1: "BIG", 2: "MEDIUM", 3: "SMALL", 4: "TINY"}
_DEFAULT_COLS = {"service": 2, "country": 1}

def _cols(kind):
    """Ek row e koyta button (side by side). 1=boro, 4=sobcheye choto."""
    try:
        n = int(bot_settings.get(f"btn_cols_{kind}", _DEFAULT_COLS[kind]))
    except Exception:
        n = _DEFAULT_COLS[kind]
    return max(1, min(4, n))

def _btn_style(kind, idx):
    """Admin je colour select korechhe: primary(blue) / success(green) / danger(red) / default(grey, style nai) / mixed(blue-green-red ghure)."""
    v = bot_settings.get(f"btn_color_{kind}") or DEFAULT_STYLE.get(kind, "primary")   # "" / nai = original default
    if v == "default":
        return None
    if v in ("primary", "success", "danger"):
        return v
    return ("primary", "success", "danger")[idx % 3]

def _with_style(b, kind, idx=0):
    st = _btn_style(kind, idx)
    if st: b["style"] = st
    else: b.pop("style", None)
    return b

def _force_menu_rebuild():
    """Colour bodlale sathe sathe menu notun colour e (10s opekkha kora lage na)."""
    global cached_services_kb, cached_countries_kb
    try:
        new_s, new_c = {}, {}
        for v in ["auto"] + [p["name"] for p in list(panels) if p.get("enabled", True)]:
            kb, cm = _build_menu_view(v)
            if kb:
                new_s[v] = kb; new_c[v] = cm
        if new_s:
            cached_services_kb, cached_countries_kb = new_s, new_c
    except Exception as e:
        print(f"menu rebuild error: {e}")

def _build_menu_view(view):
    """view = "auto" (sob panel mile, besi OTP age) ba kono ekta panel er name."""
    svcs = []
    for sid, s_data in list(voltx_dynamic_data.items()):
        rg = {}
        for r, rd in list(s_data["ranges"].items()):
            _raw_ph = rd.get("ph") or {}
            ph = _raw_ph
            if view == "auto":
                if not _raw_ph:
                    rg[r] = rd["hits"]
                elif len(ph) == len(_raw_ph):
                    rg[r] = rd["hits"]
                elif ph:
                    rg[r] = sum(ph.values())          # panel er hit
            else:
                if view in ph:
                    rg[r] = ph[view]
        if rg:
            svcs.append((sid, s_data["emoji_id"], rg, sum(rg.values())))
    _allow = {str(a).lower() for a in (bot_settings.get("allowed_services") or [])}
    svcs = [x for x in svcs if (not _allow or str(x[0]).lower() in _allow)]   # admin je service select korechhe shudhu seigulo
    svcs = [x for x in svcs if str(x[0]).lower() != "other"]            # "Other" menu te dekhabe na
    top_services = sorted(svcs, key=lambda x: x[3], reverse=True)[:30]   # Sob service (besi OTP age)
    if not top_services:
        return None, {}

    srv_kb = {"inline_keyboard": []}
    row = []; styles = ["primary", "success", "danger"]; style_idx = 0
    for sid, emoji_id, rg, hits in top_services:
        safe_sid = html.escape(str(sid))
        _b = {"text": safe_sid, "callback_data": f"srv_{safe_sid[:15]}", "icon_custom_emoji_id": emoji_id}
        _st = _btn_style("service", style_idx)
        if _st: _b["style"] = _st
        row.append(_b)
        style_idx += 1
        if len(row) >= _cols("service"): srv_kb["inline_keyboard"].append(row); row = []
    if row: srv_kb["inline_keyboard"].append(row)
    srv_kb["inline_keyboard"].append([
        _with_style({"text": "REFRESH", "callback_data": "back_to_services", "icon_custom_emoji_id": "5352694861990501856"}, "refresh"),
        _with_style({"text": "CLOSE", "callback_data": "close_panel", "icon_custom_emoji_id": "5438541186539232243"}, "close")])

    cnt_map = {}
    for sid, emoji_id, rg, hits in top_services:
        safe_sid_short = html.escape(str(sid))[:15]
        country_map = {}
        for r, r_hits in rg.items():
            clean_r = str(r).replace("X", "")
            if not re.match(r'^\d+$', clean_r): continue
            c_code, c_name = get_country_info(clean_r)
            if c_code not in country_map: country_map[c_code] = {"name": c_name, "hits": 0}
            country_map[c_code]["hits"] += r_hits
            _ph = ((voltx_dynamic_data.get(sid) or {}).get("ranges", {}).get(r) or {}).get("ph") or {}
            _cp = country_map[c_code].setdefault("ph", {})
            for _pn, _pv in _ph.items():
                _cp[_pn] = _cp.get(_pn, 0) + _pv
        # sob cheye beshi OTP hit wala country shobar upore
        def _vis(item, view=view):
            _c, _d = item
            _ph = _d.get("ph") or {}
            if view != "auto":
                return not panel_country_blocked(view, _c)
            return (not _ph) or any(not panel_country_blocked(k, _c) for k in _ph)
        top_countries = [it for it in sorted(country_map.items(), key=lambda x: x[1]["hits"], reverse=True) if _vis(it)][:20]

        cnt_kb = {"inline_keyboard": []}
        styles_c = ["primary", "success", "danger"]; style_idx_c = 0
        _dsvc = detect_service("", sid)
        rate = get_otp_reward(_dsvc)
        row_c = []
        for c_code, c_data in top_countries:
            _cph = {k: v for k, v in (c_data.get("ph") or {}).items() if not panel_country_blocked(k, c_code)}
            _pn = view if view != "auto" else (max(_cph, key=_cph.get) if _cph else None)
            rate = get_otp_reward(_dsvc, c_code, _pn)
            emoji_char = c_data["name"].split(" ", 1)[0]
            c_plain = c_data["name"].partition(" ")[2] or c_data["name"]     # full country name (flag chhara)
            _nc = _cols("country")
            if _nc == 1:   label = f"{c_plain} ({c_code}) · {rate:.2f} TK"     # Morocco (212) · 0.30 TK
            elif _nc == 2: label = f"{c_plain} ({c_code}) · {rate:.2f}"        # Morocco (212) · 0.30
            else:          label = f"{c_plain} ({c_code})"                      # Morocco (212)  (choto button e jaiga kom)
            bolt = " ⚡" if (c_data["hits"] > 0 and _nc <= 2) else ""
            if emoji_char in GLOBAL_BODY_EMOJIS:
                btn = {"text": f"{label}{bolt}", "icon_custom_emoji_id": GLOBAL_BODY_EMOJIS[emoji_char]}
            else:
                btn = {"text": f"{emoji_char} {label}{bolt}"}
            btn["callback_data"] = f"cc_{safe_sid_short}_{c_code}"
            _st = _btn_style("country", style_idx_c)
            if _st: btn["style"] = _st
            style_idx_c += 1
            row_c.append(btn)
            if len(row_c) >= _nc:
                cnt_kb["inline_keyboard"].append(row_c); row_c = []
        if row_c: cnt_kb["inline_keyboard"].append(row_c)
        cnt_kb["inline_keyboard"].append([
            _with_style({"text": "REFRESH", "callback_data": f"srv_{safe_sid_short}", "icon_custom_emoji_id": "5352694861990501856"}, "refresh"),
            _with_style({"text": "BACK", "callback_data": "back_to_services", "icon_custom_emoji_id": "5438541186539232243"}, "back"),
        ])
        cnt_map[safe_sid_short] = cnt_kb
    return srv_kb, cnt_map

_menu_sig = [None]

def auto_cache_menu_thread():
    global cached_services_kb, cached_countries_kb, voltx_auto_mode, voltx_dynamic_data
    while True:
        try:
            if voltx_auto_mode and voltx_dynamic_data:
                sig = hash((
                    tuple(sorted((sid, tuple(sorted((r, rd["hits"], tuple(sorted((rd.get("ph") or {}).items()))) for r, rd in list(sd["ranges"].items()))))
                                 for sid, sd in list(voltx_dynamic_data.items()))),
                    tuple(p["name"] for p in list(panels) if p.get("enabled", True)),
                    tuple(str(a) for a in (bot_settings.get("allowed_services") or [])),
                    json.dumps(bot_settings.get("otp_country_rates") or {}, sort_keys=True),
                    json.dumps(bot_settings.get("otp_service_rates") or {}, sort_keys=True),
                    json.dumps(bot_settings.get("panel_country_rates") or {}, sort_keys=True),
                    str(bot_settings.get("otp_default_rate")),
                    json.dumps({k: v for k, v in bot_settings.items() if k.startswith("btn_color_") or k.startswith("btn_cols_")}, sort_keys=True),
                ))
                if sig != _menu_sig[0] or not cached_services_kb:
                    views = ["auto"] + [p["name"] for p in list(panels) if p.get("enabled", True)]
                    new_s, new_c = {}, {}
                    for v in views:
                        kb, cm = _build_menu_view(v)
                        if kb:
                            new_s[v] = kb
                            new_c[v] = cm
                    cached_services_kb = new_s
                    cached_countries_kb = new_c
                    _menu_sig[0] = sig

            # RAM cap: baro cache gulo purano hole porishkar
            if len(user_cache) > 1500:
                for k in list(user_cache)[:750]:
                    user_cache.pop(k, None)
            if len(user_cooldowns) > 1500: user_cooldowns.clear()
            if len(fj_cache) > 1500: fj_cache.clear()
            if len(user_panel_choice) > 1500: user_panel_choice.clear()

            # --- 🌟 Leaderboard Caching ---
            global cached_leaderboard_text, daily_user_otps
            today = time.strftime("%Y-%m-%d")
            if daily_user_otps.get("date") != today:
                daily_user_otps["date"] = today
                daily_user_otps["users"] = {}
                
            top_users = sorted(daily_user_otps["users"].items(), key=lambda x: x[1], reverse=True)[:5]
            lb_msg = "<blockquote><tg-emoji emoji-id=\"5240021484516185513\">🏆</tg-emoji> <b>𝗧𝗢𝗣 𝟱 𝗟𝗘𝗔𝗗𝗘𝗥𝗕𝗢𝗔𝗥𝗗 (TODAY)</b></blockquote>\n━━━━━━━━━━━━━━━━━\n"
            emoji_map = [("1️⃣", "5238176680098440792"), ("2️⃣", "5237806896299157399"), ("3️⃣", "5239965456667812809"), ("4️⃣", "5237911487342751418"), ("5️⃣", "5240278297790686165")]
            
            if not top_users: 
                lb_msg += "<i>No OTPs received today.</i>\n"
            else:
                for idx, (uid_str, otp_count) in enumerate(top_users):
                    u_data = get_user(int(uid_str))
                    fname = u_data["first_name"] if u_data else "User"
                    emoji_char, emoji_id = emoji_map[idx]
                    lb_msg += f"<blockquote><tg-emoji emoji-id=\"{emoji_id}\">{emoji_char}</tg-emoji> <a href='tg://user?id={uid_str}'>{html.escape(str(fname))}</a> - {otp_count} OTP</blockquote>\n"
            lb_msg += "━━━━━━━━━━━━━━━━━"
            cached_leaderboard_text = lb_msg
            
        except Exception as e:
            pass
        time.sleep(10) # CPU kom tai 10 sec por por check (data bodlale-i menu rebuild hoy)

# Admin Settings (DXA Control)
bot_settings = {
    "withdraw_on": True,
    "min_withdraw": 10.0,
    "support_link": "",
    "w_group": "",
    "auto_br_on": False,
    "auto_br_interval": 60,
    "cooldown": 5, # Default 5 seconds
    "num_req": 1, # Default 1 number per request
    "w_methods": ["bKash", "Nagad"],
    "otp_default_rate": 0.5,
    "otp_service_rates": {},
    "otp_country_rates": {},   # {"261": 0.5, "39": 0.2}  country code -> rate
    "main_channel_link": "",
    "user_panel_select": False,
    "allowed_services": []   # khali = sob service dekhabe; naile shudhu ei service gulo
}

BOT_DATA_FILE = "bot_data.json"
USERS_LIST_FILE = "users_list.json"

# ==========================================
# Helper: Get Active Voltx Key & Rates
# ==========================================

def panel_country_blocked(panel, country_code):
    """Ei panel e ei country er rate 0 (ba kom) set kora thakle True -> menu te lukano, number-o dibe na."""
    pr = (bot_settings.get("panel_country_rates") or {}).get(panel) or {}
    if not pr or not country_code:
        return False
    cc0 = str(country_code).lstrip("+")
    for cc in (cc0, get_country_info(cc0)[0]):
        if cc in pr:
            try: return float(pr[cc]) <= 0
            except Exception: return False
    return False

def get_otp_reward(service_name, country_code=None, panel=None):
    """Priority: panel+country rate > country rate > service rate > default rate"""
    if country_code and panel:
        pr = (bot_settings.get("panel_country_rates") or {}).get(panel) or {}
        if pr:
            cc0 = str(country_code).lstrip("+")
            for cc in (cc0, get_country_info(cc0)[0]):
                if cc in pr:
                    try: return float(pr[cc])
                    except Exception: pass
    if country_code:
        crates = bot_settings.get("otp_country_rates") or {}
        cc = str(country_code).lstrip("+")
        if cc in crates:
            try: return float(crates[cc])
            except Exception: pass
    rates = bot_settings.get("otp_service_rates", {})
    val = rates.get(service_name, bot_settings.get("otp_default_rate", 0.5))
    return float(val)

def find_country_code(text):
    """'Madagascar' / 'mada' / '261' / '+261' -> ('261', '🇲🇬 Madagascar') ba None"""
    t = str(text).strip().lstrip("+").lower()
    if not t: return None
    if t.isdigit():
        return (t, COUNTRY_CODES[t]) if t in COUNTRY_CODES else None
    exact, partial = None, None
    for code, name in COUNTRY_CODES.items():
        plain = name.split(" ", 1)[-1].lower()
        if plain == t: exact = (code, name); break
        if t in plain and partial is None: partial = (code, name)
    return exact or partial

# ==========================================
# Editable Texts (Owner Panel > EDIT TEXTS)
# ==========================================
TEXT_DEFS = {
    "welcome": {
        "title": "WELCOME MESSAGE",
        "vars": ["name"],
        "sample": {"name": "Rahim"},
        "default": (
            "<blockquote>𝗩𝗜𝗥𝗧𝗨𝗔𝗟 𝗡𝗨𝗠𝗕𝗘𝗥 𝗕𝗢𝗧\n"
            "✨ Premium Number &amp; OTP Service</blockquote>\n\n"
            "<blockquote>👋 <b>WELCOME, {name}!</b>\n"
            "🔹 Fast, simple and fully automated\n"
            "🔹 Reliable, designed for smooth use\n"
            "💰 Every OTP = instant earning</blockquote>\n\n"
            "📍 <b>Choose an option below to start</b>"
        ),
    },
    "number": {
        "title": "NUMBER MESSAGE",
        "vars": ["flag", "country", "iso", "code", "service_icon", "service", "price", "minutes"],
        "sample": {"flag": "🇸🇾", "country": "SYRIA", "iso": "SY", "code": "963", "service_icon": "📘", "service": "Facebook", "price": "0.50", "minutes": "15"},
        "default": (
            "{flag} <b>{country}</b> ({iso}) | {service_icon} <b>{service}</b>\n"
            "💎 <b>{price}৳</b> · ⏳ <b>{minutes} Min</b>\n\n"
            "╭───────────────╮\n"
            "│    ⏳ Waiting for OTP...\n"
            "╰───────────────╯"
        ),
    },
    "inbox": {
        "title": "USER OTP MESSAGE",
        "vars": ["number", "reward", "balance", "cur"],
        "sample": {"number": "963931359037", "reward": "0.50", "balance": "2.70", "cur": " TK"},
        "default": (
            '<tg-emoji emoji-id="5337132498965010628">📞</tg-emoji> +{number}\n'
            '<tg-emoji emoji-id="5429612421977253466">💵</tg-emoji> +{reward}{cur}\n'
            '<tg-emoji emoji-id="5190576863226933563">💰</tg-emoji> Balance : {balance}{cur}'
        ),
    },
    "group": {
        "title": "GROUP OTP POST",
        "vars": ["flag", "country", "service_icon", "service", "number", "otp", "sms"],
        "sample": {"bot": "NUMBER BOT", "iso": "SY", "flag": "🇸🇾", "country": "Syria", "service_icon": "📘", "service": "Facebook",
                   "number": "9639****0161", "otp": "976706", "sms": "976706 is your Instagram code"},
        "default": (
            "<b>🚀 OTP RECEIVED 🚀</b>\n\n"
            '<tg-emoji emoji-id="5337132498965010628">📞</tg-emoji> <b>Number:</b> +{number}\n'
            "🌍 <b>Country:</b> {flag} {country}\n"
            "⚙️ <b>Service:</b> {service_icon} {service}\n"
            "🎁 <b>OTP:</b> <code>{otp}</code>\n\n"
            "<blockquote>{sms}</blockquote>"
        ),
    },
}

def get_text_template(key):
    custom = (bot_settings.get("texts") or {}).get(key)
    if custom and custom.strip().upper() in MENU_TEXTS:      # bhul kore menu button er naam save hoye thakle default
        custom = None
    return custom if custom else TEXT_DEFS[key]["default"]

def render_template(tmpl, vals):
    return re.sub(r"\{(\w+)\}", lambda m: str(vals.get(m.group(1), m.group(0))), tmpl)

def get_text(key, **vals):
    """Admin edit kora text thakle seta, na hole default. Placeholder gulo vals diye bose."""
    try:
        return render_template(get_text_template(key), vals)
    except Exception:
        return render_template(TEXT_DEFS[key]["default"], vals)

def entities_to_html(text, entities):
    """Telegram er bold/italic/emoji formatting ke HTML e convert kore (admin text edit er jonno)."""
    u = text.encode("utf-16-le")
    n = len(u) // 2
    tags = {
        "bold": ("<b>", "</b>"), "italic": ("<i>", "</i>"), "underline": ("<u>", "</u>"),
        "strikethrough": ("<s>", "</s>"), "spoiler": ("<tg-spoiler>", "</tg-spoiler>"),
        "code": ("<code>", "</code>"), "pre": ("<pre>", "</pre>"),
        "blockquote": ("<blockquote>", "</blockquote>"),
        "expandable_blockquote": ("<blockquote expandable>", "</blockquote>"),
    }
    opens, closes, bounds = {}, {}, {0, n}
    for idx, e in enumerate(entities or []):
        t = e.get("type")
        if t in tags:
            o, c = tags[t]
        elif t == "text_link" and e.get("url"):
            o, c = f'<a href="{html.escape(e["url"], quote=True)}">', "</a>"
        elif t == "custom_emoji" and e.get("custom_emoji_id"):
            o, c = f'<tg-emoji emoji-id="{e["custom_emoji_id"]}">', "</tg-emoji>"
        else:
            continue
        a = max(0, min(n, e["offset"]))
        b = max(a, min(n, e["offset"] + e["length"]))
        if a == b:
            continue
        opens.setdefault(a, []).append((-(b - a), idx, o))
        closes.setdefault(b, []).append((b - a, -idx, c))
        bounds.update((a, b))
    out = []
    pts = sorted(bounds)
    for i, p in enumerate(pts):
        for _, _, c in sorted(closes.get(p, [])):
            out.append(c)
        for _, _, o in sorted(opens.get(p, [])):
            out.append(o)
        if i + 1 < len(pts):
            seg = u[p * 2:pts[i + 1] * 2].decode("utf-16-le", "ignore")
            out.append(html.escape(seg, quote=False))
    return "".join(out)

def get_edit_texts_keyboard():
    kb = {"inline_keyboard": []}
    for k, d in TEXT_DEFS.items():
        custom = bool((bot_settings.get("texts") or {}).get(k))
        kb["inline_keyboard"].append([{"text": d["title"] + (" ✏️" if custom else ""), "callback_data": f"et_{k}", "style": "primary"}])
    kb["inline_keyboard"].append([{"text": "BACK", "callback_data": "back_to_admin", "icon_custom_emoji_id": "5438541186539232243", "style": "danger"}])
    return kb

EDIT_TEXTS_TITLE = "✏️ <b>EDIT TEXTS</b>\nKon lekha ta change korben? (✏️ = change kora ase)"

def update_daily_stat(key, amount=1):
    global daily_stats
    today = time.strftime("%Y-%m-%d")
    if daily_stats.get("date") != today:
        daily_stats = {"date": today, "numbers": 0, "otps": 0}
    daily_stats[key] = daily_stats.get(key, 0) + amount

# ==========================================
# Local Storage Managers
# ==========================================
def load_local_data():
    global recent_traffic, voltx_dynamic_data, panels, panel_pending, force_join_status, force_join_channels, voltx_auto_mode, otp_forward_groups, otp_button_link, recent_success_otps, bot_settings, user_active_sessions, daily_stats, daily_user_otps
    if os.path.exists(BOT_DATA_FILE):
        try:
            with open(BOT_DATA_FILE, "r") as f:
                data = json.load(f)
                recent_traffic = data.get("recent_traffic", [])
                voltx_dynamic_data = data.get("voltx_dynamic_data", {})
                panels = data.get("panels", [])
                _purge_dead_panels()
                panel_pending = data.get("panel_pending", {})
                    
                force_join_status = data.get("force_join_status", False)
                force_join_channels = data.get("force_join_channels", [])
                voltx_auto_mode = data.get("voltx_auto_mode", True)
                otp_forward_groups = data.get("otp_forward_groups", [])
                otp_button_link = data.get("otp_button_link", "https://t.me/your_default_bot")
                recent_success_otps = set(data.get("recent_success_otps", []))
                
                loaded_settings = data.get("bot_settings", {})
                for k, v in loaded_settings.items(): bot_settings[k] = v
                
                daily_stats = data.get("daily_stats", {"date": "", "numbers": 0, "otps": 0})
                daily_user_otps = data.get("daily_user_otps", {"date": "", "users": {}})
                user_active_sessions = data.get("user_active_sessions", {})
                ext_load(data.get("ext_data"))
        except Exception as e:
            print(f"Error loading local data: {e}")

_save_evt = threading.Event()
_save_started = False
_save_start_lock = threading.Lock()

def save_local_data(sync=False):
    """Default: background e save hoy (button atkay na). sync=True hole sathe sathe save."""
    global _save_started
    if sync:
        return _save_local_data_now()
    with _save_start_lock:
        if not _save_started:
            _save_started = True
            threading.Thread(target=_save_worker, daemon=True).start()
    _save_evt.set()

def _save_worker():
    while True:
        _save_evt.wait()
        time.sleep(1.5)          # onek click ekshathe holeo ekbar-i save (disk write kom)
        _save_evt.clear()
        try: _save_local_data_now()
        except Exception as e: print(f"save worker error: {e}")

def _save_local_data_now():
    global recent_traffic, voltx_dynamic_data, panels, panel_pending, force_join_status, force_join_channels, voltx_auto_mode, otp_forward_groups, otp_button_link, recent_success_otps, bot_settings, user_active_sessions, daily_stats
    try:
        with open(BOT_DATA_FILE + ".tmp", "w") as f:
            json.dump({
                "recent_traffic": recent_traffic, 
                "voltx_dynamic_data": voltx_dynamic_data,
                "panels": panels,
                "panel_pending": panel_pending,
                "force_join_status": force_join_status,
                "force_join_channels": force_join_channels,
                "voltx_auto_mode": voltx_auto_mode,
                "otp_forward_groups": otp_forward_groups,
                "otp_button_link": otp_button_link,
                "recent_success_otps": list(recent_success_otps),
                "bot_settings": bot_settings,
                "user_active_sessions": user_active_sessions,
                "daily_stats": daily_stats,
                "daily_user_otps": daily_user_otps,
                "ext_data": ext_snapshot()
            }, f)
        os.replace(BOT_DATA_FILE + ".tmp", BOT_DATA_FILE)
    except Exception as e:
        print(f"Error saving local data: {e}")
        
    # 🌟 Firebase এ লাইভ আপডেট পাঠানো
    if current_db_mode == "firebase" and db_firebase:
        try:
            db_firebase.collection('settings').document('bot_config').set({
                "bot_settings": bot_settings,
                "force_join_status": force_join_status,
                "force_join_channels": force_join_channels,
                "otp_forward_groups": otp_forward_groups,
                "otp_button_link": otp_button_link,
                "panels": panels,
                "voltx_auto_mode": voltx_auto_mode
            }, merge=True)
        except: pass

# গ্লোবাল ভেরিয়েবলে ইউজার লিস্ট ক্যাশ করে রাখা হলো
cached_user_list = set()

def add_to_broadcast_list(user_id):
    global cached_user_list
    if not cached_user_list and os.path.exists(USERS_LIST_FILE):
        try:
            with open(USERS_LIST_FILE, "r") as f:
                cached_user_list = set(json.load(f))
        except: pass
        
    if user_id not in cached_user_list:
        cached_user_list.add(user_id)
        try:
            with open(USERS_LIST_FILE, "w") as f:
                json.dump(list(cached_user_list), f)
        except: pass

def get_all_user_ids():
    global user_cache
    users = set()
    
    # 🌟 ১. প্রথমে RAM Cache থেকে দ্রুত ইউজার নিবে
    for uid in user_cache.keys():
        users.add(int(uid))
        
    # 🌟 ২. এরপর লোকাল JSON ফাইল থেকে নিবে
    if os.path.exists(USERS_LIST_FILE):
        try:
            with open(USERS_LIST_FILE, "r") as f:
                for u in json.load(f): users.add(int(u))
        except: pass
        
    #RAM সবসময় আপডেটেড থাকে!
    return list(users)

# ==========================================
# Telegram APIs & Force Join Helpers
# ==========================================
def get_bot_info():
    try:
        res = S.get(BASE_URL + "getMe").json()
        if res.get("ok"): return res["result"]["username"]
    except Exception: pass
    return ""

def set_bot_commands():
    commands = [{"command": "start", "description": "Start the bot or refresh menu"}]
    try: S.post(BASE_URL + "setMyCommands", json={"commands": commands})
    except Exception: pass

def send_message(chat_id, text, reply_markup=None, parse_mode="HTML"):
    payload = {"chat_id": chat_id, "text": apply_emojis(text), "parse_mode": parse_mode}
    if reply_markup: payload["reply_markup"] = reply_markup
    for attempt in range(2):
        try:
            r = S.post(BASE_URL + "sendMessage", json=payload).json()
        except Exception:
            return None
        if not r.get("ok") and r.get("error_code") == 429 and attempt == 0:
            time.sleep(min(int((r.get("parameters") or {}).get("retry_after", 1)), 5))
            continue
        return r
    return None

def edit_message(chat_id, message_id, text, reply_markup=None, parse_mode="HTML"):
    payload = {"chat_id": chat_id, "message_id": message_id, "text": apply_emojis(text), "parse_mode": parse_mode}
    if reply_markup: payload["reply_markup"] = reply_markup
    for attempt in range(3):
        try:
            r = S.post(BASE_URL + "editMessageText", json=payload).json()
        except Exception as e:
            print(f"editMessage error: {e}")
            time.sleep(0.3)
            continue
        if r.get("ok"): return
        desc = str(r.get("description", ""))
        if r.get("error_code") == 429:
            time.sleep(min(int((r.get("parameters") or {}).get("retry_after", 1)), 3))
            continue
        if "not modified" not in desc:
            print(f"editMessage failed: {desc}")
        return

def answer_callback_query(callback_query_id, text="", show_alert=False):
    payload = {"callback_query_id": callback_query_id, "text": text, "show_alert": show_alert}
    def _go():
        try: S.post(BASE_URL + "answerCallbackQuery", json=payload)
        except Exception: pass
    _cb_pool.submit(_go)

def delete_message(chat_id, message_id):
    payload = {"chat_id": chat_id, "message_id": message_id}
    S.post(BASE_URL + "deleteMessage", json=payload)

def copy_message(chat_id, from_chat_id, message_id, reply_markup=None):
    payload = {"chat_id": chat_id, "from_chat_id": from_chat_id, "message_id": message_id}
    if reply_markup: payload["reply_markup"] = reply_markup
    try: return S.post(BASE_URL + "copyMessage", json=payload).json()
    except Exception: return None

def get_chat_details(chat_identifier):
    chat_identifier = str(chat_identifier).strip()
    if chat_identifier.startswith("https://t.me/"):
        chat_identifier = "@" + chat_identifier.split("/")[-1]
    elif not chat_identifier.startswith("@") and not chat_identifier.startswith("-100"):
        chat_identifier = "@" + chat_identifier
        
    url = BASE_URL + "getChat"
    res = S.get(url, params={"chat_id": chat_identifier}).json()
    if res.get("ok"):
        chat = res["result"]
        chat_data = {
            "id": chat["id"],
            "username": "@" + chat["username"] if "username" in chat else "",
            "title": chat.get("title", "Private Channel"),
            "invite_link": chat.get("invite_link", "")
        }
        if not chat_data["invite_link"]:
            inv_res = S.post(BASE_URL + "exportChatInviteLink", json={"chat_id": chat["id"]}).json()
            if inv_res.get("ok"):
                chat_data["invite_link"] = inv_res["result"]
        return chat_data
    return None

fj_cache = {}  # user_id -> last verified time (2 min cache, protibar Telegram e check kore delay hoy na)

def is_user_joined(user_id, force=False):
    if not force_join_status or not force_join_channels: return True
    if _is_admin(user_id): return True
    if not force and time.time() - fj_cache.get(user_id, 0) < 120: return True
    
    for ch in force_join_channels:
        try:
            res = S.get(BASE_URL + "getChatMember", params={"chat_id": ch["id"], "user_id": user_id}).json()
            if res.get("ok"):
                status = res["result"]["status"]
                if status in ["left", "kicked"]: return False
            else:
                return False
        except: return False
    fj_cache[user_id] = time.time()
    return True

# ==========================================
# Global Emojis Map
# ==========================================
GLOBAL_BODY_EMOJIS = {
    "➖": "5870818207383686839", "🚫": "5334807341109908955", "😒": "5334763399299506604",
    "🖥": "5334880948259427772", "🌐": "5334590977837403844", "🌟": "5337102391244263212",
    "🕓": "5336983442125001376", "⌛": "5337172996211648018", "💬": "5337302974806922068",
    "🔐": "5337255927735163754", "🍏": "5337132498965010628", "❔": "5336850036145823599",
    "⚠️": "5336944168944047463", "🔥": "5337267511261960341", "💸": "5429612421977253466",
    "🥚": "5348390922507817684", "👨‍⚖": "5334763399299506604", "🐁": "5348494358205207761",
    "🧻": "5348486915026884464", "⚗": "5346311574221000149", "🛴": "5348075478634766440",
    "📊": "5353032893096567467", "🔢": "5226929552319594190", "👤": "5352861489541714456",
    "📁": "5352721946054268944", "🚀": "5352597830089347330", "💎": "5352838545826420397",
    "📍": "5352922460897452503", "👋": "5353027129250453493", "✅": "5352694861990501856",
    "1️⃣": "5352651766288652742", "2️⃣": "5355186458418257716", "3️⃣": "5352867219028091093",
    "4️⃣": "5352566657216714037", "5️⃣": "5353086880835474989", "6️⃣": "5354859211975071385",
    "7️⃣": "5352859127309707652", "8️⃣": "5352957533600389988", "9️⃣": "5353060913463204207",
    "🔤": "5352727417842606016", "📣": "5352980533150259581", "📤": "5353001161878182134",
    "✨": "5352552689983067014", "🔹": "5352638632278660622", "🎙": "5355102594886833928",
    "💴": "5352985330628730418", "📅": "5352585194295564660", "📴": "5352974971167611327",
    "✏️": "5395444784611480792", "📱": "5337132498965010628", "🔗": "5420517437885943844",
    "❌": "5420130255174145507", "⚙️": "5420155432272438703", "🫂": "5420145051336485498",
    "➕": "5420323438508155202", "🗑": "5422557736330106570", "🎁": "5420396762189831222",
    "➤": "5420618897898381296", "🏢": "5420156334215565595", "💳": "5190899075968441286",
    "📝": "5192739271886282680", "🛡": "5190447043545438788", "🤝": "5192805934073685937",
    "💰": "5190576863226933563", "👀": "5190645917711114179", "🕹": "5193100774988617665",
    "🟢": "5192812028632274956", "🧪": "5190781475468915802", "🎨": "5190751148704833975",
    "📂": "5257969839313526622", "🌍": "5780471598922337683", "📌": "5318986077455795572",
    "📢": "5789428375261023681", "🆔": "5226929552319594190", "📈": "5352877703043258544",
    "🔔": "5352980533150259581", "🏦": "5429612421977253466", "🧾": "5192739271886282680",
    "👨‍⚖️": "5334763399299506604", "🔍": "5463352748751753567", "🔑": "5197288647275071607",
    "🏆": "5240021484516185513", "🚦": "5429571662737611814", "👥": "5420145051336485498", 
    "🎯": "5352922460897452503", "📶": "5429353834881261942", "⏳": "5337172996211648018", 
    "🔸": "5429576112323732785", "🎉": "5420396762189831222", "💵": "5429612421977253466", 
    "👑": "5352838545826420397", "↳": "5420618897898381296",
    "🇺🇸": "5913463998522592692", "🇺🇦": "5911406692007941050", "🇵🇱": "5913550391789752571",
    "🇰🇿": "5913724621433082323", "🇨🇳": "5913779335021466780", "🇦🇿": "5911197578640233518",
    "🇪🇺": "5911106310585193018", "🇦🇲": "5913272455866093666", "🇷🇺": "5913274246867456342",
    "🇺🇿": "5911051846104912282", "🇩🇪": "5911096835887337583", "🇯🇵": "5913293711659241040",
    "🇹🇷": "5910995113881901195", "🇧🇾": "5911011185649521599", "🇬🇧": "5913443365499703513",
    "🇮🇳": "5913754823643107921", "🇧🇷": "5911148568768418614", "🇿🇲": "5913564754160389778",
    "🇾🇪": "5913346492512341993", "🏴󠁧󠁢󠁷󠁬󠁳󠁿": "5911297801702084799", "🇻🇳": "5913428887164949581",
    "🇻🇦": "5911211932420938860", "🇻🇺": "5913511535220625585", "🇺🇾": "5913623088406204470",
    "🇦🇪": "5913726554168365343", "🇺🇬": "5913488939397681980", "🇹🇲": "5913315521503170180",
    "🇹🇳": "5911332947419468671", "🇹🇹": "5911228635548750294", "🇹🇬": "5913423260757790970",
    "🇹🇭": "5913617968805187987", "🇹🇿": "5911418949844603556", "🇹🇯": "5911287639809463107",
    "🇨🇭": "5913271227505448072", "🇸🇪": "5911156510162949403", "🇸🇿": "5913374525763883286",
    "🇸🇷": "5913275539652611719", "🇸🇩": "5911387497799094470", "🇪🇸": "5911193287967904547",
    "🇱🇰": "5911293163137406640", "🇸🇸": "5911406262511211744", "🇿🇦": "5911203119148044594",
    "🇸🇴": "5911397852965244436", "🇸🇧": "5911482712929080608", "🇸🇮": "5913431983836368644",
    "🇸🇰": "5913751666842145020", "🇸🇬": "5911531460808051849", "🇸🇱": "5911210450657218661",
    "🇸🇨": "5911185183364616913", "🇷🇸": "5913592598433369871", "🇸🇳": "5910995302860461643",
    "🏴󠁧󠁢󠁳󠁣󠁴󠁿": "5911460091336331851", "🇸🇹": "5913574331937462345", "🇸🇲": "5913587968458625465",
    "🇼🇸": "5913325971158602854", "🇰🇳": "5913691898077253637", "🇻🇨": "5911318941531116255",
    "🇱🇨": "5911243659344351824", "🇵🇸": "5913684768431541668", "🇷🇼": "5911455229433352234",
    "🇷🇴": "5913460373570195273", "🇶🇦": "5911260864983339619", "🇵🇷": "5911504350974317480",
    "🇵🇹": "5911023653939581472", "🇵🇭": "5911268638874145162", "🇵🇪": "5911207993935925780",
    "🇵🇾": "5911014265141072316", "🇵🇬": "5911107251183030903", "🇵🇦": "5913428968769327174",
    "🇵🇼": "5911283903187915549", "🇵🇰": "5913705895375672082", "🇴🇲": "5913570801474343473",
    "🇳🇴": "5913617397574537046", "🇳🇬": "5911143844304393105", "🇳🇪": "5911270086278124251",
    "🇳🇿": "5913640044937089340", "🇳🇱": "5913367645226275100", "🇳🇵": "5913496520014958723",
    "🇳🇦": "5911108535378252443", "🇲🇿": "5911333419865871464", "🇲🇦": "5911482111633658301",
    "🇲🇪": "5913239436157522151", "🇲🇳": "5911041383564580038", "🇲🇨": "5911245347266500057",
    "🇲🇩": "5913456847402045950", "🇲🇻": "5913501399097806832", "🇲🇱": "5911305266355245916",
    "🇲🇹": "5911023714069123567", "🇧🇲": "5913680005312811090", "🇲🇶": "5911378005921370347",
    "🇲🇭": "5913235935759175692", "🇲🇺": "5913291113204027321", "🇲🇽": "5913687302462246518",
    "🇫🇲": "5911271104185373336", "🇲🇾": "5913654360063087453", "🇰🇪": "5911154710571651231",
    "🇲🇬": "5913766918271012920", "🇲🇰": "5913394029210374721", "🇱🇺": "5913390842344640293",
    "🇱🇹": "5911172315642597775", "🇱🇮": "5911166650580734660", "🇱🇾": "5911236989260140996",
    "🇱🇷": "5913324167272337727", "🇰🇮": "5911294443037660118", "🇽🇰": "5911433681582429010",
    "🇰🇼": "5913290705182134003", "🇰🇬": "5911202161370337549", "🇱🇦": "5913718526874489279",
    "🇱🇻": "5913738489882480243", "🇱🇧": "5911504273664905447", "🇱🇸": "5911059881988723711",
    "🇮🇩": "5913479361620611038", "🇮🇷": "5911308891307643032", "🇮🇶": "5911382442622587735",
    "🇮🇪": "5913440715504881532", "🇮🇱": "5911471936856134692", "🇮🇹": "5913688444923547525",
    "🇯🇲": "5913232280742006526", "🇯🇴": "5913234136167878475", "🇮🇸": "5911047899029967246",
    "🇭🇺": "5913767635530551104", "🇭🇳": "5911406889576436289", "🇭🇹": "5913459789454643194",
    "🇬🇾": "5913579412883771480", "🇬🇼": "5911398694778836149", "🇬🇳": "5913471858312744319",
    "🇬🇹": "5913324858762072330", "🇬🇩": "5913228063084121946", "🇬🇷": "5911210399117611448",
    "🇬🇭": "5913391155877252952", "🇬🇪": "5913434771270144023", "🇬🇲": "5913657267755945883",
    "🇬🇦": "5911037896051137264", "🇫🇷": "5913605586414473124", "🇫🇮": "5911041344909873378",
    "🇫🇯": "5911393832875856716", "🇪🇹": "5911078333168227043", "🇩🇴": "5911152099231536123",
    "🇹🇱": "5911141915864076479", "🇪🇨": "5911273865849347408", "🇪🇬": "5913694831539916769",
    "🇸🇻": "5913238624408703010", "🏴󠁧󠁢󠁥󠁮󠁧󠁿": "5913475719488344315", "🇪🇪": "5910986042910969906",
    "🇩🇲": "5911377121158107430", "🇩🇯": "5911407709915190157", "🇩🇰": "5911206009661034712",
    "🇨🇾": "5911023550860366409", "🇭🇷": "5913692684056269311", "🇨🇷": "5911261745451635030",
    "🇨🇬": "5911338788574990168", "🇨🇩": "5913770362834783827", "🇰🇲": "5911338582416560604",
    "🇰🇭": "5913699998385573485", "🇨🇲": "5911172109484167745", "🇨🇦": "5913623736946265914",
    "🇨🇻": "5913571501554012193", "🇨🇫": "5913443245240619222", "🇹🇩": "5913299849167507310",
    "🇨🇿": "5911198691036764307", "🇨🇱": "5911470957603592832", "🇨🇴": "5913773060074246009",
    "🇧🇮": "5913766441529642752", "🇧🇼": "5911513782722499475", "🇧🇦": "5913700002680541032",
    "🇧🇴": "5913638795101606133", "🇧🇹": "5913236734623093021", "🇧🇯": "5913735869952430547",
    "🇦🇷": "5913573356979884082", "🇦🇺": "5913632326880858455", "🇦🇹": "5911338831524664592",
    "🇧🇸": "5911451643135660214", "🇧🇭": "5913581663446634403", "🇧🇩": "5911365056594973179",
    "🇧🇧": "5911016996740272263", "🇧🇪": "5913529642802745141", "🇧🇿": "5913355005137522807",
    "🇦🇬": "5913389025573475085", "🇦🇴": "5913753316109586411", "🇦🇩": "5911314702398396902",
    "🇩🇿": "5913782968563800236", "🇦🇱": "5911357458797826163", "🇦🇫": "5913492040364068694",
    "🇿🇼": "5911092502265336396", "🇨🇺": "5431551436502611633", "🇰🇵": "5434142701941437163",
    "🇻🇪": "5434009132753499322", "🇸🇾": "5433910876786670092", "🇲🇲": "5433666360003540231",
    "🇳🇮": "5334807849418003620", "🇰🇷": "5913371673905598425", "🇬🇶": "5911306279967529251",
    "🇬🇱": "5292014752283774878", "🇫🇴": "5296469342039327674", "🇨🇮": "5222233374948602940",
    "🇧🇳": "5911336409163109113", "🇧🇬": "5294329219965272288", "🇧🇫": "5913407764515786948",
    "🇪🇷": "5433723401464198287", "🇲🇼": "5433968339154122439", "🇲🇷": "5433859405898594234",
    "🇳🇷": "5434131139889478358", "🇸🇦": "4985897134424328239", "🇹🇴": "5433640100573491806",
    "🇹🇻": "5433684690923961019", "🇹🇼": "5366187256937726720", "🇭🇰": "5292166459118606932",
    "🇲🇴": "6323557758096377611"
}

def apply_emojis(text):
    hidden = []
    def hide(match):
        hidden.append(match.group(0))
        return f"__TG_EMOJI_{len(hidden)-1}__"
    text = re.sub(r'<tg-emoji[^>]*>.*?</tg-emoji>', hide, text)
    for char, eid in GLOBAL_BODY_EMOJIS.items():
        text = text.replace(char, f'<tg-emoji emoji-id="{eid}">{char}</tg-emoji>')
    for i, h in enumerate(hidden):
        text = text.replace(f"__TG_EMOJI_{i}__", h)
    return text

# ==========================================
# Premium Apps & Service Keywords Setup
# ==========================================
PREMIUM_APPS = {
    "Facebook": {"emoji": "📘", "id": "5429172110520003976"},
    "WhatsApp": {"emoji": "💬", "id": "5429612632430654504"},
    "Telegram": {"emoji": "✈️", "id": "5429136513831057777"},
    "Instagram": {"emoji": "📸", "id": "5429478178479447442"},
    "Google": {"emoji": "🔍", "id": "5429558795015593080"},
    "Microsoft": {"emoji": "🪟", "id": "5979047775470358891"},
    "TikTok": {"emoji": "🎵", "id": "5429132656950419591"},
    "Bkash": {"emoji": "🏦", "id": "5431552076452766597"},
    "Binance": {"emoji": "💱", "id": "5429438106434575354"},
    "Snapchat": {"emoji": "👻", "id": "5429398137468919845"},
    "Uber": {"emoji": "🚗", "id": "5298715455316303708"},
    "Discord": {"emoji": "🎬", "id": "5429594374524676604"},
    "Amazon": {"emoji": "🌟", "id": "5431358656895568355"},
    "Viber": {"emoji": "💜", "id": "5429470576387335368"},
    "Twitter": {"emoji": "🐦", "id": "5431899135580087595"},
    "Netflix": {"emoji": "🎥", "id": "5431641055290235797"},
    "Spotify": {"emoji": "🎵", "id": "5429235839244739644"},
    "Foodpanda": {"emoji": "🐼", "id": "5336879280578138635"},
    "Pathao": {"emoji": "🛵", "id": "5336879280578138635"},
    "ChatGPT": {"emoji": "🤖", "id": "5429503209548847635"},
    "Imo": {"emoji": "💭", "id": "5431378937731129128"},
    "Other": {"emoji": "📶", "id": "5429353834881261942"}
}

SERVICE_SMS_KEYWORDS = {
    "Facebook": ["facebook", "fb code", "fb", "meta"],
    "WhatsApp": ["whats", "whatsapp", "whatsapp code"],
    "Telegram": ["telegram", "tg code"],
    "Instagram": ["instagram", "ig code"],
    "Google": ["google", "Googl"],
    "Microsoft": ["microsoft", "micro", "Microsof", "xbox"],
    "TikTok": ["tiktok", "tik tok"],
    "Bkash": ["bkash"],
    "Binance": ["binance", "bnb"],
    "Snapchat": ["snapchat", "snap"],
    "Uber": ["uber"],
    "Discord": ["discord"],
    "Amazon": ["amazon", "aws"],
    "Viber": ["viber"],
    "Twitter": ["twitter", "x.com"],
    "Netflix": ["netflix"],
    "Spotify": ["spotify"],
    "Foodpanda": ["foodpanda", "panda"],
    "Pathao": ["pathao"],
    "ChatGPT": ["openai", "chatgpt"],
    "Imo": ["imo code", "imo"]
}

COUNTRY_CODES = {
    "1": "🇺🇸 USA/Canada", "380": "🇺🇦 Ukraine", "48": "🇵🇱 Poland", "7": "🇰🇿 Kazakhstan",
    "86": "🇨🇳 China", "994": "🇦🇿 Azerbaijan", "374": "🇦🇲 Armenia", "79": "🇷🇺 Russia",
    "998": "🇺🇿 Uzbekistan", "49": "🇩🇪 Germany", "81": "🇯🇵 Japan", "90": "🇹🇷 Turkey",
    "375": "🇧🇾 Belarus", "44": "🇬🇧 United Kingdom", "91": "🇮🇳 India", "55": "🇧🇷 Brazil",
    "260": "🇿🇲 Zambia", "967": "🇾🇪 Yemen", "84": "🇻🇳 Vietnam", "379": "🇻🇦 Vatican City",
    "678": "🇻🇺 Vanuatu", "598": "🇺🇾 Uruguay", "971": "🇦🇪 UAE", "256": "🇺🇬 Uganda",
    "993": "🇹🇲 Turkmenistan", "216": "🇹🇳 Tunisia", "228": "🇹🇬 Togo", "66": "🇹🇭 Thailand",
    "255": "🇹🇿 Tanzania", "992": "🇹🇯 Tajikistan", "41": "🇨🇭 Switzerland", "46": "🇸🇪 Sweden",
    "268": "🇸🇿 Eswatini", "597": "🇸🇷 Suriname", "249": "🇸🇩 Sudan", "34": "🇪🇸 Spain",
    "94": "🇱🇰 Sri Lanka", "211": "🇸🇸 South Sudan", "27": "🇿🇦 South Africa", "252": "🇸🇴 Somalia",
    "677": "🇸🇧 Solomon Islands", "386": "🇸🇮 Slovenia", "421": "🇸🇰 Slovakia", "65": "🇸🇬 Singapore",
    "232": "🇸🇱 Sierra Leone", "248": "🇸🇨 Seychelles", "381": "🇷🇸 Serbia", "221": "🇸🇳 Senegal",
    "239": "🇸🇹 Sao Tome", "378": "🇸🇲 San Marino", "685": "🇼🇸 Samoa", "970": "🇵🇸 Palestine",
    "250": "🇷🇼 Rwanda", "40": "🇷🇴 Romania", "974": "🇶🇦 Qatar", "351": "🇵🇹 Portugal",
    "63": "🇵🇭 Philippines", "51": "🇵🇪 Peru", "595": "🇵🇾 Paraguay", "675": "🇵🇬 Papua New Guinea",
    "507": "🇵🇦 Panama", "680": "🇵🇼 Palau", "92": "🇵🇰 Pakistan", "968": "🇴🇲 Oman",
    "47": "🇳🇴 Norway", "234": "🇳🇬 Nigeria", "227": "🇳🇪 Niger", "64": "🇳🇿 New Zealand",
    "31": "🇳🇱 Netherlands", "977": "🇳🇵 Nepal", "264": "🇳🇦 Namibia", "258": "🇲🇿 Mozambique",
    "212": "🇲🇦 Morocco", "382": "🇲🇪 Montenegro", "976": "🇲🇳 Mongolia", "377": "🇲🇨 Monaco",
    "373": "🇲🇩 Moldova", "960": "🇲🇻 Maldives", "223": "🇲🇱 Mali", "356": "🇲🇹 Malta",
    "596": "🇲🇶 Martinique", "692": "🇲🇭 Marshall Islands", "230": "🇲🇺 Mauritius", "52": "🇲🇽 Mexico",
    "691": "🇫🇲 Micronesia", "60": "🇲🇾 Malaysia", "254": "🇰🇪 Kenya", "261": "🇲🇬 Madagascar",
    "389": "🇲🇰 North Macedonia", "352": "🇱🇺 Luxembourg", "370": "🇱🇹 Lithuania", "423": "🇱🇮 Liechtenstein",
    "218": "🇱🇾 Libya", "231": "🇱🇷 Liberia", "686": "🇰🇮 Kiribati", "383": "🇽🇰 Kosovo",
    "965": "🇰🇼 Kuwait", "996": "🇰🇬 Kyrgyzstan", "856": "🇱🇦 Laos", "371": "🇱🇻 Latvia",
    "961": "🇱🇧 Lebanon", "266": "🇱🇸 Lesotho", "62": "🇮🇩 Indonesia", "98": "🇮🇷 Iran",
    "964": "🇮🇶 Iraq", "353": "🇮🇪 Ireland", "972": "🇮🇱 Israel", "39": "🇮🇹 Italy",
    "962": "🇯🇴 Jordan", "354": "🇮🇸 Iceland", "36": "🇭🇺 Hungary", "504": "🇭🇳 Honduras",
    "509": "🇭🇹 Haiti", "592": "🇬🇾 Guyana", "245": "🇬🇼 Guinea-Bissau", "224": "🇬🇳 Guinea",
    "502": "🇬🇹 Guatemala", "30": "🇬🇷 Greece", "233": "🇬🇭 Ghana", "995": "🇬🇪 Georgia",
    "220": "🇬🇲 Gambia", "241": "🇬🇦 Gabon", "33": "🇫🇷 France", "358": "🇫🇮 Finland",
    "679": "🇫🇯 Fiji", "251": "🇪🇹 Ethiopia", "670": "🇹🇱 Timor-Leste", "593": "🇪🇨 Ecuador",
    "20": "🇪🇬 Egypt", "503": "🇸🇻 El Salvador", "372": "🇪🇪 Estonia", "253": "🇩🇯 Djibouti",
    "45": "🇩🇰 Denmark", "357": "🇨🇾 Cyprus", "385": "🇭🇷 Croatia", "506": "🇨🇷 Costa Rica",
    "242": "🇨🇬 Congo", "243": "🇨🇩 DR Congo", "269": "🇰🇲 Comoros", "855": "🇰🇭 Cambodia",
    "237": "🇨🇲 Cameroon", "238": "🇨🇻 Cape Verde", "236": "🇨🇫 CAR", "235": "🇹🇩 Chad",
    "420": "🇨🇿 Czechia", "56": "🇨🇱 Chile", "57": "🇨🇴 Colombia", "257": "🇧🇮 Burundi",
    "267": "🇧🇼 Botswana", "387": "🇧🇦 Bosnia", "591": "🇧🇴 Bolivia", "975": "🇧🇹 Bhutan",
    "229": "🇧🇯 Benin", "54": "🇦🇷 Argentina", "61": "🇦🇺 Australia", "43": "🇦🇹 Austria",
    "973": "🇧🇭 Bahrain", "880": "🇧🇩 Bangladesh", "32": "🇧🇪 Belgium", "501": "🇧🇿 Belize",
    "244": "🇦🇴 Angola", "376": "🇦🇩 Andorra", "213": "🇩🇿 Algeria", "355": "🇦🇱 Albania",
    "93": "🇦🇫 Afghanistan", "263": "🇿🇼 Zimbabwe", "53": "🇨🇺 Cuba", "850": "🇰🇵 North Korea",
    "58": "🇻🇪 Venezuela", "963": "🇸🇾 Syria", "95": "🇲🇲 Myanmar", "505": "🇳🇮 Nicaragua",
    "82": "🇰🇷 South Korea", "240": "🇬🇶 Equatorial Guinea", "299": "🇬🇱 Greenland", "298": "🇫🇴 Faroe Islands",
    "225": "🇨🇮 Ivory Coast", "673": "🇧🇳 Brunei", "359": "🇧🇬 Bulgaria", "226": "🇧🇫 Burkina Faso",
    "291": "🇪🇷 Eritrea", "265": "🇲🇼 Malawi", "222": "🇲🇷 Mauritania", "674": "🇳🇷 Nauru",
    "966": "🇸🇦 Saudi Arabia", "676": "🇹🇴 Tonga", "688": "🇹🇻 Tuvalu", "886": "🇹🇼 Taiwan",
    "852": "🇭🇰 Hong Kong", "853": "🇲🇴 Macau", "297": "🇦🇼 Aruba", "599": "🇨🇼 Curacao",
    "500": "🇫🇰 Falkland Islands", "594": "🇬🇫 French Guiana", "590": "🇬🇵 Guadeloupe", "262": "🇷🇪 Reunion",
    "687": "🇳🇨 New Caledonia", "683": "🇳🇺 Niue", "672": "🇳🇫 Norfolk Island", "681": "🇼🇫 Wallis and Futuna",
    "682": "🇨🇰 Cook Islands", "689": "🇵🇫 French Polynesia", "350": "🇬🇮 Gibraltar", "508": "🇵🇲 Saint Pierre"
}

_CC_SORTED = sorted(COUNTRY_CODES.items(), key=lambda x: len(x[0]), reverse=True)
_cc_cache = {}

def get_country_info(range_str):
    clean_range = str(range_str or "").replace("X", "")
    r = _cc_cache.get(clean_range)
    if r is None:
        for code, name in _CC_SORTED:
            if clean_range.startswith(code):
                r = (code, name)
                break
        if r is None:
            r = (clean_range[:3], f"🏳️ Other (+{clean_range[:3]})")
        if len(_cc_cache) < 5000:
            _cc_cache[clean_range] = r
    return r

# ==========================================
# OTP Forwarding Pipeline 
# ==========================================

def detect_service(message_text, raw_sid=""):
    msg_lower = str(message_text).lower()
    sid_lower = str(raw_sid).lower()
    
    for service, keywords in SERVICE_SMS_KEYWORDS.items():
        for kw in keywords:
            if re.search(rf'\b{re.escape(kw)}\b', msg_lower) or kw in msg_lower:
                return service
                
    for service in PREMIUM_APPS.keys():
        if service.lower() in sid_lower:
            return service
            
    return "Other"

def service_label(message_text, raw_sid=""):
    """Chena service hole tar naam (Facebook/Instagram...). Na chena hole panel er asol naam (jemon Tinder),
    jate \"Other\" e na mile shob service alada dekhay."""
    d = detect_service(message_text, raw_sid)
    if d != "Other":
        return d
    raw = re.sub(r"[^A-Za-z0-9 \-]", "", str(raw_sid or "")).strip()
    if not raw or raw.lower() in ("unknown", "other", "none", "null", "sms"):
        return "Other"
    raw = raw[:15].strip()
    if raw.isupper() and len(raw) > 3:
        raw = raw.capitalize()
    return raw or "Other"

def get_service_info_html(service_name):
    app_info = PREMIUM_APPS.get(service_name, PREMIUM_APPS["Other"])
    emoji_id = app_info["id"]
    normal_emoji = app_info["emoji"]
    short_name = service_name.upper()
    if short_name == "FACEBOOK": short_name = "FB"
    if short_name == "WHATSAPP": short_name = "WS"
    if short_name == "INSTAGRAM": short_name = "IG"
    
    return f'<tg-emoji emoji-id="{emoji_id}">{normal_emoji}</tg-emoji> <b>{html.escape(short_name)}</b>', emoji_id

def extract_otp_code(message_text):
    # 🌟 স্পেস বা হাইফেনসহ ৩-৮ ডিজিটের কোড ধরার লজিক
    match = re.search(r'\b(\d{3}[\s-]?\d{3,4}|\d{4,8})\b', str(message_text))
    if match: return match.group(1)
    return "COPY"

def _clean_otp(msg_text):
    otp = extract_otp_code(msg_text)
    if re.search(r"\d", otp):
        otp = re.sub(r"[\s-]", "", otp)      # "123-456" -> "123456"
    return otp

def _service_icon_html(service_name):
    app_info = PREMIUM_APPS.get(service_name, PREMIUM_APPS["Other"])
    return f'<tg-emoji emoji-id="{app_info["id"]}">{app_info["emoji"]}</tg-emoji>'

def deliver_to_inbox(user_id, service_name, raw_number, msg_text, current_balance, reward):
    """User inbox (FAST OTP style):
       📞 +2917971265
       💵 +0.50 TK
       💰 Balance : 2.70 TK
       [ <service icon> 📋 812952 ]  (tap = copy OTP)
    """
    clean_raw_number = str(raw_number).lstrip("+")
    cur = CURRENCY
    text = get_text("inbox", number=html.escape(clean_raw_number), reward=f"{reward:.2f}",
                    balance=f"{current_balance:.2f}", cur=cur)
    otp = _clean_otp(msg_text)
    if not re.search(r"\d", otp):               # code ber kora na gele pura SMS copy hobe
        otp = str(msg_text).strip()[:256] or "OTP"
    app_info = PREMIUM_APPS.get(service_name, PREMIUM_APPS["Other"])
    btn = _with_style({"text": otp[:40], "copy_text": {"text": otp}, "icon_custom_emoji_id": app_info["id"]}, "otp_code")
    send_message(user_id, text, reply_markup={"inline_keyboard": [[btn]]})

def _mask_number(raw_number):
    n = str(raw_number).lstrip("+").replace("X", "*").replace(" ", "")
    if "*" in n:
        return n
    if len(n) > 8:
        return f"{n[:4]}****{n[-4:]}"
    return n

def _alloc_link(service_name, raw_number, rng=""):
    """NUMBER BOT button deep link: https://t.me/<bot>?start=alloc_<range>_<service>
    Click korle bot e giye sei range theke auto number dibe. (start param: shudhu A-Z a-z 0-9 _ -)"""
    r = re.sub(r"\D", "", str(rng or "")) or re.sub(r"\D", "", str(raw_number))[:6]
    sid = re.sub(r"[^A-Za-z0-9 ]", "", str(service_name))[:15].strip().replace(" ", "-")
    if not r or not sid:
        return f"https://t.me/{BOT_USERNAME}"
    return f"https://t.me/{BOT_USERNAME}?start=alloc_{r}_{sid}"

def generate_otp_display(service_name, raw_number, message_text, rng=""):
    """Group post:
       <BOT NAME> ✨
       🇮🇹 IT-[FB] +3937****7161
       [ 🔑 09278 ]  (red, tap = copy)
       [ Join Chnl ] [ Bot ]
    """
    c_code, c_name = get_country_info(str(raw_number).replace("X", "").replace("*", "").lstrip("+"))
    flag, _, c_plain = c_name.partition(" ")
    iso = flag_to_iso(flag, f"+{c_code}")
    otp = _clean_otp(message_text)
    sms = html.escape(str(message_text).strip()[:600])

    text = get_text("group", bot=html.escape(BOT_NAME), flag=flag, iso=html.escape(iso), country=html.escape(c_plain),
                    service_icon=_service_icon_html(service_name), service=html.escape(str(service_name)),
                    number=html.escape(_mask_number(raw_number)), otp=html.escape(otp), sms=sms)

    row = []
    main_channel_link = bot_settings.get("main_channel_link", "")
    if main_channel_link:
        row.append(_with_style({"text": "MAIN CHANNEL", "icon_custom_emoji_id": "5429353834881261942", "url": main_channel_link}, "grp_channel"))
    if BOT_USERNAME:
        row.append(_with_style({"text": "NUMBER BOT", "icon_custom_emoji_id": "5429208347159077664", "url": _alloc_link(service_name, raw_number, rng)}, "grp_numbot"))
    markup = {"inline_keyboard": [row]} if row else None
    return text, markup

# Group e shudhu ei service gulor traffic/OTP jabe. Khali ({}) rakhle shob service jabe.
GROUP_SERVICES = {"Facebook", "Instagram", "WhatsApp", "TikTok", "Imo", "Telegram"}
HOT_COOLDOWN = 1800      # ek-i range er hot alert 30 min por abar
HOT_MAX_PER_SERVICE = 3  # ek service e ek bare max koyta range
_hot_seen = {}

def _hot_range_alert(p, items):
    """ScarFace /liveaccess er hot range gulo group e (shudhu main service)."""
    if not otp_forward_groups or not items:
        return
    now = time.time()
    by_svc = {}
    for it in items:
        svc = service_label("", it.get("service") or "")
        rng = str(it.get("range", "")).replace("+", "").replace("X", "").strip()
        if not rng or (GROUP_SERVICES and svc not in GROUP_SERVICES):
            continue
        if now - _hot_seen.get((svc, rng), 0) < HOT_COOLDOWN:
            continue
        by_svc.setdefault(svc, []).append((int(it.get("hits") or 0), rng))
    for svc, lst in by_svc.items():
        lst.sort(reverse=True)
        top = lst[:HOT_MAX_PER_SERVICE]
        lines, row = [], []
        for hits, rng in top:
            _hot_seen[(svc, rng)] = now
            try: _flag = get_country_info(rng)[1]
            except Exception: _flag = ""
            lines.append(f"{html.escape(str(_flag))} <code>{html.escape(rng)}XXX</code>" + (f" · {hits} hits" if hits else ""))
            if BOT_USERNAME:
                row.append({"text": f"GET {rng}", "url": _alloc_link(svc, "", rng)})
        text = (f"🔥 <b>HOT TRAFFIC</b> · {_service_icon_html(svc)} <b>{html.escape(svc)}</b>\n"
                + "\n".join(lines) + "\n<i>Niche button chaple ei range theke number pabe.</i>")
        send_otp_to_groups(text, {"inline_keyboard": [row]} if row else None)
    if len(_hot_seen) > 800:
        for k in sorted(_hot_seen, key=_hot_seen.get)[:400]:
            _hot_seen.pop(k, None)

_fwd_seen = set()

def forward_traffic_to_group(number, service_name, msg_text, rng="", uniq=None):
    """Panel traffic er proti SMS auto group e (duplicate chhara)."""
    global _fwd_seen
    if not otp_forward_groups or not str(msg_text).strip():
        return
    if GROUP_SERVICES and service_name not in GROUP_SERVICES:
        return                          # shudhu main service er OTP group e (baki gulo bad)
    if not rng:
        rng = _match_range(number)      # NUMBER BOT button sothik range e jabe
    digits = re.sub(r"\D", "", str(number))[:5]
    _otp = _clean_otp(msg_text)
    if uniq and not re.search(r"\d", str(_otp)):
        key = f"u_{uniq}"               # masked SMS (FB-*****): code nai, tai feed er unique id diye duplicate check
    else:
        key = f"{digits}_{_otp}"
    with _otp_lock:
        if key in _fwd_seen:
            return
        _fwd_seen.add(key)
        if len(_fwd_seen) > 1500:
            _fwd_seen = set(list(_fwd_seen)[-700:])
    text, markup = generate_otp_display(service_name, number, msg_text, rng)
    send_otp_to_groups(text, markup)

def _group_worker():
    while True:
        text, markup = _group_q.get()
        try:
            for gid in list(otp_forward_groups):
                send_message(gid, text, reply_markup=markup)
        except Exception as e:
            print(f"group post error: {e}")

def send_otp_to_groups(formatted_text, markup):
    if not otp_forward_groups: return False
    _group_q.put((formatted_text, markup))
    return True

# ==========================================
# 2oo9 API & Background Listeners
# ==========================================
# ==========================================
# Multi-Panel Engine (Voltx / Zenex / MK Network)
# Notun panel add korte shudhu ekta type PANEL_TYPES e + 4ta function e branch jog korte hoy.
# ==========================================
PANEL_TYPES = {
    "voltx": {"label": "Voltx", "base": "https://api.2oo9.cloud/MXS47FLFX0U/tnevs/@public/api", "header": "mauthapi", "poll": 5},
    "zenex": {"label": "Zenex", "base": "https://api.zenexnetwork.com", "web": "https://www.zenexnetwork.com", "header": "mapikey", "poll": 3},
    "mk": {"label": "MK Network", "base": "https://v1mknetwork.com/api/v3/public", "header": "mknetwork-key", "poll": 3},
    "scarface": {"label": "ScarFace", "base": "https://nexaotpservice.com/api/v1", "header": "X-API-Key", "poll": 2},
    # AX Number: key header e na, GET e ?api_key=, POST e JSON body te jay (_http nijei jog kore)
    "axnumber": {"label": "AX Number", "base": "https://axnumberserver.shop/number/api", "header": None, "poll": 5},
}
ax_pending = {}   # AX: number -> {"uid","panel","born","exp","last","base","bdone"}  (OTP check er jonno)
ax_numbers = {}   # AX: allocate kora number gulo (CHECK OTP button dekhanor jonno)
_ax_pool = ThreadPoolExecutor(max_workers=2)
panel_state = {}   # runtime timers per panel name
panel_ranges = {}  # runtime: panel name -> set of range prefixes seen
sf_numbers = {}    # ScarFace: number id -> msisdn (runtime)
group_sent_otps = set()

def _match_range(num, panel=None):
    """Number er sathe mile jawa shobcheye lomba known range (panel er liveaccess/feed theke). Nai hole ''."""
    n = re.sub(r"\D", "", str(num))
    best = ""
    for nm in ([panel] if panel else list(panel_ranges.keys())):
        for r in list(panel_ranges.get(nm, ())):
            if r and n.startswith(r) and len(r) > len(best):
                best = r
    return best

def _panel_base(p):
    return (p.get("base") or PANEL_TYPES[p["type"]]["base"]).rstrip("/")

def _http(p, method, path, json_body=None, base=None, timeout=8, params=None):
    """Returns (status_code, parsed_json_or_None). Key is never printed."""
    st = panel_state.setdefault(p["name"], {})
    if time.time() < st.get("backoff", 0):
        return 0, None
    hdr = PANEL_TYPES[p["type"]].get("header")
    headers = {hdr: PANEL_TYPES[p["type"]].get("prefix", "") + p["key"]} if hdr else {}
    if p["type"] == "axnumber":
        if method == "GET":
            params = dict(params or {})
            if not path.startswith("/otp"):          # /otp?number= e key lage na
                params.setdefault("api_key", p["key"])
        elif json_body is not None:
            json_body = dict(json_body)
            json_body.setdefault("api_key", p["key"])
    if json_body is not None:
        headers["Content-Type"] = "application/json"
    try:
        r = S.request(method, (base or _panel_base(p)) + path, headers=headers, json=json_body, params=params, timeout=timeout)
        _ext_http_ok(p["name"], r.status_code)
        if r.status_code == 429:
            try:
                _ra = int(r.headers.get("Retry-After") or 30)
            except Exception:
                _ra = 30
            _ra = min(max(_ra, 5), 120)
            st["backoff"] = time.time() + _ra
            st["bad_until"] = time.time() + _ra
        elif r.status_code >= 500:
            st["bad_until"] = time.time() + 15
        try:
            data = r.json()
        except Exception:
            data = None
        return r.status_code, data
    except Exception:
        _ext_http_fail(p["name"])
        st["bad_until"] = time.time() + 15   # slow/down panel ke kichukkhon last e rakhbe
        return 0, None

def _pick(d, keys, default=""):
    for k in keys:
        v = d.get(k)
        if v not in (None, ""):
            return v
    return default

def _to_epoch(v, fallback):
    try:
        f = float(v)
        return f / 1000 if f > 1e11 else f
    except Exception:
        pass
    if isinstance(v, str):
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
            try:
                return calendar.timegm(time.strptime(v[:19], fmt))
            except Exception:
                pass
    return fallback

def _find_dict_list(obj, depth=0):
    """Tolerant: first list of dicts found inside a response (used where docs show no sample)."""
    if isinstance(obj, list):
        return [x for x in obj if isinstance(x, dict)] if obj and isinstance(obj[0], dict) else []
    if isinstance(obj, dict) and depth < 4:
        for k in ("traffic", "items", "rows", "list", "results", "messages", "hits", "feed", "data"):
            if k in obj:
                res = _find_dict_list(obj[k], depth + 1)
                if res:
                    return res
        for v in obj.values():
            if isinstance(v, (list, dict)):
                res = _find_dict_list(v, depth + 1)
                if res:
                    return res
    return []

def _meta_ok(data):
    return isinstance(data, dict) and (data.get("meta") or {}).get("code") == 200

# ---------- AX Number helpers ----------
_AX_RID_RE = re.compile(r"^\+?\d{3,}X*$")

def _ax_clean_rid(r):
    return str(r).replace("X", "").replace("+", "").strip()

def _ax_parse_ranges(data):
    """/liveaccess er response shape docs e nei, tai tolerant: service+ranges, flat rid list, ba {service: [rids]} -- sob chole."""
    out = []
    def name_of(d):
        return str(_pick(d, ("sid", "service", "name", "app", "title"), "Other"))
    def walk(o, depth=0):
        if depth > 6:
            return
        if isinstance(o, dict):
            rs = next((o[k] for k in ("ranges", "rids", "rid_list", "active_rids") if isinstance(o.get(k), list)), None)
            if rs is not None and any(k in o for k in ("sid", "service", "name", "app", "title")):
                nm = name_of(o)
                for r in rs:
                    if isinstance(r, dict):
                        rid = _ax_clean_rid(_pick(r, ("rid", "range", "id")))
                        hits = int(r.get("hits", 0) or 0) if str(r.get("hits", 0) or 0).isdigit() else 0
                    else:
                        rid, hits = _ax_clean_rid(r), 0
                    if rid.isdigit():
                        out.append({"range": rid, "service": nm, "hits": hits})
                return
            rid = _pick(o, ("rid", "range"))
            if rid and _AX_RID_RE.match(str(rid)):
                out.append({"range": _ax_clean_rid(rid), "service": name_of(o), "hits": int(o.get("hits", 0) or 0) if str(o.get("hits", 0) or 0).isdigit() else 0})
                return
            for k, v in o.items():       # {"Facebook": ["26134", "23278"]}
                if isinstance(v, list) and v and all(isinstance(x, (str, int)) and _AX_RID_RE.match(str(x)) for x in v):
                    for x in v:
                        out.append({"range": _ax_clean_rid(x), "service": str(k), "hits": 0})
                elif isinstance(v, (dict, list)):
                    walk(v, depth + 1)
        elif isinstance(o, list):
            for v in o:
                walk(v, depth + 1)
    walk(data)
    return out

def ax_otp_lookup(p, number):
    """GET /otp?number= -> {'otp','msg','time'} ba None (OTP ekhono ashe nai)."""
    st, d = _http(p, "GET", "/otp", params={"number": str(number)}, timeout=8)
    if isinstance(d, dict) and str(d.get("status", "")).lower() == "success" and d.get("otp"):
        return {"otp": str(d["otp"]), "msg": str(d.get("full_msg") or d.get("otp")), "time": str(d.get("time") or "")}
    return None

def _ax_baseline(p, number):
    """Allocate er sathe sathe number e ager (purano) OTP thakle seta mone rakhe, jate purano OTP user ke na jay."""
    m = ax_pending.get(number)
    try:
        res = ax_otp_lookup(p, number)
        if m is not None and res:
            m["base"] = f'{res["otp"]}|{res["time"]}'
    except Exception:
        pass
    finally:
        if m is not None:
            m["bdone"] = True

def ax_check_pending(number):
    """Ekta number er OTP ashche kina. Peyle {'id','number','text','service'} dey ar pending theke soriye dey."""
    m = ax_pending.get(number)
    if not m or not m.get("bdone"):
        return None
    p = next((x for x in panels if x["name"] == m["panel"] and x.get("enabled", True)), None)
    if not p:
        ax_pending.pop(number, None)
        return None
    res = ax_otp_lookup(p, number)
    m["last"] = time.time()
    if not res:
        return None
    sig = f'{res["otp"]}|{res["time"]}'
    if sig == m.get("base"):
        return None                  # eta allocate er age-r purano OTP
    ax_pending.pop(number, None)
    return {"id": f"ax_{number}_{sig}", "number": number, "text": res["msg"], "service": "Unknown", "panel": m["panel"]}

# ---------- Admin helpers ----------
BUILD_TAG = "v6"   # /menudebug e dekhabe, bujhte je notun file ta cholche

def _digits(x):
    return re.sub(r"\D", "", str(x or ""))

def _is_admin(uid):
    """Owner (ADMIN_ID) + /addadmin diye deya extra admin."""
    try:
        if uid == ADMIN_ID:
            return True
        return int(uid) in {int(x) for x in (bot_settings.get("extra_admins") or [])}
    except Exception:
        return False

def admin_command(text, chat_id, uid):
    parts = text.strip().split(None, 1)
    cmd = parts[0].lower().split("@")[0]
    arg = parts[1] if len(parts) > 1 else ""
    if cmd in ("/addadmin", "/deladmin", "/admins"):
        if uid != ADMIN_ID:
            send_message(chat_id, "⚠️ Shudhu owner admin add/remove korte pare."); return True
        lst = [int(x) for x in (bot_settings.get("extra_admins") or [])]
        if cmd == "/admins":
            send_message(chat_id, "👮 <b>Admins</b>\nOwner: <code>%s</code>\nExtra: %s" % (ADMIN_ID, ", ".join(f"<code>{x}</code>" for x in lst) or "nai")); return True
        try:
            t = int(arg.strip())
        except Exception:
            send_message(chat_id, "Use: <code>/addadmin 123456789</code> ba <code>/deladmin 123456789</code>"); return True
        if cmd == "/addadmin":
            if t not in lst: lst.append(t)
            note = f"✅ <code>{t}</code> extra admin hoyeche."
        else:
            lst = [x for x in lst if x != t]
            note = f"✅ <code>{t}</code> admin theke soriyeche."
        bot_settings["extra_admins"] = lst
        save_local_data()
        send_message(chat_id, note + "\n<i>Extra admin update/restore/withdraw approve korte parbe na.</i>")
        return True
    return False

# ---- 1. number ----
def panel_get_number(p, rid, uid=None, svc=None):
    t = p["type"]
    rid = str(rid).replace("X", "")
    if t == "voltx":
        st, data = _http(p, "POST", "/getnum", {"rid": rid})
    elif t == "zenex":
        st, data = _http(p, "POST", "/v1/getnum", {"range": rid + "XXX", "is_national": False, "remove_plus": False})
    elif t == "mk":
        st, data = _http(p, "POST", "/getnum/number", {"range": rid + "XXX"})
    elif t == "axnumber":
        st, data = _http(p, "POST", "/getnumber", {"rid": rid})
        if isinstance(data, dict) and str(data.get("status", "")).lower() == "success" and data.get("number"):
            return {"full_number": str(data["number"]).lstrip("+"), "country": data.get("country") or "Unknown", "operator": ""}
        return None
    elif t == "scarface":
        st, data = _http(p, "POST", "/numbers/allocate", {"prefix": rid})
        if st in (200, 201) and isinstance(data, dict) and data.get("id") and data.get("msisdn"):
            sf_numbers[str(data["id"])] = str(data["msisdn"]).lstrip("+")
            while len(sf_numbers) > 1500:
                sf_numbers.pop(next(iter(sf_numbers)))
            return {"full_number": str(data["msisdn"]).lstrip("+"), "country": data.get("country") or "Unknown", "operator": "", "number_id": data["id"]}
        return None
    else:
        return None
    if _meta_ok(data):
        d = data.get("data") or {}
        if d.get("full_number"):
            return d
    return None

# ---- 2. incoming OTPs (only for numbers of this key) ----
def panel_poll_otps(p):
    t = p["type"]
    out = []
    if t == "voltx":
        st, data = _http(p, "GET", "/success-otp", timeout=15)
        otps = []
        if isinstance(data, dict):
            d = data.get("data", data)
            if isinstance(d, list):
                otps = d
            elif isinstance(d, dict):
                otps = d.get("otps") or d.get("hits") or []
            if not otps:
                otps = data.get("otps") or data.get("hits") or []
        elif isinstance(data, list):
            otps = data
        for o in reversed(otps):
            msg = str(o.get("message", o.get("sms", o.get("code", ""))))
            num = str(o.get("number", o.get("phone", ""))).lstrip("+")
            if msg and num:
                out.append({"id": f"{num}_{msg}", "number": num, "text": msg, "service": str(o.get("sid", o.get("service", "Unknown")))})
    elif t == "zenex":
        st, data = _http(p, "GET", "/v1/numsuccess/info", timeout=15)
        d = (data or {}).get("data") if isinstance(data, dict) else None
        otps = d.get("otps", []) if isinstance(d, dict) else (d if isinstance(d, list) else [])
        for o in sorted(otps or [], key=lambda x: str(x.get("created_at", ""))):
            msg = str(o.get("otp") or o.get("message") or "")
            num = str(o.get("number") or "").lstrip("+")
            if msg and num:
                out.append({"id": str(o.get("nid") or f"{num}_{msg}"), "number": num, "text": msg, "service": "Unknown"})
    elif t == "scarface":
        st, data = _http(p, "POST", "/numbers/batch-otps", {"ids": []}, timeout=15)
        now = time.time()
        if isinstance(data, dict) and isinstance(data.get("data"), dict):
            id2num = {}
            for n in data.get("numbers") or []:
                if isinstance(n, dict) and n.get("numberId"):
                    id2num[str(n["numberId"])] = str(n.get("msisdn") or "")
            for nid, lst in data["data"].items():
                num = (id2num.get(str(nid)) or sf_numbers.get(str(nid), "")).lstrip("+")
                if not num or not isinstance(lst, list):
                    continue
                for o in reversed(lst):
                    if not isinstance(o, dict):
                        continue
                    text = str(o.get("rawMessage") or o.get("code") or "")
                    if not text or now - _to_epoch(o.get("receivedAt"), now) > 900:
                        continue   # purano OTP ignore
                    out.append({"id": "sf_" + str(o.get("id") or f"{nid}_{o.get('code')}"), "number": num,
                                "text": text, "service": str(o.get("service") or "Unknown")})
    elif t == "axnumber":
        # Proti 5s e (prothom 120s) user er number gulo /otp?number= diye check; 120s por 20s por por (15 min porjonto)
        now = time.time()
        due = []
        for num, m in list(ax_pending.items()):
            if m["panel"] != p["name"]:
                continue
            if now > m["exp"] or num not in user_active_sessions:
                ax_pending.pop(num, None)
                continue
            age = now - m["born"]
            if age < 120 or now - m.get("last", 0) >= 20:
                due.append(num)
        due.sort(key=lambda n: ax_pending.get(n, {}).get("born", 0), reverse=True)
        for r in _ax_pool.map(ax_check_pending, due[:60]):
            if r:
                out.append(r)
    elif t == "mk":
        pend = panel_pending.setdefault(p["name"], {})
        now = time.time()
        ids = [i for i in pend.keys()]
        for i in range(0, len(ids), 100):
            chunk = ids[i:i + 100]
            body = {"request_ids": [int(x) if str(x).isdigit() else x for x in chunk]}
            st, data = _http(p, "POST", "/check/status", body, timeout=15)
            results = ((data or {}).get("data") or {}).get("results") if isinstance(data, dict) else None
            for r in results or []:
                rid = str(r.get("request_id"))
                meta = pend.get(rid) or {}
                num = str(r.get("full_number") or r.get("number") or meta.get("number", "")).lstrip("+")
                msgs = r.get("messages") or []
                if not msgs and (r.get("full_sms") or r.get("otp_code")):
                    msgs = [{"sms_id": f"{rid}_{r.get('otp_count', 1)}", "full_sms": r.get("full_sms"), "otp_code": r.get("otp_code")}]
                for m in msgs:
                    text = str(m.get("full_sms") or m.get("otp_code") or "")
                    if text and num:
                        out.append({"id": "mk_" + str(m.get("sms_id") or f"{rid}_{m.get('seq')}"), "number": num, "text": text, "service": "Unknown"})
                if r.get("status") in ("expired", "not_found"):
                    pend.pop(rid, None)
        for rid, meta in list(pend.items()):
            if now > meta.get("exp", 0):
                pend.pop(rid, None)
    return out


# ---- ScarFace live traffic (global feed) ----
# Panel website er "Live" page er traffic jodi API te thake, tar path ekhane boshan (jemon "/live-feed").
# Khali rakhle bot nijei kichu common path 30 minute por por try kore dekhbe ar owner ke jaanabe.
SCARFACE_LIVE_PATH = ""
SCARFACE_LIVE_PROBE = False   # ScarFace API docs e global live SMS feed nei (/success-otp shudhu nijer account er). Tai probe bondho.
_SF_PROBE_PATHS = ["/live", "/live-feed", "/live-traffic", "/traffic", "/live/otps", "/otps/live", "/global-feed", "/feed"]
_SF_NUM_KEYS = ("number", "msisdn", "phone", "masked_number")
_SF_MSG_KEYS = ("message", "rawMessage", "sms", "text", "full_msg", "otp", "code")

def _sf_rows(data):
    rows = [h for h in _find_dict_list(data) if _pick(h, _SF_NUM_KEYS) and _pick(h, _SF_MSG_KEYS)]
    return rows

def _sf_probe(p):
    st = panel_state.setdefault(p["name"], {})
    for cand in _SF_PROBE_PATHS:
        s_, d_ = _http(p, "GET", cand, timeout=5)
        if s_ == 200 and _sf_rows(d_):
            st["sf_live_path"] = cand
            try: send_message(ADMIN_ID, f"✅ <b>{html.escape(p['name'])}</b> live traffic feed paoa gese: <code>{html.escape(cand)}</code>\nAre group e traffic ashbe.")
            except Exception: pass
            return
    if not st.get("sf_probe_told"):
        st["sf_probe_told"] = True
        try: send_message(ADMIN_ID, f"⚠️ <b>{html.escape(p['name'])}</b> er live traffic API path khuje pai nai. Panel er API docs e live/traffic endpoint er path dekhe bot.py te <code>SCARFACE_LIVE_PATH</code> e boshan.")
        except Exception: pass

def _sf_live_items(p, now):
    st = panel_state.setdefault(p["name"], {})
    path = SCARFACE_LIVE_PATH or st.get("sf_live_path")
    if not path:
        if SCARFACE_LIVE_PROBE and now >= st.get("sf_probe_next", 0):
            st["sf_probe_next"] = now + 1800
            _run_panel_task(p, "sfprobe", lambda: _sf_probe(p))
        return []
    s_, d_ = _http(p, "GET", path)
    out = []
    for h in _sf_rows(d_)[:100]:
        num = str(_pick(h, _SF_NUM_KEYS)).strip().lstrip("+")
        text = str(_pick(h, _SF_MSG_KEYS))
        ts = _to_epoch(_pick(h, ("time", "receivedAt", "received_at", "created_at", "timestamp"), None), now)
        rng = re.sub(r"\D", "", str(_pick(h, ("range", "prefix"), "")).split("*")[0].replace("X", ""))
        if not rng:
            rng = re.sub(r"\D", "", num.split("*")[0])[:6]
        hid = str(_pick(h, ("id", "otp_id", "sms_id"), "")) or f"{num}_{abs(hash(text)) % 10**8}_{int(ts)}"
        out.append({"id": "sfl_" + hid, "range": rng, "service": str(_pick(h, ("service", "sid", "app"), "Unknown")),
                    "text": text, "time": ts, "number": num})
    return out

# ---- 3. live traffic feed ----
def panel_live_feed(p):
    t = p["type"]
    now = time.time()
    out = []
    if t == "voltx":
        st, data = _http(p, "GET", "/console")
        hits = (((data or {}).get("data") or {}).get("hits") or []) if _meta_ok(data) else []
        for h in hits:
            rng = str(h.get("range", "")).replace("X", "").replace("+", "")
            out.append({"id": f"{h.get('time', 0)}_{h.get('range', '')}", "range": rng, "service": h.get("sid") or "Unknown",
                        "text": h.get("message") or "", "time": _to_epoch(h.get("time"), now),
                        "number": str(h.get("number") or "")})
    elif t == "zenex":
        st, data = _http(p, "GET", "/api/v1/global-broadcast", base=PANEL_TYPES["zenex"]["web"])
        if isinstance(data, dict) and data.get("success"):
            for h in data.get("data") or []:
                rng = str(h.get("number", "")).replace("X", "").replace("+", "")
                out.append({"id": str(h.get("id") or f"{h.get('time', 0)}_{rng}"), "range": rng, "service": h.get("service") or "Unknown",
                            "text": h.get("otp") or "", "time": _to_epoch(h.get("time"), now),
                            "number": str(h.get("number") or "")})
    elif t == "scarface":
        st, data = _http(p, "GET", "/success-otp?limit=50")
        otps = (((data or {}).get("data") or {}).get("otps") or []) if isinstance(data, dict) else []
        for h in otps:
            num = str(h.get("number", "")).lstrip("+")
            ts = _to_epoch(h.get("time"), now)
            if len(num) < 8 or now - ts > 900:
                continue
            out.append({"id": "sf_" + str(h.get("otp_id") or f"{num}_{h.get('time')}"), "range": num[:6],
                        "service": h.get("service") or "Unknown", "text": h.get("message") or h.get("otp") or "", "time": ts,
                        "number": num})
        try:
            out.extend(_sf_live_items(p, now))      # ScarFace er global live traffic (panel website er "Live" page er moto)
        except Exception as _e:
            print(f"scarface live feed error: {_e}")
    elif t == "axnumber":
        st, data = _http(p, "GET", "/success_otp", timeout=15)
        pst = panel_state.setdefault(p["name"], {})
        seen = pst.setdefault("ax_seen", set())
        first = not pst.get("ax_primed")
        items = []
        for h in _find_dict_list(data):
            num = str(_pick(h, ("number", "phone", "msisdn"))).lstrip("+")
            if len(re.sub(r"\D", "", num)) < 8:
                continue
            text = str(_pick(h, ("full_msg", "message", "sms", "otp"), ""))
            ts = _to_epoch(_pick(h, ("time", "received_at", "created_at"), None), now)
            hid = "ax_" + str(_pick(h, ("id", "otp_id"), f"{num}_{h.get('otp')}_{h.get('time')}"))
            if hid in seen:
                continue
            seen.add(hid)
            if first:
                continue            # bot chalu howar prothom bar: purano OTP gulo group e flood hobe na
            _rng = _match_range(num, p["name"]) or _match_range(num) or re.sub(r"\D", "", num)[:5]
            items.append({"id": hid, "range": _rng, "service": str(_pick(h, ("service", "sid", "app"), "Unknown")),
                          "text": text, "time": now, "number": num})   # time=now: panel er clock/timezone alada hole-o group e forward hobe
        if len(seen) > 3000:
            pst["ax_seen"] = set(list(seen)[-1500:])
        if st == 200:
            pst["ax_primed"] = True
        out.extend(items)
    elif t == "mk":
        # /radar response shape is not in the docs -> tolerant parsing
        st, data = _http(p, "GET", "/radar?limit=100")
        for h in _find_dict_list(data):
            num = str(_pick(h, ("number", "masked_number", "phone", "range", "msisdn")))
            m = re.match(r"\+?(\d{3,})", num)
            rng = m.group(1)[:8] if m else ""
            ts = _to_epoch(_pick(h, ("time", "received_at", "created_at", "timestamp"), None), now)
            out.append({"id": str(_pick(h, ("id", "sms_id", "seq"), f"{int(ts)}_{rng}")), "range": rng,
                        "service": str(_pick(h, ("service", "sid", "app", "sender"), "Unknown")),
                        "text": str(_pick(h, ("message", "sms", "full_sms", "text", "otp", "otp_code"), "")), "time": ts,
                        "number": num if len(re.sub(r"\D", "", num)) >= 8 else ""})
    return out

# ---- 4. best ranges per service ----
def panel_active_ranges(p):
    t = p["type"]
    out = []
    if t == "voltx":
        st, data = _http(p, "GET", "/liveaccess")
        if _meta_ok(data):
            for s in (data.get("data") or {}).get("services", []) or []:
                for r in s.get("ranges", []) or []:
                    out.append({"range": str(r).replace("X", ""), "service": s.get("sid") or "Other", "hits": 0})
    elif t == "zenex":
        st, data = _http(p, "GET", "/v1/active-ranges")
        if isinstance(data, dict) and data.get("success"):
            for it in (data.get("data") or {}).get("active_ranges", []) or []:
                out.append({"range": str(it.get("range", "")).replace("X", ""), "service": it.get("service") or "Other", "hits": it.get("hits", 0)})
    elif t == "scarface":
        st, data = _http(p, "GET", "/liveaccess")
        if _meta_ok(data):
            for s_ in (data.get("data") or {}).get("services", []) or []:
                rs = s_.get("ranges") or []
                hits = max(1, int(s_.get("hit_count") or 0) // max(1, len(rs)))
                for r in rs:
                    out.append({"range": str(r).replace("X", ""), "service": s_.get("sid") or "Other", "hits": hits})
    elif t == "axnumber":
        st, data = _http(p, "GET", "/liveaccess")
        pst = panel_state.setdefault(p["name"], {})
        if not pst.get("ax_logged") and data is not None:
            pst["ax_logged"] = True
            print("[axnumber] liveaccess sample:", str(data)[:400])
        out.extend(_ax_parse_ranges(data))
    # mk: access_list is not service-specific, menu is fed from /radar instead
    return out

def panel_ping(p):
    if p["type"] == "mk":
        st, d = _http(p, "GET", "/whoami")
    elif p["type"] == "scarface":
        st, d = _http(p, "GET", "/wallet/balance")
    elif p["type"] in ("voltx", "axnumber"):
        st, d = _http(p, "GET", "/liveaccess")
    else:
        st, d = _http(p, "GET", "/v1/active-ranges")
    return st == 200

def _new_panel(ptype, key, base=""):
    n = 1
    names = {p["name"] for p in panels}
    while f"{ptype}-{n}" in names:
        n += 1
    return {"name": f"{ptype}-{n}", "type": ptype, "key": key, "base": base, "enabled": True}

def seed_inline_settings():
    """File e deya OTP group / link, shudhu jodi ekhono set kora na thake (admin panel e change korle seta override hobe na)."""
    global otp_forward_groups, otp_button_link
    changed = False
    if INLINE_OTP_GROUP and not otp_forward_groups:
        otp_forward_groups = [str(INLINE_OTP_GROUP)]
        changed = True
    if INLINE_OTP_LINK:
        # file e link bodlale (ager seed theke alada hole) notun link ekbar override hobe; tarpor admin panel e change korle seta thakbe
        _seed_changed = bot_settings.get("inline_link_seed") != INLINE_OTP_LINK
        if _seed_changed or not otp_button_link or "your_default_bot" in otp_button_link:
            otp_button_link = INLINE_OTP_LINK
            changed = True
        if _seed_changed or not bot_settings.get("main_channel_link"):
            bot_settings["main_channel_link"] = INLINE_OTP_LINK
            changed = True
        if _seed_changed:
            bot_settings["inline_link_seed"] = INLINE_OTP_LINK
            changed = True
    if changed:
        save_local_data()
    print(f"OTP group: {otp_forward_groups} | link: {otp_button_link}")

def _purge_dead_panels():
    """Purano data te ivasms panel thakle seta remove (ar support nai)."""
    try:
        panels[:] = [q for q in panels if q.get("type") in PANEL_TYPES]
    except Exception:
        pass

def seed_panels_from_config():
    _purge_dead_panels()
    existing = {p["key"] for p in panels}
    changed = False
    for item in CFG.get("PANELS", []) or []:
        t = str(item.get("type", "")).lower().strip()
        k = str(item.get("key", "")).strip()
        if t in PANEL_TYPES and k and k not in existing:
            panels.append(_new_panel(t, k, str(item.get("base", "")).strip()))
            existing.add(k)
            changed = True
    if changed:
        save_local_data()
    print(f"Panels loaded: {[p['name'] for p in panels]}")

def get_user_view(user_id):
    """User kon panel select kore rekheche ("auto" = sob panel, besi OTP wala age)."""
    if user_id and can_choose_panel(user_id):
        ch = user_panel_choice.get(user_id)
        if ch and any(p["name"] == ch and p.get("enabled", True) for p in panels):
            return ch
    return "auto"

def can_choose_panel(user_id):
    # Panel selector (AUTO / VOLTX / ZENEX ...) shudhu admin er jonno. Normal user shudhu service dekhbe.
    try:
        return bool(user_id) and _is_admin(user_id)
    except Exception:
        return False

def _panel_range_score(pname, rid_clean):
    """Ei panel e ei range e koto OTP hit (None = panel ei range chene na)."""
    found, total = False, 0
    for s_data in voltx_dynamic_data.values():
        for r, rd in s_data["ranges"].items():
            if r and (r.startswith(rid_clean) or rid_clean.startswith(r)):
                ph = rd.get("ph") or {}
                if pname in ph:
                    found = True
                    total += ph[pname]
    return total if found else None

def provision_number(rid, user_id=None, view=None, svc=None):
    """Select kora panel thakle shudhu oi panel theke; na hole je panel e ei range e sob cheye besi OTP, age sei panel."""
    rid_clean = str(rid).replace("X", "")
    enabled = [p for p in panels if p.get("enabled", True)]
    view = view or get_user_view(user_id)
    if view != "auto":
        enabled = [p for p in enabled if p["name"] == view]
    enabled = [p for p in enabled if not panel_country_blocked(p["name"], rid_clean)]   # rate 0 set kora panel theke ei country er number dibe na
    def rank(p):
        bad = 1 if time.time() < panel_state.get(p["name"], {}).get("bad_until", 0) else 0
        score = _panel_range_score(p["name"], rid_clean)
        if score is None:
            rs = panel_ranges.get(p["name"], set())
            known = any(rid_clean.startswith(r) or r.startswith(rid_clean) for r in rs if r)
            return (bad, 0 if known else 1, 0, random.random())
        return (bad, 0, -score, random.random())
    for p in sorted(enabled, key=rank):
        num = panel_get_number(p, rid_clean, user_id, svc)
        if not num:
            continue
        full = str(num["full_number"]).lstrip("+")
        num["full_number"] = full
        num["panel"] = p["name"]
        if user_id:
            user_active_sessions[full] = user_id
            try: ext_note_alloc(p["name"])
            except Exception: pass
            if p["type"] == "axnumber":
                _now = time.time()
                ax_numbers[full] = 1
                ax_pending[full] = {"uid": user_id, "panel": p["name"], "born": _now, "exp": _now + 900, "last": 0, "base": None, "bdone": False}
                threading.Thread(target=_ax_baseline, args=(p, full), daemon=True).start()
                while len(ax_pending) > 3000:
                    ax_pending.pop(next(iter(ax_pending)), None)
                while len(ax_numbers) > 3000:
                    ax_numbers.pop(next(iter(ax_numbers)), None)
            if p["type"] == "mk" and num.get("request_id") is not None:
                secs = int(num.get("seconds_remaining") or 900)
                panel_pending.setdefault(p["name"], {})[str(num["request_id"])] = {"number": full, "uid": user_id, "exp": int(time.time()) + secs + 60}
            while len(user_active_sessions) > 5000:
                user_active_sessions.pop(next(iter(user_active_sessions)))
        return num
    return None

def fetch_live_access():
    """Active ranges of all enabled panels grouped by service: [{'sid','ranges'}]"""
    services = {}
    for p in list(panels):
        if not p.get("enabled", True):
            continue
        for it in panel_active_ranges(p):
            sid = service_label("", it.get("service") or "")
            services.setdefault(sid, []).append(str(it.get("range", "")))
    return [{"sid": sid, "ranges": r} for sid, r in services.items()]

def _touch_range(service_name, clean_range, hits_add=0, hits_set=None, seen_at=None, panel=None):
    global voltx_dynamic_data
    app_info = PREMIUM_APPS.get(service_name, PREMIUM_APPS["Other"])
    if service_name not in voltx_dynamic_data:
        voltx_dynamic_data[service_name] = {"emoji_id": app_info["id"], "normal_emoji": app_info["emoji"], "ranges": {}}
    rd = voltx_dynamic_data[service_name]["ranges"]
    if clean_range not in rd:
        rd[clean_range] = {"last_seen": seen_at or int(time.time()), "hits": 0}
    if seen_at:
        rd[clean_range]["last_seen"] = max(rd[clean_range]["last_seen"], seen_at)
    if hits_set is not None:
        rd[clean_range]["hits"] = max(rd[clean_range]["hits"], int(hits_set))
    rd[clean_range]["hits"] += hits_add
    if panel:   # kon panel e koto hit (panel-wise menu / best panel bachar jonno)
        ph = rd[clean_range].setdefault("ph", {})
        if hits_set is not None:
            ph[panel] = max(ph.get(panel, 0), int(hits_set))
        ph[panel] = ph.get(panel, 0) + hits_add

def _ingest_feed(p, items, now, counted_sigs):
    with _feed_lock:
        _ingest_feed_locked(p, items, now, counted_sigs)

def _ingest_feed_locked(p, items, now, counted_sigs):
    global recent_traffic
    existing = {h.get("sig") for h in recent_traffic}
    fresh = []
    for it in items:
        sig = f"{p['name']}|{it['id']}"
        if sig in existing or sig in counted_sigs:
            continue
        counted_sigs.add(sig)
        ts = min(int(it["time"]), now)
        fresh.append({"time": it["time"], "range": it["range"], "sid": it["service"], "message": it["text"],
                      "local_receive_time": ts, "sig": sig, "panel": p["name"]})
        if it["range"]:
            svc = service_label(it["text"], it["service"])
            _touch_range(svc, it["range"], hits_add=1, seen_at=ts, panel=p["name"])
            panel_ranges.setdefault(p["name"], set()).add(it["range"])
        # 🌟 Panel traffic er proti notun SMS auto group e (shudhu 2 minute er moddhe, restart e purano flood hobe na)
        if otp_forward_groups and it.get("text") and now - ts <= 120:
            num = it.get("number") or (str(it["range"])[:4] + "****")
            try:
                forward_traffic_to_group(num, service_label(it["text"], it["service"]), it["text"], it["range"], uniq=sig)
            except Exception as e:
                print(f"traffic forward error: {e}")
    if fresh:
        cutoff = now - 900
        merged = [h for h in fresh + recent_traffic if h.get("local_receive_time", 0) >= cutoff]
        merged.sort(key=lambda x: x.get("local_receive_time", 0), reverse=True)
        recent_traffic = merged[:200]

def voltx_console_listener():
    global recent_traffic, voltx_dynamic_data
    counted_sigs = set()
    cycle = 0

    def feed_job(p):
        _ingest_feed(p, panel_live_feed(p), int(time.time()), counted_sigs)

    def ranges_job(p):
        now2 = int(time.time())
        _items = panel_active_ranges(p)
        if p["type"] == "scarface":
            try: _hot_range_alert(p, _items)
            except Exception as _e: print(f"hot alert error: {_e}")
        for it in _items:
            r = str(it.get("range", "")).replace("+", "")
            if r:
                _touch_range(service_label("", it.get("service") or ""), r, hits_set=it.get("hits", 0), seen_at=now2, panel=p["name"])
                panel_ranges.setdefault(p["name"], set()).add(r)

    while True:
        try:
            now = int(time.time())
            for p in list(panels):
                if not p.get("enabled", True):
                    continue
                st = panel_state.setdefault(p["name"], {})
                if now >= st.get("next_feed", 0):
                    st["next_feed"] = now + 6
                    _run_panel_task(p, "feed", lambda p=p: feed_job(p))
                if now >= st.get("next_ranges", 0):
                    st["next_ranges"] = now + 120
                    _run_panel_task(p, "ranges", lambda p=p: ranges_job(p))

            gone = []
            for sid, s_data in list(voltx_dynamic_data.items()):
                for r in [r for r, rd in list(s_data["ranges"].items()) if now - rd["last_seen"] > 300]:
                    s_data["ranges"].pop(r, None)
                if not s_data["ranges"]:
                    gone.append(sid)
            for sid in gone:
                voltx_dynamic_data.pop(sid, None)
            if len(counted_sigs) > 5000:
                counted_sigs.clear()
            cycle += 1
            if cycle % 15 == 0:
                mark_dirty()
        except Exception as e:
            print(f"console listener error: {e}")
        time.sleep(3)

def handle_incoming_otp(sig, raw_number, msg_text, raw_service="Unknown", panel=None):
    global recent_success_otps
    detected_service = detect_service(msg_text, raw_service)

    with _otp_lock:
        post_group = sig not in group_sent_otps
        if post_group:
            group_sent_otps.add(sig)
        duplicate = sig in recent_success_otps
        owner_id = None
        if not duplicate:
            recent_success_otps.add(sig)
            last_8 = raw_number[-8:] if len(raw_number) > 8 else raw_number
            for active_num, uid in list(user_active_sessions.items()):
                if str(active_num).lstrip("+").endswith(last_8):
                    owner_id = uid
                    user_active_sessions.pop(active_num, None)
                    break

    # 1) user ke age OTP deo (sob cheye important)
    if owner_id:
        try: _cc = get_country_info(str(raw_number).lstrip("+"))[0]
        except Exception: _cc = None
        reward = get_otp_reward(detected_service, _cc, panel)
        update_user_stats(owner_id, reward, 0)
        add_user_otp_count(owner_id)
        user_balance = get_user(owner_id).get("balance", 0.0)
        deliver_to_inbox(owner_id, detected_service, raw_number, msg_text, user_balance, reward)
        try: ext_on_otp(owner_id, detected_service, raw_number, reward, panel, _cc)
        except Exception as _e: print(f"ext_on_otp error: {_e}")
        today_date = time.strftime("%Y-%m-%d")
        if daily_user_otps.get("date") != today_date:
            daily_user_otps["date"] = today_date
            daily_user_otps["users"] = {}
        uid_str = str(owner_id)
        daily_user_otps["users"][uid_str] = daily_user_otps["users"].get(uid_str, 0) + 1

    # 2) tarpor group (queue te, user ke delay kore na)
    if post_group and otp_forward_groups:
        forward_traffic_to_group(raw_number, detected_service, msg_text)

    if not duplicate:
        update_daily_stat("otps", 1)
        try: ext_panel_seen(panel)
        except Exception: pass
        mark_dirty()

def _run_panel_task(p, key, fn):
    """Panel er kaj alada thread e (ekta slow panel onno panel ke atkabe na). Ek panel e ek kaj ekbar e."""
    st = panel_state.setdefault(p["name"], {})
    if st.get(key + "_busy"):
        return
    st[key + "_busy"] = True
    def job():
        try:
            fn()
        except Exception as e:
            print(f"{key} error [{p.get('name')}]: {e}")
        finally:
            st[key + "_busy"] = False
    _pool.submit(job)

def mark_dirty():
    global _dirty
    _dirty = True

def autosave_thread():
    global _dirty
    while True:
        time.sleep(10)
        if _dirty:
            _dirty = False
            save_local_data()

def voltx_sms_listener():
    global recent_success_otps, group_sent_otps
    group_sent_otps = set(recent_success_otps)  # restart e purano OTP abar group e jabe na

    def poll_job(p):
        for o in panel_poll_otps(p):
            handle_incoming_otp(o["id"], o["number"], o["text"], o.get("service", "Unknown"), o.get("panel") or p["name"])

    while True:
        try:
            now = time.time()
            for p in list(panels):
                if not p.get("enabled", True):
                    continue
                st = panel_state.setdefault(p["name"], {})
                if now < st.get("next_poll", 0):
                    continue
                st["next_poll"] = now + PANEL_TYPES[p["type"]]["poll"]
                _run_panel_task(p, "poll", lambda p=p: poll_job(p))
            if len(recent_success_otps) > 800:
                recent_success_otps = set(list(recent_success_otps)[-400:])
                mark_dirty()
            if len(group_sent_otps) > 800:
                group_sent_otps = set(list(group_sent_otps)[-400:])
        except Exception as e:
            print(f"sms listener error: {e}")
        time.sleep(0.5)

# ==========================================
# Hybrid Database Initialization
# ==========================================
def init_sqlite():
    conn = _db()
    try: conn.execute("PRAGMA journal_mode=WAL")
    except Exception: pass
    cursor = conn.cursor()
    cursor.execute("CREATE TABLE IF NOT EXISTS users (user_id INTEGER PRIMARY KEY, first_name TEXT DEFAULT 'User', balance REAL DEFAULT 0.0, total_invites INTEGER DEFAULT 0)")
    try: cursor.execute("ALTER TABLE users ADD COLUMN first_name TEXT DEFAULT 'User'")
    except sqlite3.OperationalError: pass
    try: cursor.execute("ALTER TABLE users ADD COLUMN total_otps INTEGER DEFAULT 0")
    except sqlite3.OperationalError: pass
    conn.commit()
    conn.close()

def migrate_sqlite_to_firebase():
    global db_firebase, user_cache
    if not db_firebase: return
    _ensure_firebase()
    try:
        conn = _db()
        cursor = conn.cursor()
        cursor.execute("SELECT user_id, first_name, balance, total_invites FROM users")
        rows = cursor.fetchall()
        if not rows: return conn.close()
        
        count = 0
        batch = db_firebase.batch()
        for row in rows:
            uid, fname, bal, inv = row
            doc_ref = db_firebase.collection('users').document(str(uid))
            batch.set(doc_ref, {"user_id": uid, "first_name": fname, "balance": firestore.Increment(bal), "total_invites": firestore.Increment(inv)}, merge=True)
            count += 1
            if count % 400 == 0:
                batch.commit()
                batch = db_firebase.batch()
        if count % 400 != 0: batch.commit()
        cursor.execute("DELETE FROM users")
        conn.commit()
        conn.close()
        user_cache.clear()
    except Exception as e: print(f"Migration Error: {e}")

def _restore_firebase_cred():
    """Hosting reset hole temp_firebase.json hariye jay. Tai Firebase key ei jaygagulo theke ferot ane:
    1) Environment variable FIREBASE_JSON (poora JSON ba base64)  2) firebase_key.json file (bot.py er pashe deploy kora)"""
    raw = (os.environ.get("FIREBASE_JSON") or "").strip()
    data = None
    if raw:
        try:
            data = json.loads(raw)
        except Exception:
            try:
                data = json.loads(base64.b64decode(raw).decode("utf-8"))
            except Exception as e:
                print(f"FIREBASE_JSON read error: {e}")
    elif os.path.exists("firebase_key.json"):
        try:
            with open("firebase_key.json", "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception as e:
            print(f"firebase_key.json read error: {e}")
    if not data and INLINE_FIREBASE_B64:
        try:
            data = json.loads(base64.b64decode(INLINE_FIREBASE_B64).decode("utf-8"))
        except Exception as e:
            print(f"INLINE_FIREBASE_B64 read error: {e}")
    if data:
        try:
            with open("temp_firebase.json", "w") as f:
                json.dump(data, f)
        except Exception as e:
            print(f"Firebase key write error: {e}")

def init_firebase_from_file():
    global current_db_mode, db_firebase, bot_settings, force_join_status, force_join_channels, otp_forward_groups, otp_button_link, panels, panel_pending, voltx_auto_mode
    _restore_firebase_cred()
    if os.path.exists("temp_firebase.json"):
        try:
            _ensure_firebase()
            if not firebase_admin._apps: 
                firebase_admin.initialize_app(credentials.Certificate("temp_firebase.json"))
            db_firebase = firestore.client()
            doc = db_firebase.collection('settings').document('bot_config').get()   # connection test (fail hole SQLite e thakbe)
            current_db_mode = "firebase"
            print("✅ Firebase Auto-Connected on Startup!")
            if doc.exists:
                data = doc.to_dict()
                if "bot_settings" in data: bot_settings.update(data["bot_settings"])
                if "force_join_status" in data: force_join_status = data["force_join_status"]
                if "force_join_channels" in data: force_join_channels = data["force_join_channels"]
                if "otp_forward_groups" in data: otp_forward_groups = data["otp_forward_groups"]
                if "otp_button_link" in data: otp_button_link = data["otp_button_link"]
                if "panels" in data: panels = data["panels"]
                _purge_dead_panels()
                if "voltx_auto_mode" in data: voltx_auto_mode = data["voltx_auto_mode"]
                print("✅ Settings synced from Firebase!")

            # 🌟 One-Time Sync on Startup (বট চালু হওয়ার সময় অটো সিঙ্ক)
            try:
                local_users = set()
                if os.path.exists(USERS_LIST_FILE):
                    with open(USERS_LIST_FILE, "r") as f:
                        local_users = set(json.load(f))
                
                docs = db_firebase.collection('users').select([]).stream()
                fb_users = set(int(doc.id) for doc in docs)
                
                combined_users = local_users.union(fb_users)
                if len(combined_users) > len(local_users):
                    with open(USERS_LIST_FILE, "w") as f:
                        json.dump(list(combined_users), f)
                    print(f"✅ Auto-Synced {len(fb_users)} users on Startup!")
            except Exception as e:
                print(f"Startup Sync Error: {e}")

        except Exception as e:
            current_db_mode = "sqlite"
            db_firebase = None
            print(f"❌ Firebase Auto-Connect Error: {e}")
            print("⚠️ Firebase connect hoyni, bot SQLite diye chalbe. Firebase Console > Firestore Database > Create database kora ache kina dekhun.")

def get_user(user_id):
    global current_db_mode, db_firebase, user_cache
    if user_id in user_cache: return user_cache[user_id]
    if current_db_mode == "firebase" and db_firebase:
        doc = db_firebase.collection('users').document(str(user_id)).get()
        if doc.exists:
            user_data = doc.to_dict()
            user_cache[user_id] = user_data 
            return user_data
        return None
    else: 
        conn = _db()
        cursor = conn.cursor()
        cursor.execute("SELECT first_name, balance, total_invites, COALESCE(total_otps, 0) FROM users WHERE user_id = ?", (user_id,))
        row = cursor.fetchone()
        conn.close()
        if row: 
            user_data = {"user_id": user_id, "first_name": row[0], "balance": row[1], "total_invites": row[2], "total_otps": row[3]}
            user_cache[user_id] = user_data 
            return user_data
        return None

def add_user(user_id, first_name="User"):
    global current_db_mode, db_firebase, user_cache
    add_to_broadcast_list(user_id) 
    if user_id in user_cache and user_cache[user_id]["first_name"] == first_name: return 
    
    if current_db_mode == "firebase" and db_firebase:
        doc_ref = db_firebase.collection('users').document(str(user_id))
        if not doc_ref.get().exists:
            new_data = {"user_id": user_id, "first_name": first_name, "balance": 0.0, "total_invites": 0, "total_otps": 0}
            doc_ref.set(new_data)
            user_cache[user_id] = new_data
        else: 
            doc_ref.update({"first_name": first_name})
            if user_id in user_cache: user_cache[user_id]["first_name"] = first_name
    else: 
        conn = _db()
        cursor = conn.cursor()
        cursor.execute("INSERT OR IGNORE INTO users (user_id, first_name, balance, total_invites) VALUES (?, ?, 0.0, 0)", (user_id, first_name))
        cursor.execute("UPDATE users SET first_name = ? WHERE user_id = ?", (first_name, user_id))
        conn.commit()
        conn.close()
        if user_id not in user_cache: user_cache[user_id] = {"user_id": user_id, "first_name": first_name, "balance": 0.0, "total_invites": 0, "total_otps": 0}
        else: user_cache[user_id]["first_name"] = first_name

def update_user_stats(user_id, balance_add, invite_add):
    global current_db_mode, db_firebase, user_cache
    bal_add = float(balance_add)
    inv_add = int(invite_add)
    
    if user_id not in user_cache:
        get_user(user_id) # Ensure user is loaded
        
    if user_id in user_cache:
        user_cache[user_id]["balance"] = round(user_cache[user_id]["balance"] + bal_add, 2) # 🌟 Fix: Round balance
        user_cache[user_id]["total_invites"] += inv_add
        
    if current_db_mode == "firebase" and db_firebase:
        for _try in range(3):
            try:
                db_firebase.collection('users').document(str(user_id)).set({"balance": firestore.Increment(bal_add), "total_invites": firestore.Increment(inv_add)}, merge=True)
                break
            except Exception as e:
                print(f"firebase balance retry {_try+1}: {e}")
                time.sleep(0.5 * (_try + 1))
    else: 
        conn = _db()
        cursor = conn.cursor()
        cursor.execute("UPDATE users SET balance = balance + ?, total_invites = total_invites + ? WHERE user_id = ?", (bal_add, inv_add, user_id))
        conn.commit()
        conn.close()

def add_user_otp_count(user_id, n=1):
    if user_id not in user_cache:
        get_user(user_id)
    if user_id in user_cache:
        user_cache[user_id]["total_otps"] = user_cache[user_id].get("total_otps", 0) + n
    try:
        if current_db_mode == "firebase" and db_firebase:
            db_firebase.collection('users').document(str(user_id)).set({"total_otps": firestore.Increment(n)}, merge=True)
        else:
            conn = _db()
            conn.execute("UPDATE users SET total_otps = COALESCE(total_otps, 0) + ? WHERE user_id = ?", (n, user_id))
            conn.commit()
            conn.close()
    except Exception as e:
        print(f"otp count error: {e}")

def get_total_users(): return len(get_all_user_ids()) 

def get_top_users(limit=5):
    global current_db_mode, db_firebase
    if current_db_mode == "firebase" and db_firebase:
        docs = db_firebase.collection('users').order_by('balance', direction=firestore.Query.DESCENDING).limit(limit).stream()
        return [(doc.to_dict().get("user_id"), doc.to_dict().get("first_name", "User"), doc.to_dict().get("balance")) for doc in docs]
    else:
        conn = _db()
        cursor = conn.cursor()
        cursor.execute("SELECT user_id, first_name, balance FROM users ORDER BY balance DESC LIMIT ?", (limit,))
        rows = cursor.fetchall()
        conn.close()
        return rows

# ==========================================
# Sub-Menu Builders
# ==========================================
def get_otp_group_keyboard():
    kb = {"inline_keyboard": []}
    
    link_display = otp_button_link if otp_button_link else "Not Set"
    if len(link_display) > 25: link_display = link_display[:25] + "..."
    kb["inline_keyboard"].append([{"text": f"Link: {link_display}", "callback_data": "edit_otp_link", "icon_custom_emoji_id": "5420517437885943844", "style": "primary"}])
    
    mc_link = bot_settings.get("main_channel_link", "")
    mc_display = mc_link if mc_link else "Not Set"
    if len(mc_display) > 25: mc_display = mc_display[:25] + "..."
    kb["inline_keyboard"].append([{"text": f"Main Channel: {mc_display}", "callback_data": "edit_main_channel", "icon_custom_emoji_id": "5429353834881261942", "style": "primary"}])
    
    if otp_forward_groups:
        grp = otp_forward_groups[0]
        kb["inline_keyboard"].append([{"text": f"Delete Group: {grp}", "callback_data": "del_otp_group_0", "icon_custom_emoji_id": "5422557736330106570", "style": "danger"}])
        
    kb["inline_keyboard"].append([{"text": "Set Forward Group", "callback_data": "add_otp_group", "icon_custom_emoji_id": "5429501315468270290", "style": "success"}])
    kb["inline_keyboard"].append([{"text": "BACK", "callback_data": "back_to_admin", "icon_custom_emoji_id": "5267490665117275176", "style": "danger"}])
    return kb

def get_force_join_keyboard():
    kb = {"inline_keyboard": []}
    status_text = "STATUS: ON" if force_join_status else "STATUS: OFF"
    status_icon = "5352694861990501856" if force_join_status else "5420130255174145507"
    
    kb["inline_keyboard"].append([{"text": status_text, "callback_data": "toggle_fj", "icon_custom_emoji_id": status_icon, "style": "primary" if force_join_status else "danger"}])
    
    for idx, ch in enumerate(force_join_channels):
        name = ch.get("username", ch.get("title", f"Channel {idx}"))
        kb["inline_keyboard"].append([{"text": f"Delete: {name}", "callback_data": f"del_fj_{idx}", "icon_custom_emoji_id": "5438178416421544431", "style": "danger"}])
        
    kb["inline_keyboard"].append([{"text": "Add Channel", "callback_data": "add_fj", "icon_custom_emoji_id": "5429501315468270290", "style": "success"}])
    kb["inline_keyboard"].append([{"text": "Back", "callback_data": "back_to_admin", "icon_custom_emoji_id": "5438541186539232243", "style": "primary"}])
    return kb

def get_force_join_alert_keyboard():
    kb = {"inline_keyboard": []}
    for ch in force_join_channels:
        name = ch.get("title", ch.get("username", "Our Channel"))
        url = ch.get("invite_link", "")
        if not url and ch.get("username"): url = f"https://t.me/{ch['username'].replace('@', '')}"
        # 🌟 Join বাটনে প্রিমিয়াম লিংক ইমোজি
        kb["inline_keyboard"].append([{"text": f"JOIN {name}", "url": url, "icon_custom_emoji_id": "5420517437885943844", "style": "danger"}])
    
    # 🌟 Verify বাটনে প্রিমিয়াম টিকমার্ক ইমোজি
    kb["inline_keyboard"].append([{"text": "VERIFY", "callback_data": "check_fj_joined", "icon_custom_emoji_id": "5352694861990501856", "style": "success"}])
    return kb

PANELS_TITLE = "🔌 <b>PANEL MANAGER</b>\nVoltx, Zenex, MK, ScarFace, AX Number sob ekshathe cholbe. Panel add korun ba ON/OFF korun:"

def get_panels_keyboard():
    kb = {"inline_keyboard": []}
    status_text = "AUTO MODE: ON" if voltx_auto_mode else "AUTO MODE: OFF"
    status_icon = "5352694861990501856" if voltx_auto_mode else "5420130255174145507"
    kb["inline_keyboard"].append([{"text": status_text, "callback_data": "toggle_vk", "icon_custom_emoji_id": status_icon, "style": "primary" if voltx_auto_mode else "danger"}])
    for idx, p in enumerate(panels):
        key = p.get("key", "")
        masked = f"{key[:4]}...{key[-4:]}" if len(key) > 8 else "****"
        on = p.get("enabled", True)
        kb["inline_keyboard"].append([
            {"text": f"{'ON' if on else 'OFF'}: {p['name']} {masked}", "callback_data": f"tgl_panel_{idx}", "icon_custom_emoji_id": "5352694861990501856" if on else "5420130255174145507", "style": "success" if on else "danger"},
            {"text": "DEL", "callback_data": f"del_panel_{idx}", "icon_custom_emoji_id": "5438178416421544431", "style": "danger"}
        ])
    kb["inline_keyboard"].append([{"text": "Add Panel", "callback_data": "add_panel", "icon_custom_emoji_id": "5429501315468270290", "style": "success"}])
    kb["inline_keyboard"].append([{"text": "Back", "callback_data": "back_to_admin", "icon_custom_emoji_id": "5438541186539232243", "style": "primary"}])
    return kb

def _read_msg_text(message):
    """Message er text, na hole pathano .txt/.csv file er lekha."""
    doc = message.get("document")
    if doc:
        if (doc.get("file_size") or 0) > 5 * 1024 * 1024:
            raise ValueError("File onek boro (max 5MB)")
        info = S.get(BASE_URL + "getFile", params={"file_id": doc["file_id"]}).json()
        fp = info["result"]["file_path"]
        raw = S.get(f"https://api.telegram.org/file/bot{BOT_TOKEN}/{fp}", timeout=60).content
        fname = str(doc.get("file_name", "")).lower()
        if fname.endswith(".xlsx") or fname.endswith(".xlsm") or raw[:2] == b"PK":
            return _xlsx_text(raw)                      # Excel file: cell gulo line by line
        if fname.endswith(".xls") or raw[:4] == b"\xd0\xcf\x11\xe0":
            raise ValueError("Purano .xls support kore na. Excel e Save As > .xlsx ba .csv/.txt kore pathan")
        return raw.decode("utf-8", "ignore")
    return message.get("text") or ""

def _xlsx_text(raw):
    """Excel (.xlsx) theke sob cell er value, ekta line e ekta. Extra library lage na (RAM kom)."""
    import io, zipfile
    from decimal import Decimal
    import xml.etree.ElementTree as ET
    zf = zipfile.ZipFile(io.BytesIO(raw))
    shared = []
    if "xl/sharedStrings.xml" in zf.namelist():
        with zf.open("xl/sharedStrings.xml") as f:
            for _ev, el in ET.iterparse(f):
                if el.tag.endswith("}si"):
                    shared.append("".join(t.text or "" for t in el.iter() if t.tag.endswith("}t")))
                    el.clear()
    out = []
    for name in sorted(n for n in zf.namelist() if n.startswith("xl/worksheets/") and n.endswith(".xml")):
        with zf.open(name) as f:
            ctype, vtxt, inl = None, None, ""
            for ev, el in ET.iterparse(f, events=("start", "end")):
                tag = el.tag.rsplit("}", 1)[-1]
                if ev == "start" and tag == "c":
                    ctype, vtxt, inl = el.get("t"), None, ""
                elif ev == "end":
                    if tag == "v":
                        vtxt = el.text or ""
                    elif tag == "t":
                        inl += el.text or ""
                    elif tag == "c":
                        val = ""
                        if ctype == "s" and vtxt not in (None, ""):
                            try: val = shared[int(vtxt)]
                            except Exception: val = ""
                        elif ctype == "inlineStr":
                            val = inl
                        elif vtxt:
                            val = vtxt
                            if "E" in val.upper():
                                try: val = format(Decimal(val), "f")
                                except Exception: pass
                            if val.endswith(".0"): val = val[:-2]
                        if val: out.append(val.strip())
                        el.clear()
    return "\n".join(out)

def send_text_document(chat_id, filename, content, caption=""):
    try:
        S.post(BASE_URL + "sendDocument", data={"chat_id": chat_id, "caption": caption},
               files={"document": (filename, content.encode("utf-8"))}, timeout=60)
    except Exception as e:
        print(f"send document error: {e}")

def get_panel_type_keyboard():
    kb = {"inline_keyboard": []}
    for t, info in PANEL_TYPES.items():
        kb["inline_keyboard"].append([{"text": info["label"], "callback_data": f"addp_{t}", "style": "primary"}])
    kb["inline_keyboard"].append([{"text": "Back", "callback_data": "manage_voltx", "icon_custom_emoji_id": "5438541186539232243", "style": "danger"}])
    return kb

def get_main_keyboard(user_id):
    S_ = _with_style
    keyboard_layout = [
        [
            S_({"text": "GET NUMBER", "icon_custom_emoji_id": "5456259593082522998"}, "mm_get"),
            S_({"text": "CUSTOM RANGE", "icon_custom_emoji_id": "5352922460897452503"}, "mm_custom")
        ],
        [
            S_({"text": "BALANCE", "icon_custom_emoji_id": "5429105001655999635"}, "mm_profile"),
            S_({"text": "TRAFFIC", "icon_custom_emoji_id": "5429571662737611814"}, "mm_traffic")
        ],
        [
            S_({"text": "2FA ONLINE"}, "mm_2fa"),
            S_({"text": "HISTORY"}, "mm_history")
        ]
    ]
    if _is_admin(user_id):
        keyboard_layout.append([S_({"text": "OWNER PANEL", "icon_custom_emoji_id": "5429427051188756948"}, "mm_owner")])
    return {"keyboard": keyboard_layout, "resize_keyboard": True}

def get_admin_inline_keyboard():
    global current_db_mode
    db_status = "SQLITE ACTIVE" if current_db_mode == "sqlite" else "FIREBASE ACTIVE"
    
    return {
        "inline_keyboard": [
            [
                {
                    "text": "PANELS", 
                    "callback_data": "manage_voltx", 
                    "icon_custom_emoji_id": "5240122519326860770", 
                    "style": "danger"
                }
            ],
            [
                {
                    "text": "BROADCAST", 
                    "callback_data": "broadcast_menu", 
                    "icon_custom_emoji_id": "5296633779157243809", 
                    "style": "primary"
                },
                {
                    "text": "FORCE JOIN", 
                    "callback_data": "manage_fj", 
                    "icon_custom_emoji_id": "5429353834881261942", 
                    "style": "success"
                }
            ],
            [
                {
                    "text": "OTP GROUP", 
                    "callback_data": "manage_otp_group", 
                    "icon_custom_emoji_id": "5429208347159077664", 
                    "style": "danger"
                },
                {
                    "text": "USER CONTROL", 
                    "callback_data": "user_control", 
                    "icon_custom_emoji_id": "5429274992166609833", 
                    "style": "primary"
                }
            ],
            [
                {
                    "text": "DXA CONTROL", 
                    "callback_data": "dxa_control", 
                    "icon_custom_emoji_id": "5240451569656308978", 
                    "style": "danger"
                }
            ],
            [
                {
                    "text": "SERVICES",
                    "callback_data": "manage_services",
                    "style": "primary"
                }
            ],
            [
                {
                    "text": "TOOLS (PROFIT / STATS / GUARD / BAN)",
                    "callback_data": "x_home",
                    "style": "success"
                }
            ],
            [
                {
                    "text": "UPDATE BOT",
                    "callback_data": "update_bot",
                    "style": "primary"
                }
            ],
            [
                {
                    "text": "BACKUP NOW",
                    "callback_data": "backup_now",
                    "style": "success"
                },
                {
                    "text": "RESTORE",
                    "callback_data": "restore_data",
                    "style": "danger"
                }
            ],
            [
                {
                    "text": "EDIT TEXTS", 
                    "callback_data": "edit_texts", 
                    "style": "success"
                }
            ],
            [
                {
                    "text": "UPLOAD FIREBASE", 
                    "callback_data": "upload_firebase", 
                    "icon_custom_emoji_id": "5429362935916962442", 
                    "style": "primary"
                }
            ],
            [
                {
                    "text": db_status, 
                    "callback_data": "db_status", 
                    "icon_custom_emoji_id": "5429591316507963112", 
                    "style": "success"
                }
            ],
            [
                {
                    "text": "CLOSE", 
                    "callback_data": "close_panel", 
                    "icon_custom_emoji_id": "5438541186539232243", 
                    "style": "danger"
                }
            ]
        ]
    }

def dxa_control_keyboard():
    grp = bot_settings.get("w_group", "")
    grp_status = grp if grp else "NOT SET"
    sup = bot_settings.get("support_link", "")
    sup_status = (sup[:20] + "...") if len(sup) > 20 else (sup or "NOT SET")
    return {"inline_keyboard": [
        [{"text": f"MIN WITHDRAW: {bot_settings['min_withdraw']}", "icon_custom_emoji_id": "5352877703043258544", "callback_data": "dxa_min_w", "style": "success"},
         {"text": "OTP CONTROL", "icon_custom_emoji_id": "5190576863226933563", "callback_data": "dxa_otp_control", "style": "primary"}],
        [{"text": f"COOLDOWN: {bot_settings['cooldown']}s", "icon_custom_emoji_id": "5337172996211648018", "callback_data": "dxa_cool", "style": "primary"}],
        [{"text": f"NUM/REQ: {bot_settings['num_req']}", "icon_custom_emoji_id": "5337132498965010628", "callback_data": "dxa_num_req", "style": "success"},
         {"text": "W. METHODS", "icon_custom_emoji_id": "5190899075968441286", "callback_data": "manage_w_methods", "style": "primary"}],
        [{"text": f"W. GROUP: {grp_status}", "icon_custom_emoji_id": "5420517437885943844", "callback_data": "dxa_w_group", "style": "success"}],
        [{"text": "BUTTON COLOR", "callback_data": "dxa_color", "style": "primary"},
         {"text": "BUTTON SIZE", "callback_data": "dxa_size", "style": "success"}],
        [{"text": "BACK", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "back_to_admin", "style": "danger"}]
    ]}

def _color_label(kind):
    v = bot_settings.get(f"btn_color_{kind}")
    if not v:
        return f"DEFAULT ({COLOR_LABELS.get(DEFAULT_STYLE.get(kind, 'primary'), '')})"
    return COLOR_LABELS.get(v, v)

def _kind_group(kind):
    for g, (_t, kinds) in COLOR_GROUPS.items():
        if kind in kinds:
            return g
    return "main"

def color_home_keyboard():
    kb = {"inline_keyboard": []}
    for g, (title, _k) in COLOR_GROUPS.items():
        kb["inline_keyboard"].append([{"text": title, "callback_data": f"colgrp_{g}", "style": "primary"}])
    kb["inline_keyboard"].append([{"text": "RESET ALL COLORS (DEFAULT)", "callback_data": "colreset_all", "style": "danger"}])
    kb["inline_keyboard"].append([{"text": "BACK", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "dxa_control", "style": "danger"}])
    return kb

def color_group_keyboard(g):
    kb = {"inline_keyboard": []}
    for kind in COLOR_GROUPS[g][1]:
        b = {"text": f"{KIND_TITLES[kind]}: {_color_label(kind)}", "callback_data": f"colkind_{kind}"}
        _with_style(b, kind)          # button nijei ekhon er colour e dekhay
        kb["inline_keyboard"].append([b])
    kb["inline_keyboard"].append([{"text": "BACK", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "dxa_color", "style": "danger"}])
    return kb

def size_home_keyboard():
    kb = {"inline_keyboard": []}
    for kind, title in COLOR_KINDS.items():
        n = _cols(kind)
        kb["inline_keyboard"].append([{"text": f"{title}: {n} per row ({SIZE_NAMES[n]})", "callback_data": f"sizekind_{kind}", "style": "primary"}])
    kb["inline_keyboard"].append([{"text": "BACK", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "dxa_control", "style": "danger"}])
    return kb

def size_pick_keyboard(kind):
    cur = _cols(kind)
    kb = {"inline_keyboard": []}
    for n in (1, 2, 3, 4):
        tick = " ✅" if n == cur else ""
        kb["inline_keyboard"].append([{"text": f"{n}{tick}", "callback_data": f"sizeset_{kind}_{n}", "style": "success" if n == cur else "primary"} for _ in range(n)])
    kb["inline_keyboard"].append([{"text": "BACK", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "dxa_size", "style": "danger"}])
    return kb

def color_pick_keyboard(kind):
    cur = bot_settings.get(f"btn_color_{kind}") or ""
    kb = {"inline_keyboard": []}
    row = []
    for key in ["primary", "success", "danger", "default"] + (["mixed"] if kind in MIXABLE else []):
        b = {"text": COLOR_LABELS[key] + (" ✅" if key == cur else ""), "callback_data": f"colset_{kind}_{key}"}
        if key in ("primary", "success", "danger"):
            b["style"] = key            # button nijei oi colour e = live preview
        row.append(b)
        if len(row) == 2:
            kb["inline_keyboard"].append(row); row = []
    if row: kb["inline_keyboard"].append(row)
    kb["inline_keyboard"].append([{"text": "♻️ RESET (ORIGINAL DEFAULT)" + (" ✅" if not cur else ""), "callback_data": f"colset_{kind}_reset"}])
    kb["inline_keyboard"].append([{"text": "BACK", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"colgrp_{_kind_group(kind)}", "style": "danger"}])
    return kb

def dxa_otp_control_keyboard():
    kb = {"inline_keyboard": [
        [{"text": f"Default Rate: {bot_settings['otp_default_rate']}", "icon_custom_emoji_id": "5352877703043258544", "callback_data": "dxa_def_rate", "style": "primary"}],
        [{"text": "Set Service Rate", "icon_custom_emoji_id": "5395444784611480792", "callback_data": "dxa_srv_rate", "style": "success"}],
        [{"text": "SET COUNTRY RATE", "icon_custom_emoji_id": "5395444784611480792", "callback_data": "dxa_cty_rate", "style": "primary"}],
        [{"text": "PANEL COUNTRY RATE", "icon_custom_emoji_id": "5395444784611480792", "callback_data": "dxa_pcr", "style": "success"}]
    ]}
    for _cc, _rt in (bot_settings.get("otp_country_rates") or {}).items():
        _nm = COUNTRY_CODES.get(_cc, "+" + _cc)
        kb["inline_keyboard"].append([{"text": f"Delete: {_nm} ({float(_rt):.2f})", "callback_data": f"del_cty_rate_{_cc}", "style": "danger"}])
    
    # অ্যাড করা স্পেসিফিক সার্ভিস রেটগুলো ডায়নামিক ইনলাইন বাটন হিসেবে দেখানোর জন্য
    for srv_name, rate in bot_settings.get("otp_service_rates", {}).items():
        app_info = PREMIUM_APPS.get(srv_name, PREMIUM_APPS["Other"])
        kb["inline_keyboard"].append([{"text": f"Delete: {srv_name} ({rate})", "icon_custom_emoji_id": app_info["id"], "callback_data": f"del_srv_rate_{srv_name}", "style": "danger"}])
        
    kb["inline_keyboard"].append([{"text": "BACK", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "dxa_control", "style": "danger"}])
    return kb
    
PCR_TITLE = "🔌 <b>PANEL COUNTRY RATE</b>\nProti panel er jonno alada country OTP rate. Kon panel?"

def get_pcr_panels_keyboard():
    kb = {"inline_keyboard": []}
    pcr = bot_settings.get("panel_country_rates") or {}
    for idx, p in enumerate(panels):
        n = len(pcr.get(p["name"]) or {})
        kb["inline_keyboard"].append([{"text": f"{p['name']} ({n} rate)", "callback_data": f"pcr_p_{idx}", "style": "primary"}])
    kb["inline_keyboard"].append([{"text": "BACK", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "dxa_otp_control", "style": "danger"}])
    return kb

def pcr_panel_text(idx):
    if not (0 <= idx < len(panels)):
        return PCR_TITLE
    pn = panels[idx]["name"]
    rates = (bot_settings.get("panel_country_rates") or {}).get(pn) or {}
    lines = "\n".join(f"{html.escape(COUNTRY_CODES.get(cc, '+' + cc))} = {float(rt):.2f}" for cc, rt in rates.items()) or "<i>Kono rate set kora nei</i>"
    return (f"🌍 <b>{html.escape(pn)} · COUNTRY OTP RATE</b>\n"
            f"Ei panel er OTP te ei rate lagbe. Set na thakle normal country/service/default rate lagbe.\n\n{lines}")

def pcr_available_lines(idx):
    """Ei panel e ekhon je country gulo available, 'Name - Rate' format e (SET RATE e paste korar moto)."""
    if not (0 <= idx < len(panels)):
        return []
    pn = panels[idx]["name"]
    ccs = set()
    for r in list(panel_ranges.get(pn, ())):
        if str(r).isdigit():
            ccs.add(get_country_info(r)[0])
    for sd in list(voltx_dynamic_data.values()):
        for r, rd in list(sd["ranges"].items()):
            if pn in (rd.get("ph") or {}) and str(r).isdigit():
                ccs.add(get_country_info(r)[0])
    rows = []
    for cc in ccs:
        if cc not in COUNTRY_CODES:
            continue
        plain = COUNTRY_CODES[cc].split(" ", 1)[-1]
        hit = find_country_code(plain)
        label = plain if (hit and hit[0] == cc) else cc
        rows.append((label.lower(), f"{label} - {get_otp_reward('Other', cc, pn):.2f}"))
    return [t for _, t in sorted(rows)]

def pcr_available_ccs(idx):
    if not (0 <= idx < len(panels)):
        return set()
    pn = panels[idx]["name"]
    ccs = set()
    for r in list(panel_ranges.get(pn, ())):
        if str(r).isdigit():
            ccs.add(get_country_info(r)[0])
    for sd in list(voltx_dynamic_data.values()):
        for r, rd in list(sd["ranges"].items()):
            if pn in (rd.get("ph") or {}) and str(r).isdigit():
                ccs.add(get_country_info(r)[0])
    return {cc for cc in ccs if cc in COUNTRY_CODES}

_RATE_LINE = re.compile(r"^\s*(.+?)[\s\-:=]+(\d+(?:\.\d+)?)\s*$")

def apply_panel_rates(idx, text):
    """'Country - 0.30' / 'Country 0.30' lines + 'All - 0.00' (ei panel er shob available country). Order e kaj hoy, tai All shesh e dile shobar upor boshe."""
    pname = panels[idx]["name"]
    store = bot_settings.setdefault("panel_country_rates", {}).setdefault(pname, {})
    ok_lines, bad_lines = [], []
    for line in str(text).splitlines():
        if not line.strip():
            continue
        m = _RATE_LINE.match(line)
        if not m:
            bad_lines.append(line.strip()); continue
        nm, val = m.group(1).strip(), float(m.group(2))
        if nm.lower() in ("all", "sob", "shob", "*"):
            ccs = pcr_available_ccs(idx)
            if not ccs:
                bad_lines.append(line.strip() + "  (ekhono kono country nei)"); continue
            for cc in ccs:
                store[cc] = val
            ok_lines.append(f"ALL ({len(ccs)} country) = {val:.2f}")
            continue
        hit = find_country_code(nm)
        if not hit:
            bad_lines.append(line.strip()); continue
        store[hit[0]] = val
        ok_lines.append(f"{hit[1]} = {val:.2f}")
    return ok_lines, bad_lines

def get_pcr_keyboard(idx):
    kb = {"inline_keyboard": []}
    if 0 <= idx < len(panels):
        pn = panels[idx]["name"]
        for cc, rt in ((bot_settings.get("panel_country_rates") or {}).get(pn) or {}).items():
            kb["inline_keyboard"].append([{"text": f"Delete: {COUNTRY_CODES.get(cc, '+' + cc)} ({float(rt):.2f})", "callback_data": f"pcr_del_{idx}_{cc}", "style": "danger"}])
        kb["inline_keyboard"].append([{"text": "SET RATE", "icon_custom_emoji_id": "5395444784611480792", "callback_data": f"pcr_set_{idx}", "style": "success"},
                                      {"text": "LIST COUNTRIES", "callback_data": f"pcr_list_{idx}", "style": "primary"}])
    kb["inline_keyboard"].append([{"text": "BACK", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "dxa_pcr", "style": "danger"}])
    return kb

def dxa_manage_w_methods_keyboard():
    kb = {"inline_keyboard": []}
    for idx, method in enumerate(bot_settings.get("w_methods", [])):
        kb["inline_keyboard"].append([{"text": f"Delete: {method}", "callback_data": f"del_w_method_{idx}", "style": "danger"}])
    kb["inline_keyboard"].append([{"text": "Add Method", "callback_data": "add_w_method", "style": "success"}])
    kb["inline_keyboard"].append([{"text": "BACK", "callback_data": "dxa_control", "style": "primary"}])
    return kb

SERVICES_TITLE = ("🧩 <b>SERVICES CONTROL</b>\n"
                  "✅ = user menu te dekhabe · ➕ = lukano\n"
                  "<i>Kono ✅ na thakle sob service dekhabe. Tap kore on/off korun.</i>")

def get_services_admin_keyboard():
    allow = [str(a) for a in (bot_settings.get("allowed_services") or [])]
    allow_l = {a.lower() for a in allow}

    def _hits(s):
        try:
            return sum(rd["hits"] for rd in voltx_dynamic_data[s]["ranges"].values())
        except Exception:
            return 0
    live = sorted([s for s in list(voltx_dynamic_data.keys()) if str(s).lower() != "other"], key=_hits, reverse=True)
    names, seen = [], set()
    for n in allow + live:
        if str(n).lower() not in seen:
            seen.add(str(n).lower())
            names.append(str(n))
    kb = {"inline_keyboard": []}
    row = []
    for n in names[:60]:
        on = n.lower() in allow_l
        row.append({"text": ("✅ " if on else "➕ ") + n, "callback_data": ("svt_" + n)[:60], "style": "success" if on else "primary"})
        if len(row) == 2:
            kb["inline_keyboard"].append(row)
            row = []
    if row:
        kb["inline_keyboard"].append(row)
    kb["inline_keyboard"].append([
        {"text": "ADD MANUALLY", "callback_data": "svc_add", "style": "success"},
        {"text": "SHOW ALL", "callback_data": "svc_all", "style": "danger"}])
    kb["inline_keyboard"].append([{"text": "BACK", "callback_data": "back_to_admin", "icon_custom_emoji_id": "5438541186539232243", "style": "primary"}])
    return kb

def get_user_control_keyboard():
    return {
        "inline_keyboard": [
            [{"text": "USER PROFILE", "icon_custom_emoji_id": "5352861489541714456", "callback_data": "uc_profile", "style": "primary"}],
            [{"text": "BACK", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "back_to_admin", "style": "danger"}]
        ]
    }

def get_user_profile_keyboard(target_uid):
    return {
        "inline_keyboard": [
            [{"text": "BALANCE", "icon_custom_emoji_id": "5429612421977253466", "callback_data": f"uc_balance_{target_uid}", "style": "success"}],
            [({"text": "UNBAN USER", "callback_data": f"x_unban_{target_uid}", "style": "success"} if ext_is_banned(target_uid)
              else {"text": "BAN USER", "callback_data": f"x_ban_{target_uid}", "style": "danger"})],
            [{"text": "BACK", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "user_control", "style": "danger"}]
        ]
    }

def get_upload_firebase_keyboard():
    return {"inline_keyboard": [[{"text": "CANCEL", "callback_data": "back_to_admin", "icon_custom_emoji_id": "5420130255174145507", "style": "danger"}]]}

def get_back_only_keyboard():
    return {"inline_keyboard": [[{"text": "BACK", "callback_data": "user_cancel", "icon_custom_emoji_id": "5438541186539232243", "style": "danger"}]]}

def get_leaderboard_keyboard():
    return {"inline_keyboard": [[{"text": "REFRESH", "callback_data": "refresh_leaderboard", "icon_custom_emoji_id": "5229111790842952353", "style": "success"}]]}

def get_owner_panel_text():
    today = time.strftime("%Y-%m-%d")
    if daily_stats.get("date") != today:
        daily_stats["date"] = today
        daily_stats["numbers"] = 0
        daily_stats["otps"] = 0
        
    return (
        "<b>📊 OWNER ZONE 📊</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "<b>📊 DATABASE OVERVIEW</b>\n"
        "— — — — — — — — — —\n"
        f"<blockquote><b>👤 TOTAL USER         » {get_total_users()}</b></blockquote>\n"
        f"<blockquote><b>📱 TODAY NUMBER  » {daily_stats['numbers']}</b></blockquote>\n"
        f"<blockquote><b>💬 TODAY OTP           » {daily_stats['otps']}</b></blockquote>\n"
        f"<blockquote><b>🔌 PANELS ON           » {sum(1 for p in panels if p.get('enabled', True))}/{len(panels)}</b></blockquote>\n"
        "━━━━━━━━━━━━━━━━━━"
    )

def get_leaderboard_text():
    global cached_leaderboard_text
    if cached_leaderboard_text:
        return cached_leaderboard_text
    return "⏳ <b>Loading leaderboard, please wait...</b>"

# ==========================================
# 2FA ONLINE (TOTP generator) - secret key diye 6 digit code
# Secret key shudhu memory te thake, disk/database e save hoy na.
# ==========================================
import hmac, hashlib, base64, struct
tfa_keys = {}   # user_id -> secret (memory only)
MENU_TEXTS = {"GET NUMBER", "CUSTOM RANGE", "NUMBER", "TRAFFIC", "BALANCE", "PROFILE", "WALLET", "LEADERBOARD", "OWNER PANEL", "2FA ONLINE", "HISTORY"}

def tfa_parse_secret(text):
    """plain base32 key ba otpauth:// link theke secret ber kore. Invalid hole None."""
    raw = str(text or "").strip()
    m = re.search(r"secret=([A-Za-z2-7=\s-]+)", raw, re.I)
    if m:
        raw = m.group(1)
    sec = re.sub(r"[\s-]", "", raw).upper().rstrip("=")
    if len(sec) < 8 or not re.fullmatch(r"[A-Z2-7]+", sec):
        return None
    try:
        base64.b32decode(sec + "=" * (-len(sec) % 8))
    except Exception:
        return None
    return sec

def totp_now(secret, step=30, digits=6, t=None):
    t = time.time() if t is None else t
    key = base64.b32decode(secret + "=" * (-len(secret) % 8))
    h = hmac.new(key, struct.pack(">Q", int(t // step)), hashlib.sha1).digest()
    o = h[-1] & 0x0F
    code = (struct.unpack(">I", h[o:o + 4])[0] & 0x7FFFFFFF) % (10 ** digits)
    return str(code).zfill(digits), step - int(t % step)

LINE = "━━━━━━━━━━━━━━━"

def tfa_home_content():
    text = (f"{LINE}\n« 🔐 <b>2FA ONLINE</b> »\n{LINE}\n"
            f"<i>Generate your 2FA security code instantly using your secret key.</i>\n{LINE}")
    kb = {"inline_keyboard": [
        [{"text": "🛡 GENERATE 2FA CODE", "callback_data": "tfa_gen", "style": "success"}],
        [{"text": "❌ CLOSE", "callback_data": "tfa_close", "style": "danger"}],
    ]}
    return text, kb

def tfa_prompt_content():
    text = (f"{LINE}\n« 🔐 <b>2FA ONLINE</b> »\n{LINE}\n"
            f"✍️ <b>Send your 2FA secret key</b>\n<i>Example:</i> <code>ABCD EFGH IJKL MNOP</code>\n{LINE}")
    kb = {"inline_keyboard": [[{"text": "❌ CLOSE", "callback_data": "tfa_close", "style": "danger"}]]}
    return text, kb

def tfa_code_content(secret):
    code, left = totp_now(secret)
    text = (f"{LINE}\n« 🔐 <b>2FA CODE</b> »\n{LINE}\n"
            f"🔑 <b>CODE:</b> <code>{code}</code>\n{LINE}\n"
            f"⏱ <b>EXPIRES IN:</b> {left}s\n{LINE}")
    kb = {"inline_keyboard": [
        [_with_style({"text": f"🛡 Click to copy {code}", "copy_text": {"text": code}}, "tfa_copy")],
        [_with_style({"text": "🔄 REFRESH", "callback_data": "tfa_ref"}, "tfa_refresh"),
         _with_style({"text": "🆕 NEW CODE", "callback_data": "tfa_new"}, "tfa_new")],
        [_with_style({"text": "❌ CLOSE", "callback_data": "tfa_close"}, "tfa_close")],
    ]}
    return text, kb

def get_live_traffic_content():
    """Live traffic (last 15 min) - NUMBER BOT style:
       📱 Service — Success: N
       • 🇪🇨 593960XXX — 4   (range <code> e tap korle copy hoy)
    """
    global recent_traffic
    buttons = {"inline_keyboard": [[
        {"text": "🔄 REFRESH", "callback_data": "refresh_traffic", "style": "primary"},
        {"text": "📞 GET NUMBER", "callback_data": "back_to_services", "style": "success"},
    ]]}

    cutoff = int(time.time()) - 900
    hits = [h for h in recent_traffic if h.get("local_receive_time", 0) >= cutoff]
    if not hits:
        return "<i>No traffic data available.</i>", buttons

    services = {}   # name -> {"count": n, "ranges": {range: n}}
    for h in hits:
        rng = str(h.get("range") or "").replace("X", "").replace("+", "").strip()
        sid = detect_service(h.get("message") or "", h.get("sid") or "Unknown")
        s = services.setdefault(sid, {"count": 0, "ranges": {}})
        s["count"] += 1
        if rng.isdigit():
            s["ranges"][rng] = s["ranges"].get(rng, 0) + 1

    footer = f"\n🕒 <i>Updated: {time.strftime('%I:%M:%S %p')}</i>"
    blocks = []
    for sid, s in sorted(services.items(), key=lambda it: it[1]["count"], reverse=True):
        block = f"📱 <b>{html.escape(str(sid))}</b> — Success: {s['count']}\n"
        for rng, cnt in sorted(s["ranges"].items(), key=lambda it: it[1], reverse=True):
            flag = get_country_info(rng)[1].split(" ", 1)[0]
            if not flag or flag.isascii():
                flag = "🏳️"
            block += f"• {flag} <code>{rng}XXX</code> — {cnt}\n"
        blocks.append(block)

    msg = ""
    for b in blocks:                      # Telegram 4096 limit er jonno kete dibe
        if len(msg) + len(b) + len(footer) + 2 > 3900:
            break
        msg += b + "\n"
    return msg + footer, buttons

def _panel_selector_rows(view):
    names = [p["name"] for p in panels if p.get("enabled", True)]
    if not names:
        return []
    def _pb(text, cd, selected):
        b = {"text": ("✅ " if selected else "") + text, "callback_data": cd}
        if selected: b["style"] = "success"
        else: _with_style(b, "panel")
        return b
    btns = [_pb("AUTO", "selp_auto", view == "auto")]
    for n in names:
        btns.append(_pb(n.upper(), f"selp_{n}", view == n))
    return [btns[i:i + 3] for i in range(0, len(btns), 3)]

def get_services_content(user_id=None):
    view = get_user_view(user_id)
    kb = cached_services_kb.get(view) if isinstance(cached_services_kb, dict) else None
    can_pick = bool(user_id) and can_choose_panel(user_id)
    if not kb and not can_pick:
        return "⏳ <b>Loading services, please try again in a few seconds...</b>", None
    out = json.loads(json.dumps(kb)) if kb else {"inline_keyboard": []}
    if can_pick:
        out["inline_keyboard"] = _panel_selector_rows(view) + out["inline_keyboard"]
    if kb:
        title = "⚡ <b>Select Service:</b>" if view == "auto" else f"⚡ <b>Select Service</b> · <code>{html.escape(view)}</code>"
        return title, out
    if view != "auto":
        return f"⚠️ <b>No active ranges on {html.escape(view)} right now.</b>\nSelect AUTO or another panel.", out
    return "⏳ <b>Loading services, please try again in a few seconds...</b>", out

def get_countries_content(sid_short, user_id=None):
    view = get_user_view(user_id)
    cm = (cached_countries_kb.get(view) or {}) if isinstance(cached_countries_kb, dict) else {}
    if sid_short in cm:
        return f"<b>{html.escape(str(sid_short))} — Select Country:</b>", cm[sid_short], None
    return None, None, "❌ <b>No active countries for this service. (Out of Stock)</b>"

def build_number_kb(numbers, srv_emoji_id, sid_short, c_code, remove_cc=False):
    """numbers = full numbers without '+'. remove_cc=True -> country code ke bad diye copy hobe."""
    kb = {"inline_keyboard": []}
    for _ni, n in enumerate(numbers):
        _cc = get_country_info(c_code)[0]     # c_code custom range hole-o asol country code ber kore
        shown = n[len(_cc):] if (remove_cc and n.startswith(_cc)) else f"+{n}"
        kb["inline_keyboard"].append([
            _with_style({"text": shown, "icon_custom_emoji_id": srv_emoji_id, "copy_text": {"text": shown}}, "numbers", _ni)
        ])
    if any(str(n) in ax_numbers for n in numbers):
        kb["inline_keyboard"].append([{"text": "CHECK OTP", "icon_custom_emoji_id": "5352694861990501856", "callback_data": "axchk", "style": "primary"}])
    kb["inline_keyboard"].append([
        _with_style({"text": "ADD CC" if remove_cc else "REMOVE CC", "callback_data": f"rcc_{c_code}_{0 if remove_cc else 1}_{sid_short}"}, "remove_cc"),
        _with_style({"text": "CHANGE NUMBER", "icon_custom_emoji_id": "5429386648431405093", "callback_data": f"cc_{sid_short}_{c_code}"}, "change")
    ])
    kb["inline_keyboard"].append([
        _with_style({"text": "OTP GROUP", "icon_custom_emoji_id": "5314366268898300483", "url": otp_button_link}, "otp_group"),
        _with_style({"text": "BACK", "icon_custom_emoji_id": "5438541186539232243", "callback_data": f"srv_{sid_short}"}, "back")
    ])
    return kb

def get_number_allocation_content(sid_short, c_code, user_id=None, force_range=None):
    global voltx_auto_mode, voltx_dynamic_data, user_active_sessions, bot_settings, otp_button_link
    target_ranges = []
    full_sid = sid_short
    user_view = "auto" if force_range else get_user_view(user_id)
    
    if voltx_auto_mode:
        for sid, data in voltx_dynamic_data.items():
            if sid.lower().startswith(sid_short.lower()):
                full_sid = sid
                for r, r_data in data["ranges"].items():
                    if c_code.startswith(r) or r.startswith(c_code):
                        _rph = r_data.get("ph") or {}
                        _cph = _rph
                        if user_view == "auto":
                            target_ranges.append((r, r_data["hits"]))
                        elif user_view in _cph:
                            target_ranges.append((r, _cph[user_view]))
                break
        target_ranges.sort(key=lambda x: x[1], reverse=True)
        best_ranges = [x[0] for x in target_ranges[:5]]
    else:
        services_data = fetch_live_access()
        for s in services_data:
            sid_val = s.get('sid') or ""
            if sid_val.lower().startswith(sid_short.lower()):
                full_sid = sid_val
                for r in s.get('ranges', []):
                    clean_r = str(r).replace("X", "")
                    if c_code.startswith(clean_r) or clean_r.startswith(c_code):
                        if clean_r not in target_ranges:
                            target_ranges.append(clean_r)
                break
        best_ranges = target_ranges[:3]
            
    # 🌟 এপিআই লিস্টে না থাকলেও লিংকের রেঞ্জ দিয়ে সরাসরি রিকোয়েস্ট করবে
    if not best_ranges:
        best_ranges = [c_code]
    # 🌟 Group er NUMBER BOT button theke ashle ager sei range e age try korbe, na pele country er best range e jabe
    if force_range:
        fr = str(force_range)
        best_ranges = [fr] + [r for r in best_ranges if r != fr]
        
    req_count = max(1, min(5, int(bot_settings.get("num_req", 1))))
    fetched_numbers = []
    t0 = time.time()

    def fetch_one(i):
        # best range age, na pele porer best range (max ~10s)
        order = best_ranges[i % len(best_ranges):] + best_ranges[:i % len(best_ranges)]
        for rid_try in order:
            nd = provision_number(rid_try, user_id, view=user_view, svc=full_sid)
            if nd:
                return nd
            if time.time() - t0 > 10:
                break
        return None

    results = [fetch_one(0)] if req_count == 1 else list(_num_pool.map(fetch_one, range(req_count)))
    for num_data in results:
        if num_data:
            full_number = html.escape(str(num_data.get("full_number", "")))
            country = html.escape(str(num_data.get("country", "Unknown")))
            operator = html.escape(str(num_data.get("operator", "Unknown")))
            fetched_numbers.append((full_number, country, operator))
            if user_id and full_number:
                user_active_sessions[str(full_number)] = user_id
    print(f"[alloc] {sid_short} {c_code} -> {len(fetched_numbers)}/{req_count} in {time.time() - t0:.2f}s")

    if fetched_numbers:
        update_daily_stat("numbers", len(fetched_numbers))
        mark_dirty()

        app_info = PREMIUM_APPS.get(full_sid, PREMIUM_APPS["Other"])
        srv_icon = f'<tg-emoji emoji-id="{app_info["id"]}">{app_info["emoji"]}</tg-emoji>'
        _dial, country_with_flag = get_country_info(c_code)
        c_flag, _, c_plain = country_with_flag.partition(" ")
        c_iso = flag_to_iso(c_flag, f"+{_dial}")
        _ap = next((r.get("panel") for r in results if r), None)
        price = get_otp_reward(full_sid, c_code, _ap)

        msg = get_text("number", flag=c_flag, country=html.escape(c_plain.upper()), iso=html.escape(c_iso), code=_dial, service_icon=srv_icon,
                       service=html.escape(str(full_sid)), price=f"{price:.2f}", minutes="15")
        nums = [str(f_num).lstrip("+") for f_num, _, _ in fetched_numbers]
        return msg, build_number_kb(nums, app_info["id"], sid_short, c_code, remove_cc=False)
    else:
        return f"❌ <b>Out of stock in these ranges. Please try again.</b>", {"inline_keyboard": [[{"text": "BACK", "callback_data": f"srv_{sid_short}", "icon_custom_emoji_id": "5438541186539232243", "style": "danger"}]]}

# ==========================================
# Background Broadcaster Tool 
# ==========================================
# ==========================================
# Backup / Restore  (hosting reset hole-o user data harabe na)
# Auto backup admin er inbox e zip hishebe jay. Owner Panel > RESTORE e zip pathale sob ferot ashe.
# ==========================================
BACKUP_FILES = ("bot_data.json", "users_list.json")

def make_backup_zip():
    """bot_database.db (safe copy) + bot_data.json + users_list.json -> zip. Path return kore."""
    tmpdir = tempfile.mkdtemp(prefix="bk_")
    zpath = os.path.join(tmpdir, "backup_" + time.strftime("%Y%m%d_%H%M") + ".zip")
    try:
        save_local_data(sync=True)
        with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as z:
            if os.path.exists("bot_database.db"):
                dbcopy = os.path.join(tmpdir, "bot_database.db")
                src = _db()
                dst = sqlite3.connect(dbcopy)
                try:
                    src.backup(dst)
                finally:
                    dst.close()
                    src.close()
                z.write(dbcopy, "bot_database.db")
            for fn in BACKUP_FILES:
                if os.path.exists(fn):
                    z.write(fn, fn)
        return zpath
    except Exception as e:
        print(f"backup error: {e}")
        shutil.rmtree(tmpdir, ignore_errors=True)
        return None

def send_backup(chat_id, auto=False):
    zpath = make_backup_zip()
    if not zpath:
        return False
    try:
        cap = (f"💾 {'Auto ' if auto else ''}Backup · {time.strftime('%d %b %Y %I:%M %p')}\n"
               f"Users: {get_total_users()}\nRestore korte: OWNER PANEL > RESTORE")
        with open(zpath, "rb") as f:
            r = S.post(BASE_URL + "sendDocument", data={"chat_id": chat_id, "caption": cap},
                       files={"document": (os.path.basename(zpath), f)}, timeout=90).json()
        return bool(r.get("ok"))
    except Exception as e:
        print(f"backup send error: {e}")
        return False
    finally:
        shutil.rmtree(os.path.dirname(zpath), ignore_errors=True)

def backup_thread():
    time.sleep(120)
    while True:
        hrs = 6.0
        try:
            hrs = max(1.0, float(bot_settings.get("backup_hours", 6)))
            send_backup(ADMIN_ID, auto=True)
        except Exception as e:
            print(f"backup thread error: {e}")
        time.sleep(hrs * 3600)

def restore_from_zip(path):
    """Backup zip theke database + settings ferot ane (validate kore tarpor replace)."""
    global cached_user_list
    tmpdir = tempfile.mkdtemp(prefix="rs_")
    try:
        with zipfile.ZipFile(path) as z:
            names = set(z.namelist())
            if not names & ({"bot_database.db"} | set(BACKUP_FILES)):
                raise ValueError("Eta ei bot er backup zip na")
            if sum(i.file_size for i in z.infolist()) > 300 * 1024 * 1024:
                raise ValueError("File onek boro")
            if "bot_database.db" in names:
                dbp = os.path.join(tmpdir, "bot_database.db")
                with open(dbp, "wb") as f:
                    f.write(z.read("bot_database.db"))
                src = sqlite3.connect(dbp)
                try:
                    src.execute("SELECT COUNT(*) FROM users").fetchone()   # valid DB kina
                    dst = _db()
                    try:
                        src.backup(dst)
                    finally:
                        dst.close()
                finally:
                    src.close()
            for fn in BACKUP_FILES:
                if fn in names:
                    raw = z.read(fn)
                    json.loads(raw.decode("utf-8"))                        # valid JSON kina
                    with open(fn + ".tmp", "wb") as f:
                        f.write(raw)
                    os.replace(fn + ".tmp", fn)
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
    init_sqlite()                      # purano backup e notun column na thakle jog kore
    user_cache.clear()
    cached_user_list = set()
    load_local_data()
    if current_db_mode == "firebase" and db_firebase:
        migrate_sqlite_to_firebase()

# ==========================================
# Bot Update (Owner Panel > UPDATE BOT e notun bot.py pathale nijei replace + restart)
# ==========================================
SCRIPT_PATH = os.path.abspath(__file__)

def apply_bot_update(raw):
    """Notun bot.py check kore (syntax, token) tarpor purano file backup rekhe replace kore."""
    src = raw.decode("utf-8")
    compile(src, "bot_update.py", "exec")                       # syntax thik kina
    if "def main(" not in src or "getUpdates" not in src:
        raise ValueError("Eta bot.py file mone hocche na")
    m = re.search(r'^INLINE_BOT_TOKEN\s*=\s*"([^"]*)"', src, re.M)
    if not ((m and m.group(1).strip()) or os.environ.get("BOT_TOKEN") or os.path.exists("config.json")):
        raise ValueError("Notun file e BOT TOKEN nai, tai update bondho korlam")
    shutil.copy2(SCRIPT_PATH, SCRIPT_PATH + ".bak")
    tmp = SCRIPT_PATH + ".new"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(src)
    os.replace(tmp, SCRIPT_PATH)
    try:
        with open(SCRIPT_PATH + ".updated", "w") as _f:      # restart er por sobai ke "Bot Updated" message pathabe
            _f.write(str(int(time.time())))
    except Exception as e:
        print(f"update marker error: {e}")
    try:                                                         # file marker hariye gelew (host reset) notice jeno jay
        bot_settings["pending_update_notice"] = int(time.time())
        save_local_data(sync=True)
    except Exception as e:
        print(f"update flag error: {e}")

UPDATE_NOTICE_TEXT = ("🔄 <b>Bot Update Complete!</b>\n━━━━━━━━━━━━━━━━━\n"
                      "আপনার বটটি সফলভাবে নতুন ভার্সনে আপডেট হয়েছে। 🎉\n"
                      "নতুন আপডেট ঠিকভাবে কাজ করার জন্য নিচের বাটনে ক্লিক করে <b>বট রিসেট</b> করে নিন।")

def send_update_notice():
    """Update er por prothom start e (restart e na) sob user ke 'Bot Updated' + RESET BOT button pathay."""
    marker = SCRIPT_PATH + ".updated"
    if not os.path.exists(marker) and not bot_settings.get("pending_update_notice"):
        return
    try:
        os.remove(marker)
    except Exception:
        pass
    if bot_settings.get("pending_update_notice"):
        bot_settings.pop("pending_update_notice", None)
        try: save_local_data(sync=True)
        except Exception: pass
    if bot_settings.get("update_notice", True) is False:
        return
    time.sleep(8)                                    # bot puro chalu hote deoa
    text = bot_settings.get("update_notice_text") or UPDATE_NOTICE_TEXT
    kb = {"inline_keyboard": [[{"text": "🔄 RESET BOT", "callback_data": "bot_reset", "style": "primary"}]]}
    users = [u for u in get_all_user_ids() if u != ADMIN_ID] + [ADMIN_ID]
    ok_n = 0
    for uid in users:
        try:
            r = send_message(uid, text, reply_markup=kb)
            if r and r.get("ok"):
                ok_n += 1
            elif r and (r.get("parameters") or {}).get("retry_after"):
                time.sleep(min(int(r["parameters"]["retry_after"]), 30))
                r = send_message(uid, text, reply_markup=kb)
                if r and r.get("ok"): ok_n += 1
        except Exception:
            pass
        time.sleep(0.05)
    try:
        send_message(ADMIN_ID, f"📣 <b>Update notice pathano shesh.</b>\n{ok_n}/{len(users)} jon user paise.")
    except Exception:
        pass

def restart_bot(notify_chat=None):
    time.sleep(1.5)
    try:
        save_local_data(sync=True)
    except Exception:
        pass
    try:
        os.execv(sys.executable, [sys.executable, SCRIPT_PATH] + sys.argv[1:])
    except Exception as e:
        # Kichu hosting e self-restart kaj kore na. Bot bondho na kore purano code e chalu rakhi (file update hoyeche).
        print(f"restart error: {e}")
        if notify_chat:
            try:
                send_message(notify_chat, "⚠️ <b>Auto restart hoyni.</b> Bot ekhono purano code e cholche. Notun code chalate hosting app theke <b>Stop → Deploy</b> korun.")
            except Exception:
                pass

# ==========================================================
# EXTRA TOOLS (OWNER PANEL > TOOLS)
# 1 Profit  2 Withdraw/referral guard  4 Ban  5 Daily+weekly report
# 6 Panel health alert  7 Service/country stats  10 User history  12 Flood protect
# ==========================================================
_ext_lock = threading.RLock()
_EXT_DEFAULTS = {
    "banned": {}, "first_seen": {}, "panel_rate": {}, "daily": {}, "life": {},
    "wd_log": {}, "wd_accts": {}, "wd_pending": {}, "ref_pending": {}, "last_otp_ts": {},
    "rules": {"min_age_h": 24, "min_otps": 3, "cooldown_h": 24, "ref_after_otp": True, "dup_acct": True},
    "report_on": True, "report_hour": 23, "last_report": "", "last_weekly": "",
    "health_min": 10,
}
ext_data = json.loads(json.dumps(_EXT_DEFAULTS))
_ext_rt = {"fails": {}, "alerted": {}, "flood": {}, "muted": {}, "ban_notice": {},
           "ref_hour": {}, "alloc_n": {}, "pending_since": {}, "wd_done": set()}

def _new_day():
    return {"tot": {"o": 0, "p": 0.0, "i": 0.0}, "new": 0, "wn": 0, "wa": 0.0, "wok": 0.0,
            "panel": {}, "svc": {}, "cty": {}}

def ext_load(d):
    with _ext_lock:
        fresh = json.loads(json.dumps(_EXT_DEFAULTS))
        if isinstance(d, dict):
            for k, v in d.items():
                if k == "rules" and isinstance(v, dict):
                    fresh["rules"].update(v)
                else:
                    fresh[k] = v
        if not fresh.get("life") or "tot" not in fresh["life"]:
            fresh["life"] = _new_day()
        ext_data.clear()
        ext_data.update(fresh)

def ext_snapshot():
    with _ext_lock:
        return json.loads(json.dumps(ext_data))

def _bd_ts(): return time.time() + 6 * 3600           # Bangladesh time (UTC+6)
def _bd_date(off=0): return time.strftime("%Y-%m-%d", time.gmtime(_bd_ts() - off * 86400))

def _bk(d, key):
    b = d.get(key)
    if b is None:
        b = d[key] = {"o": 0, "p": 0.0, "i": 0.0}
    return b

def _bk_add(b, paid, inc):
    b["o"] += 1
    b["p"] = round(b["p"] + paid, 4)
    b["i"] = round(b["i"] + inc, 4)

def _day(date=None):
    date = date or _bd_date()
    d = ext_data["daily"].get(date)
    if d is None:
        d = ext_data["daily"][date] = _new_day()
        if len(ext_data["daily"]) > 45:
            for k in sorted(ext_data["daily"])[:-40]:
                ext_data["daily"].pop(k, None)
    return d

def _merge_into(out, d):
    for k in ("o", "p", "i"):
        out["tot"][k] += d["tot"][k]
    for k in ("new", "wn", "wa", "wok"):
        out[k] += d.get(k, 0)
    for grp in ("panel", "svc", "cty"):
        for key, b in d.get(grp, {}).items():
            ob = _bk(out[grp], key)
            ob["o"] += b["o"]; ob["p"] += b["p"]; ob["i"] += b["i"]

def _merge_days(n):
    out = _new_day()
    with _ext_lock:
        for off in range(n):
            d = ext_data["daily"].get(_bd_date(off))
            if d:
                _merge_into(out, d)
    return out

def _period_data(period):
    if period == "today": return _merge_days(1)
    if period == "yest":
        out = _new_day()
        with _ext_lock:
            d = ext_data["daily"].get(_bd_date(1))
            if d: _merge_into(out, d)
        return out
    if period == "7d": return _merge_days(7)
    if period == "30d": return _merge_days(30)
    out = _new_day()
    with _ext_lock:
        _merge_into(out, ext_data["life"])
    return out

def _f(x): return f"{float(x):.2f}"

def ext_admin_alert(text, kb=None):
    try:
        send_message(ADMIN_ID, text, reply_markup=kb)
    except Exception as e:
        print(f"admin alert error: {e}")

def _ban_kb(*uids):
    rows = []
    for u in uids:
        rows.append([{"text": f"🚫 BAN {u}", "callback_data": f"x_ban_{u}", "style": "danger"}])
    return {"inline_keyboard": rows}

# ---------- history (sqlite) ----------
def ext_init_db():
    try:
        c = _db()
        c.execute("CREATE TABLE IF NOT EXISTS ext_history (uid INTEGER, ts INTEGER, kind TEXT, info TEXT, amt REAL, status TEXT)")
        c.execute("CREATE INDEX IF NOT EXISTS ix_ext_hist ON ext_history(uid, ts)")
        c.commit(); c.close()
    except Exception as e:
        print(f"ext_init_db error: {e}")

def ext_hist_add(uid, kind, info, amt, status):
    try:
        c = _db()
        c.execute("INSERT INTO ext_history (uid, ts, kind, info, amt, status) VALUES (?,?,?,?,?,?)",
                  (int(uid), int(time.time()), kind, str(info)[:80], float(amt), status))
        c.commit(); c.close()
    except Exception as e:
        print(f"hist add error: {e}")

def ext_hist_set(uid, amt, status):
    try:
        c = _db()
        c.execute("UPDATE ext_history SET status=? WHERE rowid=(SELECT rowid FROM ext_history WHERE uid=? AND kind='wd' "
                  "AND status='pending' AND ABS(amt-?)<0.001 ORDER BY ts DESC LIMIT 1)", (status, int(uid), float(amt)))
        c.commit(); c.close()
    except Exception as e:
        print(f"hist set error: {e}")

def _hmask(n):
    n = str(n).lstrip("+")
    return n[:4] + "***" + n[-3:] if len(n) > 8 else n

def ext_hist_text(uid):
    try:
        c = _db()
        rows = c.execute("SELECT ts, kind, info, amt, status FROM ext_history WHERE uid=? ORDER BY ts DESC LIMIT 15", (int(uid),)).fetchall()
        otp_n, otp_sum = c.execute("SELECT COUNT(*), COALESCE(SUM(amt),0) FROM ext_history WHERE uid=? AND kind='otp'", (int(uid),)).fetchone()
        wd_sum = c.execute("SELECT COALESCE(SUM(amt),0) FROM ext_history WHERE uid=? AND kind='wd' AND status='paid'", (int(uid),)).fetchone()[0]
        c.close()
    except Exception as e:
        print(f"hist read error: {e}")
        return "📜 <b>HISTORY</b>\n\nCould not load history. Try again."
    if not rows:
        return "📜 <b>YOUR HISTORY</b>\n━━━━━━━━━━━━━━━━━\nNo activity yet. Get a number and receive your first OTP!"
    lines = []
    for ts, kind, info, amt, st in rows:
        t = time.strftime("%d %b %H:%M", time.gmtime(ts + 6 * 3600))
        if kind == "otp":
            lines.append(f"✅ <code>{t}</code> {html.escape(info)} <b>+{amt:.2f}</b>")
        else:
            mark = {"pending": "⏳ Pending", "paid": "✅ Paid", "rejected": "❌ Rejected"}.get(st, st)
            lines.append(f"💸 <code>{t}</code> {html.escape(info)} <b>{amt:.2f}</b> {mark}")
    return ("📜 <b>YOUR HISTORY</b> <i>(last 15)</i>\n━━━━━━━━━━━━━━━━━\n" + "\n".join(lines) +
            f"\n━━━━━━━━━━━━━━━━━\n<b>OTPs:</b> {otp_n} • <b>Earned:</b> {otp_sum:.2f}{CURRENCY}\n<b>Withdrawn:</b> {wd_sum:.2f}{CURRENCY}\n"
            "<i>Times are Bangladesh time. Only the last 90 days are kept.</i>")

# ---------- ban ----------
def ext_is_banned(uid):
    return str(uid) in ext_data["banned"]

def ext_ban(uid, why=""):
    with _ext_lock:
        ext_data["banned"][str(uid)] = {"t": int(time.time()), "why": str(why)[:80]}
    for k, v in list(user_active_sessions.items()):
        if v == uid:
            user_active_sessions.pop(k, None)
    mark_dirty()

def ext_unban(uid):
    with _ext_lock:
        ok = ext_data["banned"].pop(str(uid), None) is not None
    mark_dirty()
    return ok

def ext_banlist_text():
    b = ext_data["banned"]
    lines = []
    for uid, info in sorted(b.items(), key=lambda x: -x[1].get("t", 0))[:20]:
        t = time.strftime("%d %b", time.gmtime(info.get("t", 0) + 6 * 3600))
        lines.append(f"• <code>{uid}</code> {t} {html.escape(info.get('why') or '')}")
    return (f"🚫 <b>BAN LIST</b> ({len(b)})\n━━━━━━━━━━━━━━━━━\n" + ("\n".join(lines) if lines else "Nobody is banned.") +
            "\n\n<i>Shortcut: /ban ID reason  •  /unban ID</i>")

def ext_banlist_kb():
    return {"inline_keyboard": [
        [{"text": "BAN USER", "callback_data": "x_ban_prompt", "style": "danger"},
         {"text": "UNBAN USER", "callback_data": "x_unban_prompt", "style": "success"}],
        [{"text": "BACK", "callback_data": "x_home", "style": "primary"}]]}

# ---------- flood ----------
def _flood_hit(uid):
    """True = drop this update. >6 actions in 3s are dropped; >40 in 60s = 1 minute mute."""
    now = time.time()
    notify = False
    with _ext_lock:
        if now < _ext_rt["muted"].get(uid, 0):
            return True
        q = _ext_rt["flood"].setdefault(uid, [])
        q.append(now)
        while q and now - q[0] > 60:
            q.pop(0)
        if len(q) > 40:
            _ext_rt["muted"][uid] = now + 60
            q.clear()
            notify = True
        elif sum(1 for t in q if now - t <= 3) > 6:
            return True
    if notify:
        send_message(uid, "⚠️ <b>Too many requests.</b> Please wait 1 minute.")
        return True
    return False

def ext_gate_message(message, uid, chat_id, text):
    """True = stop handling this message."""
    if _is_admin(uid):
        if text.startswith("/") and (admin_command(text, chat_id, uid) or ext_admin_command(text, chat_id)):
            return True
        return False
    key = str(uid)
    if key not in ext_data["first_seen"]:
        try:
            if get_user(uid) is None:
                with _ext_lock:
                    ext_data["first_seen"][key] = time.time()
                    _day()["new"] += 1
                mark_dirty()
        except Exception:
            pass
    if key in ext_data["banned"]:
        now = time.time()
        if now - _ext_rt["ban_notice"].get(uid, 0) > 3600:
            _ext_rt["ban_notice"][uid] = now
            send_message(chat_id, "🚫 <b>You are banned from using this bot.</b>")
        return True
    return _flood_hit(uid)

def ext_gate_callback(query_id, uid, data):
    if _is_admin(uid):
        return False
    if str(uid) in ext_data["banned"]:
        answer_callback_query(query_id, "🚫 You are banned.", show_alert=True)
        return True
    if _flood_hit(uid):
        answer_callback_query(query_id)
        return True
    return False

def ext_admin_command(text, chat_id):
    parts = text.strip().split(None, 2)
    cmd = parts[0].lower().split("@")[0]
    if cmd in ("/ban", "/unban"):
        try:
            uid = int(parts[1])
        except Exception:
            send_message(chat_id, "Use: <code>/ban 123456789 reason</code> or <code>/unban 123456789</code>")
            return True
        if _is_admin(uid):
            send_message(chat_id, "❌ You cannot ban yourself.")
        elif cmd == "/ban":
            ext_ban(uid, parts[2] if len(parts) > 2 else "")
            send_message(chat_id, f"🚫 <code>{uid}</code> banned.")
        else:
            send_message(chat_id, f"✅ <code>{uid}</code> unbanned." if ext_unban(uid) else "That user was not banned.")
        return True
    if cmd == "/report":
        send_message(chat_id, ext_report_text("today"), reply_markup=ext_report_kb())
        return True
    if cmd == "/profit":
        send_message(chat_id, ext_profit_text(), reply_markup=ext_profit_kb())
        return True
    return False

# ---------- OTP hooks: profit / stats / history / referral payout ----------
def ext_note_alloc(pname):
    n = _ext_rt["alloc_n"].get(pname, 0)
    if n == 0:
        _ext_rt["pending_since"][pname] = time.time()
    _ext_rt["alloc_n"][pname] = n + 1

def ext_panel_seen(pname):
    if not pname:
        return
    with _ext_lock:
        ext_data["last_otp_ts"][pname] = time.time()
    _ext_rt["alloc_n"][pname] = 0
    _ext_rt["pending_since"].pop(pname, None)

def ext_on_otp(uid, service, raw_number, reward, panel, cc):
    try:
        rate = float((ext_data.get("panel_rate") or {}).get(panel or "", 0) or 0)
    except Exception:
        rate = 0.0
    with _ext_lock:
        for d in (_day(), ext_data["life"]):
            d["tot"]["o"] += 1
            d["tot"]["p"] = round(d["tot"]["p"] + reward, 4)
            d["tot"]["i"] = round(d["tot"]["i"] + rate, 4)
            _bk_add(_bk(d["panel"], panel or "?"), reward, rate)
            _bk_add(_bk(d["svc"], service or "Other"), reward, rate)
            _bk_add(_bk(d["cty"], str(cc or "?")), reward, rate)
        ref = ext_data["ref_pending"].pop(str(uid), None)
    ext_hist_add(uid, "otp", f"{service} {_hmask(raw_number)}", reward, "ok")
    if ref:
        try:
            inv = int(ref["by"]); amt = float(ref.get("amt", 0.2))
            if not ext_is_banned(inv):
                update_user_stats(inv, amt, 1)
                send_message(inv, f"🎉 <b>Referral Confirmed!</b>\nYour invited friend completed their first OTP. You received {amt} BDT.")
        except Exception as e:
            print(f"referral payout error: {e}")

# ---------- referral guard ----------
def ext_ref_defer(inviter_id, user_id, amt):
    """True = the old instant payout must NOT run (banned inviter, or reward is deferred until first OTP)."""
    if ext_is_banned(inviter_id):
        return True
    now = time.time()
    with _ext_lock:
        lst = [t for t in _ext_rt["ref_hour"].get(inviter_id, []) if now - t < 3600]
        lst.append(now)
        _ext_rt["ref_hour"][inviter_id] = lst
        n = len(lst)
    if n == 10 or (n > 10 and n % 20 == 0):
        ext_admin_alert(f"⚠️ <b>Possible fake referrals</b>\nUser <code>{inviter_id}</code> got {n} referrals within 1 hour.", _ban_kb(inviter_id))
    if not ext_data["rules"].get("ref_after_otp", True):
        return False
    with _ext_lock:
        ext_data["ref_pending"][str(user_id)] = {"by": inviter_id, "amt": amt, "t": int(now)}
    mark_dirty()
    send_message(inviter_id, f"👥 <b>New friend joined!</b>\nYou will receive {amt} BDT after they complete their first OTP.")
    return True

# ---------- withdraw guard ----------
def ext_withdraw_check(uid, method, amount, acct, first_name=""):
    """None = allowed (cooldown slot reserved). Otherwise a user-facing reason."""
    r = ext_data["rules"]
    now = time.time()
    u = get_user(uid) or {}
    acct_n = re.sub(r"\D", "", str(acct))[-10:] or str(acct).strip().lower()
    reason, flag_owner = None, None
    with _ext_lock:
        fs = ext_data["first_seen"].get(str(uid))
        log = [t for t in ext_data["wd_log"].get(str(uid), []) if now - t < 30 * 86400]
        if fs and r.get("min_age_h") and now - fs < r["min_age_h"] * 3600:
            left = max(1, int((r["min_age_h"] * 3600 - (now - fs)) / 3600) + 1)
            reason = f"New accounts must wait {r['min_age_h']} hours before the first withdraw. Try again in about {left}h."
        elif int(u.get("total_otps", 0) or 0) < int(r.get("min_otps", 0)):
            reason = f"You need at least {r['min_otps']} successful OTPs before withdrawing. You have {int(u.get('total_otps', 0) or 0)}."
        elif r.get("cooldown_h") and log and now - max(log) < r["cooldown_h"] * 3600:
            left = max(1, int((r["cooldown_h"] * 3600 - (now - max(log))) / 3600) + 1)
            reason = f"You can request a withdraw once every {r['cooldown_h']} hours. Try again in about {left}h."
        elif r.get("dup_acct") and acct_n:
            owner = ext_data["wd_accts"].get(acct_n)
            if owner and int(owner) != int(uid):
                reason = "This account number is already linked to another user."
                flag_owner = int(owner)
        if not reason:
            log.append(now)
            ext_data["wd_log"][str(uid)] = log[-20:]
            if acct_n:
                ext_data["wd_accts"][acct_n] = int(uid)
    if reason:
        extra = ""
        if flag_owner:
            extra = f"\n⚠️ Same account number used by <code>{flag_owner}</code> and <code>{uid}</code>."
        ext_admin_alert(f"🛡 <b>Withdraw blocked</b>\nUser: <a href='tg://user?id={uid}'>{html.escape(str(first_name))}</a> (<code>{uid}</code>)\n"
                        f"Amount: {amount:.2f} • {html.escape(str(method))}\nReason: {html.escape(reason)}{extra}",
                        _ban_kb(*([uid] + ([flag_owner] if flag_owner else []))) if flag_owner else None)
    else:
        mark_dirty()
    return reason

def ext_wd_requested(uid, amount, method):
    with _ext_lock:
        for d in (_day(), ext_data["life"]):
            d["wn"] += 1
            d["wa"] = round(d["wa"] + amount, 4)
    ext_hist_add(uid, "wd", f"Withdraw {method}", amount, "pending")
    mark_dirty()

def _wd_text(w, status=None):
    """Withdraw card - same style as the reference screenshot."""
    uname = f"@{w['un']}" if w.get("un") else "—"
    t = ("📥 <b>NEW WITHDRAWAL REQUEST</b>\n\n"
         f"💳 Method: <b>{html.escape(str(w['m']))}</b>\n"
         f"📨 Account: <code>{html.escape(str(w['a']))}</code>\n"
         f"👤 Name: <a href='tg://user?id={w['u']}'>{html.escape(str(w['n']))}</a>\n"
         f"🔗 Username: {html.escape(uname)}\n\n"
         f"💲 <b>YOU SEND: ৳{float(w['amt']):.2f}</b>\n"
         f"💰 Balance Left: <b>৳{float(w.get('left', 0)):.2f}</b>\n\n"
         f"🆔 User ID: <code>{w['u']}</code>")
    if status:
        t += f"\n\n{status}"
    return t

def ext_wd_create(uid, first_name, username, method, amount, acct):
    import uuid
    wid = uuid.uuid4().hex[:10]
    w = {"u": int(uid), "n": first_name or "User", "un": username or "", "m": method,
         "amt": float(amount), "a": str(acct), "msgs": [],
         "left": round(float((get_user(uid) or {}).get("balance", 0) or 0), 2)}   # withdraw er por baki balance
    with _ext_lock:
        ext_data.setdefault("wd_pending", {})[wid] = w
    mark_dirty()
    return wid, w

def ext_wd_notify(wid, w):
    """Admin (owner) always gets it directly; W.GROUP gets a copy if set."""
    kb = {"inline_keyboard": [[
        {"text": "Approve", "callback_data": f"wdp_a_{wid}"},
        {"text": "Reject", "callback_data": f"wdp_r_{wid}"}]]}
    targets = [ADMIN_ID]
    grp = bot_settings.get("w_group", "")
    if grp and str(grp) != str(ADMIN_ID):
        targets.append(grp)
    sent = 0
    for t in targets:
        r = send_message(t, _wd_text(w), reply_markup=kb)
        if r and r.get("ok"):
            sent += 1
            w["msgs"].append([t, r["result"]["message_id"]])
        else:
            print(f"withdraw notify failed ({t}): {(r or {}).get('description')}")
    mark_dirty()
    return sent

def ext_wd_process(wid, approve):
    """Returns the pending dict, or None if already processed. Pops FIRST => no double refund."""
    with _ext_lock:
        w = ext_data.setdefault("wd_pending", {}).pop(wid, None)
    if not w:
        return None
    ext_wd_result(w["u"], w["amt"], approve)
    if not approve:
        update_user_stats(w["u"], w["amt"], 0)   # refund balance
    mark_dirty()
    return w

def ext_wd_claim(chat_id, message_id):
    k = (chat_id, message_id)
    with _ext_lock:
        if k in _ext_rt["wd_done"]:
            return False
        _ext_rt["wd_done"].add(k)
        if len(_ext_rt["wd_done"]) > 2000:
            _ext_rt["wd_done"].clear(); _ext_rt["wd_done"].add(k)
    return True

def ext_wd_result(uid, amount, approved):
    with _ext_lock:
        if approved:
            for d in (_day(), ext_data["life"]):
                d["wok"] = round(d["wok"] + amount, 4)
        else:
            log = ext_data["wd_log"].get(str(uid)) or []
            if log:
                log.pop()                       # refunded -> user may try again
    ext_hist_set(uid, amount, "paid" if approved else "rejected")
    mark_dirty()

# ---------- panel health ----------
def _ext_http_ok(name, status):
    f = _ext_rt["fails"].setdefault(name, {"n": 0, "auth": 0})
    if status in (401, 403):
        f["auth"] += 1
    elif status >= 500:
        f["n"] += 1
    elif status != 429:
        f["n"] = 0; f["auth"] = 0

def _ext_http_fail(name):
    f = _ext_rt["fails"].setdefault(name, {"n": 0, "auth": 0})
    f["n"] += 1

def _ago(ts):
    if not ts: return "never"
    s = int(time.time() - ts)
    if s < 90: return f"{s}s ago"
    if s < 5400: return f"{s // 60}m ago"
    if s < 172800: return f"{s // 3600}h ago"
    return f"{s // 86400}d ago"

def ext_health_tick():
    now = time.time()
    hm = int(ext_data.get("health_min", 10) or 0)
    al = _ext_rt["alerted"]
    for p in list(panels):
        if not p.get("enabled", True):
            continue
        name = p.get("name")
        f = _ext_rt["fails"].get(name, {"n": 0, "auth": 0})
        bad = f["n"] >= 5 or f["auth"] >= 2
        if bad and not al.get("api:" + name):
            al["api:" + name] = now
            why = "API key rejected (401/403)" if f["auth"] >= 2 else "panel not responding"
            ext_admin_alert(f"🔴 <b>PANEL PROBLEM</b>\nPanel: <b>{html.escape(name)}</b>\n{why}. Check the key / panel status.")
        elif not bad and al.pop("api:" + name, None):
            ext_admin_alert(f"🟢 <b>Panel OK again:</b> {html.escape(name)}")
        if hm:
            n = _ext_rt["alloc_n"].get(name, 0)
            since = _ext_rt["pending_since"].get(name)
            if n >= 3 and since and now - since > hm * 60 and not al.get("sil:" + name):
                al["sil:" + name] = now
                last = ext_data["last_otp_ts"].get(name)
                ext_admin_alert(f"🟠 <b>NO OTP FROM PANEL</b>\nPanel: <b>{html.escape(name)}</b>\n{n} numbers given, no OTP for {hm}+ min.\nLast OTP: {_ago(last)}")
            elif n == 0 and al.pop("sil:" + name, None):
                ext_admin_alert(f"🟢 <b>OTP flowing again:</b> {html.escape(name)}")

def ext_health_text():
    lines = []
    for p in panels:
        name = p.get("name"); on = p.get("enabled", True)
        f = _ext_rt["fails"].get(name, {"n": 0, "auth": 0})
        st = "⚪ OFF" if not on else ("🔴 PROBLEM" if (f["n"] >= 5 or f["auth"] >= 2) else "🟢 OK")
        lines.append(f"{st} <b>{html.escape(name)}</b> • last OTP {_ago(ext_data['last_otp_ts'].get(name))}")
    hm = int(ext_data.get("health_min", 10) or 0)
    return ("🩺 <b>PANEL HEALTH</b>\n━━━━━━━━━━━━━━━━━\n" + ("\n".join(lines) if lines else "No panels.") +
            f"\n━━━━━━━━━━━━━━━━━\nSilence alert: <b>{'OFF' if not hm else str(hm) + ' min'}</b>\n"
            "<i>Alert = 3+ numbers given but no OTP for that long, or API key/panel errors.</i>")

def ext_health_kb():
    hm = int(ext_data.get("health_min", 10) or 0)
    return {"inline_keyboard": [
        [{"text": f"🔔 SILENCE ALERT: {'OFF' if not hm else str(hm) + ' MIN'}", "callback_data": "x_hm", "style": "primary"}],
        [{"text": "REFRESH", "callback_data": "x_health", "style": "success"}, {"text": "BACK", "callback_data": "x_home", "style": "danger"}]]}

# ---------- profit / stats / report ----------
def ext_profit_text():
    rows = []
    for label, per in (("Today", "today"), ("Yesterday", "yest"), ("7 days", "7d"), ("30 days", "30d"), ("All time", "all")):
        t = _period_data(per)["tot"]
        rows.append(f"<b>{label}</b>\n  OTP {t['o']} • In {_f(t['i'])} • Paid {_f(t['p'])} • <b>Profit {_f(t['i'] - t['p'])}</b>")
    a = _period_data("all"); td = _period_data("today")
    pr = ext_data.get("panel_rate") or {}
    plines = []
    for p in panels:
        nm = p.get("name"); b = td["panel"].get(nm, {"o": 0, "p": 0, "i": 0})
        plines.append(f"• {html.escape(nm)}: income/OTP <b>{pr.get(nm, 0)}</b> • today {b['o']} OTP, profit {_f(b['i'] - b['p'])}")
    owed = ""
    try:
        if current_db_mode == "sqlite":
            c = _db(); s = c.execute("SELECT COALESCE(SUM(balance),0) FROM users").fetchone()[0]; c.close()
            owed = f"\n💼 Users' balances (you owe): <b>{_f(s)}</b>"
    except Exception:
        pass
    note = "" if any(float(v or 0) > 0 for v in pr.values()) else "\n⚠️ <i>Set each panel's income per OTP (button below), otherwise profit shows negative.</i>"
    return ("💹 <b>PROFIT</b>\n━━━━━━━━━━━━━━━━━\n" + "\n".join(rows) +
            f"\n━━━━━━━━━━━━━━━━━\n<b>Withdraw requested (all):</b> {a['wn']} ({_f(a['wa'])})\n<b>Withdraw approved (all):</b> {_f(a['wok'])}{owed}\n"
            "━━━━━━━━━━━━━━━━━\n<b>PANELS</b>\n" + "\n".join(plines) + note +
            "\n<i>Only OTPs delivered to users are counted. Day = Bangladesh time.</i>")

def ext_profit_kb():
    return {"inline_keyboard": [
        [{"text": "SET PANEL INCOME / OTP", "callback_data": "x_prate", "style": "success"}],
        [{"text": "SERVICE / COUNTRY STATS", "callback_data": "x_stats_today", "style": "primary"}],
        [{"text": "REFRESH", "callback_data": "x_profit", "style": "success"}, {"text": "BACK", "callback_data": "x_home", "style": "danger"}]]}

def _cty_label(cc):
    nm = COUNTRY_CODES.get(cc) if isinstance(COUNTRY_CODES, dict) else None
    return nm or f"+{cc}"

def _rank(group, label_fn, n):
    items = sorted(group.items(), key=lambda x: -x[1]["o"])[:n]
    if not items:
        return "—"
    return "\n".join(f"{i + 1}. {html.escape(str(label_fn(k)))} — <b>{b['o']}</b> OTP • paid {_f(b['p'])} • profit {_f(b['i'] - b['p'])}"
                     for i, (k, b) in enumerate(items))

def ext_stats_text(period):
    names = {"today": "TODAY", "yest": "YESTERDAY", "7d": "LAST 7 DAYS", "30d": "LAST 30 DAYS", "all": "ALL TIME"}
    d = _period_data(period)
    t = d["tot"]
    return (f"📈 <b>STATS — {names.get(period, period)}</b>\n━━━━━━━━━━━━━━━━━\n"
            f"OTP <b>{t['o']}</b> • Paid {_f(t['p'])} • Profit {_f(t['i'] - t['p'])}\n"
            f"━━━━━━━━━━━━━━━━━\n<b>TOP SERVICES</b>\n{_rank(d['svc'], lambda k: k, 8)}\n"
            f"━━━━━━━━━━━━━━━━━\n<b>TOP COUNTRIES</b>\n{_rank(d['cty'], _cty_label, 10)}\n"
            f"━━━━━━━━━━━━━━━━━\n<b>PANELS</b>\n{_rank(d['panel'], lambda k: k, 8)}")

def ext_stats_kb(period):
    def b(lbl, per):
        return {"text": ("• " if per == period else "") + lbl, "callback_data": f"x_stats_{per}", "style": "success" if per == period else "primary"}
    return {"inline_keyboard": [[b("TODAY", "today"), b("YEST", "yest"), b("7D", "7d")], [b("30D", "30d"), b("ALL", "all")],
                                [{"text": "BACK", "callback_data": "x_profit", "style": "danger"}]]}

def ext_report_text(kind="today"):
    if kind == "week":
        d = _merge_days(7); title = f"WEEKLY REPORT (7 days to {_bd_date()})"
    else:
        d = _merge_days(1); title = f"DAILY REPORT {_bd_date()}"
    t = d["tot"]
    return (f"📑 <b>{title}</b>\n━━━━━━━━━━━━━━━━━\n"
            f"💬 OTP: <b>{t['o']}</b>\n💵 Panel income: <b>{_f(t['i'])}</b>\n👥 Paid to users: <b>{_f(t['p'])}</b>\n"
            f"📈 <b>PROFIT: {_f(t['i'] - t['p'])}</b>\n"
            f"👤 New users: <b>{d['new']}</b> • Total users: {get_total_users()}\n"
            f"💸 Withdraw req: {d['wn']} ({_f(d['wa'])}) • Approved: {_f(d['wok'])}\n"
            f"━━━━━━━━━━━━━━━━━\n<b>PANELS</b>\n{_rank(d['panel'], lambda k: k, 8)}\n"
            f"━━━━━━━━━━━━━━━━━\n<b>TOP SERVICES</b>\n{_rank(d['svc'], lambda k: k, 5)}\n"
            f"━━━━━━━━━━━━━━━━━\n<b>TOP COUNTRIES</b>\n{_rank(d['cty'], _cty_label, 5)}")

def ext_report_kb():
    on = ext_data.get("report_on", True)
    return {"inline_keyboard": [
        [{"text": f"AUTO REPORT: {'ON' if on else 'OFF'}", "callback_data": "x_rep_toggle", "style": "success" if on else "danger"},
         {"text": f"TIME: {int(ext_data.get('report_hour', 23)):02d}:00", "callback_data": "x_rep_hour", "style": "primary"}],
        [{"text": "WEEKLY NOW", "callback_data": "x_rep_week", "style": "primary"}, {"text": "REFRESH", "callback_data": "x_report", "style": "success"}],
        [{"text": "BACK", "callback_data": "x_home", "style": "danger"}]]}

def ext_report_tick():
    if not ext_data.get("report_on", True):
        return
    t = time.gmtime(_bd_ts()); today = _bd_date()
    if t.tm_hour == int(ext_data.get("report_hour", 23)) and ext_data.get("last_report") != today:
        ext_data["last_report"] = today
        ext_admin_alert(ext_report_text("today"))
        if t.tm_wday == 4 and ext_data.get("last_weekly") != today:      # Friday night
            ext_data["last_weekly"] = today
            ext_admin_alert(ext_report_text("week"))
        mark_dirty()

def ext_prune():
    now = time.time()
    with _ext_lock:
        for k in [k for k, v in ext_data["ref_pending"].items() if now - v.get("t", 0) > 30 * 86400]:
            ext_data["ref_pending"].pop(k, None)
        for k in [k for k, v in ext_data["wd_log"].items() if not [t for t in v if now - t < 30 * 86400]]:
            ext_data["wd_log"].pop(k, None)
        for dct in (_ext_rt["flood"], _ext_rt["muted"], _ext_rt["ban_notice"], _ext_rt["ref_hour"]):
            if len(dct) > 5000:
                dct.clear()
    try:
        c = _db(); c.execute("DELETE FROM ext_history WHERE ts < ?", (int(now - 90 * 86400),)); c.commit(); c.close()
    except Exception as e:
        print(f"hist prune error: {e}")

def ext_bg_thread():
    last_prune = 0
    while True:
        try:
            ext_health_tick()
            ext_report_tick()
            if time.time() - last_prune > 3600:
                last_prune = time.time()
                ext_prune()
        except Exception as e:
            print(f"ext_bg error: {e}")
        time.sleep(30)

# ---------- withdraw guard screen ----------
def ext_guard_text():
    r = ext_data["rules"]
    def v(x, unit): return "OFF" if not x else f"{x}{unit}"
    return ("🛡 <b>WITHDRAW GUARD</b>\n━━━━━━━━━━━━━━━━━\n"
            f"• New account wait: <b>{v(r['min_age_h'], 'h')}</b>\n"
            f"• Min OTPs before withdraw: <b>{v(r['min_otps'], '')}</b>\n"
            f"• One withdraw every: <b>{v(r['cooldown_h'], 'h')}</b>\n"
            f"• Same account no. on 2 users: <b>{'BLOCK' if r['dup_acct'] else 'ALLOW'}</b>\n"
            f"• Referral reward after friend's 1st OTP: <b>{'ON' if r['ref_after_otp'] else 'OFF'}</b>\n"
            "━━━━━━━━━━━━━━━━━\n<i>Existing users are not treated as new. Blocked withdraws are reported to you with a BAN button. "
            "10+ referrals in 1 hour from one user also alerts you.</i>")

def ext_guard_kb():
    r = ext_data["rules"]
    def v(x, unit): return "OFF" if not x else f"{x}{unit}"
    return {"inline_keyboard": [
        [{"text": f"NEW ACCOUNT WAIT: {v(r['min_age_h'], 'H')}", "callback_data": "x_g_age", "style": "primary"}],
        [{"text": f"MIN OTPs: {v(r['min_otps'], '')}", "callback_data": "x_g_otp", "style": "primary"}],
        [{"text": f"COOLDOWN: {v(r['cooldown_h'], 'H')}", "callback_data": "x_g_cd", "style": "primary"}],
        [{"text": f"SAME ACCOUNT NO.: {'BLOCK' if r['dup_acct'] else 'ALLOW'}", "callback_data": "x_g_dup", "style": "success" if r["dup_acct"] else "danger"}],
        [{"text": f"REFERRAL AFTER 1st OTP: {'ON' if r['ref_after_otp'] else 'OFF'}", "callback_data": "x_g_ref", "style": "success" if r["ref_after_otp"] else "danger"}],
        [{"text": "BACK", "callback_data": "x_home", "style": "danger"}]]}

def _cycle(cur, opts):
    try:
        return opts[(opts.index(cur) + 1) % len(opts)]
    except ValueError:
        return opts[0]

HOME_TITLE = "🧰 <b>TOOLS</b>\nProfit, stats, withdraw guard, ban, report, panel health:"
def ext_home_kb():
    return {"inline_keyboard": [
        [{"text": "PROFIT", "callback_data": "x_profit", "style": "success"}, {"text": "STATS", "callback_data": "x_stats_today", "style": "primary"}],
        [{"text": "WITHDRAW GUARD", "callback_data": "x_guard", "style": "danger"}, {"text": "BAN LIST", "callback_data": "x_banlist", "style": "danger"}],
        [{"text": "REPORT", "callback_data": "x_report", "style": "primary"}, {"text": "PANEL HEALTH", "callback_data": "x_health", "style": "success"}],
        [{"text": "BACK", "callback_data": "back_to_admin", "style": "danger"}]]}

def ext_admin_callback(chat_id, message_id, query_id, user_id, data):
    def show(text, kb, toast=""):
        edit_message(chat_id, message_id, text, reply_markup=kb)
        answer_callback_query(query_id, toast)
    rules = ext_data["rules"]
    if data == "x_home":
        user_states.pop(user_id, None)
        show(HOME_TITLE, ext_home_kb())
    elif data == "x_profit":
        user_states.pop(user_id, None)
        show(ext_profit_text(), ext_profit_kb())
    elif data.startswith("x_stats_"):
        per = data[8:]
        show(ext_stats_text(per), ext_stats_kb(per))
    elif data == "x_prate":
        user_states[user_id] = {"state": "x_prate", "msg_id": message_id}
        names = "\n".join(f"<code>{html.escape(p['name'])} 0.8</code>" for p in panels[:12]) or "(no panels)"
        show("💹 <b>PANEL INCOME PER OTP</b>\nSend one line per panel: <b>name rate</b>\nExample:\n" + names +
             "\n\n<i>Rate = what the panel pays you for one OTP (same currency as user reward).</i>",
             {"inline_keyboard": [[{"text": "CANCEL", "callback_data": "x_profit", "style": "danger"}]]})
    elif data == "x_guard":
        show(ext_guard_text(), ext_guard_kb())
    elif data in ("x_g_age", "x_g_otp", "x_g_cd", "x_g_dup", "x_g_ref"):
        with _ext_lock:
            if data == "x_g_age": rules["min_age_h"] = _cycle(rules["min_age_h"], [0, 6, 12, 24, 48])
            elif data == "x_g_otp": rules["min_otps"] = _cycle(rules["min_otps"], [0, 1, 3, 5, 10])
            elif data == "x_g_cd": rules["cooldown_h"] = _cycle(rules["cooldown_h"], [0, 12, 24, 48, 72])
            elif data == "x_g_dup": rules["dup_acct"] = not rules["dup_acct"]
            else: rules["ref_after_otp"] = not rules["ref_after_otp"]
        save_local_data()
        show(ext_guard_text(), ext_guard_kb(), "Updated")
    elif data == "x_banlist":
        user_states.pop(user_id, None)
        show(ext_banlist_text(), ext_banlist_kb())
    elif data in ("x_ban_prompt", "x_unban_prompt"):
        st = "x_ban_id" if data == "x_ban_prompt" else "x_unban_id"
        user_states[user_id] = {"state": st, "msg_id": message_id}
        show("🚫 <b>Send the user ID</b>" + (" (and an optional reason after a space):\n<code>123456789 spam</code>" if st == "x_ban_id" else ":"),
             {"inline_keyboard": [[{"text": "CANCEL", "callback_data": "x_banlist", "style": "danger"}]]})
    elif data.startswith("x_ban_") or data.startswith("x_unban_"):
        try:
            uid = int(data.split("_")[-1])
        except ValueError:
            answer_callback_query(query_id); return
        if data.startswith("x_ban_"):
            if _is_admin(uid):
                answer_callback_query(query_id, "Cannot ban admin", show_alert=True); return
            ext_ban(uid, "banned by admin")
            toast = f"{uid} banned"
        else:
            ext_unban(uid); toast = f"{uid} unbanned"
        answer_callback_query(query_id, toast, show_alert=True)
        try:
            edit_message(chat_id, message_id, ext_banlist_text(), reply_markup=ext_banlist_kb())
        except Exception:
            pass
    elif data == "x_health":
        show(ext_health_text(), ext_health_kb())
    elif data == "x_hm":
        with _ext_lock:
            ext_data["health_min"] = _cycle(int(ext_data.get("health_min", 10) or 0), [0, 5, 10, 20, 30])
        save_local_data()
        show(ext_health_text(), ext_health_kb(), "Updated")
    elif data == "x_report":
        show(ext_report_text("today"), ext_report_kb())
    elif data == "x_rep_toggle":
        ext_data["report_on"] = not ext_data.get("report_on", True)
        save_local_data()
        show(ext_report_text("today"), ext_report_kb(), f"Auto report {'ON' if ext_data['report_on'] else 'OFF'}")
    elif data == "x_rep_hour":
        ext_data["report_hour"] = _cycle(int(ext_data.get("report_hour", 23)), [20, 21, 22, 23])
        save_local_data()
        show(ext_report_text("today"), ext_report_kb(), "Updated (Bangladesh time)")
    elif data == "x_rep_week":
        send_message(chat_id, ext_report_text("week"))
        answer_callback_query(query_id, "Sent")
    else:
        answer_callback_query(query_id)

def ext_admin_state(state, text, chat_id, message_id, target_msg_id, uid=None):
    """True = handled (caller returns). False = state cancelled, continue normal flow."""
    uid = uid or ADMIN_ID
    if text.startswith("/") or text.strip().upper() in MENU_TEXTS:
        user_states.pop(uid, None)
        return False
    user_states.pop(uid, None)
    delete_message(chat_id, message_id)
    if state in ("x_ban_id", "x_unban_id"):
        parts = text.strip().split(None, 1)
        try:
            tid = int(parts[0])
            if state == "x_ban_id":
                if _is_admin(tid):
                    note = "❌ You cannot ban yourself."
                else:
                    ext_ban(tid, parts[1] if len(parts) > 1 else ""); note = f"🚫 <code>{tid}</code> banned."
            else:
                note = f"✅ <code>{tid}</code> unbanned." if ext_unban(tid) else "That user was not banned."
        except Exception:
            note = "❌ Invalid user ID."
        if target_msg_id:
            edit_message(chat_id, target_msg_id, note + "\n\n" + ext_banlist_text(), reply_markup=ext_banlist_kb())
        else:
            send_message(chat_id, note, reply_markup=ext_banlist_kb())
    elif state == "x_prate":
        ok, bad = [], []
        by_name = {p["name"].lower(): p["name"] for p in panels}
        for ln in text.splitlines():
            m = re.match(r"^\s*(.+?)[\s:=]+(\d+(?:\.\d+)?)\s*$", ln)
            if not m:
                if ln.strip(): bad.append(ln.strip())
                continue
            nm = by_name.get(m.group(1).strip().lower())
            if nm:
                with _ext_lock:
                    ext_data["panel_rate"][nm] = float(m.group(2))
                ok.append(f"{nm} = {m.group(2)}")
            else:
                bad.append(ln.strip())
        save_local_data()
        note = ("✅ Saved: " + ", ".join(ok) if ok else "") + (("\n❌ Not matched: " + ", ".join(bad)) if bad else "")
        body = (note.strip() + "\n\n" if note.strip() else "") + ext_profit_text()
        if target_msg_id:
            edit_message(chat_id, target_msg_id, body, reply_markup=ext_profit_kb())
        else:
            send_message(chat_id, body, reply_markup=ext_profit_kb())
    return True


def broadcast_worker(from_chat_id, message_id, target_msg_id):
    users = get_all_user_ids() 
    success_count = 0
    for uid in users:
        try:
            res = copy_message(uid, from_chat_id, message_id)
            if res and res.get("ok"): success_count += 1
            time.sleep(0.05) 
        except: pass
        
    send_message(from_chat_id, f"✅ <b>Broadcast Completed!</b>\nSuccessfully sent to {success_count} users out of {len(users)}.")
    
    if target_msg_id:
        edit_message(from_chat_id, target_msg_id, get_owner_panel_text(), reply_markup=get_admin_inline_keyboard())

# ==========================================
# Message Handlers
# ==========================================
def handle_message(message):
    global waiting_for_firebase, current_db_mode, db_firebase, user_states, panels, panel_pending, force_join_channels, otp_forward_groups, otp_button_link, bot_settings
    
    # 🌟 বট শুধুমাত্র ইনবক্সের মেসেজে রিপ্লাই দিবে (গ্রুপ ইগনোর করবে)
    if message.get("chat", {}).get("type") != "private":
        return
        
    chat_id = message["chat"]["id"]
    user_id = message["from"]["id"]
    text = message.get("text", "")
    message_id = message["message_id"]
    first_name = message["from"].get("first_name", "User")

    if ext_gate_message(message, user_id, chat_id, text):
        return

    # 🌟 AUTO UPDATE: Admin je kono .py file pathale button na chapleo bot nijei update + restart hobe
    _udoc = message.get("document")
    if user_id == ADMIN_ID and _udoc and str(_udoc.get("file_name", "")).lower().endswith(".py"):
        _ok_update = False
        try:
            if (_udoc.get("file_size") or 0) > 2 * 1024 * 1024:
                raise ValueError("File onek boro")
            _info = S.get(BASE_URL + "getFile", params={"file_id": _udoc["file_id"]}).json()
            _fp = _info["result"]["file_path"]
            _raw = S.get(f"https://api.telegram.org/file/bot{BOT_TOKEN}/{_fp}", timeout=60).content
            apply_bot_update(_raw)
            _ok_update = True
            send_message(chat_id, "✅ <b>Bot update hoyeche!</b> Restart hocche, 10-20 second por /start din.")
        except Exception as e:
            send_message(chat_id, f"❌ <b>Update failed:</b> <code>{html.escape(str(e))}</code>\nPurano bot-i cholche.")
        user_states.pop(user_id, None)
        if _ok_update:
            threading.Thread(target=restart_bot, args=(chat_id,), daemon=True).start()
        return

    # 🌟 Admin premium emoji (ba custom emoji sticker) pathale tar ID dekhabe
    if _is_admin(user_id) and user_id not in user_states:
        found = []
        src_text = message.get("text") or message.get("caption") or ""
        ents = message.get("entities") or message.get("caption_entities") or []
        u16 = src_text.encode("utf-16-le")
        for e in ents:
            if e.get("type") == "custom_emoji" and e.get("custom_emoji_id"):
                ch = u16[e["offset"] * 2:(e["offset"] + e["length"]) * 2].decode("utf-16-le", "ignore") or "⭐"
                found.append((ch, e["custom_emoji_id"]))
        stk = message.get("sticker") or {}
        if stk.get("custom_emoji_id"):
            found.append((stk.get("emoji", "⭐"), stk["custom_emoji_id"]))
        if found:
            seen, lines = set(), []
            for ch, eid in found:
                if eid in seen:
                    continue
                seen.add(eid)
                lines.append(f"{html.escape(ch)} ➜ <code>{eid}</code>")
            send_message(chat_id, "🆔 <b>Premium Emoji ID:</b>\n" + "\n".join(lines) + "\n\n<i>ID te tap korle copy hobe.</i>")
            return

    # Admin only: /styles -> number message er 4ta notun style er real preview
    if text.strip().lower() == "/styles" and _is_admin(user_id):
        t = time.strftime('%I:%M %p')
        previews = [
            "<b>Style 5: Neon Frame</b>\n\n"
            "╭─────────────────╮\n ✨ <b>WAITING FOR SMS</b>\n╰─────────────────╯\n"
            "🇸🇾 <b>SYRIA</b> ➜ 📘 <b>Facebook</b>\n"
            "💎 Price: <b>0.50৳</b>\n⏳ Expires in: <b>15 Min</b>\n"
            "🟢 <b>LIVE</b>",
            "<b>Style 6: Dot List</b>\n\n"
            "📡 <b>Number Allocated</b>\n\n"
            "• 🌍 Country: <b>🇸🇾 SYRIA</b>\n• 📱 Service: <b>📘 Facebook</b>\n"
            "• 💵 Reward: <b>0.50৳</b>\n• ⏱ Validity: <b>15 Min</b>\n"
            f"• 🕒 Time: {t}\n\n🔴 <b>Waiting for OTP...</b>",
            "<b>Style 7: Code Style</b>\n\n"
            "🟢 <b>LIVE</b> | 🇸🇾 <b>SYRIA</b> | 📘 <b>Facebook</b>\n\n"
            "<code>PRICE : 0.50৳</code>\n<code>VALID : 15 Min</code>\n"
            f"<code>TIME  : {t}</code>\n\n⏳ <i>Waiting for SMS...</i>",
            "<b>Style 8: Double Box</b>\n\n"
            "<blockquote>🇸🇾 <b>SYRIA</b> | 📘 <b>Facebook</b></blockquote>\n"
            f"<blockquote>💰 <b>0.50৳</b>  ⏱ <b>15 Min</b>  🕒 {t}</blockquote>\n"
            "🔴 <b>LIVE</b> · ⏳ <i>Waiting for SMS...</i>",
        ]
        for pv in previews:
            send_message(chat_id, pv)
        return

    # Admin only: /menudebug -> kon panel theke kon country menu te ashche (debug)
    if text.strip().lower() == "/menudebug" and _is_admin(user_id):
        L = [f"🧪 <b>BUILD:</b> <code>{BUILD_TAG}</code>",
             f"Menu view: <code>{html.escape(str(get_user_view(user_id)))}</code>",
             "Panels: " + html.escape(", ".join(f"{q.get('name')}({q.get('type')},{'ON' if q.get('enabled', True) else 'OFF'})" for q in panels))]
        now_ = int(time.time())
        for sid, sd in list(voltx_dynamic_data.items()):
            if not str(sid).lower().startswith("facebook"):
                continue
            L.append(f"\n<b>{html.escape(str(sid))}</b> ranges:")
            for r, rd in sorted(sd["ranges"].items(), key=lambda x: x[0])[:40]:
                ph = rd.get("ph") or {}
                L.append(f"<code>{html.escape(str(r))}</code> {html.escape(get_country_info(r)[1])} · hits {rd.get('hits', 0)} · {now_ - rd.get('last_seen', now_)}s · {html.escape(json.dumps(ph))}")
        send_message(chat_id, "\n".join(L)[:3900])
        return

    if text == "🔙 BACK" and _is_admin(user_id):
        send_message(chat_id, "❌ <b>Action Cancelled!</b>", reply_markup=get_main_keyboard(user_id)) 
        if user_id in user_states: del user_states[user_id]
        send_message(chat_id, get_owner_panel_text(), reply_markup=get_admin_inline_keyboard())
        return

    # Native Chat Selection Listener
    if "chat_shared" in message:
        shared_chat_id = message["chat_shared"]["chat_id"]
        if _is_admin(user_id) and user_id in user_states:
            state_data = user_states[user_id]
            state = state_data.get("state")
            target_msg_id = state_data.get("msg_id")
            
            send_message(chat_id, "✅ <b>Successfully Selected!</b>", reply_markup=get_main_keyboard(user_id)) 
            
            if state == "waiting_otp_group":
                otp_forward_groups.clear() 
                otp_forward_groups.append(str(shared_chat_id))
                
                new_link = ""
                try:
                    inv_res = S.post(BASE_URL + "exportChatInviteLink", json={"chat_id": shared_chat_id}).json()
                    if inv_res.get("ok"): new_link = inv_res["result"]
                except Exception: pass
                if not new_link:
                    try:
                        gc = S.get(BASE_URL + "getChat", params={"chat_id": shared_chat_id}).json().get("result", {})
                        if gc.get("username"): new_link = "https://t.me/" + gc["username"]
                        elif gc.get("invite_link"): new_link = gc["invite_link"]
                    except Exception: pass
                if new_link:
                    otp_button_link = new_link
                else:
                    send_message(chat_id, "⚠️ <b>Group set hoyeche, kintu OTP GROUP button-er link toiri hoy nai.</b>\nBot ke oi group e <b>Admin</b> banan (Invite Users permission shoho), nahole OTP GROUP menu theke <b>Link</b> button diye group-er invite link nijei din.")
                
                save_local_data()
                if target_msg_id: edit_message(chat_id, target_msg_id, "🛡 <b>OTP GROUP MANAGEMENT</b>\nManage settings below:", reply_markup=get_otp_group_keyboard())
                del user_states[user_id]
                return
                
            elif state == "waiting_dxa_w_group":
                bot_settings["w_group"] = str(shared_chat_id)
                save_local_data()
                if target_msg_id: edit_message(chat_id, target_msg_id, "⚙️ <b>DXA CONTROL PANEL</b>\nManage core bot configurations:", reply_markup=dxa_control_keyboard())
                del user_states[user_id]
                return
                
            elif state == "waiting_fj_channel":
                chat_details = get_chat_details(str(shared_chat_id))
                if chat_details:
                    force_join_channels.append(chat_details)
                    save_local_data()
                    if target_msg_id: edit_message(chat_id, target_msg_id, "🔗 <b>FORCE JOIN SYSTEM</b>\nManage channels below:", reply_markup=get_force_join_keyboard())
                else:
                    if target_msg_id: edit_message(chat_id, target_msg_id, "❌ <b>Failed to verify channel! Make sure bot is admin.</b>", reply_markup=get_back_only_keyboard())
                del user_states[user_id]
                return

    if not is_user_joined(user_id):
        fj_msg = (
            "<b>════《 <tg-emoji emoji-id=\"5337267511261960341\">🔥</tg-emoji> ACCESS REQUIRED 》════</b>\n\n"
            "<b><tg-emoji emoji-id=\"5420517437885943844\">🔗</tg-emoji> JOIN ALL CHANNELS BELOW TO USE THIS BOT.</b>\n\n"
            "<b><tg-emoji emoji-id=\"5352694861990501856\">✅</tg-emoji> JOIN ALL CHANNELS, THEN CLICK VERIFY.</b>"
        )
        send_message(chat_id, fj_msg, reply_markup=get_force_join_alert_keyboard())
        return

    # Handle Admin & User Input States
    if user_id in user_states:
        state_data = user_states[user_id]
        if isinstance(state_data, dict):
            state = state_data.get("state")
            target_msg_id = state_data.get("msg_id")
        else:
            state = state_data
            target_msg_id = None

        if isinstance(state, str) and state.startswith("x_") and _is_admin(user_id):
            if ext_admin_state(state, text, chat_id, message_id, target_msg_id, user_id):
                return

        if state == "waiting_custom_range":
            if text.startswith("/") or text.strip().upper() in MENU_TEXTS:
                del user_states[user_id]          # menu button chaple cancel, normal flow e jabe
            else:
                digits = re.sub(r"[\s+xX\-]", "", text or "")
                if not re.fullmatch(r"\d{3,15}", digits):
                    send_message(chat_id, "❌ <b>Invalid range.</b>\nShudhu sonkhya pathan (kom pokkhe 3 digit). Jemon: <code>5085</code> ba <code>508512XXX</code>", reply_markup=get_back_only_keyboard())
                    return
                last_req = user_cooldowns.get(user_id, 0)
                now = time.time()
                if now - last_req < bot_settings.get("cooldown", 0):
                    send_message(chat_id, f"⌛ <b>Please wait {int(bot_settings['cooldown'] - (now - last_req))} seconds before requesting again.</b>")
                    return
                user_cooldowns[user_id] = now
                del user_states[user_id]
                wait_msg = send_message(chat_id, f"⏳ <b>Fetching number for range {digits}...</b>")
                msg, markup = get_number_allocation_content("Custom", digits, user_id=user_id)
                if wait_msg and "result" in wait_msg:
                    edit_message(chat_id, wait_msg["result"]["message_id"], msg, reply_markup=markup)
                else:
                    send_message(chat_id, msg, reply_markup=markup)
                return

        if state == "waiting_2fa_key":
            if text.startswith("/") or text.strip().upper() in MENU_TEXTS:
                del user_states[user_id]          # menu button chaple state cancel, normal flow e jabe
            else:
                secret = tfa_parse_secret(text)
                try: delete_message(chat_id, message_id)   # key chat e theke jabe na
                except Exception: pass
                if not secret:
                    send_message(chat_id, "❌ <b>Invalid secret key.</b> Please send a valid 2FA key (letters A-Z and digits 2-7).")
                    return
                tfa_keys[user_id] = secret
                while len(tfa_keys) > 5000:
                    tfa_keys.pop(next(iter(tfa_keys)))
                del user_states[user_id]
                msg, markup = tfa_code_content(secret)
                if target_msg_id:
                    edit_message(chat_id, target_msg_id, msg, reply_markup=markup)
                else:
                    send_message(chat_id, msg, reply_markup=markup)
                return

        if isinstance(state, str) and state.startswith("waiting_text_"):
            key = state[len("waiting_text_"):]
            raw = message.get("text") or ""
            if raw.strip().upper() in MENU_TEXTS:
                send_message(chat_id, "⚠️ <b>Eta menu button, save hoy ni.</b>\nNotun lekha pathao, ba RESET DEFAULT chapo.")
                return          # state thake, abar lekha pathate parbe
            if key in TEXT_DEFS and raw.strip() and len(raw) <= 3000:
                new_tmpl = entities_to_html(raw, message.get("entities"))
                d = TEXT_DEFS[key]
                preview = render_template(new_tmpl, d["sample"])
                r = send_message(chat_id, preview)
                if r and r.get("ok"):
                    (bot_settings.setdefault("texts", {}))[key] = new_tmpl
                    save_local_data()
                    note = "✅ <b>Save hoyeche.</b> Upore preview dekho."
                else:
                    note = "❌ <b>Format thik na, save hoy ni.</b> Abar try koro."
            else:
                note = "❌ <b>Shudhu text pathao (3000 akkhor porjonto).</b>"
            if target_msg_id: edit_message(chat_id, target_msg_id, EDIT_TEXTS_TITLE + "\n\n" + note, reply_markup=get_edit_texts_keyboard())
            del user_states[user_id]
            return

        if isinstance(state, str) and state.startswith("waiting_panel_key_"):
            ptype = state[len("waiting_panel_key_"):]
            key = text.strip()
            if ptype in PANEL_TYPES and len(key) >= 6 and " " not in key:
                newp = _new_panel(ptype, key)
                panels.append(newp)
                save_local_data()
                note = f"✅ <b>{newp['name']} added, key kaj korche.</b>" if panel_ping(newp) else f"⚠️ <b>{newp['name']} added, kintu test fail hoyeche. Key ba internet check korun.</b>"
            else:
                note = "❌ <b>Invalid key.</b>"
            if target_msg_id: edit_message(chat_id, target_msg_id, PANELS_TITLE + "\n\n" + note, reply_markup=get_panels_keyboard())
            del user_states[user_id]
            delete_message(chat_id, message_id)
            return

        elif state == "waiting_bot_update":
            doc = message.get("document")
            if not doc:
                send_message(chat_id, "❌ <b>Shudhu bot.py file ta pathan.</b>", reply_markup=get_back_only_keyboard())
                return
            ok_update = False
            try:
                if (doc.get("file_size") or 0) > 2 * 1024 * 1024:
                    raise ValueError("File onek boro")
                info = S.get(BASE_URL + "getFile", params={"file_id": doc["file_id"]}).json()
                fp = info["result"]["file_path"]
                raw = S.get(f"https://api.telegram.org/file/bot{BOT_TOKEN}/{fp}", timeout=60).content
                apply_bot_update(raw)
                ok_update = True
                send_message(chat_id, "✅ <b>Bot update hoyeche!</b> Restart hocche, 10-20 second por /start din.")
            except Exception as e:
                send_message(chat_id, f"❌ <b>Update failed:</b> <code>{html.escape(str(e))}</code>\nPurano bot-i cholche.")
            user_states.pop(user_id, None)
            if ok_update:
                threading.Thread(target=restart_bot, args=(chat_id,), daemon=True).start()
            return

        elif state == "waiting_restore":
            doc = message.get("document")
            if not doc:
                send_message(chat_id, "❌ <b>Shudhu backup .zip file pathan.</b>", reply_markup=get_back_only_keyboard())
                return
            tmpd = tempfile.mkdtemp(prefix="up_")
            try:
                info = S.get(BASE_URL + "getFile", params={"file_id": doc["file_id"]}).json()
                fp = info["result"]["file_path"]
                raw = S.get(f"https://api.telegram.org/file/bot{BOT_TOKEN}/{fp}", timeout=60).content
                tmpf = os.path.join(tmpd, "restore.zip")
                with open(tmpf, "wb") as f:
                    f.write(raw)
                restore_from_zip(tmpf)
                note = f"✅ <b>Restore complete!</b>\nUsers: {get_total_users()}"
            except Exception as e:
                note = f"❌ <b>Restore failed:</b> <code>{html.escape(str(e))}</code>"
            finally:
                shutil.rmtree(tmpd, ignore_errors=True)
            send_message(chat_id, note)
            if target_msg_id: edit_message(chat_id, target_msg_id, get_owner_panel_text(), reply_markup=get_admin_inline_keyboard())
            del user_states[user_id]
            return

        elif state == "waiting_service_name":
            lst = [str(a) for a in (bot_settings.get("allowed_services") or [])]
            for n in [x.strip()[:40] for x in re.split(r"[,\n]", text) if x.strip()]:
                if n.lower() not in [a.lower() for a in lst]:
                    lst.append(n)
            bot_settings["allowed_services"] = lst
            save_local_data()
            if target_msg_id: edit_message(chat_id, target_msg_id, SERVICES_TITLE, reply_markup=get_services_admin_keyboard())
            del user_states[user_id]
            delete_message(chat_id, message_id)
            return

        elif state == "waiting_otp_link":
            if text.startswith("http"):
                otp_button_link = text.strip()
                save_local_data()
                if target_msg_id: edit_message(chat_id, target_msg_id, "🛡 <b>OTP GROUP MANAGEMENT</b>\nManage settings below:", reply_markup=get_otp_group_keyboard())
            else:
                if target_msg_id: edit_message(chat_id, target_msg_id, "❌ <b>Invalid URL format. Must start with http/https.</b>", reply_markup=get_back_only_keyboard())
            del user_states[user_id]
            delete_message(chat_id, message_id)
            return

        elif state == "waiting_main_channel_link":
            if text.startswith("http"):
                bot_settings["main_channel_link"] = text.strip()
                save_local_data()
                if target_msg_id: edit_message(chat_id, target_msg_id, "🛡 <b>OTP GROUP MANAGEMENT</b>\nManage settings below:", reply_markup=get_otp_group_keyboard())
            else:
                if target_msg_id: edit_message(chat_id, target_msg_id, "❌ <b>Invalid URL format. Must start with http/https.</b>", reply_markup=get_back_only_keyboard())
            del user_states[user_id]
            delete_message(chat_id, message_id)
            return

        elif state == "waiting_broadcast":
            if target_msg_id: edit_message(chat_id, target_msg_id, "⏳ <b>Broadcasting message to all users...</b>")
            threading.Thread(target=broadcast_worker, args=(chat_id, message_id, target_msg_id), daemon=True).start()
            del user_states[user_id]
            return
            
        elif state == "waiting_firebase":
            try:
                # 🌟 ফাইল আপলোড সাপোর্ট অ্যাড করা হলো
                if "document" in message:
                    file_id = message["document"]["file_id"]
                    file_info = S.get(BASE_URL + f"getFile?file_id={file_id}").json()
                    file_path = file_info["result"]["file_path"]
                    file_url = f"https://api.telegram.org/file/bot{BOT_TOKEN}/{file_path}"
                    text = S.get(file_url).text
                
                # 🌟 স্মার্ট কোট (Smart Quotes) বা ভুল টেক্সট ফিক্স
                text = text.replace("“", '"').replace("”", '"').replace("‘", "'").replace("’", "'")

                firebase_cred = json.loads(text)
                with open("temp_firebase.json", "w") as f: json.dump(firebase_cred, f)
                try:
                    _ensure_firebase()
                    if not firebase_admin._apps: firebase_admin.initialize_app(credentials.Certificate("temp_firebase.json"))
                    db_firebase = firestore.client()
                    current_db_mode = "firebase"
                    waiting_for_firebase = False
                    
                    # 🌟 One-Time Sync: Firebase থেকে সব ইউজার ID লোকালে সেভ করা (লিমিট বাঁচাতে)
                    try:
                        local_users = set()
                        if os.path.exists(USERS_LIST_FILE):
                            with open(USERS_LIST_FILE, "r") as f:
                                local_users = set(json.load(f))
                        
                        # শুধুমাত্র ID গুলো আনা হচ্ছে, পুরো ডাটা নয় (এতে ব্যান্ডউইথ ও লিমিট বাঁচবে)
                        docs = db_firebase.collection('users').select([]).stream()
                        fb_users = set(int(doc.id) for doc in docs)
                        
                        combined_users = local_users.union(fb_users)
                        if len(combined_users) > len(local_users):
                            with open(USERS_LIST_FILE, "w") as f:
                                json.dump(list(combined_users), f)
                            print(f"✅ Synced {len(fb_users)} users from Firebase to Local List!")
                    except Exception as e:
                        print(f"User Sync Error: {e}")

                    # 🌟 Firebase এ সেটিংস চেক এবং সেভ/সিঙ্ক করার লজিক
                    try:
                        config_ref = db_firebase.collection('settings').document('bot_config')
                        doc = config_ref.get()
                        if not doc.exists:
                            config_data = {
                                "bot_settings": bot_settings,
                                "force_join_status": force_join_status,
                                "force_join_channels": force_join_channels,
                                "otp_forward_groups": otp_forward_groups,
                                "otp_button_link": otp_button_link,
                                "panels": panels,
                                "voltx_auto_mode": voltx_auto_mode
                            }
                            config_ref.set(config_data)
                        else:
                            data = doc.to_dict()
                            if "bot_settings" in data: bot_settings.update(data["bot_settings"])
                            if "force_join_status" in data: force_join_status = data["force_join_status"]
                            if "force_join_channels" in data: force_join_channels = data["force_join_channels"]
                            if "otp_forward_groups" in data: otp_forward_groups = data["otp_forward_groups"]
                            if "otp_button_link" in data: otp_button_link = data["otp_button_link"]
                            if "panels" in data: panels = data["panels"]
                            _purge_dead_panels()
                            if "voltx_auto_mode" in data: voltx_auto_mode = data["voltx_auto_mode"]
                            save_local_data()
                    except Exception as e:
                        pass
                    
                    if target_msg_id: edit_message(chat_id, target_msg_id, "⏳ <b>Syncing SQLite data to Firebase... Please wait.</b>")
                    migrate_sqlite_to_firebase()
                    
                    if target_msg_id: edit_message(chat_id, target_msg_id, get_owner_panel_text(), reply_markup=get_admin_inline_keyboard())
                    send_message(chat_id, "✅ <b>Firebase successfully connected & Synced!</b>")
                except Exception as e:
                    if target_msg_id: edit_message(chat_id, target_msg_id, f"❌ <b>Failed to connect to Firebase:</b>\n<code>{html.escape(str(e))}</code>", reply_markup=get_back_only_keyboard())
            except Exception:
                if target_msg_id: edit_message(chat_id, target_msg_id, "⚠️ <b>Invalid JSON format. Please upload the .json file directly.</b>", reply_markup=get_back_only_keyboard())
            del user_states[user_id]
            delete_message(chat_id, message_id)
            return

        elif isinstance(state, str) and state.startswith("waiting_withdraw_amount_"):
            method = state[24:]
            user_data = get_user(user_id)
            bal = user_data.get("balance", 0)
            min_w = bot_settings.get("min_withdraw", 10.0)
            
            try:
                amount = float(text.strip())
                if amount < min_w:
                    if target_msg_id: edit_message(chat_id, target_msg_id, f"❌ <b>Minimum withdraw is {min_w} BDT.</b>\nTry again:", reply_markup=get_back_only_keyboard())
                elif amount > bal:
                    if target_msg_id: edit_message(chat_id, target_msg_id, f"❌ <b>Insufficient balance! You only have {bal:.2f} BDT.</b>\nTry again:", reply_markup=get_back_only_keyboard())
                else:
                    user_states[user_id] = {"state": f"waiting_withdraw_number_{method}_{amount}", "msg_id": target_msg_id}
                    if target_msg_id: edit_message(chat_id, target_msg_id, f"✅ <b>Amount Set: {amount:.2f} BDT</b>\n\n💳 <b>Method:</b> {method}\n💬 <b>Now send your {method} account number:</b>", reply_markup=get_back_only_keyboard())
            except ValueError:
                if target_msg_id: edit_message(chat_id, target_msg_id, "❌ <b>Invalid amount. Send numbers only.</b>\nTry again:", reply_markup=get_back_only_keyboard())
            delete_message(chat_id, message_id)
            return

        elif isinstance(state, str) and state.startswith("waiting_withdraw_number_"):
            parts = state.split("_")
            method = parts[3]
            amount = float(parts[4])
            
            user_data = get_user(user_id)
            bal = user_data.get("balance", 0)
            
            if bal < amount:
                if target_msg_id: edit_message(chat_id, target_msg_id, "❌ <b>Insufficient balance!</b>", reply_markup=get_main_keyboard(user_id))
            else:
                account_number = text.strip()
                _why = ext_withdraw_check(user_id, method, amount, account_number, first_name)
                if _why:
                    if target_msg_id: delete_message(chat_id, target_msg_id)
                    send_message(chat_id, f"❌ <b>Withdraw not allowed</b>\n{html.escape(_why)}", reply_markup=get_main_keyboard(user_id))
                    user_states.pop(user_id, None)
                    delete_message(chat_id, message_id)
                    return
                update_user_stats(user_id, -amount, 0)
                ext_wd_requested(user_id, amount, method)
                
                _un = message["from"].get("username", "")
                _wid, _w = ext_wd_create(user_id, first_name, _un, method, amount, account_number)
                if ext_wd_notify(_wid, _w) == 0:
                    # admin ke pathano gelo na -> auto refund, user ke janiye dao
                    ext_wd_process(_wid, False)
                    send_message(chat_id, "❌ <b>Withdraw request admin ke pathano jayni. Balance refund hoyeche, pore abar try korun.</b>", reply_markup=get_main_keyboard(user_id))
                    user_states.pop(user_id, None)
                    delete_message(chat_id, message_id)
                    return

                success_msg = (
                    "📤 <b>WITHDRAWAL REQUEST SENT</b>\n\n"
                    f"💳 Method: <b>{html.escape(str(method))}</b>\n"
                    f"📨 Account: <code>{html.escape(str(account_number))}</code>\n\n"
                    f"💲 <b>AMOUNT: ৳{amount:.2f}</b>\n"
                    f"💰 Balance Left: <b>৳{float(_w.get('left', 0)):.2f}</b>\n\n"
                    "⏳ <b>Status: Pending</b> (admin approve korle taka pabe)"
                )
                if target_msg_id:
                    delete_message(chat_id, target_msg_id)
                send_message(chat_id, success_msg, reply_markup=get_main_keyboard(user_id))
                    
            del user_states[user_id]
            delete_message(chat_id, message_id)
            return

        elif state == "waiting_dxa_support":
            link = text.strip()
            if link == "-":
                bot_settings["support_link"] = ""
            elif link:
                if link.startswith("@"): link = "https://t.me/" + link[1:]
                elif not link.startswith("http"): link = "https://t.me/" + link
                bot_settings["support_link"] = link
            save_local_data()
            if target_msg_id: edit_message(chat_id, target_msg_id, "⚙️ <b>DXA CONTROL PANEL</b>\nManage core bot configurations:", reply_markup=dxa_control_keyboard())
            del user_states[user_id]
            delete_message(chat_id, message_id)
            return

        elif state == "waiting_dxa_ref_r":
            try:
                bot_settings["refer_reward"] = float(text.strip())
                save_local_data()
                if target_msg_id: edit_message(chat_id, target_msg_id, "⚙️ <b>DXA CONTROL PANEL</b>\nManage core bot configurations:", reply_markup=dxa_control_keyboard())
            except ValueError: pass
            del user_states[user_id]
            delete_message(chat_id, message_id)
            return

        elif state == "waiting_dxa_min_w":
            try:
                bot_settings["min_withdraw"] = float(text.strip())
                save_local_data()
                if target_msg_id: edit_message(chat_id, target_msg_id, "⚙️ <b>DXA CONTROL PANEL</b>\nManage core bot configurations:", reply_markup=dxa_control_keyboard())
            except ValueError: pass
            del user_states[user_id]
            delete_message(chat_id, message_id)
            return
            
        elif state == "waiting_dxa_cool":
            try:
                bot_settings["cooldown"] = int(text.strip())
                save_local_data()
                if target_msg_id: edit_message(chat_id, target_msg_id, "⚙️ <b>DXA CONTROL PANEL</b>\nManage core bot configurations:", reply_markup=dxa_control_keyboard())
            except ValueError: pass
            del user_states[user_id]
            delete_message(chat_id, message_id)
            return
            
        elif state == "waiting_dxa_num_req":
            try:
                bot_settings["num_req"] = int(text.strip())
                save_local_data()
                if target_msg_id: edit_message(chat_id, target_msg_id, "⚙️ <b>DXA CONTROL PANEL</b>\nManage core bot configurations:", reply_markup=dxa_control_keyboard())
            except ValueError: pass
            del user_states[user_id]
            delete_message(chat_id, message_id)
            return
            
        elif state == "waiting_w_method":
            bot_settings["w_methods"].append(text.strip())
            save_local_data()
            if target_msg_id: edit_message(chat_id, target_msg_id, "💳 <b>WITHDRAW METHODS</b>\nManage methods below:", reply_markup=dxa_manage_w_methods_keyboard())
            del user_states[user_id]
            delete_message(chat_id, message_id)
            return
            
        elif state == "waiting_dxa_def_rate":
            try:
                bot_settings["otp_default_rate"] = float(text.strip())
                save_local_data()
                if target_msg_id: edit_message(chat_id, target_msg_id, "💰 <b>OTP REWARD CONTROL</b>\nManage rates below:", reply_markup=dxa_otp_control_keyboard())
            except ValueError: pass
            del user_states[user_id]
            delete_message(chat_id, message_id)
            return
            
        elif state == "waiting_dxa_cty_rate":
            ok_lines, bad_lines = [], []
            for line in str(text).splitlines():
                if not line.strip(): continue
                try:
                    nm, rt = line.rsplit("-", 1)
                    hit = find_country_code(nm)
                    if not hit: raise ValueError("country")
                    bot_settings.setdefault("otp_country_rates", {})[hit[0]] = float(rt.strip())
                    ok_lines.append(f"{hit[1]} = {float(rt.strip()):.2f}")
                except Exception:
                    bad_lines.append(line.strip())
            if ok_lines: save_local_data()
            if target_msg_id: edit_message(chat_id, target_msg_id, "💰 <b>OTP REWARD CONTROL</b>\nManage rates below:", reply_markup=dxa_otp_control_keyboard())
            if ok_lines: send_message(chat_id, "✅ <b>Country rate set:</b>\n" + "\n".join(html.escape(x) for x in ok_lines))
            if bad_lines: send_message(chat_id, "❌ <b>Bujhte parini:</b>\n" + "\n".join(html.escape(x) for x in bad_lines) + "\n\nFormat: <code>Madagascar - 0.50</code>")
            del user_states[user_id]
            delete_message(chat_id, message_id)
            return

        elif isinstance(state, str) and state.startswith("waiting_pcr_"):
            try: idx = int(state[len("waiting_pcr_"):])
            except ValueError: idx = -1
            pname = panels[idx]["name"] if 0 <= idx < len(panels) else None
            ok_lines, bad_lines = [], []
            if pname:
                ok_lines, bad_lines = apply_panel_rates(idx, text)
                if ok_lines: save_local_data()
            if target_msg_id:
                if pname: edit_message(chat_id, target_msg_id, pcr_panel_text(idx), reply_markup=get_pcr_keyboard(idx))
                else: edit_message(chat_id, target_msg_id, PCR_TITLE, reply_markup=get_pcr_panels_keyboard())
            if ok_lines: send_message(chat_id, f"✅ <b>{html.escape(pname)} rate set:</b>\n" + "\n".join(html.escape(x) for x in ok_lines))
            if bad_lines: send_message(chat_id, "❌ <b>Bujhte parini:</b>\n" + "\n".join(html.escape(x) for x in bad_lines) + "\n\nFormat: <code>Madagascar - 0.50</code>")
            del user_states[user_id]
            delete_message(chat_id, message_id)
            return

        elif state == "waiting_dxa_srv_rate":
            try:
                parts = text.split("-")
                srv_name = parts[0].strip()
                srv_rate = float(parts[1].strip())
                bot_settings["otp_service_rates"][srv_name] = srv_rate
                save_local_data()
                if target_msg_id: edit_message(chat_id, target_msg_id, "💰 <b>OTP REWARD CONTROL</b>\nManage rates below:", reply_markup=dxa_otp_control_keyboard())
            except Exception:
                send_message(chat_id, "❌ Invalid format. Use: ServiceName - Rate (e.g. Telegram - 5.0)")
            del user_states[user_id]
            delete_message(chat_id, message_id)
            return
            
        elif state == "waiting_uc_id":
            try:
                target_uid = int(text.strip())
                target_data = get_user(target_uid)
                
                if target_data:
                    safe_name = html.escape(str(target_data.get('first_name', 'User')))
                    total_otps = target_data.get('total_otps', 0)
                    msg = (
                        f"<tg-emoji emoji-id=\"5352861489541714456\">👤</tg-emoji> <b>USER PROFILE</b>\n"
                        f"━━━━━━━━━━━━━━━━━\n"
                        f"<b>Name:</b> {safe_name}\n"
                        f"<b>ID:</b> <code>{target_uid}</code>\n"
                        f"<b>Balance:</b> {target_data.get('balance', 0):.2f} BDT\n"
                        f"<b>Total OTPs:</b> {total_otps}\n"
                        f"<b>Total Invites:</b> {target_data.get('total_invites', 0)}\n"
                        f"━━━━━━━━━━━━━━━━━"
                    )
                    if target_msg_id: edit_message(chat_id, target_msg_id, msg, reply_markup=get_user_profile_keyboard(target_uid))
                else:
                    if target_msg_id: edit_message(chat_id, target_msg_id, "❌ <b>User not found in database!</b>", reply_markup=get_user_control_keyboard())
            except ValueError:
                if target_msg_id: edit_message(chat_id, target_msg_id, "❌ <b>Invalid User ID format!</b>", reply_markup=get_user_control_keyboard())
            del user_states[user_id]
            delete_message(chat_id, message_id)
            return
            
        elif isinstance(state, str) and state.startswith("waiting_uc_balance_"):
            target_uid = int(state[19:])
            try:
                amount_to_add = float(text.strip())
                update_user_stats(target_uid, amount_to_add, 0)
                
                target_data = get_user(target_uid)
                msg = (
                    f"✅ <b>Balance Updated Successfully!</b>\n\n"
                    f"<tg-emoji emoji-id=\"5352861489541714456\">👤</tg-emoji> <b>Name:</b> {html.escape(target_data['first_name'])}\n"
                    f"<tg-emoji emoji-id=\"5429612421977253466\">💵</tg-emoji> <b>New Balance:</b> {target_data['balance']:.2f} BDT"
                )
                if target_msg_id: edit_message(chat_id, target_msg_id, msg, reply_markup=get_user_profile_keyboard(target_uid))
            except ValueError:
                if target_msg_id: edit_message(chat_id, target_msg_id, "❌ <b>Invalid amount format! Use numbers (e.g. 50 or -10).</b>", reply_markup=get_user_profile_keyboard(target_uid))
            del user_states[user_id]
            delete_message(chat_id, message_id)
            return

    text = {"GET NUMBER": "NUMBER", "LIVE NUMBER": "NUMBER", "LIVE TRAFFIC": "TRAFFIC", "PROFILE": "BALANCE", "WALLET": "BALANCE"}.get(text, text)
    if text in ["NUMBER", "CUSTOM RANGE", "TRAFFIC", "BALANCE", "LEADERBOARD", "OWNER PANEL", "2FA ONLINE", "HISTORY"]:
        if user_id in user_states: del user_states[user_id]

    # 🌟 চেক করা হচ্ছে ইউজার আগে থেকেই ডাটাবেসে আছে কি না
    is_new_user = (get_user(user_id) is None)

    add_user(user_id, first_name)
    user_data = get_user(user_id)

    if text.startswith("/start"):
        parts = text.split()
        if len(parts) > 1:
            param = parts[1]
            if param.startswith("alloc_"):
                try:
                    _, req_range, req_sid = param.split("_", 2)
                    req_sid = req_sid.replace("-", " ")
                    req_cc = get_country_info(req_range)[0]

                    last_req = user_cooldowns.get(user_id, 0)
                    now = time.time()
                    if now - last_req < bot_settings.get("cooldown", 0):
                        send_message(chat_id, f"⌛ <b>Please wait {int(bot_settings['cooldown'] - (now - last_req))} seconds before requesting again.</b>")
                        return
                    user_cooldowns[user_id] = now
                    
                    # 🌟 মেসেজ পাঠিয়ে মেসেজ আইডি ক্যাচ করা
                    wait_msg = send_message(chat_id, f"⏳ <b>Fetching number for {req_sid.title().replace('_', ' ')}...</b>")
                    
                    msg, markup = get_number_allocation_content(req_sid, req_cc, user_id=user_id, force_range=req_range)
                    
                    # 🌟 নতুন মেসেজ না দিয়ে আগেরটাতেই এডিট করা
                    if wait_msg and "result" in wait_msg:
                        edit_message(chat_id, wait_msg["result"]["message_id"], msg, reply_markup=markup)
                    else:
                        send_message(chat_id, msg, reply_markup=markup)
                    return
                except Exception:
                    pass
            else:
                try:
                    inviter_id = int(param)
                    # 🌟 শুধুমাত্র নতুন ইউজার হলেই রেফারেল কাউন্ট হবে!
                    if is_new_user and inviter_id != user_id and get_user(inviter_id):
                        ref_amount = bot_settings.get("refer_reward", 0.2)
                        if not ext_ref_defer(inviter_id, user_id, ref_amount):
                            update_user_stats(inviter_id, ref_amount, 1)
                            send_message(inviter_id, f"🎉 <b>New Referral!</b>\nSomeone joined using your link. You received {ref_amount} BDT.")
                except ValueError: pass
        welcome = get_text("welcome", name=html.escape(str(first_name)))
        send_message(chat_id, welcome, reply_markup=get_main_keyboard(user_id))
        
    elif text == "2FA ONLINE":
        # FIX: GENERATE 2FA CODE button baad. 2FA ONLINE chaplei sorasori secret key chaibe.
        msg, markup = tfa_prompt_content()
        _r = send_message(chat_id, msg, reply_markup=markup)
        _mid = ((_r or {}).get("result") or {}).get("message_id")
        user_states[user_id] = {"state": "waiting_2fa_key", "msg_id": _mid}

    elif text == "NUMBER":
        msg, markup = get_services_content(user_id)
        if markup:
            send_message(chat_id, msg, reply_markup=markup)
        else:
            send_message(chat_id, msg)
        
    elif text == "CUSTOM RANGE":
        user_states[user_id] = {"state": "waiting_custom_range", "msg_id": None}
        send_message(chat_id,
                     "📍 <b>CUSTOM RANGE</b>\n━━━━━━━━━━━━━━━━━\n"
                     "Range pathan, panel theke sei range er number chole ashbe.\n\n"
                     "<i>Example:</i> <code>5085</code> ba <code>508512XXX</code>",
                     reply_markup=get_back_only_keyboard())

    elif text == "TRAFFIC":
        msg, markup = get_live_traffic_content()
        send_message(chat_id, msg, reply_markup=markup)
            
    elif text == "BALANCE":
        today = time.strftime("%Y-%m-%d")
        today_otps = daily_user_otps.get("users", {}).get(str(user_id), 0) if daily_user_otps.get("date") == today else 0
        bal = float(user_data.get("balance", 0) or 0)
        bal_txt = (
            f"<tg-emoji emoji-id=\"5429105001655999635\">💰</tg-emoji> <b>আপনার ব্যালেন্স</b>\n"
            f"━━━━━━━━━━━━━━━━━\n\n"
            f"<tg-emoji emoji-id=\"5429612421977253466\">💵</tg-emoji> <b>{bal:.2f} TK</b>\n\n"
            f"━━━━━━━━━━━━━━━━━\n"
            f"<tg-emoji emoji-id=\"5352861489541714456\">👤</tg-emoji> NAME : <b>{html.escape(str(first_name))}</b>\n"
            f"<tg-emoji emoji-id=\"5226929552319594190\">🆔</tg-emoji> ID : <code>{user_id}</code>\n"
            f"📊 TODAY OTP : <b>{today_otps}</b> • TOTAL OTP : <b>{user_data.get('total_otps', 0)}</b>"
        )
        kb = {"inline_keyboard": [[{"text": "💸 Withdraw", "callback_data": "user_wd_start"}]]}
        send_message(chat_id, bal_txt, reply_markup=kb)

    elif text == "HISTORY":
        send_message(chat_id, ext_hist_text(user_id))

    elif text == "LEADERBOARD":
        send_message(chat_id, get_leaderboard_text(), reply_markup=get_leaderboard_keyboard())

    elif text == "OWNER PANEL":
        if _is_admin(user_id):
            send_message(chat_id, get_owner_panel_text(), reply_markup=get_admin_inline_keyboard())
        else:
            send_message(chat_id, "⚠️ <b>Access Denied!</b>\nThis menu is restricted to the admin.")

def handle_callback(callback_query):
    global user_states, voltx_auto_mode, current_db_mode, force_join_status, force_join_channels, panels, panel_pending, otp_forward_groups, bot_settings
    query_id = callback_query["id"]
    user_id = callback_query["from"]["id"]
    data = callback_query["data"]
    chat_id = callback_query["message"]["chat"]["id"]
    message_id = callback_query["message"]["message_id"]

    if ext_gate_callback(query_id, user_id, data):
        return

    if data == "check_fj_joined":
        if is_user_joined(user_id, force=True):
            delete_message(chat_id, message_id)
            send_message(chat_id, "✅ <b>Thank you for joining! You can now use the bot.</b>", reply_markup=get_main_keyboard(user_id))
        else:
            answer_callback_query(query_id, "❌ You haven't joined all channels!", show_alert=True)
        return

    if not is_user_joined(user_id):
        answer_callback_query(query_id, "Join channels first!", show_alert=True)
        return

    if data == "bot_reset":
        user_states.pop(user_id, None)
        user_cooldowns.pop(user_id, None)
        try: edit_message(chat_id, message_id, "✅ <b>Bot reset hoyeche!</b>")
        except Exception: pass
        send_message(chat_id, "✅ <b>Bot reset complete.</b>\nEkhon bot normal vabe use korte paren 👇", reply_markup=get_main_keyboard(user_id))
        answer_callback_query(query_id, "Bot reset hoyeche ✅")
        return

    if data == "refresh_traffic":
        msg, markup = get_live_traffic_content()
        edit_message(chat_id, message_id, msg, reply_markup=markup)
        answer_callback_query(query_id, "Traffic Refreshed!")
        return

    if data.startswith("selp_"):
        if not can_choose_panel(user_id):
            answer_callback_query(query_id, "Not allowed", show_alert=True)
            return
        name = data[5:]
        if name == "auto":
            user_panel_choice.pop(user_id, None)
        elif any(p["name"] == name for p in panels):
            user_panel_choice[user_id] = name
        msg, markup = get_services_content(user_id)
        edit_message(chat_id, message_id, msg, reply_markup=markup)
        answer_callback_query(query_id, f"Panel: {name.upper()}")
        return

    if data == "back_to_services":
        msg, markup = get_services_content(user_id)
        edit_message(chat_id, message_id, msg, reply_markup=markup)
        answer_callback_query(query_id)
        return

    if data.startswith("srv_"):
        sid_short = data[4:]
        if sid_short == "Custom":      # custom range er BACK -> service list
            msg, markup = get_services_content(user_id)
            edit_message(chat_id, message_id, msg, reply_markup=markup)
            answer_callback_query(query_id)
            return
        msg, markup, err = get_countries_content(sid_short, user_id)
        if err: answer_callback_query(query_id, err, show_alert=True)
        else:
            edit_message(chat_id, message_id, msg, reply_markup=markup)
            answer_callback_query(query_id)
        return

    if data.startswith("cc_"):
        parts = data.split("_")
        sid_short = parts[1]
        c_code = parts[2]
        
        last_req = user_cooldowns.get(user_id, 0)
        now = time.time()
        if now - last_req < bot_settings.get("cooldown", 0):
            answer_callback_query(query_id, f"Please wait {int(bot_settings['cooldown'] - (now - last_req))} seconds.", show_alert=True)
            return
        user_cooldowns[user_id] = now
        
        answer_callback_query(query_id, "Allocating number...")

        # CHANGE NUMBER chaple (message e already number ase) animation dekhabe
        cur_kb = ((callback_query.get("message") or {}).get("reply_markup") or {}).get("inline_keyboard", [])
        is_change = any(str(b.get("callback_data", "")).startswith("rcc_") for row in cur_kb for b in row)

        if is_change:
            edit_message(chat_id, message_id, "🔄 <b>Changing number...</b>\n▰▰▱▱")
            try:
                msg, markup = get_number_allocation_content(sid_short, c_code, user_id=user_id)
            except Exception as e:
                print(f"change number error: {e}")
                msg, markup = ("❌ <b>Something went wrong. Please try again.</b>", {"inline_keyboard": [[{"text": "BACK", "callback_data": f"srv_{sid_short}", "icon_custom_emoji_id": "5438541186539232243"}]]})
            edit_message(chat_id, message_id, msg, reply_markup=markup)
            return

        msg, markup = get_number_allocation_content(sid_short, c_code, user_id=user_id)
        
        edit_message(chat_id, message_id, msg, reply_markup=markup)
        return

    if data in ("tfa_gen", "tfa_new"):
        user_states[user_id] = {"state": "waiting_2fa_key", "msg_id": message_id}
        msg, markup = tfa_prompt_content()
        edit_message(chat_id, message_id, msg, reply_markup=markup)
        answer_callback_query(query_id)
        return

    if data == "tfa_ref":
        secret = tfa_keys.get(user_id)
        if not secret:
            answer_callback_query(query_id, "Please send your secret key again.", show_alert=True)
            return
        msg, markup = tfa_code_content(secret)
        edit_message(chat_id, message_id, msg, reply_markup=markup)
        answer_callback_query(query_id, "Refreshed!")
        return

    if data == "tfa_close":
        user_states.pop(user_id, None)
        tfa_keys.pop(user_id, None)
        delete_message(chat_id, message_id)
        answer_callback_query(query_id)
        return

    if data == "axchk":
        mine = [n for n, m in list(ax_pending.items()) if m.get("uid") == user_id]
        if not mine:
            answer_callback_query(query_id, "Kono pending number nei (OTP age-i eshe geche ba time shesh). Notun number nin.", show_alert=True)
            return
        got = 0
        for r in list(_ax_pool.map(ax_check_pending, mine)):
            if r:
                handle_incoming_otp(r["id"], r["number"], r["text"], r["service"], r.get("panel"))
                got += 1
        if got:
            answer_callback_query(query_id, "✅ OTP peyechi! Upore inbox message dekhun.")
        else:
            answer_callback_query(query_id, "⏳ OTP ekhono ashe nai. Bot 5 second por por nijei check korche, ashle sathe sathe pathabe.", show_alert=True)
        return

    if data.startswith("rcc_"):
        # rcc_<cc>_<1=remove|0=add>_<sid_short>
        try:
            _, cc, flag, sid_short = data.split("_", 3)
            rng_code = cc                         # custom range hole poora range, nahole country code
            cc = get_country_info(rng_code)[0]
            remove = (flag == "1")
            nums = []
            for row in (callback_query["message"].get("reply_markup") or {}).get("inline_keyboard", []):
                for btn in row:
                    if "copy_text" in btn:
                        d = re.sub(r"\D", "", btn["copy_text"]["text"])
                        if not remove:          # ekhon CC chhara dekhachhe -> CC abar jog
                            d = cc + d
                        nums.append(d)
            full_sid = next((k for k in PREMIUM_APPS if k.lower().startswith(sid_short.lower())), "Other")
            kb = build_number_kb(nums, PREMIUM_APPS[full_sid]["id"], sid_short, rng_code, remove_cc=remove)
            S.post(BASE_URL + "editMessageReplyMarkup", json={"chat_id": chat_id, "message_id": message_id, "reply_markup": kb})
            answer_callback_query(query_id, "Country code removed" if remove else "Country code added")
        except Exception as e:
            answer_callback_query(query_id, "Failed", show_alert=True)
        return

    if data == "refresh_leaderboard":
        edit_message(chat_id, message_id, get_leaderboard_text(), reply_markup=get_leaderboard_keyboard())
        answer_callback_query(query_id, "Leaderboard Refreshed!")
        return

    if data == "user_wd_start":
        user_data = get_user(user_id) or {}
        bal = float(user_data.get("balance", 0) or 0)
        min_w = float(bot_settings.get("min_withdraw", 10.0) or 0)
        answer_callback_query(query_id)
        if bal < min_w:
            send_message(chat_id,
                "❌ <b>Not Enough Balance Yet</b>\n━━━━━━━━━━━━━━━\n"
                f"💰 You have: <b>৳{bal:.2f}</b>\n"
                f"💵 Minimum: <b>৳{min_w:.2f}</b>\n"
                f"⏳ Need <b>৳{(min_w - bal):.2f}</b> more\n"
                "━━━━━━━━━━━━━━━\n"
                "🌟 <b>How to earn:</b>\n"
                "☎️ Take a number from /start\n"
                "📩 Receive OTPs on it\n"
                "💰 Every OTP pays you instantly")
            return
        methods = bot_settings.get("w_methods", [])
        if not methods:
            send_message(chat_id, "⚠️ <b>Withdraw method ekhon available nai.</b>")
            return
        kb = {"inline_keyboard": [[{"text": m, "icon_custom_emoji_id": "5431783519355444455", "callback_data": f"user_withdraw_{m}"}] for m in methods]}
        edit_message(chat_id, message_id, f"💳 <b>Choose withdrawal method</b>\n💵 Balance: <b>৳{bal:.2f}</b>", reply_markup=kb)
        return

    if data.startswith("user_withdraw_"):
        method = data[14:]
        user_data = get_user(user_id)
        bal = user_data.get("balance", 0)
        min_w = bot_settings.get("min_withdraw", 10.0)
        
        if bal < min_w:
            answer_callback_query(query_id, f"❌ Minimum withdraw is {min_w} BDT. You have {bal:.2f} BDT.", show_alert=True)
            return
            
        user_states[user_id] = {"state": f"waiting_withdraw_amount_{method}", "msg_id": message_id}
        edit_message(chat_id, message_id, f"💳 <b>Withdraw via {method}</b>\n\n💵 Your Balance: {bal:.2f} BDT\n💬 <b>Enter the amount you want to withdraw:</b>", reply_markup=get_back_only_keyboard())
        answer_callback_query(query_id)
        return

    if data == "user_cancel":
        if user_id in user_states: del user_states[user_id]
        delete_message(chat_id, message_id)
        send_message(chat_id, "❌ Action Cancelled.", reply_markup=get_main_keyboard(user_id))
        answer_callback_query(query_id)
        return

    # Admin Operations Only
    if not _is_admin(user_id):
        answer_callback_query(query_id, "Access Denied!", show_alert=True)
        return
    if user_id != ADMIN_ID and data in ("update_bot", "restore_data", "upload_firebase", "manage_w_methods"):
        answer_callback_query(query_id, "Shudhu owner ei kaj korte pare.", show_alert=True)
        return

    if data.startswith("x_"):
        ext_admin_callback(chat_id, message_id, query_id, user_id, data)
        return
        
    if data.startswith("wdp_a_") or data.startswith("wdp_r_"):
        if user_id != ADMIN_ID:
            answer_callback_query(query_id, "⚠️ Access Denied! You cannot perform this action.", show_alert=True)
            return
        approve = data.startswith("wdp_a_")
        w = ext_wd_process(data[6:], approve)
        if not w:
            answer_callback_query(query_id, "Already processed", show_alert=True)
            return
        acc = str(w["a"])
        masked = f"{acc[:3]}DXA{acc[-3:]}" if len(acc) >= 6 else acc
        if approve:
            status = "✅ <b>APPROVED BY ADMIN</b>"
            send_message(w["u"], f"🎉 <b>Withdrawal Approved!</b>\nYour request of {w['amt']:.2f} BDT has been sent to <code>{masked}</code>.")
        else:
            status = "❌ <b>REJECTED BY ADMIN</b> (balance refunded)"
            send_message(w["u"], f"⚠️ <b>Withdrawal Rejected!</b>\nYour request of {w['amt']:.2f} BDT to <code>{masked}</code> was rejected and refunded to your balance.")
        done_kb = {"inline_keyboard": [[{"text": "APPROVED" if approve else "REJECTED", "callback_data": "ignore_action"}]]}
        for (c, m) in (w.get("msgs") or [[chat_id, message_id]]):
            edit_message(c, m, _wd_text(w, status), reply_markup=done_kb)
        answer_callback_query(query_id, "Approved!" if approve else "Rejected & refunded!")
        return

    # ===== Panel Manager =====
    if data == "manage_voltx":
        edit_message(chat_id, message_id, PANELS_TITLE, reply_markup=get_panels_keyboard())
        answer_callback_query(query_id)
    elif data == "toggle_vk":
        voltx_auto_mode = not voltx_auto_mode
        save_local_data()
        edit_message(chat_id, message_id, PANELS_TITLE, reply_markup=get_panels_keyboard())
        answer_callback_query(query_id, f"Auto Mode: {'ON' if voltx_auto_mode else 'OFF'}")
    elif data == "add_panel":
        edit_message(chat_id, message_id, "🔌 <b>Kon panel add korben?</b>", reply_markup=get_panel_type_keyboard())
        answer_callback_query(query_id)
    elif data.startswith("addp_"):
        ptype = data[5:]
        if ptype in PANEL_TYPES:
            user_states[user_id] = {"state": f"waiting_panel_key_{ptype}", "msg_id": message_id}
            edit_message(chat_id, message_id, f"🔑 <b>{PANEL_TYPES[ptype]['label']} panel er API key ekhane pathan.</b>", reply_markup=get_back_only_keyboard())
        answer_callback_query(query_id)
    elif data.startswith("tgl_panel_"):
        idx = int(data[10:])
        if idx < len(panels):
            panels[idx]["enabled"] = not panels[idx].get("enabled", True)
            save_local_data()
        edit_message(chat_id, message_id, PANELS_TITLE, reply_markup=get_panels_keyboard())
        answer_callback_query(query_id, "Updated!")
    elif data.startswith("del_panel_"):
        idx = int(data[10:])
        if idx < len(panels):
            gone = panels.pop(idx)
            panel_pending.pop(gone["name"], None)
            (bot_settings.get("panel_country_rates") or {}).pop(gone["name"], None)
            save_local_data()
        edit_message(chat_id, message_id, PANELS_TITLE, reply_markup=get_panels_keyboard())
        answer_callback_query(query_id, "Panel Deleted!")

    # ===== Force Join Manager =====
    elif data == "manage_fj":
        edit_message(chat_id, message_id, "🔗 <b>FORCE JOIN SYSTEM</b>\nManage channels below:", reply_markup=get_force_join_keyboard())
        answer_callback_query(query_id)
    elif data == "toggle_fj":
        force_join_status = not force_join_status
        save_local_data()
        edit_message(chat_id, message_id, "🔗 <b>FORCE JOIN SYSTEM</b>\nManage channels below:", reply_markup=get_force_join_keyboard())
        answer_callback_query(query_id, f"Force Join: {'ON' if force_join_status else 'OFF'}")
    elif data == "add_fj":
        user_states[user_id] = {"state": "waiting_fj_channel", "msg_id": message_id}
        select_kb = {"keyboard": [[{"text": "Select Force Join Channel", "request_chat": {"request_id": 3, "chat_is_channel": True}}], [{"text": "🔙 BACK"}]], "resize_keyboard": True, "one_time_keyboard": True}
        send_message(chat_id, "👇 <b>Select Channel from below:</b>\n<i>(Make sure bot is an admin there)</i>", reply_markup=select_kb)
        answer_callback_query(query_id)
    elif data.startswith("del_fj_"):
        idx = int(data[7:])
        if idx < len(force_join_channels): force_join_channels.pop(idx)
        save_local_data()
        edit_message(chat_id, message_id, "🔗 <b>FORCE JOIN SYSTEM</b>\nManage channels below:", reply_markup=get_force_join_keyboard())
        answer_callback_query(query_id, "Channel Deleted!")

    # ===== OTP Group Manager =====
    elif data == "manage_otp_group":
        edit_message(chat_id, message_id, "🛡 <b>OTP GROUP MANAGEMENT</b>\nManage settings below:", reply_markup=get_otp_group_keyboard())
        answer_callback_query(query_id)
    elif data == "add_otp_group":
        user_states[user_id] = {"state": "waiting_otp_group", "msg_id": message_id}
        select_kb = {"keyboard": [[{"text": "Select OTP Group", "request_chat": {"request_id": 1, "chat_is_channel": False}}], [{"text": "🔙 BACK"}]], "resize_keyboard": True, "one_time_keyboard": True}
        send_message(chat_id, "👇 <b>Select OTP Group from below:</b>", reply_markup=select_kb)
        answer_callback_query(query_id)
    elif data.startswith("del_otp_group_"):
        idx = int(data[14:])
        if idx < len(otp_forward_groups): otp_forward_groups.pop(idx)
        save_local_data()
        edit_message(chat_id, message_id, "🛡 <b>OTP GROUP MANAGEMENT</b>\nManage settings below:", reply_markup=get_otp_group_keyboard())
        answer_callback_query(query_id, "Group Deleted!")
    elif data == "edit_otp_link":
        user_states[user_id] = {"state": "waiting_otp_link", "msg_id": message_id}
        edit_message(chat_id, message_id, "🔗 <b>Please send the new URL for the inline button attached to forwarded OTPs.</b>", reply_markup=get_back_only_keyboard())
        answer_callback_query(query_id)
    elif data == "edit_main_channel":
        user_states[user_id] = {"state": "waiting_main_channel_link", "msg_id": message_id}
        edit_message(chat_id, message_id, "🔗 <b>Please send the URL for the MAIN CHANNEL inline button.</b>", reply_markup=get_back_only_keyboard())
        answer_callback_query(query_id)

    # ===== DXA Control Panel =====
    elif data == "dxa_control":
        edit_message(chat_id, message_id, "⚙️ <b>DXA CONTROL PANEL</b>\nManage core bot configurations:", reply_markup=dxa_control_keyboard())
        answer_callback_query(query_id)
    elif data == "dxa_size":
        edit_message(chat_id, message_id, "📐 <b>BUTTON SIZE</b>\nEk row e koyta button side by side hobe (beshi hole button choto):", reply_markup=size_home_keyboard())
        answer_callback_query(query_id)
    elif data.startswith("sizekind_"):
        kind = data[9:]
        if kind in COLOR_KINDS:
            edit_message(chat_id, message_id, f"📐 <b>{COLOR_KINDS[kind]}</b>\nEkhon: <b>{_cols(kind)} per row ({SIZE_NAMES[_cols(kind)]})</b>\n\nNiche button gulor choto-boro-i preview. Je row ta pochondo oitate chapun:", reply_markup=size_pick_keyboard(kind))
        answer_callback_query(query_id)
    elif data.startswith("sizeset_"):
        _, kind, n_s = data.split("_", 2)
        if kind in COLOR_KINDS and n_s in ("1", "2", "3", "4"):
            bot_settings[f"btn_cols_{kind}"] = int(n_s)
            save_local_data()
            _pool.submit(_force_menu_rebuild)
            edit_message(chat_id, message_id, f"📐 <b>{COLOR_KINDS[kind]}</b>\nEkhon: <b>{_cols(kind)} per row ({SIZE_NAMES[_cols(kind)]})</b>\n\nNiche button gulor choto-boro-i preview. Je row ta pochondo oitate chapun:", reply_markup=size_pick_keyboard(kind))
            answer_callback_query(query_id, "Size set hoyeche!")
        else:
            answer_callback_query(query_id)
    elif data == "dxa_color":
        edit_message(chat_id, message_id, "🎨 <b>BUTTON COLOR</b>\nKon button er colour bodlate chan?", reply_markup=color_home_keyboard())
        answer_callback_query(query_id)
    elif data.startswith("colgrp_"):
        g = data[7:]
        if g in COLOR_GROUPS:
            edit_message(chat_id, message_id, f"🎨 <b>{COLOR_GROUPS[g][0]}</b>\nButton chapun, tarpor colour select korun. (Button gulo nijeder ekhon er colour e dekhay)", reply_markup=color_group_keyboard(g))
        answer_callback_query(query_id)
    elif data.startswith("colkind_"):
        kind = data[8:]
        if kind in KIND_TITLES:
            edit_message(chat_id, message_id, f"🎨 <b>{KIND_TITLES[kind]}</b>\nEkhon: <b>{_color_label(kind)}</b>\n\nNicher button gulo nijei oi colour e dekhay. Ja pochondo chapun, ba RESET diye original e firun:", reply_markup=color_pick_keyboard(kind))
        answer_callback_query(query_id)
    elif data == "colreset_all":
        for k in [k for k in list(bot_settings) if k.startswith("btn_color_")]:
            bot_settings[k] = ""
        save_local_data()
        _pool.submit(_force_menu_rebuild)
        edit_message(chat_id, message_id, "🎨 <b>BUTTON COLOR</b>\nShob colour original default e firlo ✅", reply_markup=color_home_keyboard())
        send_message(chat_id, "♻️ <b>Main menu colour default kora hoyeche.</b>", reply_markup=get_main_keyboard(user_id))
        answer_callback_query(query_id, "Shob colour default!")
    elif data.startswith("colset_"):
        kind, _, val = data[7:].rpartition("_")
        if kind in KIND_TITLES and (val == "reset" or val in COLOR_LABELS):
            bot_settings[f"btn_color_{kind}"] = "" if val == "reset" else val       # "" = original default
            save_local_data()
            _pool.submit(_force_menu_rebuild)
            edit_message(chat_id, message_id, f"🎨 <b>{KIND_TITLES[kind]}</b>\nEkhon: <b>{_color_label(kind)}</b>\n\nNicher button gulo nijei oi colour e dekhay. Ja pochondo chapun, ba RESET diye original e firun:", reply_markup=color_pick_keyboard(kind))
            if kind.startswith("mm_"):
                send_message(chat_id, "✅ <b>Main menu colour update hoyeche.</b>", reply_markup=get_main_keyboard(user_id))
            answer_callback_query(query_id, "Default kora hoyeche!" if val == "reset" else "Colour set hoyeche!")
        else:
            answer_callback_query(query_id)
    elif data == "dxa_min_w":
        user_states[user_id] = {"state": "waiting_dxa_min_w", "msg_id": message_id}
        edit_message(chat_id, message_id, "💸 <b>Enter new Minimum Withdraw Amount (e.g. 50):</b>", reply_markup=get_back_only_keyboard())
        answer_callback_query(query_id)
    elif data == "dxa_support":
        user_states[user_id] = {"state": "waiting_dxa_support", "msg_id": message_id}
        edit_message(chat_id, message_id, "💬 <b>Send the support @username or link.</b>\nSend <code>-</code> to remove it.", reply_markup=get_back_only_keyboard())
        answer_callback_query(query_id)
    elif data == "dxa_ref_r":
        user_states[user_id] = {"state": "waiting_dxa_ref_r", "msg_id": message_id}
        edit_message(chat_id, message_id, "💸 <b>Enter new Referral Reward Amount (e.g. 5.0):</b>", reply_markup=get_back_only_keyboard())
        answer_callback_query(query_id)
    elif data == "dxa_otp_control":
        edit_message(chat_id, message_id, "💰 <b>OTP REWARD CONTROL</b>\nManage rates below:", reply_markup=dxa_otp_control_keyboard())
        answer_callback_query(query_id)
    elif data == "dxa_def_rate":
        user_states[user_id] = {"state": "waiting_dxa_def_rate", "msg_id": message_id}
        edit_message(chat_id, message_id, "💰 <b>Enter new Default OTP Rate (e.g. 0.5):</b>", reply_markup=get_back_only_keyboard())
        answer_callback_query(query_id)
        
    elif data.startswith("del_srv_rate_"):
        srv_name = data[13:]
        if srv_name in bot_settings["otp_service_rates"]:
            del bot_settings["otp_service_rates"][srv_name]
            save_local_data()
        edit_message(chat_id, message_id, "💰 <b>OTP REWARD CONTROL</b>\nManage rates below:", reply_markup=dxa_otp_control_keyboard())
        answer_callback_query(query_id, f"Rate for {srv_name} deleted!")
    elif data == "dxa_srv_rate":
        user_states[user_id] = {"state": "waiting_dxa_srv_rate", "msg_id": message_id}
        edit_message(chat_id, message_id, "💰 <b>Enter Specific Service Rate.</b>\nFormat: <code>ServiceName - Rate</code>\nExample: <code>Telegram - 2.5</code>", reply_markup=get_back_only_keyboard())
        answer_callback_query(query_id)
    elif data == "dxa_cty_rate":
        user_states[user_id] = {"state": "waiting_dxa_cty_rate", "msg_id": message_id}
        edit_message(chat_id, message_id, "🌍 <b>Country OTP Rate set korun.</b>\nFormat: <code>CountryName - Rate</code> (ba country code)\nEkadhik hole alada line e din:\n<code>Madagascar - 0.50\nItaly - 0.20\n261 - 0.50</code>", reply_markup=get_back_only_keyboard())
        answer_callback_query(query_id)
    elif data.startswith("del_cty_rate_"):
        cc = data[len("del_cty_rate_"):]
        if cc in (bot_settings.get("otp_country_rates") or {}):
            del bot_settings["otp_country_rates"][cc]
            save_local_data()
        edit_message(chat_id, message_id, "💰 <b>OTP REWARD CONTROL</b>\nManage rates below:", reply_markup=dxa_otp_control_keyboard())
        answer_callback_query(query_id, "Country rate deleted!")
    elif data == "dxa_pcr":
        if user_id in user_states: del user_states[user_id]
        edit_message(chat_id, message_id, PCR_TITLE, reply_markup=get_pcr_panels_keyboard())
        answer_callback_query(query_id)
    elif data.startswith("pcr_p_"):
        idx = int(data[6:])
        edit_message(chat_id, message_id, pcr_panel_text(idx), reply_markup=get_pcr_keyboard(idx))
        answer_callback_query(query_id)
    elif data.startswith("pcr_set_"):
        idx = int(data[8:])
        user_states[user_id] = {"state": f"waiting_pcr_{idx}", "msg_id": message_id}
        edit_message(chat_id, message_id, "🌍 <b>Country rate set korun.</b>\nFormat: <code>CountryName - Rate</code> (ba country code)\nEkadhik hole alada line e din:\n<code>Madagascar - 0.50\nItaly - 0.20\n261 - 0.50</code>\n\nShob country ekshathe (shesh line e din): <code>All - 0.00</code>", reply_markup={"inline_keyboard": [[{"text": "BACK", "callback_data": f"pcr_p_{idx}", "icon_custom_emoji_id": "5438541186539232243", "style": "danger"}]]})
        answer_callback_query(query_id)
    elif data.startswith("pcr_list_"):
        idx = int(data[9:])
        lines = pcr_available_lines(idx)
        if lines:
            body = ""
            for ln in lines:
                if len(body) + len(ln) > 3500: break
                body += ln + "\n"
            send_message(chat_id, f"🌍 <b>{html.escape(panels[idx]['name'])} · available countries</b>\n<i>Copy kore rate bodle SET RATE e paste korun (0.00 = hide).</i>\n\n<code>{html.escape(body.strip())}</code>")
            answer_callback_query(query_id)
        else:
            answer_callback_query(query_id, "Ekhono kono range paini. 1-2 minute por abar try korun.", show_alert=True)
    elif data.startswith("pcr_del_"):
        _, _, idx_s, cc = data.split("_", 3)
        idx = int(idx_s)
        if 0 <= idx < len(panels):
            (bot_settings.get("panel_country_rates") or {}).get(panels[idx]["name"], {}).pop(cc, None)
            save_local_data()
        edit_message(chat_id, message_id, pcr_panel_text(idx), reply_markup=get_pcr_keyboard(idx))
        answer_callback_query(query_id, "Rate deleted!")
    elif data == "dxa_cool":
        user_states[user_id] = {"state": "waiting_dxa_cool", "msg_id": message_id}
        edit_message(chat_id, message_id, "⏳ <b>Enter new Cooldown time in seconds (e.g. 10):</b>", reply_markup=get_back_only_keyboard())
        answer_callback_query(query_id)
    elif data == "dxa_num_req":
        user_states[user_id] = {"state": "waiting_dxa_num_req", "msg_id": message_id}
        edit_message(chat_id, message_id, "📱 <b>Enter how many numbers a user gets per request (e.g. 3):</b>", reply_markup=get_back_only_keyboard())
        answer_callback_query(query_id)
    elif data == "manage_w_methods":
        edit_message(chat_id, message_id, "💳 <b>WITHDRAW METHODS</b>\nManage methods below:", reply_markup=dxa_manage_w_methods_keyboard())
        answer_callback_query(query_id)
    elif data == "add_w_method":
        user_states[user_id] = {"state": "waiting_w_method", "msg_id": message_id}
        edit_message(chat_id, message_id, "💳 <b>Enter new Withdraw Method Name (e.g. bKash):</b>", reply_markup=get_back_only_keyboard())
        answer_callback_query(query_id)
    elif data.startswith("del_w_method_"):
        idx = int(data[13:])
        if idx < len(bot_settings["w_methods"]): bot_settings["w_methods"].pop(idx)
        save_local_data()
        edit_message(chat_id, message_id, "💳 <b>WITHDRAW METHODS</b>\nManage methods below:", reply_markup=dxa_manage_w_methods_keyboard())
        answer_callback_query(query_id, "Method Deleted!")
    elif data == "dxa_w_group":
        user_states[user_id] = {"state": "waiting_dxa_w_group", "msg_id": message_id}
        select_kb = {"keyboard": [[{"text": "Select Withdraw Group", "request_chat": {"request_id": 2, "chat_is_channel": False}}], [{"text": "🔙 BACK"}]], "resize_keyboard": True, "one_time_keyboard": True}
        send_message(chat_id, "👇 <b>Select Withdraw Group from below:</b>", reply_markup=select_kb)
        answer_callback_query(query_id)

    # ===== Broadcast System =====
    elif data == "broadcast_menu":
        user_states[user_id] = {"state": "waiting_broadcast", "msg_id": message_id}
        edit_message(chat_id, message_id, "📣 <b>BROADCAST SYSTEM</b>\n\nSend any text, photo, video, or audio message you want to broadcast to all users.", reply_markup=get_back_only_keyboard())
        answer_callback_query(query_id)

    elif data == "upload_firebase":
        user_states[user_id] = {"state": "waiting_firebase", "msg_id": message_id}
        edit_message(chat_id, message_id, "🔥 <b>FIREBASE SETUP</b>\n\nPlease reply with the <b>entire JSON content</b> of your Firebase Service Account file.", reply_markup=get_upload_firebase_keyboard())
        answer_callback_query(query_id, "Send JSON Now")

    # ===== User Control =====
    elif data == "user_control":
        msg = f"👥 <b>USER CONTROL</b>\n━━━━━━━━━━━━━━━━━\n📊 <b>Total Users:</b> {get_total_users()}\n\n👇 Manage users below:"
        edit_message(chat_id, message_id, msg, reply_markup=get_user_control_keyboard())
        answer_callback_query(query_id)
        
    elif data == "uc_profile":
        user_states[user_id] = {"state": "waiting_uc_id", "msg_id": message_id}
        edit_message(chat_id, message_id, "🆔 <b>Send the Telegram User ID to view profile:</b>", reply_markup=get_back_only_keyboard())
        answer_callback_query(query_id)
        
    elif data.startswith("uc_balance_"):
        target_uid = int(data[11:])
        user_states[user_id] = {"state": f"waiting_uc_balance_{target_uid}", "msg_id": message_id}
        edit_message(chat_id, message_id, f"💵 <b>Send the amount to Add or Subtract.</b>\n<i>(Examples: To add use 50, to deduct use -10)</i>", reply_markup=get_back_only_keyboard())
        answer_callback_query(query_id)
        
    elif data == "update_bot":
        user_states[user_id] = {"state": "waiting_bot_update", "msg_id": message_id}
        edit_message(chat_id, message_id, "🛠 <b>UPDATE BOT</b>\n\nNotun <b>bot.py</b> file ta ekhane pathan. Bot nijei replace hoye restart hobe.\n⚠️ <i>Purano file <code>bot.py.bak</code> e save thakbe. Notun file e BOT TOKEN thaka dorkar.</i>", reply_markup=get_back_only_keyboard())
        answer_callback_query(query_id)
    elif data == "backup_now":
        answer_callback_query(query_id, "Backup toiri hocche...")
        threading.Thread(target=send_backup, args=(chat_id,), daemon=True).start()
    elif data == "restore_data":
        user_states[user_id] = {"state": "waiting_restore", "msg_id": message_id}
        edit_message(chat_id, message_id, "♻️ <b>RESTORE</b>\n\nBackup <b>.zip</b> file ta ekhane pathan.\n⚠️ <i>Ekhon er data replace hoye jabe.</i>", reply_markup=get_back_only_keyboard())
        answer_callback_query(query_id)
    elif data == "manage_services":
        if user_id in user_states: del user_states[user_id]
        edit_message(chat_id, message_id, SERVICES_TITLE, reply_markup=get_services_admin_keyboard())
        answer_callback_query(query_id)
    elif data.startswith("svt_"):
        name = data[4:]
        lst = [str(a) for a in (bot_settings.get("allowed_services") or [])]
        low = [a.lower() for a in lst]
        if name.lower() in low:
            lst.pop(low.index(name.lower()))
        else:
            lst.append(name)
        bot_settings["allowed_services"] = lst
        save_local_data()
        edit_message(chat_id, message_id, SERVICES_TITLE, reply_markup=get_services_admin_keyboard())
        answer_callback_query(query_id, "Updated! (3 sec e menu te dekhabe)")
    elif data == "svc_all":
        bot_settings["allowed_services"] = []
        save_local_data()
        edit_message(chat_id, message_id, SERVICES_TITLE, reply_markup=get_services_admin_keyboard())
        answer_callback_query(query_id, "Sob service dekhabe")
    elif data == "svc_add":
        user_states[user_id] = {"state": "waiting_service_name", "msg_id": message_id}
        edit_message(chat_id, message_id, "🧩 <b>Service er naam pathan.</b>\nEkadhik hole comma diye alada korun. Jemon: <code>Facebook, WhatsApp, Imo</code>", reply_markup=get_back_only_keyboard())
        answer_callback_query(query_id)
    elif data == "edit_texts":
        if user_id in user_states: del user_states[user_id]
        edit_message(chat_id, message_id, EDIT_TEXTS_TITLE, reply_markup=get_edit_texts_keyboard())
        answer_callback_query(query_id)
    elif data.startswith("et_reset_"):
        key = data[len("et_reset_"):]
        if key in TEXT_DEFS:
            (bot_settings.setdefault("texts", {})).pop(key, None)
            save_local_data()
            if user_id in user_states: del user_states[user_id]
            edit_message(chat_id, message_id, EDIT_TEXTS_TITLE + "\n\n✅ <b>Default e ferot gese.</b>", reply_markup=get_edit_texts_keyboard())
            answer_callback_query(query_id, "Reset done")
        else:
            answer_callback_query(query_id)
    elif data.startswith("et_") and data[3:] in TEXT_DEFS:
        key = data[3:]
        d = TEXT_DEFS[key]
        user_states[user_id] = {"state": f"waiting_text_{key}", "msg_id": message_id}
        phs = " ".join("{" + v + "}" for v in d["vars"])
        cur_txt = html.escape(get_text_template(key))
        kb = {"inline_keyboard": [
            [{"text": "RESET DEFAULT", "callback_data": f"et_reset_{key}", "style": "danger"}],
            [{"text": "BACK", "callback_data": "edit_texts", "icon_custom_emoji_id": "5438541186539232243", "style": "primary"}]
        ]}
        edit_message(chat_id, message_id,
            f"✏️ <b>{d['title']}</b>\n\n<b>Ekhon ase:</b>\n{cur_txt}\n\n"
            f"<b>Placeholder (ei shobdo gulo hubohu bosao):</b>\n{html.escape(phs)}\n\n"
            f"Notun lekha ta pathao. Bold, italic, emoji shob use korte paro.", reply_markup=kb)
        answer_callback_query(query_id)
    elif data == "back_to_admin":
        if user_id in user_states: del user_states[user_id]
        edit_message(chat_id, message_id, get_owner_panel_text(), reply_markup=get_admin_inline_keyboard())
        answer_callback_query(query_id)
        
    elif data == "db_status": 
        answer_callback_query(query_id, f"Current DB: {current_db_mode.upper()}", show_alert=True)
        
    elif data == "close_panel":
        answer_callback_query(query_id, "Closed")
        delete_message(chat_id, message_id)
        
    else:
        answer_callback_query(query_id, f"{data} clicked!", show_alert=True)

# ==========================================
# Main
# ==========================================
def _start_health_server():
    """Host ke dekhano je bot jibito: ekta choto web server sob somoy chalu thake (PORT env na thakleo 8080).
    Onek hosting app e port e kono response na paile process 'idle' dhore bondho kore dey."""
    port = os.environ.get("PORT") or os.environ.get("SERVER_PORT") or os.environ.get("API_PORT") or "8080"
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200); self.send_header("Content-Length", "2"); self.end_headers(); self.wfile.write(b"ok")
        def do_HEAD(self):
            self.send_response(200); self.send_header("Content-Length", "2"); self.end_headers()
        def log_message(self, *a):
            pass
    try:
        srv = ThreadingHTTPServer(("0.0.0.0", int(port)), H)
        srv.daemon_threads = True
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        print(f"health server on :{port}")
    except Exception as e:
        print(f"health server error (port {port}): {e}")

def _keepalive_thread():
    """Free host (Render/Koyeb etc.) idle hole ghumiye pore. KEEPALIVE_URL (nijer app er public link) set thakle proti 4 min e nijeke ping kore."""
    url = (os.environ.get("KEEPALIVE_URL") or os.environ.get("RENDER_EXTERNAL_URL") or "").strip()
    if not url:
        return
    if not url.startswith("http"):
        url = "https://" + url
    while True:
        time.sleep(240)
        try:
            requests.get(url, timeout=15)
        except Exception as e:
            print(f"keepalive ping error: {e}")

# ---- background thread watchdog: kono thread morle abar chalu kore dey ----
_bg_threads = {}

def _spawn_bg(name, fn):
    def run():
        try:
            fn()
        except BaseException:
            print(f"[watchdog] {name} crashed:")
            traceback.print_exc()
    t = threading.Thread(target=run, daemon=True, name=name)
    _bg_threads[name] = (fn, t)
    t.start()

def _watchdog_thread():
    while True:
        time.sleep(30)
        for name, (fn, t) in list(_bg_threads.items()):
            if not t.is_alive():
                print(f"[watchdog] {name} dead -> restarting")
                _spawn_bg(name, fn)

def main():
    global BOT_USERNAME
    _start_health_server()

    # Persistent disk thakle DATA_DIR env set korun (jemon /data) - sob file ekhane thakbe
    dd = os.environ.get("DATA_DIR", "").strip()
    if dd:
        os.makedirs(dd, exist_ok=True)
        for fn in ("config.json", "firebase_key.json"):
            if os.path.exists(fn) and not os.path.exists(os.path.join(dd, fn)):
                shutil.copy(fn, os.path.join(dd, fn))
        os.chdir(dd)

    def _graceful(*a):
        try:
            save_local_data(sync=True)
        finally:
            os._exit(143)        # non-zero: host "restart on failure" hole abar chalu korbe
    try:
        signal.signal(signal.SIGTERM, _graceful)
    except Exception:
        pass
    try:
        signal.signal(signal.SIGHUP, signal.SIG_IGN)     # terminal/session bondho holeo bot cholbe
    except Exception:
        pass

    load_local_data()
    init_sqlite()
    ext_init_db()
    init_firebase_from_file()
    seed_panels_from_config()
    seed_inline_settings()
    
    BOT_USERNAME = get_bot_info()
    if not BOT_USERNAME:
        print("WARNING: getMe fail. Token vul ba internet nei.")
    set_bot_commands()
    
    for _nm, _fn in (("console", voltx_console_listener), ("sms", voltx_sms_listener), ("menu", auto_cache_menu_thread),
                     ("group", _group_worker), ("autosave", autosave_thread), ("backup", backup_thread),
                     ("ext", ext_bg_thread), ("ram", _ram_trim_thread)):
        _spawn_bg(_nm, _fn)
    threading.Thread(target=_watchdog_thread, daemon=True).start()
    threading.Thread(target=_keepalive_thread, daemon=True).start()
    threading.Thread(target=send_update_notice, daemon=True).start()
    print(f"[boot] started, pid={os.getpid()}, RAM={_ram_mb()} MB")
    
    print(f"Bot @{BOT_USERNAME} is running with Voltx, DXA Control & OTP Forwarding...")
    
    offset = None
    while True:
        try:
            url = BASE_URL + "getUpdates"
            res = S.get(url, params={"timeout": 30, "offset": offset, "allowed_updates": json.dumps(["message", "callback_query"])}, timeout=45).json()
            if not res.get("ok"):
                print(f"Telegram error: {res.get('description')} (token thik ache?)")
                time.sleep(5)
            if res.get("ok"):
                for update in res["result"]:
                    offset = update["update_id"] + 1
                    if "message" in update: 
                        _ui_pool.submit(_safe_run, handle_message, update["message"])
                    elif "callback_query" in update: 
                        _ui_pool.submit(_safe_run, handle_callback, update["callback_query"])
        except Exception as e:
            print(f"polling error: {str(e).replace(BOT_TOKEN, '***')}")
            time.sleep(3)

if __name__ == "__main__":
    # Kono karone bot crash korle nijei notun kore chalu hobe (backoff diye), host er upor nirbhor korte hobe na
    try:
        _crashes = int(os.environ.get("_BOT_CRASHES", "0"))
    except Exception:
        _crashes = 0
    try:
        main()
    except KeyboardInterrupt:
        pass
    except SystemExit:
        raise
    except BaseException:
        traceback.print_exc()
        try:
            save_local_data(sync=True)
        except Exception:
            pass
        if time.time() - _BOOT_T > 600:
            _crashes = 0
        os.environ["_BOT_CRASHES"] = str(_crashes + 1)
        _wait = min(60, 5 * (_crashes + 1))
        print(f"[fatal] bot crashed -> {_wait}s por auto restart (crash #{_crashes + 1})")
        time.sleep(_wait)
        os.execv(sys.executable, [sys.executable, SCRIPT_PATH] + sys.argv[1:])