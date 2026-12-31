"""
Single-file Telegram Chat ID Info Bot + Admin Panel + Groq AI + Anti-Spam.
Deploy on Render: set env vars in dashboard, start command: python bot.py
"""

import asyncio
import csv
import html
import io
import logging
import os
import secrets
import sqlite3
import threading
import time
from bisect import bisect_right
from collections import OrderedDict
from datetime import date, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer

import httpx
from dotenv import load_dotenv
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputFile,
    KeyboardButton,
    KeyboardButtonRequestChat,
    KeyboardButtonRequestUsers,
    LinkPreviewOptions,
    MessageOriginChannel,
    MessageOriginChat,
    MessageOriginHiddenUser,
    MessageOriginUser,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    Update,
)
from telegram.constants import ChatType, ParseMode
from telegram.error import BadRequest, Forbidden, RetryAfter, TelegramError, TimedOut
from telegram.ext import (
    Application,
    ApplicationHandlerStop,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

try:
    from telegram import CopyTextButton
    _HAS_COPY_TEXT = True
except ImportError:
    CopyTextButton = None
    _HAS_COPY_TEXT = False

load_dotenv()

# ---------------------------------------------------------------------------
# CONFIG
# ---------------------------------------------------------------------------
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
OWNER_ID = int(os.getenv("OWNER_ID", "0") or "0")
BOT_USERNAME_FALLBACK = os.getenv("BOT_USERNAME", "GetTgIdinfobot").strip()
CHANNEL_URL = os.getenv("CHANNEL_URL", "https://t.me/kozpy").strip()
CHANNEL_LABEL = os.getenv("CHANNEL_LABEL", "@kozpy").strip()
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "").strip()
GROQ_MODEL = os.getenv("GROQ_MODEL", "llama-3.3-70b-versatile").strip()
GROQ_API_URL = "https://api.groq.com/openai/v1/chat/completions"
DB_PATH = os.getenv("DB_PATH", "idbot_data.db").strip()
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").strip().upper()
START_TIME = time.time()

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    level=getattr(logging, LOG_LEVEL, logging.INFO),
)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("idbot")

NO_PREVIEW = LinkPreviewOptions(is_disabled=True)
BAN_FAREWELL = "Niga now get lost. Bahan ke lode, ma chuda."
INVISIBLE_CANDIDATES = ("\u2063", "\u2060", "\u2063\u2060", "\ufeff", "·")

KB_MSG = {}
CARD_STATE = {}
SPAM_TRACK = {}


# ---------------------------------------------------------------------------
# SMALL-CAPS
# ---------------------------------------------------------------------------
_SMALL_CAPS = {
    "a": "ᴀ", "b": "ʙ", "c": "ᴄ", "d": "ᴅ", "e": "ᴇ", "f": "ꜰ",
    "g": "ɢ", "h": "ʜ", "i": "ɪ", "j": "ᴊ", "k": "ᴋ", "l": "ʟ",
    "m": "ᴍ", "n": "ɴ", "o": "ᴏ", "p": "ᴘ", "q": "ǫ", "r": "ʀ",
    "s": "s", "t": "ᴛ", "u": "ᴜ", "v": "ᴠ", "w": "ᴡ", "x": "x",
    "y": "ʏ", "z": "ᴢ",
}


def sc(text: str) -> str:
    if not text:
        return text
    out, first = [], True
    for c in text:
        if c.isalpha():
            if first:
                out.append(c.upper())
                first = False
            else:
                out.append(_SMALL_CAPS.get(c.lower(), c.lower()))
        else:
            out.append(c)
    return "".join(out)


def bq(text: str, expandable: bool = False) -> str:
    if expandable:
        return f"<blockquote expandable>{text}</blockquote>"
    return f"<blockquote>{text}</blockquote>"


def esc(v) -> str:
    if v is None:
        return "—"
    s = str(v).strip()
    return html.escape(s, quote=False) if s else "—"


def full_name(first, last=None) -> str:
    parts = [p for p in (first, last) if p]
    return " ".join(parts).strip()


# ---------------------------------------------------------------------------
# DATABASE
# ---------------------------------------------------------------------------
conn = sqlite3.connect(DB_PATH, check_same_thread=False)
conn.row_factory = sqlite3.Row


