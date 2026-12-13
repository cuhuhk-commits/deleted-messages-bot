"""
Deleted & edited message logger for your own Telegram account.

Runs free on Render. Sends a copy of any deleted or edited message to your
Saved Messages. No bot and no Telegram Premium needed.

First run (no SESSION_STRING set):
  The logs print a private login link. Open it and scan the QR code with
  Telegram (Settings -> Devices -> Link Desktop Device). The page then shows a
  session string. Save it on Render as SESSION_STRING so you stay logged in
  after restarts.
"""

import asyncio
import html
import logging
import os
import secrets
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs

import qrcode
import qrcode.image.svg
from telethon import TelegramClient, events, utils
from telethon.errors import (FloodWaitError, PasswordHashInvalidError, PhoneCodeExpiredError,
                             PhoneCodeInvalidError, PhoneNumberInvalidError, SessionPasswordNeededError)
from telethon.sessions import StringSession
from telethon.tl.types import MessageMediaWebPage

BASE_DIR = Path(__file__).resolve().parent


def env_bool(name, default):
    return os.environ.get(name, str(default)).strip().lower() in ("1", "true", "yes", "on")


API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
SESSION_STRING = os.environ.get("SESSION_STRING", "").strip()

WATCH_PRIVATE = env_bool("WATCH_PRIVATE", True)
WATCH_GROUPS = env_bool("WATCH_GROUPS", False)
WATCH_CHANNELS = env_bool("WATCH_CHANNELS", False)
WATCH_BOTS = env_bool("WATCH_BOTS", False)
INCLUDE_OUTGOING = env_bool("INCLUDE_OUTGOING", False)
SAVE_MEDIA = env_bool("SAVE_MEDIA", True)
MAX_MEDIA_MB = float(os.environ.get("MAX_MEDIA_MB", "20"))
KEEP_DAYS = float(os.environ.get("KEEP_DAYS", "3"))
TZ_OFFSET_HOURS = float(os.environ.get("TZ_OFFSET_HOURS", "0"))

PORT = int(os.environ.get("PORT", "10000"))
PUBLIC_URL = os.environ.get("RENDER_EXTERNAL_URL", f"http://localhost:{PORT}").rstrip("/")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("userbot")

DB_PATH = BASE_DIR / "cache.db"
MEDIA_DIR = BASE_DIR / "media_cache"
MEDIA_DIR.mkdir(exist_ok=True)

# --------------------------------------------------------------------------- #
# Cache
# --------------------------------------------------------------------------- #
db = sqlite3.connect(DB_PATH)
db.execute(
    """
    CREATE TABLE IF NOT EXISTS messages (
        chat_id INTEGER NOT NULL, msg_id INTEGER NOT NULL, is_channel INTEGER NOT NULL,
        chat_title TEXT, sender_id INTEGER, sender_name TEXT, text TEXT,
        media_path TEXT, media_kind TEXT, date INTEGER NOT NULL,
        PRIMARY KEY (chat_id, msg_id)
    )
    """
)
db.execute("CREATE INDEX IF NOT EXISTS idx_msg ON messages (msg_id)")
db.commit()
COLS = "chat_id, msg_id, is_channel, chat_title, sender_id, sender_name, text, media_path, media_kind, date"
KEYS = [c.strip() for c in COLS.split(",")]


def lookup(chat_id, msg_id):
    if chat_id is not None:
        row = db.execute(f"SELECT {COLS} FROM messages WHERE chat_id=? AND msg_id=?", (chat_id, msg_id)).fetchone()
    else:
        # Private chats and basic groups share one message-ID sequence per account.
        row = db.execute(f"SELECT {COLS} FROM messages WHERE is_channel=0 AND msg_id=?", (msg_id,)).fetchone()
    return dict(zip(KEYS, row)) if row else None


def forget(chat_id, msg_id, media_path):
    db.execute("DELETE FROM messages WHERE chat_id=? AND msg_id=?", (chat_id, msg_id))
    db.commit()
    if media_path:
        Path(media_path).unlink(missing_ok=True)


# --------------------------------------------------------------------------- #
# Telegram
# --------------------------------------------------------------------------- #
client = TelegramClient(StringSession(SESSION_STRING), API_ID, API_HASH)
client.parse_mode = "html"
ME_ID = None


def esc(s):
    return html.escape(s or "")


def media_kind(msg):
    if not msg.media or isinstance(msg.media, MessageMediaWebPage):
        return None
    for attr, name in (("photo", "photo"), ("video_note", "video message"), ("voice", "voice message"),
                       ("gif", "GIF"), ("video", "video"), ("sticker", "sticker"),
                       ("audio", "audio"), ("document", "file")):
        if getattr(msg, attr, None):
            return name
    return "media"


