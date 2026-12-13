"""
Telegram Business bot: sends you deleted and edited messages.

Anyone with Telegram Premium can connect this bot to their account
(Settings -> Telegram Business -> Chatbots). From then on, the bot sees the
user's private chats. If the other person deletes or edits a message, the bot
sends the original to the user in the bot's chat.

Telegram only reports the IDs of deleted messages, so every message is cached
when it arrives, and the cached copy is looked up later.
"""

import html
import logging
import os
import sqlite3
import time
from pathlib import Path

from telegram import Update
from telegram.constants import ParseMode
from telegram.ext import Application, CommandHandler, ContextTypes, TypeHandler

BASE_DIR = Path(__file__).resolve().parent


def load_env(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


load_env(BASE_DIR / ".env")

BOT_TOKEN = os.environ["BOT_TOKEN"]
KEEP_DAYS = float(os.environ.get("KEEP_DAYS", "7"))
INCLUDE_OWN = os.environ.get("INCLUDE_OWN", "false").lower() in ("1", "true", "yes")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("bot")

# --------------------------------------------------------------------------- #
# Storage
# --------------------------------------------------------------------------- #
db = sqlite3.connect(BASE_DIR / "bot.db", check_same_thread=False)
db.executescript(
    """
    CREATE TABLE IF NOT EXISTS connections (
        conn_id      TEXT PRIMARY KEY,
        owner_id     INTEGER NOT NULL,
        owner_chat   INTEGER NOT NULL,
        enabled      INTEGER NOT NULL
    );
    CREATE TABLE IF NOT EXISTS messages (
        conn_id     TEXT NOT NULL,
        chat_id     INTEGER NOT NULL,
        msg_id      INTEGER NOT NULL,
        chat_name   TEXT,
        sender_id   INTEGER,
        sender_name TEXT,
        text        TEXT,
        media_kind  TEXT,
        file_id     TEXT,
        date        INTEGER NOT NULL,
        PRIMARY KEY (conn_id, chat_id, msg_id)
    );
    """
)
db.commit()


def get_owner_chat(conn_id: str):
    row = db.execute(
        "SELECT owner_chat, owner_id FROM connections WHERE conn_id=? AND enabled=1",
        (conn_id,),
    ).fetchone()
    return row if row else (None, None)


def esc(s) -> str:
    return html.escape(s or "")


def display_name(user_or_chat) -> str:
    if user_or_chat is None:
        return "Unknown"
    if getattr(user_or_chat, "full_name", None):
        return user_or_chat.full_name
    return getattr(user_or_chat, "title", None) or "Unknown"


def extract_media(msg):
    """Return (kind, file_id) for the message's media, if any."""
    if msg.photo:
        return "photo", msg.photo[-1].file_id
    for kind in ("video", "animation", "voice", "video_note", "audio", "sticker", "document"):
        obj = getattr(msg, kind, None)
        if obj:
            return kind, obj.file_id
    return None, None


def header(icon, title, sender_id, sender_name, date):
    who = esc(sender_name)
    if sender_id:
        who = f'<a href="tg://user?id={sender_id}">{who}</a>'
    when = time.strftime("%Y-%m-%d %H:%M", time.localtime(date)) if date else ""
    return f"{icon} <b>{title}</b>\n<b>From:</b> {who}" + (f"\n<b>Sent:</b> {when}" if when else "")


def clip(s, n):
    return s if len(s) <= n else s[: n - 1] + "…"


# --------------------------------------------------------------------------- #
# Handlers
# --------------------------------------------------------------------------- #
async def on_update(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.business_connection:
        await on_connection(update, context)
    elif update.business_message:
        save_message(update.business_message)
    elif update.edited_business_message:
        await on_edit(update, context)
    elif update.deleted_business_messages:
        await on_delete(update, context)


async def on_connection(update: Update, context: ContextTypes.DEFAULT_TYPE):
    bc = update.business_connection
    db.execute(
        "INSERT OR REPLACE INTO connections VALUES (?,?,?,?)",
        (bc.id, bc.user.id, bc.user_chat_id, 1 if bc.is_enabled else 0),
    )
    db.commit()
    text = (
        "✅ Connected! I'll send you deleted and edited messages from your chats here."
        if bc.is_enabled
        else "❌ Disconnected. I won't log your messages anymore."
    )
    try:
        await context.bot.send_message(bc.user_chat_id, text)
    except Exception as e:
        log.warning("Couldn't notify owner %s: %s", bc.user.id, e)


def save_message(msg):
    owner_chat, owner_id = get_owner_chat(msg.business_connection_id)
    if owner_chat is None:
        return
    sender = msg.from_user
    if sender and sender.id == owner_id and not INCLUDE_OWN:
        return
    kind, file_id = extract_media(msg)
    db.execute(
        "INSERT OR REPLACE INTO messages VALUES (?,?,?,?,?,?,?,?,?,?)",
        (
            msg.business_connection_id,
            msg.chat.id,
            msg.message_id,
            display_name(msg.chat),
            sender.id if sender else None,
            display_name(sender),
            msg.text or msg.caption or "",
            kind,
            file_id,
            int(msg.date.timestamp()),
        ),
    )
    db.commit()


async def on_edit(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.edited_business_message
    owner_chat, owner_id = get_owner_chat(msg.business_connection_id)
    if owner_chat is None:
        return
    if msg.from_user and msg.from_user.id == owner_id and not INCLUDE_OWN:
        return

    new_text = msg.text or msg.caption or ""
    row = db.execute(
        "SELECT text FROM messages WHERE conn_id=? AND chat_id=? AND msg_id=?",
        (msg.business_connection_id, msg.chat.id, msg.message_id),
    ).fetchone()
    old_text = row[0] if row else None

    if old_text is not None and old_text == new_text:
        return  # not a text change

    before = (
        esc(old_text) or "<i>(no text)</i>"
        if old_text is not None
        else "<i>(not saved – sent before the bot was connected)</i>"
    )
    body = (
        header("✏️", "Message edited", msg.from_user.id if msg.from_user else None,
               display_name(msg.from_user), int(msg.date.timestamp()))
        + f"\n\n<b>Before:</b>\n{before}\n\n<b>After:</b>\n{esc(new_text) or '<i>(no text)</i>'}"
    )
    await context.bot.send_message(owner_chat, clip(body, 4000), parse_mode=ParseMode.HTML)
    save_message(msg)  # remember the new version


async def on_delete(update: Update, context: ContextTypes.DEFAULT_TYPE):
    d = update.deleted_business_messages
    owner_chat, _ = get_owner_chat(d.business_connection_id)
    if owner_chat is None:
        return
    bot = context.bot
    for msg_id in d.message_ids:
        row = db.execute(
            "SELECT sender_id, sender_name, text, media_kind, file_id, date FROM messages "
            "WHERE conn_id=? AND chat_id=? AND msg_id=?",
            (d.business_connection_id, d.chat.id, msg_id),
        ).fetchone()
        if not row:
            continue
        sender_id, sender_name, text, kind, file_id, date = row
        body = header("🗑", "Message deleted", sender_id, sender_name, date)
        if kind:
            body += f"\n<b>Media:</b> {kind.replace('_', ' ')}"
        if text:
            body += f"\n\n{esc(text)}"

        try:
            if kind and file_id:
                caption_ok = kind not in ("sticker", "video_note") and len(body) <= 1000
                if not caption_ok:
                    await bot.send_message(owner_chat, clip(body, 4000), parse_mode=ParseMode.HTML)
                send = getattr(bot, f"send_{kind}")
                kwargs = {"caption": body, "parse_mode": ParseMode.HTML} if caption_ok else {}
                await send(owner_chat, file_id, **kwargs)
            else:
                await bot.send_message(owner_chat, clip(body, 4000), parse_mode=ParseMode.HTML)
        except Exception as e:
            log.error("Failed to send deleted message %s: %s", msg_id, e)
            continue

        db.execute(
            "DELETE FROM messages WHERE conn_id=? AND chat_id=? AND msg_id=?",
            (d.business_connection_id, d.chat.id, msg_id),
        )
        db.commit()


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "👋 I send you messages that people delete or edit in your chats.\n\n"
        "How to connect me (needs Telegram Premium):\n"
        "Settings → Telegram Business → Chatbots → type my username → Add.\n\n"
        "After that, deleted and edited messages will show up here."
    )


async def prune(context: ContextTypes.DEFAULT_TYPE):
    cutoff = int(time.time() - KEEP_DAYS * 86400)
    n = db.execute("DELETE FROM messages WHERE date < ?", (cutoff,)).rowcount
    db.commit()
    if n:
        log.info("Pruned %d old cached messages", n)


async def keep_awake(context: ContextTypes.DEFAULT_TYPE):
    """Render's free plan sleeps after 15 min without traffic; ping ourselves."""
    import httpx

    try:
        async with httpx.AsyncClient(timeout=20) as c:
            await c.get(PUBLIC_URL)
    except Exception as e:
        log.debug("keep-awake ping failed: %s", e)


PUBLIC_URL = os.environ.get("RENDER_EXTERNAL_URL", "").rstrip("/")  # set by Render


def main():
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(TypeHandler(Update, on_update), group=1)
    app.job_queue.run_repeating(prune, interval=3600, first=60)

    if PUBLIC_URL:
        # Running on Render: receive updates by webhook so Telegram wakes us up.
        import hashlib

        path = hashlib.sha256(BOT_TOKEN.encode()).hexdigest()[:32]
        app.job_queue.run_repeating(keep_awake, interval=600, first=30)
        log.info("Bot running (webhook) at %s", PUBLIC_URL)
        app.run_webhook(
            listen="0.0.0.0",
            port=int(os.environ.get("PORT", "10000")),
            url_path=path,
            webhook_url=f"{PUBLIC_URL}/{path}",
            secret_token=hashlib.sha256(("s" + BOT_TOKEN).encode()).hexdigest()[:48],
            allowed_updates=Update.ALL_TYPES,
        )
    else:
        log.info("Bot running (polling).")
        app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