def db_init():
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            first_name TEXT,
            is_premium INTEGER DEFAULT 0,
            is_banned INTEGER DEFAULT 0,
            kb_enabled INTEGER DEFAULT 1,
            joined_at INTEGER
        );
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT
        );
        CREATE TABLE IF NOT EXISTS force_join (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id INTEGER UNIQUE,
            title TEXT,
            link TEXT,
            mode TEXT DEFAULT 'manual',
            active INTEGER DEFAULT 1,
            showcase INTEGER DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS analytics (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            event_type TEXT,
            kind TEXT,
            ts INTEGER
        );
        """
    )
    for sql in (
        "ALTER TABLE users ADD COLUMN banned_at INTEGER DEFAULT 0",
    ):
        try:
            conn.execute(sql)
        except sqlite3.OperationalError:
            pass
    conn.commit()


def get_setting(key: str, default: str = "") -> str:
    row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row["value"] if row and row["value"] is not None else default


def set_setting(key: str, value: str):
    conn.execute(
        "INSERT INTO settings(key,value) VALUES(?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, str(value)),
    )
    conn.commit()


def get_int_setting(key: str, default: int) -> int:
    try:
        return int(get_setting(key, str(default)))
    except (TypeError, ValueError):
        return default


def ensure_user(user) -> sqlite3.Row:
    now = int(time.time())
    row = conn.execute("SELECT * FROM users WHERE user_id=?", (user.id,)).fetchone()
    if row is None:
        conn.execute(
            "INSERT INTO users(user_id, username, first_name, is_premium, joined_at) VALUES(?,?,?,?,?)",
            (
                user.id, user.username, user.first_name,
                1 if getattr(user, "is_premium", False) else 0, now,
            ),
        )
        conn.commit()
    else:
        conn.execute(
            "UPDATE users SET username=?, first_name=?, is_premium=? WHERE user_id=?",
            (
                user.username, user.first_name,
                1 if getattr(user, "is_premium", False) else 0, user.id,
            ),
        )
        conn.commit()
    return conn.execute("SELECT * FROM users WHERE user_id=?", (user.id,)).fetchone()


def get_user_row(user_id: int):
    return conn.execute("SELECT * FROM users WHERE user_id=?", (user_id,)).fetchone()


def set_kb_enabled(user_id: int, enabled: bool):
    conn.execute(
        "UPDATE users SET kb_enabled=? WHERE user_id=?",
        (1 if enabled else 0, user_id),
    )
    conn.commit()


def is_kb_enabled(user_id: int) -> bool:
    row = get_user_row(user_id)
    if row is None:
        return get_setting("default_kb_on", "1") == "1"
    return bool(row["kb_enabled"])


def set_banned(user_id: int, banned: bool):
    ts = int(time.time()) if banned else 0
    conn.execute(
        "UPDATE users SET is_banned=?, banned_at=? WHERE user_id=?",
        (1 if banned else 0, ts, user_id),
    )
    conn.commit()


def uptime_text() -> str:
    sec = int(time.time() - START_TIME)
    d, rem = divmod(sec, 86400)
    h, rem = divmod(rem, 3600)
    m, s = divmod(rem, 60)
    parts = []
    if d:
        parts.append(f"{d}d")
    parts.extend([f"{h}h", f"{m}m", f"{s}s"])
    return " ".join(parts)


def track_event(user_id: int, event_type: str, kind: str = ""):
    try:
        conn.execute(
            "INSERT INTO analytics(user_id, event_type, kind, ts) VALUES(?,?,?,?)",
            (user_id, event_type, kind, int(time.time())),
        )
        conn.commit()
    except Exception as e:
        log.debug("track_event failed: %s", e)


def _today_start_ts() -> int:
    now = time.time()
    t = time.localtime(now)
    start = time.mktime((t.tm_year, t.tm_mon, t.tm_mday, 0, 0, 0, 0, 0, -1))
    return int(start)


def _week_start_ts() -> int:
    return int(time.time()) - 7 * 86400


def analytics_snapshot() -> dict:
    today_ts = _today_start_ts()
    week_ts = _week_start_ts()
    total_users = conn.execute("SELECT COUNT(*) c FROM users").fetchone()["c"]
    banned = conn.execute("SELECT COUNT(*) c FROM users WHERE is_banned=1").fetchone()["c"]
    new_week = conn.execute(
        "SELECT COUNT(*) c FROM users WHERE joined_at >= ?", (week_ts,)
    ).fetchone()["c"]
    total_lookups = conn.execute(
        "SELECT COUNT(*) c FROM analytics WHERE event_type IN ('forward','picker_user','picker_chat')"
    ).fetchone()["c"]
    today_lookups = conn.execute(
        "SELECT COUNT(*) c FROM analytics WHERE event_type IN ('forward','picker_user','picker_chat') AND ts >= ?",
        (today_ts,),
    ).fetchone()["c"]
    forwards = conn.execute(
        "SELECT COUNT(*) c FROM analytics WHERE event_type='forward'"
    ).fetchone()["c"]
    pickers = conn.execute(
        "SELECT COUNT(*) c FROM analytics WHERE event_type IN ('picker_user','picker_chat')"
    ).fetchone()["c"]
    unique_today = conn.execute(
        "SELECT COUNT(DISTINCT user_id) c FROM analytics WHERE ts >= ?", (today_ts,)
    ).fetchone()["c"]
    return {
        "total_users": total_users,
        "banned": banned,
        "new_week": new_week,
        "total_lookups": total_lookups,
        "today_lookups": today_lookups,
        "forwards": forwards,
        "pickers": pickers,
        "unique_today": unique_today,
    }


db_init()


# ---------------------------------------------------------------------------
# AGE ESTIMATE
# ---------------------------------------------------------------------------
_ANCHORS = [
    (1, date(2013, 8, 14)),
    (100_000, date(2013, 9, 1)),
    (1_000_000, date(2013, 11, 1)),
    (10_000_000, date(2014, 6, 1)),
    (100_000_000, date(2015, 6, 1)),
    (200_000_000, date(2016, 1, 1)),
    (400_000_000, date(2017, 3, 1)),
    (600_000_000, date(2018, 6, 1)),
    (800_000_000, date(2019, 5, 1)),
    (1_000_000_000, date(2019, 11, 1)),
    (1_500_000_000, date(2021, 1, 1)),
    (2_000_000_000, date(2021, 10, 1)),
    (3_000_000_000, date(2022, 7, 1)),
    (4_000_000_000, date(2023, 1, 1)),
    (5_000_000_000, date(2023, 8, 1)),
    (6_000_000_000, date(2024, 1, 1)),
    (7_000_000_000, date(2024, 7, 1)),
    (8_000_000_000, date(2025, 2, 1)),
    (8_600_000_000, date(2025, 11, 9)),
]
_IDS = [a[0] for a in _ANCHORS]


def age_estimate(user_id):
    if not user_id or user_id <= 0:
        return "N/A"
    if user_id < _IDS[0]:
        return f"before {_ANCHORS[0][1]:%b %Y}"
    if user_id > _IDS[-1]:
        return f"after {_ANCHORS[-1][1]:%b %Y}"
    i = bisect_right(_IDS, user_id)
    x0, y0 = _ANCHORS[i - 1]
    x1, y1 = _ANCHORS[i]
    if user_id == x0:
        est = y0
    elif user_id == x1:
        est = y1
    else:
        est = y0 + timedelta(days=(user_id - x0) / (x1 - x0) * (y1 - y0).days)
    return f"~{est:%b %Y}"


# ---------------------------------------------------------------------------
# RESULT CACHE
# ---------------------------------------------------------------------------
class Cache:
    def __init__(self, ttl=1800, cap=4096):
        self._ttl = ttl
        self._cap = cap
        self._d = OrderedDict()

    def put(self, payload):
        now = time.monotonic()
        self._purge(now)
        tok = secrets.token_urlsafe(9)
        self._d[tok] = (now + self._ttl, payload)
        self._d.move_to_end(tok)
        while len(self._d) > self._cap:
            self._d.popitem(last=False)
        return tok

    def get(self, tok):
        now = time.monotonic()
        self._purge(now)
        item = self._d.get(tok)
        if not item:
            return None
        self._d.move_to_end(tok)
        return item[1]

    def _purge(self, now):
        for k in [k for k, (exp, _) in self._d.items() if exp <= now]:
            self._d.pop(k, None)


bot_data_cache = Cache()


# ---------------------------------------------------------------------------
# BUTTON HELPERS
# ---------------------------------------------------------------------------
def ibtn(text, cb=None, url=None, style="primary"):
    kwargs = {"text": text}
    if cb is not None:
        kwargs["callback_data"] = cb
    if url is not None:
        kwargs["url"] = url
    for extra in ({"style": style}, {"api_kwargs": {"style": style}}, {}):
        try:
            return InlineKeyboardButton(**kwargs, **extra)
        except TypeError:
            continue
    return InlineKeyboardButton(**kwargs)


def rbtn(text, style="primary", **kw):
    for extra in ({"style": style}, {"api_kwargs": {"style": style}}, {}):
        try:
            return KeyboardButton(text=text, **kw, **extra)
        except TypeError:
            continue
    return KeyboardButton(text=text, **kw)


def copy_btn(id_value):
    text = str(id_value)
    if _HAS_COPY_TEXT:
        try:
            return InlineKeyboardButton(
                text="Copy Chat Id",
                copy_text=CopyTextButton(text=text),
            )
        except TypeError:
            pass
    return InlineKeyboardButton(text="Copy Chat Id", callback_data=f"copy:{text}")


# ---------------------------------------------------------------------------
# REPLY KEYBOARD (12 buttons, unique monochrome symbols)
# ---------------------------------------------------------------------------
def picker_kb():
    rows = [
        [
            rbtn("◉ User", "primary",
                 request_users=KeyboardButtonRequestUsers(
                     request_id=1, max_quantity=1,
                     request_name=True, request_username=True,
                     user_is_bot=False, user_is_premium=False)),
            rbtn("★\ufe0e Premium", "success",
                 request_users=KeyboardButtonRequestUsers(
                     request_id=2, max_quantity=1,
                     request_name=True, request_username=True,
                     user_is_bot=False, user_is_premium=True)),
            rbtn("◈ Bot", "danger",
                 request_users=KeyboardButtonRequestUsers(
                     request_id=3, max_quantity=1,
                     request_name=True, request_username=True,
                     user_is_bot=True)),
        ],
        [
            rbtn("◇ Private GC", "primary",
                 request_chat=KeyboardButtonRequestChat(
                     request_id=4, request_title=True, request_username=True,
                     chat_is_channel=False, chat_has_username=False)),
            rbtn("◆ Public GC", "success",
                 request_chat=KeyboardButtonRequestChat(
                     request_id=5, request_title=True, request_username=True,
                     chat_is_channel=False, chat_has_username=True)),
            rbtn("☰ Forum", "danger",
                 request_chat=KeyboardButtonRequestChat(
                     request_id=6, request_title=True, request_username=True,
                     chat_is_channel=False, chat_is_forum=True)),
        ],
        [
            rbtn("▣ Private Channel", "primary",
                 request_chat=KeyboardButtonRequestChat(
                     request_id=7, request_title=True, request_username=True,
                     chat_is_channel=True, chat_has_username=False)),
            rbtn("▤ Public Channel", "success",
                 request_chat=KeyboardButtonRequestChat(
                     request_id=8, request_title=True, request_username=True,
                     chat_is_channel=True, chat_has_username=True)),
            rbtn("▥ My Channel", "danger",
                 request_chat=KeyboardButtonRequestChat(
                     request_id=9, request_title=True, request_username=True,
                     chat_is_channel=True, chat_is_created=True)),
        ],
        [
            rbtn("❖ My Group", "primary",
                 request_chat=KeyboardButtonRequestChat(
                     request_id=10, request_title=True, request_username=True,
                     chat_is_channel=False, chat_is_forum=False,
                     chat_is_created=True)),
            rbtn("✦ My Bots", "success",
                 request_users=KeyboardButtonRequestUsers(
                     request_id=11, max_quantity=1,
                     request_name=True, request_username=True,
                     user_is_bot=True)),
            rbtn("⌗ My Forums", "danger",
                 request_chat=KeyboardButtonRequestChat(
                     request_id=12, request_title=True, request_username=True,
                     chat_is_channel=False, chat_is_forum=True,
                     chat_is_created=True)),
        ],
    ]
    return ReplyKeyboardMarkup(rows, resize_keyboard=True, is_persistent=True)


def main_inline_kb(token: str, id_value, user_id: int):
    rows = []
    if id_value is not None and str(id_value).strip():
        rows.append([copy_btn(id_value)])
    kb_on = is_kb_enabled(user_id)
    rows.append([
        ibtn("⌕ AI Q&A", cb=f"ai:{token}", style="primary"),
        ibtn("ⓘ Check Info", cb=f"info:{token}", style="success"),
        ibtn("▣ Keyboard ON" if kb_on else "▢ Keyboard OFF",
             cb=f"togkb:{token}", style="danger"),
    ])
    showcase = conn.execute(
        "SELECT title, link FROM force_join WHERE showcase=1 AND active=1"
    ).fetchall()
    if showcase:
        buttons = []
        for r in showcase:
            if r["link"]:
                buttons.append(ibtn(f"▸ {r['title'] or 'Channel'}",
                                    url=r["link"], style="primary"))
        if buttons:
            rows.append(buttons)
    return InlineKeyboardMarkup(rows)


def subview_inline_kb(token: str, id_value):
    row = []
    if id_value is not None and str(id_value).strip():
        row.append(copy_btn(id_value))
    row.append(ibtn("← Back", cb=f"back:{token}", style="primary"))
    return InlineKeyboardMarkup([row])


def admin_kb():
    return InlineKeyboardMarkup([
        [
            ibtn("▤ Dashboard", cb="adm:dash", style="primary"),
            ibtn("⚙ Settings", cb="adm:set", style="success"),
        ],
        [
            ibtn("◉ Users", cb="adm:users:p:0", style="primary"),
            ibtn("⛔ Banned", cb="adm:banned", style="danger"),
        ],
        [
            ibtn("◈ Broadcast", cb="adm:bc", style="success"),
            ibtn("❖ Content", cb="adm:ce", style="primary"),
        ],
        [
            ibtn("◇ Force Join", cb="adm:fj", style="success"),
            ibtn("📡 Log Channel", cb="adm:log", style="primary"),
        ],
        [
            ibtn("▣ Export", cb="adm:exp", style="primary"),
            ibtn("▢ Import", cb="adm:imp", style="danger"),
        ],
        [
            ibtn("✕ Close", cb="adm:close", style="danger"),
        ],
    ])


# ---------------------------------------------------------------------------
# SAFE API
# ---------------------------------------------------------------------------
async def safe_send(bot, chat_id, text, **kw):
    kw.setdefault("link_preview_options", NO_PREVIEW)
    for attempt in range(3):
        try:
            return await bot.send_message(chat_id=chat_id, text=text, **kw)
        except RetryAfter as e:
            await asyncio.sleep(int(e.retry_after) + 1)
        except TimedOut:
            await asyncio.sleep(1 + attempt)
        except (BadRequest, Forbidden) as e:
            log.warning("send rejected: %s", e)
            return None
        except TelegramError as e:
            log.exception("send error: %s", e)
            return None
    return None


async def safe_reply(msg, text, **kw):
    return await safe_send(msg.get_bot(), msg.chat_id, text, **kw)


async def try_get_chat(bot, chat_id):
    try:
        return await bot.get_chat(chat_id)
    except TelegramError:
        return None


async def edit_card(bot, chat_id, msg_id, text, markup, has_media: bool):
    for attempt in range(3):
        try:
            if has_media:
                await bot.edit_message_caption(
                    chat_id=chat_id, message_id=msg_id, caption=text,
                    parse_mode=ParseMode.HTML, reply_markup=markup,
                )
            else:
                await bot.edit_message_text(
                    chat_id=chat_id, message_id=msg_id, text=text,
                    parse_mode=ParseMode.HTML, reply_markup=markup,
                    link_preview_options=NO_PREVIEW,
                )
            return True
        except BadRequest as e:
            if "not modified" in str(e).lower():
                return True
            log.warning("edit_card BadRequest: %s", e)
            return False
        except RetryAfter as e:
            await asyncio.sleep(int(e.retry_after) + 1)
        except TelegramError as e:
            log.warning("edit_card failed: %s", e)
            return False
    return False


async def log_event(bot, text):
    log_chat = get_setting("log_channel_id", "").strip()
    if not log_chat:
        return
    try:
        log_chat_id = int(log_chat)
    except ValueError:
        return
    try:
        await bot.send_message(
            chat_id=log_chat_id,
            text=text,
            parse_mode=ParseMode.HTML,
            link_preview_options=NO_PREVIEW,
        )
    except TelegramError as e:
        log.debug("log_event failed: %s", e)


# ---------------------------------------------------------------------------
# PERSISTENT REPLY KEYBOARD
# ---------------------------------------------------------------------------
async def apply_reply_keyboard(bot, chat_id: int, user_id: int, enabled: bool):
    kb = picker_kb() if enabled else ReplyKeyboardRemove()
    msg = None
    for blank in INVISIBLE_CANDIDATES:
        try:
            msg = await bot.send_message(
                chat_id=chat_id, text=blank, reply_markup=kb,
                disable_notification=True,
            )
            break
        except (BadRequest, TelegramError) as e:
            log.debug("blank %r rejected: %s", blank, e)
            continue

    if msg is None:
        log.error("apply_reply_keyboard: all candidates failed")
        return

    prev = KB_MSG.get(user_id)
    KB_MSG[user_id] = msg.message_id
    if prev and prev != msg.message_id:
        try:
            await bot.delete_message(chat_id=chat_id, message_id=prev)
        except TelegramError:
            pass


# ---------------------------------------------------------------------------
# SPAM MIDDLEWARE
# ---------------------------------------------------------------------------
async def spam_gate_middleware(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user:
        return
    if user.id == OWNER_ID:
        ensure_user(user)
        return

    row = ensure_user(user)
    if row["is_banned"]:
        raise ApplicationHandlerStop

    if get_setting("autoban_enabled", "1") == "1":
        window = max(1, get_int_setting("spam_window_sec", 5))
        threshold = max(2, get_int_setting("spam_threshold", 6))
        now = time.monotonic()
        arr = [t for t in SPAM_TRACK.get(user.id, []) if now - t < window]
        arr.append(now)
        SPAM_TRACK[user.id] = arr

        if len(arr) >= threshold:
            set_banned(user.id, True)
            SPAM_TRACK.pop(user.id, None)
            try:
                await context.bot.send_message(chat_id=user.id, text=BAN_FAREWELL)
            except TelegramError:
                pass
            await log_event(
                context.bot,
                f"⛔ <b>Auto-ban</b>\n"
                + bq(f"User: {esc(user.full_name)} | @{esc(user.username or 'N/A')}\n"
                     f"ID: <code>{user.id}</code>\n"
                     f"Reason: spam ({threshold} msgs in {window}s)"),
            )
            raise ApplicationHandlerStop

    if update.effective_message and update.effective_message.text:
        if update.effective_message.text.strip().startswith("/admin"):
            raise ApplicationHandlerStop
    if update.callback_query and update.callback_query.data:
        d = update.callback_query.data
        if d.startswith(("adm:", "ce:", "fj:")):
            try:
                await update.callback_query.answer()
            except TelegramError:
                pass
            raise ApplicationHandlerStop


async def gate(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    user = update.effective_user
    if not user:
        return True
    if user.id != OWNER_ID:
        row = ensure_user(user)
        if row["is_banned"]:
            return False
        if get_setting("maintenance", "0") == "1":
            if update.callback_query:
                try:
                    await update.callback_query.answer(
                        "Maintenance mode is ON", show_alert=True
                    )
                except TelegramError:
                    pass
            elif update.effective_message:
                await safe_reply(
                    update.effective_message,
                    "⚠ <b>Maintenance</b>\n"
                    + bq("Bot is temporarily under maintenance. Please check back shortly."),
                    parse_mode=ParseMode.HTML,
                )
            return False
    else:
        ensure_user(user)
    return True


# ---------------------------------------------------------------------------
# MESSAGE BUILDER
# ---------------------------------------------------------------------------
def build_identity_caption(
    *,
    title: str,
    display_name: str,
    last_name: str | None,
    username: str | None,
    lang: str | None,
    id_value,
    first_name: str,
    custom_caption: str | None = None,
    payload_note: str | None = None,
) -> str:
    last_disp = last_name if last_name else "N/A"
    uname = f"@{username.lstrip('@')}" if username else "N/A"
    lang_disp = lang if lang else "N/A"
    id_disp = str(id_value) if id_value is not None else "N/A"

    if custom_caption:
        try:
            return custom_caption.format(
                name=esc(display_name), last=esc(last_disp),
                username=esc(uname), lang=esc(lang_disp),
                id=esc(id_disp), first=esc(first_name),
            )
        except Exception:
            return esc(custom_caption)

    details = (
        f"Name: {display_name} {last_disp}\n"
        f"Username: {uname}\n"
        f"Language: {lang_disp}\n"
        f"Chat Id: {id_disp}"
    )
    details_esc = html.escape(details, quote=False)

    desc_short = (
        f"In <a href=\"https://t.me/{BOT_USERNAME_FALLBACK}\">@{BOT_USERNAME_FALLBACK}</a>, "
        f"you can easily retrieve the chat ID of any user, bot, group, or channel "
        f"regardless of their privacy settings."
    )
    desc_long = (
        "Whether message forwarding is enabled or disabled, you can still get the chat ID "
        "effortlessly! Simply use the buttons below according to your needs. After choosing "
        "an option, share the chat you want to identify. The bot will then provide you with "
        "the chat ID instantly."
    )
    channel_line = (
        f"Hey, {esc(first_name)}! You can join this channel to receive updates and "
        f"announcements about <a href=\"https://t.me/{BOT_USERNAME_FALLBACK}\">@{BOT_USERNAME_FALLBACK}</a>: "
        f"<a href=\"{CHANNEL_URL}\">{CHANNEL_LABEL}</a>"
    )

    parts = [
        f"<b>◉ {sc(title)}</b>",
        f"<pre>{details_esc}</pre>",
        bq(desc_short),
        bq(desc_long, expandable=True),
        bq(channel_line),
    ]
    if payload_note:
        parts.append(bq(f"<i>{esc(payload_note)}</i>", expandable=True))
    return "\n\n".join(parts)


def make_payload(
    *,
    kind: str, id_value, display_name: str,
    first_name: str | None = None, last_name: str | None = None,
    username: str | None = None, lang: str | None = None,
    registered: str | None = None, is_bot: bool | None = None,
    is_premium: bool | None = None, note: str | None = None,
):
    return {
        "kind": kind, "id": id_value, "display_name": display_name,
        "first_name": first_name, "last_name": last_name,
        "username": username, "language_code": lang,
        "registered": registered, "is_bot": is_bot,
        "is_premium": is_premium, "note": note,
    }


# ---------------------------------------------------------------------------
# FORCE JOIN
# ---------------------------------------------------------------------------
def active_force_join_rows():
    return conn.execute(
        "SELECT * FROM force_join WHERE active=1 ORDER BY id"
    ).fetchall()


async def check_force_join(bot, user_id: int):
    if user_id == OWNER_ID:
        return []
    if get_setting("force_join_enabled", "1") != "1":
        return []
    missing = []
    for row in active_force_join_rows():
        try:
            member = await bot.get_chat_member(row["chat_id"], user_id)
            status = getattr(member, "status", "")
            if status in ("left", "kicked"):
                missing.append(row)
        except TelegramError as e:
            log.debug("force join check failed for %s: %s", row["chat_id"], e)
            continue
    return missing


async def send_force_join_prompt(bot, chat_id: int, missing, edit_msg_id=None):
    lines = [
        f"<b>◉ {sc('Join required')}</b>",
        bq("Please join the channels below to use this bot, then tap Verify.", expandable=False),
    ]
    rows = []
    for r in missing:
        title = r["title"] or f"Channel {r['chat_id']}"
        lines.append(f"• {esc(title)}")
        if r["link"]:
            rows.append([ibtn(f"▸ Join {title}", url=r["link"], style="primary")])
    rows.append([ibtn("✓ Verify", cb="verify_join", style="success")])
    markup = InlineKeyboardMarkup(rows)
    text = "\n".join(lines)

    if edit_msg_id:
        try:
            await bot.edit_message_text(
                chat_id=chat_id, message_id=edit_msg_id, text=text,
                parse_mode=ParseMode.HTML, reply_markup=markup,
                link_preview_options=NO_PREVIEW,
            )
            return
        except BadRequest as e:
            if "not modified" in str(e).lower():
                return
        except TelegramError:
            pass

    await safe_send(bot, chat_id, text, parse_mode=ParseMode.HTML, reply_markup=markup)


# ---------------------------------------------------------------------------
# CORE SEND: card + inline + keyboard
# ---------------------------------------------------------------------------
async def send_identity_card(
    bot, chat_id: int, *,
    title: str, display_name: str, first_name: str, last_name: str | None,
    username: str | None, lang: str | None, id_value, payload: dict,
    user_id: int, note: str | None = None, send_keyboard: bool = False,
):
    prev = CARD_STATE.get(chat_id)
    if prev:
        try:
            await bot.delete_message(chat_id=chat_id, message_id=prev["msg_id"])
        except TelegramError:
            pass

    token = bot_data_cache.put(payload)
    caption = build_identity_caption(
        title=title, display_name=display_name, last_name=last_name,
        username=username, lang=lang, id_value=id_value,
        first_name=first_name,
        custom_caption=get_setting("welcome_caption", "") or None,
        payload_note=note,
    )
    markup = main_inline_kb(token, id_value, user_id)

    media_type = get_setting("welcome_media_type", "")
    media_id = get_setting("welcome_media_id", "")

    sent_msg = None
    has_media = False

    if media_type and media_id and len(caption) <= 1024:
        try:
            if media_type == "photo":
                sent_msg = await bot.send_photo(
                    chat_id=chat_id, photo=media_id, caption=caption,
                    parse_mode=ParseMode.HTML, reply_markup=markup,
                )
                has_media = True
            elif media_type == "video":
                sent_msg = await bot.send_video(
                    chat_id=chat_id, video=media_id, caption=caption,
                    parse_mode=ParseMode.HTML, reply_markup=markup,
                )
                has_media = True
            elif media_type == "animation":
                sent_msg = await bot.send_animation(
                    chat_id=chat_id, animation=media_id, caption=caption,
                    parse_mode=ParseMode.HTML, reply_markup=markup,
                )
                has_media = True
        except TelegramError as e:
            log.warning("welcome media send failed: %s", e)
            sent_msg = None

    if sent_msg is None:
        sent_msg = await safe_send(
            bot, chat_id, caption,
            parse_mode=ParseMode.HTML, reply_markup=markup,
        )
        has_media = False

    if sent_msg is not None:
        CARD_STATE[chat_id] = {
            "msg_id": sent_msg.message_id, "token": token,
            "caption": caption, "has_media": has_media,
            "id_value": id_value, "user_id": user_id,
        }

    if send_keyboard and is_kb_enabled(user_id):
        await apply_reply_keyboard(bot, chat_id, user_id, True)


# ---------------------------------------------------------------------------
# GROQ AI
# ---------------------------------------------------------------------------
async def ask_groq(payload: dict) -> str | None:
    if not GROQ_API_KEY:
        return None
    prompt = (
        "Analyze this Telegram entity metadata. Give a concise plain-text explanation, "
        "max 4 short lines. Focus on: account type, likely age, any obvious red flags. "
        "Do not use markdown, do not invent missing values.\n\n"
        f"Kind: {payload.get('kind')}\n"
        f"Chat ID: {payload.get('id')}\n"
        f"Username: {payload.get('username') or 'none'}\n"
        f"First name: {payload.get('first_name') or 'none'}\n"
        f"Last name: {payload.get('last_name') or 'none'}\n"
        f"Language: {payload.get('language_code') or 'unknown'}\n"
        f"Is bot: {payload.get('is_bot')}\n"
        f"Is premium: {payload.get('is_premium')}\n"
        f"Registered (approx): {payload.get('registered')}\n"
        f"Note: {payload.get('note') or 'none'}"
    )
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            r = await client.post(
                GROQ_API_URL,
                headers={"Authorization": f"Bearer {GROQ_API_KEY}"},
                json={
                    "model": GROQ_MODEL,
                    "messages": [
                        {"role": "system",
                         "content": "You are a concise Telegram metadata analyst. Plain text, no markdown, max 4 lines."},
                        {"role": "user", "content": prompt},
                    ],
                    "temperature": 0.3,
                    "max_tokens": 200,
                },
            )
            r.raise_for_status()
            data = r.json()
            return data["choices"][0]["message"]["content"].strip()
    except Exception as e:
        log.warning("groq failed: %s", e)
        return None


def _build_ai_fallback(payload: dict) -> str:
    lines = [
        f"Kind: <code>{esc(payload.get('kind'))}</code>",
        f"Chat Id: <code>{esc(payload.get('id'))}</code>",
        f"Username: {esc('@' + payload['username'] if payload.get('username') else 'N/A')}",
        f"First name: {esc(payload.get('first_name') or payload.get('display_name'))}",
        f"Language: {esc(payload.get('language_code'))}",
        f"Registered (est): {esc(payload.get('registered'))}",
    ]
    if payload.get("note"):
        lines.append(f"Note: {esc(payload.get('note'))}")
    return "\n".join(lines)


async def build_ai_text(payload: dict) -> str:
    ai = await ask_groq(payload)
    if ai:
        return (
            f"<b>◉ {sc('AI Q&A')} — {esc(payload.get('display_name'))}</b>\n\n"
            + bq(html.escape(ai), expandable=True)
            + "\n\n"
            + bq("Generated by Groq AI. Metadata-only, may omit hidden fields.", expandable=False)
        )
    fallback = _build_ai_fallback(payload)
    return (
        f"<b>◉ {sc('AI Q&A')} — {esc(payload.get('display_name'))}</b>\n\n"
        + bq(fallback, expandable=True)
        + "\n\n"
        + bq("AI key not configured or request failed — showing raw metadata.", expandable=False)
    )


def build_info_text(payload: dict) -> str:
    lines = [
        f"Kind: <code>{esc(payload.get('kind'))}</code>",
        f"Chat Id: <code>{esc(payload.get('id'))}</code>",
        f"Display: {esc(payload.get('display_name'))}",
        f"Username: {esc(payload.get('username') or 'N/A')}",
        f"Language: {esc(payload.get('language_code') or 'N/A')}",
        f"Registered (ID estimate): {esc(payload.get('registered') or 'N/A')}",
    ]
    if payload.get("is_bot") is not None:
        lines.append(f"Is bot: {'Yes' if payload['is_bot'] else 'No'}")
    if payload.get("is_premium") is not None:
        lines.append(f"Premium: {'Yes' if payload['is_premium'] else 'No'}")
    return (
        f"<b>◉ {sc('Check Info')}</b>\n\n"
        + bq("\n".join(lines), expandable=True)
        + "\n\n"
        + bq(
            "Telegram does not expose real account registration dates. "
            "The 'Registered' value is interpolated from the numeric user ID "
            "against approximate ID/date anchor points.",
            expandable=True,
        )
    )


# ---------------------------------------------------------------------------
# USER HANDLERS
# ---------------------------------------------------------------------------
async def start_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await gate(update, context):
        return
    user = update.effective_user
    msg = update.effective_message
    if not user or not msg:
        return
    context.user_data.pop("admin_state", None)

    missing = await check_force_join(context.bot, user.id)
    if missing:
        await send_force_join_prompt(context.bot, msg.chat_id, missing)
        return

    name = full_name(user.first_name, user.last_name) or f"User {user.id}"
    payload = make_payload(
        kind="user", id_value=user.id, display_name=name,
        first_name=user.first_name, last_name=user.last_name,
        username=user.username, lang=user.language_code,
        registered=age_estimate(user.id),
        is_bot=user.is_bot, is_premium=getattr(user, "is_premium", None),
        note="Your own Telegram account details.",
    )
    await send_identity_card(
        context.bot, msg.chat_id,
        title="Profile Card", display_name=name,
        first_name=user.first_name or "there",
        last_name=user.last_name, username=user.username,
        lang=user.language_code, id_value=user.id, payload=payload,
        user_id=user.id, send_keyboard=True,
    )
    track_event(user.id, "start")


async def forward_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await gate(update, context):
        return
    msg = update.effective_message
    user = update.effective_user
    if not msg or not msg.forward_origin:
        return
    origin = msg.forward_origin

    if isinstance(origin, MessageOriginUser):
        u = origin.sender_user
        name = full_name(u.first_name, u.last_name) or f"User {u.id}"
        payload = make_payload(
            kind="user", id_value=u.id, display_name=name,
            first_name=u.first_name, last_name=u.last_name,
            username=u.username, lang=u.language_code,
            registered=age_estimate(u.id),
            is_bot=u.is_bot, is_premium=getattr(u, "is_premium", None),
            note="Forwarded from a bot." if u.is_bot else "Forwarded from a user.",
        )
        await send_identity_card(
            context.bot, msg.chat_id,
            title=f"Forwarded from {name}", display_name=name,
            first_name=u.first_name or "there", last_name=u.last_name,
            username=u.username, lang=u.language_code,
            id_value=u.id, payload=payload, user_id=user.id,
        )
        track_event(user.id, "forward", "user")

    elif isinstance(origin, MessageOriginHiddenUser):
        name = origin.sender_user_name or "Hidden sender"
        payload = make_payload(
            kind="hidden_user", id_value=None, display_name=name,
            first_name=name, note="Telegram hid the original sender's ID and username.",
        )
        await send_identity_card(
            context.bot, msg.chat_id,
            title="Hidden Sender", display_name=name, first_name=name,
            last_name=None, username=None, lang=None, id_value=None,
            payload=payload, user_id=user.id,
            note="Hidden sender: ID not available.",
        )
        track_event(user.id, "forward", "hidden")

    elif isinstance(origin, MessageOriginChat):
        c = origin.sender_chat
        enriched = await try_get_chat(context.bot, c.id) or c
        title = getattr(enriched, "title", None) or getattr(enriched, "full_name", None) or f"Chat {c.id}"
        username = getattr(enriched, "username", None)
        note = "Forwarded from a group/chat."
        if origin.author_signature:
            note = f"Sender hidden behind signature '{origin.author_signature}'."
        payload = make_payload(
            kind="chat", id_value=c.id, display_name=title,
            username=username, note=note,
        )
        await send_identity_card(
            context.bot, msg.chat_id,
            title=f"Forwarded from {title}", display_name=title,
            first_name=title, last_name=None, username=username,
            lang=None, id_value=c.id, payload=payload,
            user_id=user.id, note=note,
        )
        track_event(user.id, "forward", "chat")

    elif isinstance(origin, MessageOriginChannel):
        c = origin.chat
        enriched = await try_get_chat(context.bot, c.id) or c
        title = getattr(enriched, "title", None) or f"Channel {c.id}"
        username = getattr(enriched, "username", None)
        note = f"Forwarded from channel post (message {origin.message_id})."
        payload = make_payload(
            kind="chat", id_value=c.id, display_name=title,
            username=username, note=note,
        )
        await send_identity_card(
            context.bot, msg.chat_id,
            title=f"Forwarded from {title}", display_name=title,
            first_name=title, last_name=None, username=username,
            lang=None, id_value=c.id, payload=payload,
            user_id=user.id, note=note,
        )
        track_event(user.id, "forward", "channel")
    else:
        await safe_reply(msg, "⚠ Could not determine forward origin.",
                         parse_mode=ParseMode.HTML)


def _user_flags(rid):
    if rid == 3:
        return True, None
    if rid == 2:
        return False, True
    if rid == 1:
        return False, False
    return None, None


async def users_shared_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await gate(update, context):
        return
    msg = update.effective_message
    user = update.effective_user
    shared = msg.users_shared if msg else None
    if not msg or not shared:
        return
    for su in shared.users:
        enriched = await try_get_chat(context.bot, su.user_id)
        first = su.first_name or getattr(enriched, "first_name", None) or ""
        last = su.last_name or getattr(enriched, "last_name", None)
        username = su.username or getattr(enriched, "username", None)
        lang = getattr(enriched, "language_code", None)
        is_bot, is_prem = _user_flags(shared.request_id)
        name = full_name(first, last) or username or f"User {su.user_id}"
        payload = make_payload(
            kind="user", id_value=su.user_id, display_name=name,
            first_name=first, last_name=last, username=username,
            lang=lang, registered=age_estimate(su.user_id),
            is_bot=is_bot, is_premium=is_prem,
            note="Shared via the picker.",
        )
        await send_identity_card(
            context.bot, msg.chat_id,
            title=f"You shared {name}", display_name=name,
            first_name=first or "there", last_name=last,
            username=username, lang=lang, id_value=su.user_id,
            payload=payload, user_id=user.id,
        )
        track_event(user.id, "picker_user", "user")


async def chat_shared_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await gate(update, context):
        return
    msg = update.effective_message
    user = update.effective_user
    shared = msg.chat_shared if msg else None
    if not msg or not shared:
        return
    enriched = await try_get_chat(context.bot, shared.chat_id)
    title = getattr(shared, "title", None) or getattr(enriched, "title", None) or f"Chat {shared.chat_id}"
    username = getattr(shared, "username", None) or getattr(enriched, "username", None)
    payload = make_payload(
        kind="chat", id_value=shared.chat_id, display_name=title,
        username=username, note="Shared via the picker.",
    )
    await send_identity_card(
        context.bot, msg.chat_id,
        title=f"You shared {title}", display_name=title,
        first_name=title, last_name=None, username=username,
        lang=None, id_value=shared.chat_id, payload=payload,
        user_id=user.id,
    )
    track_event(user.id, "picker_chat", "chat")


async def about_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await gate(update, context):
        return
    msg = update.effective_message
    text = get_setting("about_text", "") or (
        f"<b>◉ {sc('About this bot')}</b>\n\n"
        + bq(
            f"This bot extracts numeric Telegram IDs and public metadata from forwarded "
            f"messages and the entity picker. It works for users, bots, groups, channels, "
            f"and forums. Hidden senders and private chats may expose limited fields.\n\n"
            f"Bot: <a href=\"https://t.me/{BOT_USERNAME_FALLBACK}\">@{BOT_USERNAME_FALLBACK}</a>\n"
            f"Channel: <a href=\"{CHANNEL_URL}\">{CHANNEL_LABEL}</a>",
            expandable=True,
        )
    )
    await safe_reply(msg, text, parse_mode=ParseMode.HTML)


# ---------------------------------------------------------------------------
# CALLBACKS: USER SIDE
# ---------------------------------------------------------------------------
async def callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not q:
        return
    data = q.data or ""

    if data.startswith(("adm:", "ce:", "fj:")):
        await admin_callback(update, context)
        return

    if not await gate(update, context):
        try:
            await q.answer()
        except TelegramError:
            pass
        return

    if data.startswith("copy:"):
        try:
            await q.answer(f"Chat ID: {data.split(':', 1)[1]}", show_alert=True)
        except TelegramError:
            pass
        return

    if data.startswith("togkb:"):
        token = data.split(":", 1)[1]
        uid = q.from_user.id
        new_val = not is_kb_enabled(uid)
        set_kb_enabled(uid, new_val)
        try:
            await q.answer("Keyboard enabled" if new_val else "Keyboard disabled")
        except TelegramError:
            pass

        chat_id = q.message.chat.id if q.message else uid
        card = CARD_STATE.get(chat_id)
        if card and card["token"] == token:
            new_markup = main_inline_kb(token, card["id_value"], uid)
            try:
                await context.bot.edit_message_reply_markup(
                    chat_id=chat_id, message_id=card["msg_id"], reply_markup=new_markup,
                )
            except BadRequest as e:
                if "not modified" not in str(e).lower():
                    log.warning("edit markup: %s", e)
            except TelegramError as e:
                log.warning("edit markup: %s", e)

        await apply_reply_keyboard(context.bot, chat_id, uid, new_val)
        return

    if data == "verify_join":
        uid = q.from_user.id
        missing = await check_force_join(context.bot, uid)
        chat_id = q.message.chat.id if q.message else uid
        prompt_msg_id = q.message.message_id if q.message else None

        if missing:
            try:
                await q.answer("Still missing some channels.", show_alert=True)
            except TelegramError:
                pass
            await send_force_join_prompt(
                context.bot, chat_id, missing, edit_msg_id=prompt_msg_id
            )
        else:
            try:
                await q.answer()
            except TelegramError:
                pass
            if q.message:
                try:
                    await q.message.delete()
                except TelegramError:
                    pass
            user = q.from_user
            name = full_name(user.first_name, user.last_name) or f"User {user.id}"
            payload = make_payload(
                kind="user", id_value=user.id, display_name=name,
                first_name=user.first_name, last_name=user.last_name,
                username=user.username, lang=user.language_code,
                registered=age_estimate(user.id),
                is_bot=user.is_bot, is_premium=getattr(user, "is_premium", None),
                note="Your own Telegram account details.",
            )
            await send_identity_card(
                context.bot, chat_id,
                title="Profile Card", display_name=name,
                first_name=user.first_name or "there", last_name=user.last_name,
                username=user.username, lang=user.language_code,
                id_value=user.id, payload=payload, user_id=uid, send_keyboard=True,
            )
        return

    try:
        await q.answer()
    except TelegramError:
        pass

    if data.startswith("ai:") or data.startswith("info:"):
        action, tok = data.split(":", 1)
        payload = bot_data_cache.get(tok)
        chat_id = q.message.chat.id if q.message else q.from_user.id
        if not payload:
            await safe_send(
                context.bot, chat_id,
                "⚠ " + bq("Result expired. Share again."),
                parse_mode=ParseMode.HTML,
            )
            return

        response_text = await build_ai_text(payload) if action == "ai" else build_info_text(payload)
        id_value = payload.get("id")
        back_markup = subview_inline_kb(tok, id_value)

        if action == "ai":
            track_event(q.from_user.id, "ai_ask", payload.get("kind") or "")
        else:
            track_event(q.from_user.id, "info_ask", payload.get("kind") or "")

        if q.message:
            has_media = bool(
                getattr(q.message, "photo", None)
                or getattr(q.message, "video", None)
                or getattr(q.message, "animation", None)
            )
            ok = await edit_card(
                context.bot, chat_id, q.message.message_id,
                response_text, back_markup, has_media=has_media,
            )
            if ok:
                return

        await safe_send(
            context.bot, chat_id, response_text,
            parse_mode=ParseMode.HTML, reply_markup=back_markup,
        )
        return

    if data.startswith("back:"):
        tok = data.split(":", 1)[1]
        chat_id = q.message.chat.id if q.message else q.from_user.id
        card = CARD_STATE.get(chat_id)
        if not card or card["token"] != tok:
            return
        orig_markup = main_inline_kb(tok, card["id_value"], card["user_id"])
        if q.message:
            has_media = bool(
                getattr(q.message, "photo", None)
                or getattr(q.message, "video", None)
                or getattr(q.message, "animation", None)
            )
            await edit_card(
                context.bot, chat_id, q.message.message_id,
                card["caption"], orig_markup, has_media=has_media,
            )
        return


# ---------------------------------------------------------------------------
# ADMIN PANEL
# ---------------------------------------------------------------------------
async def admin_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    msg = update.effective_message
    if not user or not msg or user.id != OWNER_ID:
        return
    context.user_data.pop("admin_state", None)
    await safe_reply(
        msg,
        f"<b>◉ {sc('Admin Panel')}</b>\n\n"
        + bq("Select an option below to manage the bot.", expandable=False),
        parse_mode=ParseMode.HTML,
        reply_markup=admin_kb(),
    )


def _admin_home_text():
    s = analytics_snapshot()
    maint = "ON" if get_setting("maintenance", "0") == "1" else "OFF"
    return (
        f"<b>◉ {sc('Admin Dashboard')}</b>\n\n"
        + bq(
            f"Users: <code>{s['total_users']}</code>  |  "
            f"Banned: <code>{s['banned']}</code>\n"
            f"Maintenance: <code>{maint}</code>\n"
            f"Uptime: <code>{uptime_text()}</code>\n\n"
            f"Today lookups: <code>{s['today_lookups']}</code>\n"
            f"Total lookups: <code>{s['total_lookups']}</code>\n"
            f"Forwards: <code>{s['forwards']}</code>  |  "
            f"Pickers: <code>{s['pickers']}</code>\n"
            f"Unique today: <code>{s['unique_today']}</code>\n"
            f"New this week: <code>{s['new_week']}</code>",
            expandable=False,
        )
    )


async def admin_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not q or q.from_user.id != OWNER_ID:
        if q:
            try:
                await q.answer()
            except TelegramError:
                pass
        return
    data = q.data or ""
    chat_id = q.message.chat.id if q.message else q.from_user.id

    try:
        await q.answer()
    except TelegramError:
        pass

    async def _edit(text, markup):
        try:
            await q.edit_message_text(
                text, parse_mode=ParseMode.HTML, reply_markup=markup,
                link_preview_options=NO_PREVIEW,
            )
        except BadRequest as e:
            if "not modified" not in str(e).lower():
                log.warning("admin edit: %s", e)
        except TelegramError as e:
            log.warning("admin edit: %s", e)

    # --- Close ---
    if data == "adm:close":
        try:
            await q.message.delete()
        except TelegramError:
            pass
        return

    # --- Dashboard ---
    if data == "adm:dash":
        await _edit(_admin_home_text(), admin_kb())
        return

    # --- Settings ---
    if data == "adm:set":
        await _edit(_settings_text(), _settings_kb())
        return

    if data == "adm:set:autoban":
        new = "0" if get_setting("autoban_enabled", "1") == "1" else "1"
        set_setting("autoban_enabled", new)
        await _edit(_settings_text(), _settings_kb())
        return

    if data == "adm:set:fj":
        new = "0" if get_setting("force_join_enabled", "1") == "1" else "1"
        set_setting("force_join_enabled", new)
        await _edit(_settings_text(), _settings_kb())
        return

    if data == "adm:set:kb":
        new = "0" if get_setting("default_kb_on", "1") == "1" else "1"
        set_setting("default_kb_on", new)
        await _edit(_settings_text(), _settings_kb())
        return

    if data == "adm:set:spam":
        context.user_data["admin_state"] = "admin_set_spam"
        await _edit(
            f"<b>◉ {sc('Spam Threshold')}</b>\n\n"
            + bq(f"Current: <code>{get_int_setting('spam_threshold', 6)}</code> messages\n\n"
                 f"Send a new number (2–20).", expandable=False),
            InlineKeyboardMarkup([[ibtn("← Back", cb="adm:set", style="primary")]]),
        )
        return

    if data == "adm:set:window":
        context.user_data["admin_state"] = "admin_set_window"
        await _edit(
            f"<b>◉ {sc('Spam Window')}</b>\n\n"
            + bq(f"Current: <code>{get_int_setting('spam_window_sec', 5)}</code> seconds\n\n"
                 f"Send a new number (1–60).", expandable=False),
            InlineKeyboardMarkup([[ibtn("← Back", cb="adm:set", style="primary")]]),
        )
        return

    if data == "adm:set:maint":
        new = "0" if get_setting("maintenance", "0") == "1" else "1"
        set_setting("maintenance", new)
        await _edit(_settings_text(), _settings_kb())
        return

    # --- Users (paginated browser) ---
    if data.startswith("adm:users:p:"):
        page = int(data.split(":")[-1])
        await _edit(*_users_page_text_kb(page))
        return

    if data.startswith("adm:users:view:"):
        uid = int(data.split(":")[-1])
        await _edit(*_user_view_text_kb(uid))
        return

    if data.startswith("adm:ban:") or data.startswith("adm:unban:"):
        parts = data.split(":")
        act, uid = parts[1], int(parts[2])
        set_banned(uid, act == "ban")
        await log_event(
            context.bot,
            f"◉ <b>Manual {act}</b>\n" + bq(f"User ID: <code>{uid}</code>"),
        )
        await _edit(*_user_view_text_kb(uid))
        return

    if data.startswith("adm:rstkb:"):
        uid = int(data.split(":")[-1])
        set_kb_enabled(uid, False)
        try:
            await context.bot.send_message(
                chat_id=uid, text="\u2063", reply_markup=ReplyKeyboardRemove(),
                disable_notification=True,
            )
        except TelegramError:
            pass
        await q.answer("Keyboard reset", show_alert=True)
        return

    if data.startswith("adm:dm:"):
        uid = int(data.split(":")[-1])
        context.user_data["admin_state"] = f"admin_dm:{uid}"
        await _edit(
            f"<b>◉ DM User {uid}</b>\n\n"
            + bq("Send the message (text/photo/GIF/video/forward). It will be delivered to the user with a DM header.", expandable=False),
            InlineKeyboardMarkup([
                [ibtn("← Cancel", cb=f"adm:users:view:{uid}", style="danger")]
            ]),
        )
        return

    # --- Banned list ---
    if data == "adm:banned":
        rows = conn.execute(
            "SELECT * FROM users WHERE is_banned=1 ORDER BY banned_at DESC LIMIT 20"
        ).fetchall()
        if not rows:
            text = f"<b>◉ {sc('Banned Users')}</b>\n\n" + bq("No banned users.")
            markup = InlineKeyboardMarkup([[ibtn("← Back", cb="adm:dash", style="primary")]])
        else:
            lines = []
            btns = []
            for r in rows:
                lines.append(
                    f"• <code>{r['user_id']}</code> — @{esc(r['username'] or 'N/A')} "
                    f"({esc(r['first_name'] or 'N/A')})"
                )
                btns.append([
                    ibtn(f"Unban {r['user_id']}", cb=f"adm:bl:{r['user_id']}", style="success")
                ])
            btns.append([ibtn("← Back", cb="adm:dash", style="primary")])
            text = f"<b>◉ {sc('Banned Users')}</b>\n\n" + bq("\n".join(lines), expandable=True)
            markup = InlineKeyboardMarkup(btns)
        await _edit(text, markup)
        return

    if data.startswith("adm:bl:"):
        uid = int(data.split(":")[-1])
        set_banned(uid, False)
        await log_event(
            context.bot,
            f"◉ <b>Unban from list</b>\n" + bq(f"User ID: <code>{uid}</code>"),
        )
        # Refresh banned list
        rows = conn.execute(
            "SELECT * FROM users WHERE is_banned=1 ORDER BY banned_at DESC LIMIT 20"
        ).fetchall()
        if not rows:
            text = f"<b>◉ {sc('Banned Users')}</b>\n\n" + bq("No banned users.")
            markup = InlineKeyboardMarkup([[ibtn("← Back", cb="adm:dash", style="primary")]])
        else:
            lines = []
            btns = []
            for r in rows:
                lines.append(
                    f"• <code>{r['user_id']}</code> — @{esc(r['username'] or 'N/A')} "
                    f"({esc(r['first_name'] or 'N/A')})"
                )
                btns.append([
                    ibtn(f"Unban {r['user_id']}", cb=f"adm:bl:{r['user_id']}", style="success")
                ])
            btns.append([ibtn("← Back", cb="adm:dash", style="primary")])
            text = f"<b>◉ {sc('Banned Users')}</b>\n\n" + bq("\n".join(lines), expandable=True)
            markup = InlineKeyboardMarkup(btns)
        await _edit(text, markup)
        return

    # --- Broadcast ---
    if data == "adm:bc":
        await _edit(
            f"<b>◉ {sc('Broadcast')}</b>\n\n"
            + bq("Tap Send to start — next message you send will go to ALL non-banned users.", expandable=False),
            InlineKeyboardMarkup([
                [ibtn("Send to All Users", cb="adm:bct:all", style="success")],
                [ibtn("← Back", cb="adm:dash", style="primary")],
            ]),
        )
        return

    if data == "adm:bct:all":
        context.user_data["admin_state"] = "admin_broadcast_all"
        await _edit(
            f"<b>◉ {sc('Broadcast')} — All Users</b>\n\n"
            + bq("Now send the message (text / photo / GIF / video / forward). It will be copied to all non-banned users.", expandable=False),
            InlineKeyboardMarkup([[ibtn("← Cancel", cb="adm:dash", style="danger")]]),
        )
        return

    # --- Content Editor ---
    if data == "adm:ce":
        await _edit(
            f"<b>◉ {sc('Content Editor')}</b>\n\n"
            + bq("Edit welcome caption, welcome media, or about text.", expandable=False),
            InlineKeyboardMarkup([
                [
                    ibtn("Welcome Text", cb="ce:wtxt", style="primary"),
                    ibtn("Welcome Media", cb="ce:wmed", style="success"),
                ],
                [
                    ibtn("Remove Welcome Media", cb="ce:wmed_clr", style="danger"),
                    ibtn("About Text", cb="ce:about", style="primary"),
                ],
                [ibtn("← Back", cb="adm:dash", style="primary")],
            ]),
        )
        return

    if data == "ce:wtxt":
        context.user_data["admin_state"] = "admin_edit_welcome_text"
        await _edit(
            f"<b>◉ {sc('Edit Welcome Caption')}</b>\n\n"
            + bq("Send the new HTML caption. Placeholders: {name}, {last}, {username}, {lang}, {id}, {first}. Send '-' to reset to default.", expandable=True),
            InlineKeyboardMarkup([[ibtn("← Cancel", cb="adm:ce", style="danger")]]),
        )
        return

    if data == "ce:wmed":
        context.user_data["admin_state"] = "admin_edit_welcome_media"
        await _edit(
            f"<b>◉ {sc('Welcome Media')}</b>\n\n"
            + bq("Send a photo, video, or GIF. It will be shown with the welcome caption.", expandable=False),
            InlineKeyboardMarkup([[ibtn("← Cancel", cb="adm:ce", style="danger")]]),
        )
        return

    if data == "ce:wmed_clr":
        set_setting("welcome_media_type", "")
        set_setting("welcome_media_id", "")
        await _edit(
            f"<b>◉ {sc('Welcome Media Cleared')}</b>",
            InlineKeyboardMarkup([[ibtn("← Back", cb="adm:ce", style="primary")]]),
        )
        return

    if data == "ce:about":
        context.user_data["admin_state"] = "admin_edit_about"
        await _edit(
            f"<b>◉ {sc('Edit About Text')}</b>\n\n"
            + bq("Send new HTML text for /about. Send '-' to reset to default.", expandable=False),
            InlineKeyboardMarkup([[ibtn("← Cancel", cb="adm:ce", style="danger")]]),
        )
        return

    # --- Force Join ---
    if data == "adm:fj":
        await _edit(
            f"<b>◉ {sc('Force Join')}</b>\n\n"
            + bq("Add channels, toggle active/showcase, delete, or test current state.", expandable=False),
            InlineKeyboardMarkup([
                [
                    ibtn("Add Channel", cb="fj:add", style="success"),
                    ibtn("List Channels", cb="fj:list", style="primary"),
                ],
                [ibtn("Test Force Join", cb="fj:test", style="success")],
                [ibtn("← Back", cb="adm:dash", style="primary")],
            ]),
        )
        return

    if data == "fj:add":
        context.user_data["admin_state"] = "admin_fj_add"
        await _edit(
            f"<b>◉ {sc('Add Channel')}</b>\n\n"
            + bq("Forward a message from the channel OR send @username / -100... chat ID.", expandable=False),
            InlineKeyboardMarkup([[ibtn("← Cancel", cb="adm:fj", style="danger")]]),
        )
        return

    if data == "fj:list":
        await _edit(*_fj_list_text_kb())
        return

    if data == "fj:test":
        missing = await check_force_join(context.bot, OWNER_ID)
        if not active_force_join_rows():
            await q.answer("No channels configured", show_alert=True)
        else:
            await q.answer(
                f"Active: {len(active_force_join_rows())}, you're in all (owner bypass)",
                show_alert=True,
            )
        return

    if data.startswith("fj:tg:"):
        _, _, rid, field = data.split(":")
        row = conn.execute("SELECT * FROM force_join WHERE id=?", (int(rid),)).fetchone()
        if row:
            if field == "a":
                conn.execute(
                    "UPDATE force_join SET active=? WHERE id=?",
                    (0 if row["active"] else 1, row["id"]),
                )
            else:
                conn.execute(
                    "UPDATE force_join SET showcase=? WHERE id=?",
                    (0 if row["showcase"] else 1, row["id"]),
                )
            conn.commit()
        await _edit(*_fj_list_text_kb())
        return

    if data.startswith("fj:del:"):
        rid = int(data.split(":", 2)[2])
        conn.execute("DELETE FROM force_join WHERE id=?", (rid,))
        conn.commit()
        await _edit(*_fj_list_text_kb())
        return

    # --- Log Channel ---
    if data == "adm:log":
        cur = get_setting("log_channel_id", "").strip()
        await _edit(
            f"<b>◉ {sc('Log Channel')}</b>\n\n"
            + bq(
                f"Current: <code>{esc(cur or 'Not set')}</code>\n\n"
                f"Bot logs events (new users, bans, broadcasts, force-join changes, DMs) "
                f"to this channel. Add bot as admin in the channel first.",
                expandable=False,
            ),
            InlineKeyboardMarkup([
                [ibtn("Set Channel", cb="adm:log:set", style="success")],
                [ibtn("Test Log", cb="adm:log:test", style="primary"),
                 ibtn("Clear", cb="adm:log:clear", style="danger")],
                [ibtn("← Back", cb="adm:dash", style="primary")],
            ]),
        )
        return

    if data == "adm:log:set":
        context.user_data["admin_state"] = "admin_set_log_channel"
        await _edit(
            f"<b>◉ {sc('Set Log Channel')}</b>\n\n"
            + bq("Send @username or -100... chat ID. Bot must be admin there.", expandable=False),
            InlineKeyboardMarkup([[ibtn("← Cancel", cb="adm:log", style="danger")]]),
        )
        return

    if data == "adm:log:clear":
        set_setting("log_channel_id", "")
        await _edit(
            f"<b>◉ {sc('Log Channel Cleared')}</b>",
            InlineKeyboardMarkup([[ibtn("← Back", cb="adm:log", style="primary")]]),
        )
        return

    if data == "adm:log:test":
        await log_event(context.bot, "◉ <b>Test log</b>\n" + bq("Log channel is working."))
        await q.answer("Test log sent", show_alert=True)
        return

    # --- Export / Import ---
    if data == "adm:exp":
        await export_users(update, context)
        return

    if data == "adm:imp":
        context.user_data["admin_state"] = "admin_import_csv"
        await _edit(
            f"<b>◉ {sc('Import Users')}</b>\n\n"
            + bq("Upload CSV with columns: user_id,username,first_name,is_premium,is_banned", expandable=True),
            InlineKeyboardMarkup([[ibtn("← Cancel", cb="adm:dash", style="danger")]]),
        )
        return


def _settings_text():
    return (
        f"<b>◉ {sc('Bot Settings')}</b>\n\n"
        + bq(
            f"Auto-ban: <code>{'ON' if get_setting('autoban_enabled','1')=='1' else 'OFF'}</code>\n"
            f"Spam threshold: <code>{get_int_setting('spam_threshold',6)}</code> msgs\n"
            f"Spam window: <code>{get_int_setting('spam_window_sec',5)}</code> sec\n"
            f"Force join: <code>{'ON' if get_setting('force_join_enabled','1')=='1' else 'OFF'}</code>\n"
            f"Default keyboard: <code>{'ON' if get_setting('default_kb_on','1')=='1' else 'OFF'}</code>\n"
            f"Maintenance: <code>{'ON' if get_setting('maintenance','0')=='1' else 'OFF'}</code>",
            expandable=False,
        )
    )


def _settings_kb():
    return InlineKeyboardMarkup([
        [
            ibtn("Toggle Auto-ban", cb="adm:set:autoban", style="primary"),
            ibtn("Toggle Force Join", cb="adm:set:fj", style="success"),
        ],
        [
            ibtn("Toggle Default KB", cb="adm:set:kb", style="primary"),
            ibtn("Toggle Maintenance", cb="adm:set:maint", style="danger"),
        ],
        [
            ibtn("Spam Threshold", cb="adm:set:spam", style="primary"),
            ibtn("Spam Window", cb="adm:set:window", style="success"),
        ],
        [ibtn("← Back", cb="adm:dash", style="primary")],
    ])


def _fj_list_text_kb():
    rows = conn.execute("SELECT * FROM force_join ORDER BY id").fetchall()
    if not rows:
        text = f"<b>◉ {sc('Force Join Channels')}</b>\n\n" + bq("No channels added yet.")
        markup = InlineKeyboardMarkup([[ibtn("← Back", cb="adm:fj", style="primary")]])
        return text, markup
    lines = []
    btns = []
    for r in rows:
        lines.append(
            f"• {esc(r['title'] or r['chat_id'])} | <code>{r['chat_id']}</code> | "
            f"active {'✓' if r['active'] else '✕'} | showcase {'✓' if r['showcase'] else '✕'}"
        )
        btns.append([
            ibtn(f"Active {r['id']}", cb=f"fj:tg:{r['id']}:a", style="primary"),
            ibtn(f"Showcase {r['id']}", cb=f"fj:tg:{r['id']}:s", style="success"),
            ibtn(f"Delete {r['id']}", cb=f"fj:del:{r['id']}", style="danger"),
        ])
    btns.append([ibtn("← Back", cb="adm:fj", style="primary")])
    return f"<b>◉ {sc('Force Join Channels')}</b>\n\n" + bq("\n".join(lines), expandable=True), InlineKeyboardMarkup(btns)


PAGE_SIZE = 5


def _users_page_text_kb(page: int):
    total = conn.execute("SELECT COUNT(*) c FROM users").fetchone()["c"]
    max_page = max(0, (total - 1) // PAGE_SIZE)
    page = max(0, min(page, max_page))
    offset = page * PAGE_SIZE
    rows = conn.execute(
        "SELECT * FROM users ORDER BY joined_at DESC LIMIT ? OFFSET ?",
        (PAGE_SIZE, offset),
    ).fetchall()

    lines = []
    btns = []
    for r in rows:
        banned_mark = " ⛔" if r["is_banned"] else ""
        kb_mark = " ⌨" if r["kb_enabled"] else " ⌨✕"
        lines.append(
            f"• <code>{r['user_id']}</code> — @{esc(r['username'] or 'N/A')} "
            f"({esc(r['first_name'] or 'N/A')}){banned_mark}{kb_mark}"
        )
        btns.append([
            ibtn(f"View {r['user_id']}", cb=f"adm:users:view:{r['user_id']}", style="primary")
        ])

    nav = []
    if page > 0:
        nav.append(ibtn("◀ Prev", cb=f"adm:users:p:{page-1}", style="primary"))
    nav.append(ibtn(f"{page+1}/{max_page+1}", cb="adm:noop", style="success"))
    if page < max_page:
        nav.append(ibtn("Next ▶", cb=f"adm:users:p:{page+1}", style="primary"))
    btns.append(nav)
    btns.append([ibtn("← Back", cb="adm:dash", style="primary")])

    text = (
        f"<b>◉ {sc('Users')}</b> — <code>{total}</code> total\n\n"
        + bq("\n".join(lines) if lines else "No users.", expandable=True)
    )
    return text, InlineKeyboardMarkup(btns)


def _user_view_text_kb(uid: int):
    row = get_user_row(uid)
    if not row:
        text = f"<b>◉ User {uid}</b>\n\n" + bq("Not in database.")
        markup = InlineKeyboardMarkup([[ibtn("← Back", cb="adm:users:p:0", style="primary")]])
        return text, markup
    lookups = conn.execute(
        "SELECT COUNT(*) c FROM analytics WHERE user_id=? AND event_type IN ('forward','picker_user','picker_chat')",
        (uid,),
    ).fetchone()["c"]
    days_ago = int((time.time() - (row["joined_at"] or 0)) / 86400) if row["joined_at"] else 0
    banned_line = (
        f"Yes (at {time.strftime('%Y-%m-%d %H:%M', time.localtime(row['banned_at']))})"
        if row["is_banned"] else "No"
    )
    text = (
        f"<b>◉ User {uid}</b>\n\n"
        + bq(
            f"Username: @{esc(row['username'] or 'N/A')}\n"
            f"First name: {esc(row['first_name'] or 'N/A')}\n"
            f"Premium: {'Yes' if row['is_premium'] else 'No'}\n"
            f"Keyboard: {'ON' if row['kb_enabled'] else 'OFF'}\n"
            f"Banned: {esc(banned_line)}\n"
            f"Joined: {days_ago}d ago\n"
            f"Lookups: {lookups}",
            expandable=False,
        )
    )
    ban_btn = (
        ibtn("Unban", cb=f"adm:unban:{uid}", style="success")
        if row["is_banned"] else
        ibtn("Ban", cb=f"adm:ban:{uid}", style="danger")
    )
    markup = InlineKeyboardMarkup([
        [ban_btn, ibtn("DM User", cb=f"adm:dm:{uid}", style="primary")],
        [ibtn("Reset Keyboard", cb=f"adm:rstkb:{uid}", style="danger")],
        [ibtn("← Back", cb="adm:users:p:0", style="primary")],
    ])
    return text, markup


# ---------------------------------------------------------------------------
# EXPORT
# ---------------------------------------------------------------------------
async def export_users(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    chat_id = q.message.chat.id if q and q.message else update.effective_chat.id
    rows = conn.execute("SELECT * FROM users ORDER BY user_id").fetchall()
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["user_id", "username", "first_name", "is_premium",
                     "is_banned", "kb_enabled", "joined_at", "banned_at"])
    for r in rows:
        writer.writerow([
            r["user_id"], r["username"] or "", r["first_name"] or "",
            r["is_premium"], r["is_banned"], r["kb_enabled"],
            r["joined_at"], r["banned_at"],
        ])
    data = buf.getvalue().encode("utf-8")
    await context.bot.send_document(
        chat_id=chat_id,
        document=InputFile(io.BytesIO(data), filename="users_export.csv"),
        caption=f"<b>◉ {sc('Users Export')}</b>\n" + bq(f"Total: {len(rows)} users"),
        parse_mode=ParseMode.HTML,
    )


# ---------------------------------------------------------------------------
# ADMIN STATE HANDLER (group -1)
# ---------------------------------------------------------------------------
async def admin_state_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    state = context.user_data.get("admin_state")
    user = update.effective_user
    msg = update.effective_message
    if not state or not user or user.id != OWNER_ID or not msg:
        return

    if msg.text and msg.text.startswith("/"):
        context.user_data.pop("admin_state", None)
        return

    # --- Spam threshold ---
    if state == "admin_set_spam":
        context.user_data.pop("admin_state", None)
        try:
            val = int((msg.text or "").strip())
            if 2 <= val <= 20:
                set_setting("spam_threshold", str(val))
                await safe_reply(msg, f"✓ Threshold set to <code>{val}</code>.",
                                 parse_mode=ParseMode.HTML)
            else:
                await safe_reply(msg, "⚠ Number must be 2–20.", parse_mode=ParseMode.HTML)
        except ValueError:
            await safe_reply(msg, "⚠ Send a number.", parse_mode=ParseMode.HTML)
        raise ApplicationHandlerStop

    # --- Spam window ---
    if state == "admin_set_window":
        context.user_data.pop("admin_state", None)
        try:
            val = int((msg.text or "").strip())
            if 1 <= val <= 60:
                set_setting("spam_window_sec", str(val))
                await safe_reply(msg, f"✓ Window set to <code>{val}s</code>.",
                                 parse_mode=ParseMode.HTML)
            else:
                await safe_reply(msg, "⚠ Number must be 1–60.", parse_mode=ParseMode.HTML)
        except ValueError:
            await safe_reply(msg, "⚠ Send a number.", parse_mode=ParseMode.HTML)
        raise ApplicationHandlerStop

    # --- DM user ---
    if state.startswith("admin_dm:"):
        uid = int(state.split(":", 1)[1])
        context.user_data.pop("admin_state", None)
        try:
            await context.bot.send_message(
                chat_id=uid,
                text="<b>◉ Message from admin</b>",
                parse_mode=ParseMode.HTML,
            )
            await context.bot.copy_message(
                chat_id=uid, from_chat_id=msg.chat_id, message_id=msg.message_id,
            )
            await safe_reply(msg, f"✓ <b>DM sent to</b> <code>{uid}</code>.",
                             parse_mode=ParseMode.HTML)
            await log_event(
                context.bot,
                f"◉ <b>DM sent</b>\n" + bq(f"To: <code>{uid}</code>"),
            )
        except Forbidden:
            await safe_reply(msg, f"⚠ User <code>{uid}</code> blocked the bot.",
                             parse_mode=ParseMode.HTML)
        except TelegramError as e:
            await safe_reply(msg, f"⚠ DM failed: {esc(str(e))}",
                             parse_mode=ParseMode.HTML)
        raise ApplicationHandlerStop

    # --- Log channel set ---
    if state == "admin_set_log_channel":
        context.user_data.pop("admin_state", None)
        raw = (msg.text or "").strip()
        if not raw:
            await safe_reply(msg, "⚠ Send @username or -100... chat ID.",
                             parse_mode=ParseMode.HTML)
            raise ApplicationHandlerStop
        try:
            chat = await context.bot.get_chat(raw)
            set_setting("log_channel_id", str(chat.id))
            await safe_reply(
                msg,
                f"✓ Log channel set to <code>{chat.id}</code> ({esc(chat.title or 'channel')}).",
                parse_mode=ParseMode.HTML,
            )
            await log_event(context.bot, "◉ <b>Log channel configured</b>")
        except TelegramError as e:
            await safe_reply(msg, f"⚠ Could not resolve: {esc(str(e))}",
                             parse_mode=ParseMode.HTML)
        raise ApplicationHandlerStop

    # --- Broadcast ---
    if state == "admin_broadcast_all":
        context.user_data.pop("admin_state", None)
        rows = conn.execute(
            "SELECT user_id FROM users WHERE is_banned=0"
        ).fetchall()
        total = len(rows)
        sent = 0
        failed = 0
        status = await safe_reply(
            msg,
            f"<b>◉ {sc('Broadcast')} started</b>\n" + bq(f"Target: {total} users"),
            parse_mode=ParseMode.HTML,
        )
        for r in rows:
            uid = r["user_id"]
            try:
                await context.bot.copy_message(
                    chat_id=uid, from_chat_id=msg.chat_id,
                    message_id=msg.message_id,
                )
                sent += 1
            except RetryAfter as e:
                await asyncio.sleep(int(e.retry_after) + 1)
                try:
                    await context.bot.copy_message(
                        chat_id=uid, from_chat_id=msg.chat_id,
                        message_id=msg.message_id,
                    )
                    sent += 1
                except TelegramError:
                    failed += 1
            except (Forbidden, BadRequest, TelegramError):
                failed += 1
            await asyncio.sleep(0.04)

        if status:
            try:
                await status.edit_text(
                    f"<b>✓ {sc('Broadcast')} finished</b>\n"
                    + bq(f"Sent: {sent}\nFailed: {failed}\nTotal: {total}"),
                    parse_mode=ParseMode.HTML,
                )
            except TelegramError:
                pass
        await log_event(
            context.bot,
            f"◈ <b>Broadcast sent</b>\n" + bq(f"Sent: {sent} | Failed: {failed} | Total: {total}"),
        )
        raise ApplicationHandlerStop

    # --- Welcome text ---
    if state == "admin_edit_welcome_text":
        context.user_data.pop("admin_state", None)
        txt = msg.text or msg.caption or ""
        if txt.strip() == "-":
            set_setting("welcome_caption", "")
            await safe_reply(msg, "✓ Caption reset to default.", parse_mode=ParseMode.HTML)
        else:
            set_setting("welcome_caption", txt)
            await safe_reply(msg, "✓ Welcome caption updated.", parse_mode=ParseMode.HTML)
        raise ApplicationHandlerStop

    # --- Welcome media ---
    if state == "admin_edit_welcome_media":
        context.user_data.pop("admin_state", None)
        mtype, mid = "", ""
        if msg.photo:
            mtype, mid = "photo", msg.photo[-1].file_id
        elif msg.video:
            mtype, mid = "video", msg.video.file_id
        elif msg.animation:
            mtype, mid = "animation", msg.animation.file_id
        if not mtype:
            await safe_reply(msg, "⚠ Send a photo, video, or GIF.",
                             parse_mode=ParseMode.HTML)
        else:
            set_setting("welcome_media_type", mtype)
            set_setting("welcome_media_id", mid)
            await safe_reply(
                msg,
                f"✓ Welcome media updated (<code>{mtype}</code>).",
                parse_mode=ParseMode.HTML,
            )
        raise ApplicationHandlerStop

    # --- About ---
    if state == "admin_edit_about":
        context.user_data.pop("admin_state", None)
        txt = msg.text or msg.caption or ""
        if txt.strip() == "-":
            set_setting("about_text", "")
            await safe_reply(msg, "✓ About reset to default.", parse_mode=ParseMode.HTML)
        else:
            set_setting("about_text", txt)
            await safe_reply(msg, "✓ About text updated.", parse_mode=ParseMode.HTML)
        raise ApplicationHandlerStop

    # --- Force join add ---
    if state == "admin_fj_add":
        context.user_data.pop("admin_state", None)
        chat = None
        if msg.forward_origin and isinstance(msg.forward_origin, MessageOriginChannel):
            chat = msg.forward_origin.chat
        elif msg.sender_chat:
            chat = msg.sender_chat
        elif msg.text:
            raw = msg.text.strip()
            if raw.startswith("https://t.me/"):
                raw = "@" + raw.rstrip("/").split("/")[-1]
            try:
                chat = await context.bot.get_chat(raw)
            except TelegramError:
                chat = None
        if chat is None:
            await safe_reply(
                msg,
                "⚠ Could not resolve. Forward a channel post or send @username / -100... ID.",
                parse_mode=ParseMode.HTML,
            )
            raise ApplicationHandlerStop
        chat_id = chat.id
        title = getattr(chat, "title", None) or str(chat_id)
        username = getattr(chat, "username", None)
        link = f"https://t.me/{username}" if username else ""
        if not link:
            try:
                link = await context.bot.export_chat_invite_link(chat_id)
            except TelegramError:
                link = ""
        conn.execute(
            """
            INSERT INTO force_join(chat_id, title, link, mode, active, showcase)
            VALUES(?,?,?,?,1,0)
            ON CONFLICT(chat_id) DO UPDATE SET
                title=excluded.title, link=excluded.link
            """,
            (chat_id, title, link, "forward" if msg.forward_origin else "manual"),
        )
        conn.commit()
        await safe_reply(
            msg,
            f"✓ <b>Channel added</b>\n\n"
            + bq(f"Title: {esc(title)}\nChat ID: <code>{chat_id}</code>\nLink: {esc(link or 'N/A')}",
                 expandable=False),
            parse_mode=ParseMode.HTML,
        )
        await log_event(
            context.bot,
            f"◇ <b>Force join added</b>\n" + bq(f"{esc(title)} | <code>{chat_id}</code>"),
        )
        raise ApplicationHandlerStop

    # --- CSV Import ---
    if state == "admin_import_csv":
        if not msg.document:
            await safe_reply(msg, "⚠ Upload a CSV file.", parse_mode=ParseMode.HTML)
            raise ApplicationHandlerStop
        context.user_data.pop("admin_state", None)
        try:
            tg_file = await msg.document.get_file()
            raw = await tg_file.download_as_bytearray()
            text_data = raw.decode("utf-8-sig")
            reader = csv.DictReader(io.StringIO(text_data))
            imported = 0
            for row in reader:
                try:
                    uid = int(row.get("user_id") or row.get("id") or 0)
                except (TypeError, ValueError):
                    continue
                if not uid:
                    continue
                conn.execute(
                    """
                    INSERT INTO users(user_id, username, first_name, is_premium, is_banned, joined_at)
                    VALUES(?,?,?,?,?,?)
                    ON CONFLICT(user_id) DO UPDATE SET
                        username=excluded.username,
                        first_name=excluded.first_name,
                        is_premium=excluded.is_premium,
                        is_banned=excluded.is_banned
                    """,
                    (
                        uid,
                        row.get("username") or "",
                        row.get("first_name") or "",
                        1 if str(row.get("is_premium", "0")).strip().lower() in ("1", "true") else 0,
                        1 if str(row.get("is_banned", "0")).strip().lower() in ("1", "true") else 0,
                        int(time.time()),
                    ),
                )
                imported += 1
            conn.commit()
            await safe_reply(
                msg,
                f"✓ <b>Import complete</b>\n" + bq(f"Imported: {imported} users"),
                parse_mode=ParseMode.HTML,
            )
        except Exception as e:
            log.exception("CSV import failed")
            await safe_reply(
                msg,
                f"⚠ <b>Import failed</b>\n" + bq(esc(str(e))),
                parse_mode=ParseMode.HTML,
            )
        raise ApplicationHandlerStop

    raise ApplicationHandlerStop


# ---------------------------------------------------------------------------
# HEALTH SERVER (Render Web Service)
# ---------------------------------------------------------------------------
def start_health_server():
    port_str = os.getenv("PORT")
    enable = os.getenv("ENABLE_HEALTH_SERVER", "").strip().lower()
    if not port_str and enable not in ("1", "true", "yes"):
        return
    port = int(port_str or "10000")

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"OK")

        def log_message(self, *args):
            pass

    try:
        server = HTTPServer(("0.0.0.0", port), H)
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        log.info("Health server on 0.0.0.0:%s", port)
    except Exception as e:
        log.warning("Health server failed: %s", e)


# ---------------------------------------------------------------------------
# BOOTSTRAP
# ---------------------------------------------------------------------------
async def post_init(app: Application):
    me = await app.bot.get_me()
    app.bot_data["bot_username"] = me.username or BOT_USERNAME_FALLBACK
    log.info("Started as @%s (%s)", me.username, me.id)
    await log_event(app.bot, f"◉ <b>Bot started</b> @{me.username}")


async def error_handler(update, context):
    log.exception("Unhandled error: %s", context.error)


def main():
    if not BOT_TOKEN:
        raise SystemExit("❌ BOT_TOKEN env var required. Set in .env or Render dashboard.")
    if not OWNER_ID:
        raise SystemExit("❌ OWNER_ID env var required.")

    start_health_server()

    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .post_init(post_init)
        .read_timeout(30).write_timeout(30).connect_timeout(30)
        .build()
    )

    app.add_handler(MessageHandler(filters.ALL, spam_gate_middleware), group=-2)
    app.add_handler(MessageHandler(filters.ALL, admin_state_handler), group=-1)
    app.add_handler(CommandHandler("start", start_handler))
    app.add_handler(CommandHandler("admin", admin_command))
    app.add_handler(CommandHandler("about", about_command))
    app.add_handler(MessageHandler(filters.StatusUpdate.USERS_SHARED, users_shared_handler))
    app.add_handler(MessageHandler(filters.StatusUpdate.CHAT_SHARED, chat_shared_handler))
    app.add_handler(MessageHandler(filters.FORWARDED, forward_handler))
    app.add_handler(CallbackQueryHandler(callback_handler))
    # No text_fallback — chat stays clean
    app.add_error_handler(error_handler)

    log.info("Polling...")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()