def should_watch(event):
    if ME_ID is None or event.chat_id == ME_ID:
        return False
    if event.out and not INCLUDE_OUTGOING:
        return False
    if event.is_private:
        return WATCH_PRIVATE
    if event.is_group:
        return WATCH_GROUPS
    if event.is_channel:
        return WATCH_CHANNELS
    return False


def fmt_time(ts):
    tz = timezone(timedelta(hours=TZ_OFFSET_HOURS))
    return datetime.fromtimestamp(ts, tz).strftime("%Y-%m-%d %H:%M")


def header(icon, title, info):
    who = esc(info.get("sender_name") or "Unknown")
    if info.get("sender_id"):
        who = f'<a href="tg://user?id={info["sender_id"]}">{who}</a>'
    lines = [f"{icon} <b>{title}</b>", f"<b>From:</b> {who}"]
    if info.get("chat_title") and info["chat_title"] != info.get("sender_name"):
        lines.append(f"<b>Chat:</b> {esc(info['chat_title'])}")
    if info.get("date"):
        lines.append(f"<b>Sent:</b> {fmt_time(info['date'])}")
    return "\n".join(lines)


def clip(s, n):
    return s if len(s) <= n else s[: n - 1] + "…"


async def send_to_saved(text, file_path=None):
    if file_path and Path(file_path).exists():
        if len(text) <= 1000:
            await client.send_file("me", file_path, caption=text)
            return
        await client.send_message("me", clip(text, 4000))
        await client.send_file("me", file_path)
    else:
        await client.send_message("me", clip(text, 4000))


@client.on(events.NewMessage)
async def on_new(event):
    if not should_watch(event):
        return
    msg = event.message
    try:
        sender = await event.get_sender()
        chat = await event.get_chat()
    except Exception:
        sender = chat = None
    if event.is_private and getattr(sender, "bot", False) and not WATCH_BOTS:
        return

    kind = media_kind(msg)
    path = None
    if kind and SAVE_MEDIA and (getattr(msg.file, "size", 0) or 0) <= MAX_MEDIA_MB * 1024 * 1024:
        try:
            ext = (msg.file.ext if msg.file else "") or ""
            path = await msg.download_media(file=str(MEDIA_DIR / f"{event.chat_id}_{msg.id}{ext}"))
        except Exception as e:
            log.warning("Media download failed: %s", e)

    db.execute(
        f"INSERT OR REPLACE INTO messages ({COLS}) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (event.chat_id, msg.id, 1 if event.is_channel else 0,
         utils.get_display_name(chat) if chat else None,
         getattr(sender, "id", None), utils.get_display_name(sender) if sender else None,
         msg.message or "", path, kind, int(msg.date.timestamp())),
    )
    db.commit()


@client.on(events.MessageEdited)
async def on_edit(event):
    if not should_watch(event):
        return
    msg = event.message
    new_text = msg.message or ""
    old = lookup(event.chat_id, msg.id)
    if old is None:
        return  # sent before the logger started; nothing to compare with
    if old["text"] == new_text:
        return  # reaction, link preview etc. – not a text edit
    body = (header("✏️", "Message edited", old)
            + f"\n\n<b>Before:</b>\n{esc(old['text']) or '<i>(no text)</i>'}"
            + f"\n\n<b>After:</b>\n{esc(new_text) or '<i>(no text)</i>'}")
    await send_to_saved(body)
    db.execute("UPDATE messages SET text=? WHERE chat_id=? AND msg_id=?", (new_text, old["chat_id"], old["msg_id"]))
    db.commit()


@client.on(events.MessageDeleted)
async def on_delete(event):
    for msg_id in event.deleted_ids:
        old = lookup(event.chat_id, msg_id)
        if old is None:
            continue
        body = header("🗑", "Message deleted", old)
        if old["media_kind"]:
            note = "" if old["media_path"] else " <i>(not saved – too large)</i>"
            body += f"\n<b>Media:</b> {old['media_kind']}{note}"
        if old["text"]:
            body += f"\n\n{esc(old['text'])}"
        try:
            await send_to_saved(body, old["media_path"])
        except Exception as e:
            log.error("Failed to send deleted message: %s", e)
            continue
        forget(old["chat_id"], old["msg_id"], old["media_path"])


# --------------------------------------------------------------------------- #
# Login (only when there is no valid SESSION_STRING): QR code or phone + code
# --------------------------------------------------------------------------- #
LOGIN_KEY = secrets.token_urlsafe(16)
LOGGED_IN = asyncio.Event()
login = {"state": "starting", "qr_url": None, "error": "", "session": None,
         "phone": None, "phone_hash": None, "qr_task": None}


async def on_logged_in():
    global ME_ID
    me = await client.get_me()
    ME_ID = me.id
    log.info("Logged in as %s. Watching for deleted and edited messages.", utils.get_display_name(me))


async def finish_login():
    if login["state"] == "done":
        return
    login["session"] = client.session.save()
    login["state"] = "done"
    login["error"] = ""
    await on_logged_in()
    LOGGED_IN.set()
    log.info("Login finished. Copy the session string from the login page into SESSION_STRING on Render.")


async def qr_login_flow():
    try:
        qr = await client.qr_login()
        while True:
            login["state"], login["qr_url"] = "qr", qr.url
            try:
                await qr.wait(timeout=25)
                break
            except asyncio.TimeoutError:
                await qr.recreate()
        await finish_login()
    except SessionPasswordNeededError:
        login["state"] = "password"
    except asyncio.CancelledError:
        raise
    except Exception as e:
        log.warning("QR login failed: %r", e)
        login["error"] = "QR login didn't work. Use your phone number instead."
        login["state"] = "phone"


def stop_qr():
    t = login.get("qr_task")
    if t and not t.done():
        t.cancel()


async def handle_login_post(form):
    action = form.get("action", [""])[0]
    try:
        if action == "phone":
            phone = form.get("phone", [""])[0].replace(" ", "")
            if not phone:
                return
            stop_qr()
            sent = await client.send_code_request(phone)
            login.update(phone=phone, phone_hash=sent.phone_code_hash, state="code", error="")
        elif action == "code" and login["state"] == "code":
            code = form.get("code", [""])[0].replace(" ", "")
            await client.sign_in(login["phone"], code, phone_code_hash=login["phone_hash"])
            await finish_login()
        elif action == "password" and login["state"] == "password":
            await client.sign_in(password=form.get("password", [""])[0])
            await finish_login()
    except SessionPasswordNeededError:
        login.update(state="password", error="")
    except PhoneCodeInvalidError:
        login["error"] = "That code is wrong. Try again."
    except PhoneCodeExpiredError:
        login.update(state="phone", error="That code expired. Enter your number again to get a new one.")
    except PasswordHashInvalidError:
        login["error"] = "Wrong password. Try again."
    except PhoneNumberInvalidError:
        login["error"] = "That phone number isn't valid. Include the country code, like +251912345678."
    except FloodWaitError as e:
        login["error"] = f"Telegram says to wait {e.seconds} seconds before trying again."
    except Exception as e:
        log.warning("Login error: %r", e)
        login["error"] = f"Telegram error: {e}"


# --------------------------------------------------------------------------- #
# Tiny web server (Render needs an open port; also serves the login page)
# --------------------------------------------------------------------------- #
PAGE = """<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Telegram logger</title><style>body{{font-family:system-ui,sans-serif;max-width:560px;margin:40px auto;padding:0 16px;line-height:1.5;color:#111;background:#fff}}
.qr svg{{width:300px;height:300px}}.qr{{background:#fff;padding:16px;display:inline-block}}textarea{{width:100%;height:120px;font-family:monospace}}
input,button{{font-size:18px;padding:8px}}.err{{color:#b00;font-weight:600}}hr{{margin:28px 0}}</style></head><body>{body}{script}</body></html>"""

# Reload the QR page every 5 s so the code stays fresh, unless the user is typing.
AUTO_RELOAD = """<script>setInterval(function(){var i=document.querySelector('input[name=phone]');
if(!i||(!i.value&&document.activeElement!==i))location.replace(location.pathname)},5000)</script>"""


def page(body, reload=False):
    return PAGE.format(body=body, script=AUTO_RELOAD if reload else "")


def form(action, label, name, kind="text", placeholder=""):
    return (f'<form method="post"><input type="hidden" name="action" value="{action}">'
            f'<p>{label}</p><input type="{kind}" name="{name}" placeholder="{placeholder}" autocomplete="off" required> '
            '<button>Continue</button></form>')


def login_page():
    s = login["state"]
    err = f'<p class="err">{esc(login["error"])}</p>' if login["error"] else ""
    phone_form = form("phone", "Enter your phone number with country code. Telegram will send a login "
                      "code to your Telegram app (on your PC or phone).", "phone", "tel", "+251912345678")
    if s == "qr" and login["qr_url"]:
        svg = qrcode.make(login["qr_url"], image_factory=qrcode.image.svg.SvgPathImage).to_string(encoding="unicode")
        return page(
            f"<h2>Log in to Telegram</h2>{err}<h3>Option 1: phone number</h3>{phone_form}<hr>"
            "<h3>Option 2: QR code</h3><p>On your phone: Telegram → <b>Settings → Devices → Link Desktop Device</b>, "
            f'then scan this.</p><div class="qr">{svg}</div>', reload=True)
    if s == "phone":
        return page(f"<h2>Log in to Telegram</h2>{err}{phone_form}")
    if s == "code":
        return page(f"<h2>Enter the code</h2>{err}<p>Telegram sent a login code to {esc(login['phone'])}. "
                    "Look for a message from <b>Telegram</b> in your Telegram app.</p>"
                    + form("code", "Login code:", "code", "text", "12345")
                    + '<p><a href="?restart=1">Use a different number</a></p>')
    if s == "password":
        return page(f"<h2>Two-step verification</h2>{err}"
                    + form("password", "Your account has a cloud password. Enter it to finish logging in.",
                           "password", "password"))
    if s == "done":
        return page(
            "<h2>✅ Logged in</h2><p>The logger is running now. To stay logged in after Render restarts, "
            "copy this text and save it on Render as an environment variable named <b>SESSION_STRING</b>:</p>"
            f'<textarea readonly onclick="this.select()">{esc(login["session"])}</textarea>'
            "<p><b>Keep it secret.</b> It gives full access to your Telegram account. "
            "If it ever leaks, end the session in Telegram under Settings → Devices.</p>")
    if s == "authorized":
        return page("<h2>✅ Already logged in</h2><p>The logger is running.</p>")
    return page(f"{err}<p>Starting…</p>", reload=True)


async def handle_http(reader, writer):
    try:
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 10)
        lines = head.decode("latin-1").split("\r\n")
        method, path, _ = lines[0].split(" ", 2)
        headers = {k.lower(): v.strip() for k, v in (l.split(":", 1) for l in lines[1:] if ":" in l)}
        body = b""
        if method == "POST":
            n = min(int(headers.get("content-length", "0")), 4096)
            body = await reader.readexactly(n)

        status, html_out = "200 OK", page("<p>Running.</p>")
        route, _, query = path.partition("?")
        if route == f"/login/{LOGIN_KEY}":
            if method == "POST" and login["state"] != "done":
                await handle_login_post(parse_qs(body.decode("utf-8")))
            elif "restart=1" in query and login["state"] == "code":
                login.update(state="phone", error="")
            html_out = login_page()
        elif route.startswith("/login/"):
            status, html_out = "404 Not Found", page("<p>This login link is old. Check the Render logs for the new one.</p>")

        data = html_out.encode("utf-8")
        writer.write(
            f"HTTP/1.1 {status}\r\nContent-Type: text/html; charset=utf-8\r\nContent-Length: {len(data)}\r\n"
            "Cache-Control: no-store\r\nReferrer-Policy: no-referrer\r\nConnection: close\r\n\r\n".encode() + data)
        await writer.drain()
    except Exception as e:
        log.debug("HTTP error: %r", e)
    finally:
        writer.close()


# --------------------------------------------------------------------------- #
# Background jobs
# --------------------------------------------------------------------------- #
async def keep_awake():
    """Render's free plan sleeps after 15 min without web traffic; ping ourselves."""
    if not PUBLIC_URL.startswith("https://"):
        return
    host = PUBLIC_URL[len("https://"):]
    while True:
        await asyncio.sleep(600)
        try:
            r, w = await asyncio.wait_for(asyncio.open_connection(host, 443, ssl=True), 20)
            w.write(f"GET / HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n\r\n".encode())
            await w.drain()
            await asyncio.wait_for(r.read(200), 20)
            w.close()
        except Exception as e:
            log.warning("Keep-awake ping failed: %s", e)


async def prune_loop():
    while True:
        cutoff = int(time.time() - KEEP_DAYS * 86400)
        for (p,) in db.execute("SELECT media_path FROM messages WHERE date < ? AND media_path IS NOT NULL", (cutoff,)):
            Path(p).unlink(missing_ok=True)
        db.execute("DELETE FROM messages WHERE date < ?", (cutoff,))
        db.commit()
        await asyncio.sleep(3600)


async def main():
    server = await asyncio.start_server(handle_http, "0.0.0.0", PORT)
    log.info("Web server listening on port %s", PORT)
    asyncio.create_task(keep_awake())
    asyncio.create_task(prune_loop())

    await client.connect()
    if await client.is_user_authorized():
        login["state"] = "authorized"
        await on_logged_in()
    else:
        if SESSION_STRING:
            log.warning("SESSION_STRING is not valid anymore. You need to log in again.")
        log.info("=" * 60)
        log.info("NOT LOGGED IN. Open this private link to log in:")
        log.info("%s/login/%s", PUBLIC_URL, LOGIN_KEY)
        log.info("=" * 60)
        login["qr_task"] = asyncio.create_task(qr_login_flow())
        await LOGGED_IN.wait()  # wait here until you log in on the web page

    async with server:
        await client.run_until_disconnected()


if __name__ == "__main__":
    asyncio.run(main())
