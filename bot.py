#!/usr/bin/env python3
"""
╔═══════════════════════════════════════════════════════════╗
║         TELEGRAM BACKUP BOT  —  v4.0  FINAL              ║
║   StringSession based — NO VPS login block ever           ║
║   Text-only backup · Auto ZIP · Progress updates          ║
╚═══════════════════════════════════════════════════════════╝

HOW IT WORKS:
  1. User runs session_gen.py on their PHONE/PC (not VPS)
  2. Gets a StringSession string
  3. Sends API ID + API Hash + StringSession to this bot
  4. Bot uses StringSession to backup — no IP block, ever

INSTALL:
    pip install python-telegram-bot==20.7 telethon

RUN:
    export BOT_TOKEN="your_bot_token"
    python3 bot.py
"""

import asyncio
import json
import logging
import os
import shutil
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from telegram import Update
from telegram.constants import ParseMode, ChatAction
from telegram.error import BadRequest, NetworkError, TimedOut
from telegram.ext import (
    Application,
    CommandHandler,
    ConversationHandler,
    MessageHandler,
    ContextTypes,
    filters,
)
from telethon import TelegramClient, errors
from telethon.sessions import StringSession
from telethon.tl.types import (
    User, Chat, Channel,
    MessageMediaPhoto, MessageMediaDocument,
    MessageMediaGeo, MessageMediaPoll,
    MessageMediaContact, MessageMediaVenue,
    MessageMediaWebPage,
)

# ─── Config ────────────────────────────────────────────────────────────────────
BOT_TOKEN      = os.getenv("BOT_TOKEN", "8999428100:AAGFHK3gRC5-xHLe3BTf1BgPGfR-sQIGD6k")
BACKUP_ROOT    = Path(os.getenv("BACKUP_DIR", "./backups"))
SESSION_DIR    = Path("./sessions")
MAX_ZIP_MB     = 45       # Telegram Bot API hard limit ~50 MB
PROGRESS_EVERY = 10       # Update progress message every N dialogs
MSG_BATCH      = 200      # Messages to fetch per Telethon request

# ─── States ────────────────────────────────────────────────────────────────────
S_API_ID, S_API_HASH, S_SESSION = range(3)

# ─── Runtime user state ────────────────────────────────────────────────────────
# uid → {api_id, api_hash, session_str, client, backup_dir, task, chat_id}
USERS: dict[int, dict] = {}

# ─── Logging ───────────────────────────────────────────────────────────────────
logging.basicConfig(
    format="%(asctime)s | %(levelname)-8s | %(message)s",
    datefmt="%H:%M:%S",
    level=logging.INFO,
)
log = logging.getLogger("BackupBot")
logging.getLogger("telethon").setLevel(logging.WARNING)
logging.getLogger("httpx").setLevel(logging.WARNING)

BACKUP_ROOT.mkdir(parents=True, exist_ok=True)
SESSION_DIR.mkdir(parents=True, exist_ok=True)


# ══════════════════════════════════════════════════════════════════════════════
#  UTILS
# ══════════════════════════════════════════════════════════════════════════════

def utc_str(dt) -> str:
    if not dt:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat()

def human_dt(dt) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S") if dt else ""

def safe_fname(name: str) -> str:
    ok = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
             "0123456789 _-.()")
    return "".join(c if c in ok else "_" for c in (name or "")).strip()[:72] or "unnamed"

def entity_type(e) -> str:
    if isinstance(e, User):       return "bot" if e.bot else "private"
    if isinstance(e, Chat):       return "group"
    if isinstance(e, Channel):    return "channel" if e.broadcast else "supergroup"
    return "unknown"

def media_note(msg) -> Optional[str]:
    """Return a human-readable note if msg has media; None if text-only."""
    if msg.media is None:
        return None
    MAP = {
        MessageMediaPhoto:    "📷 Photo",
        MessageMediaDocument: "📎 File/Document",
        MessageMediaGeo:      "📍 Location",
        MessageMediaPoll:     "📊 Poll",
        MessageMediaContact:  "👤 Contact",
        MessageMediaVenue:    "🏠 Venue",
        MessageMediaWebPage:  None,   # inline preview — keep text only
    }
    for cls, label in MAP.items():
        if isinstance(msg.media, cls):
            return f"[{label} — not downloaded]" if label else None
    return "[Media — not downloaded]"

def pbar(done: int, total: int, w: int = 18) -> str:
    if total == 0:
        return "▓" * w
    n = int(w * done / total)
    return "▓" * n + "░" * (w - n)

def fmt_eta(seconds: float) -> str:
    if seconds < 10:
        return "almost done!"
    h, rem = divmod(int(seconds), 3600)
    m, s   = divmod(rem, 60)
    if h:
        return f"{h}h {m}m"
    if m:
        return f"{m}m {s}s"
    return f"{s}s"

async def safe_edit(bot, chat_id: int, msg_id: int, text: str):
    """Edit message — silently ignore 'not modified' and network blips."""
    for _ in range(3):
        try:
            await bot.edit_message_text(
                chat_id=chat_id, message_id=msg_id,
                text=text, parse_mode=ParseMode.HTML,
            )
            return
        except BadRequest as e:
            if "not modified" in str(e).lower():
                return
            log.debug("edit BadRequest: %s", e)
            return
        except (NetworkError, TimedOut):
            await asyncio.sleep(2)
        except Exception as e:
            log.debug("edit failed: %s", e)
            return

def cleanup(uid: int):
    state = USERS.pop(uid, {})
    client: TelegramClient = state.get("client")
    if client and client.is_connected():
        asyncio.create_task(client.disconnect())


# ══════════════════════════════════════════════════════════════════════════════
#  BACKUP ENGINE
# ══════════════════════════════════════════════════════════════════════════════

async def collect_messages(client: TelegramClient, entity) -> list[dict]:
    """
    Fetch ALL messages for one entity.
    Returns list of dicts (text only — media gets a placeholder note).
    Handles FloodWait automatically.
    """
    sender_cache: dict[int, str] = {}

    async def resolve_name(sender_id: Optional[int]) -> tuple:
        if sender_id is None:
            return None, "Unknown"
        if sender_id in sender_cache:
            return sender_id, sender_cache[sender_id]
        for _ in range(4):
            try:
                ent = await client.get_entity(sender_id)
                if isinstance(ent, User):
                    parts = [ent.first_name or "", ent.last_name or ""]
                    name  = " ".join(p for p in parts if p).strip()
                    name  = name or ent.username or str(sender_id)
                else:
                    name = getattr(ent, "title", None) or str(sender_id)
                break
            except errors.FloodWaitError as e:
                await asyncio.sleep(e.seconds + 2)
            except Exception:
                name = str(sender_id)
                break
        else:
            name = str(sender_id)
        sender_cache[sender_id] = name
        return sender_id, name

    # ── Fetch raw messages with retry ────────────────────────────────────────
    raw = []
    for attempt in range(6):
        try:
            async for m in client.iter_messages(
                entity, reverse=True, wait_time=1
            ):
                raw.append(m)
            break
        except errors.FloodWaitError as e:
            log.info("FloodWait %ss on iter_messages", e.seconds)
            await asyncio.sleep(e.seconds + 3)
        except (errors.ChannelPrivateError, errors.ChatAdminRequiredError):
            break   # No access — return empty
        except Exception as e:
            log.warning("iter_messages attempt %d failed: %s", attempt, e)
            if attempt == 5:
                break
            await asyncio.sleep(5)

    # ── Process ──────────────────────────────────────────────────────────────
    result = []
    for msg in raw:
        note   = media_note(msg)
        is_med = note is not None
        text   = (msg.message or "").strip()

        if is_med and not text:
            display = note
        elif is_med and text:
            display = f"{text}\n{note}"
        else:
            display = text

        sid, sname = await resolve_name(msg.sender_id)

        result.append({
            "id":          msg.id,
            "date":        utc_str(msg.date),
            "sender_id":   sid,
            "sender_name": sname,
            "text":        display,
            "reply_to":    msg.reply_to_msg_id,
            "is_media":    is_med,
        })

    return result


def write_dialog(folder: Path, msgs: list[dict]):
    """Write messages.json + messages.txt to folder."""
    folder.mkdir(parents=True, exist_ok=True)

    with open(folder / "messages.json", "w", encoding="utf-8") as f:
        json.dump(msgs, f, ensure_ascii=False, indent=2)

    lines = []
    for m in msgs:
        ts   = m["date"][:19].replace("T", " ")
        name = m["sender_name"]
        body = m["text"] or "(empty)"
        lines.append(f"[{ts}] {name}: {body}")

    with open(folder / "messages.txt", "w", encoding="utf-8") as f:
        f.write("\n".join(lines))


def create_zip(src: Path, dest: Path):
    """Blocking — run in executor thread."""
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for file in src.rglob("*"):
            if file.is_file():
                zf.write(file, file.relative_to(src.parent))


async def run_backup(uid: int, app: Application):
    """
    Main backup coroutine — runs as background asyncio Task.
    Posts progress updates and delivers ZIP via Telegram.
    """
    state = USERS.get(uid)
    if not state:
        return

    bot        = app.bot
    chat_id    = state["chat_id"]
    client     = state["client"]
    backup_dir = state["backup_dir"]
    loop       = asyncio.get_event_loop()

    # ── Helper shorthands ─────────────────────────────────────────────────────
    async def send(text: str) -> int:
        m = await bot.send_message(chat_id, text, parse_mode=ParseMode.HTML)
        return m.message_id

    async def edit(mid: int, text: str):
        await safe_edit(bot, chat_id, mid, text)

    # ── Step 1: Gather all dialogs ────────────────────────────────────────────
    scan_id = await send("⏳ <b>Saare chats scan ho rahe hain...</b>")

    dialogs = []
    for attempt in range(5):
        try:
            async for d in client.iter_dialogs():
                dialogs.append(d)
            break
        except errors.FloodWaitError as e:
            await asyncio.sleep(e.seconds + 2)
        except Exception as e:
            await edit(scan_id,
                f"❌ <b>Dialogs fetch karne mein error:</b>\n<code>{e}</code>\n\n"
                f"/start se dobara try karo.")
            cleanup(uid)
            return

    total = len(dialogs)
    await edit(scan_id,
        f"✅ <b>{total} chats mile!</b>\n"
        f"⚡ Backup shuru ho raha hai — please wait...")

    # ── Step 2: Per-dialog backup ─────────────────────────────────────────────
    prog_id = await send(
        f"📦 <b>Backup Progress</b>\n\n"
        f"<code>{pbar(0, total)} 0%</code>\n"
        f"<b>0 / {total}</b> chats done\n"
        f"<b>0</b> messages saved\n"
        f"⏱ ETA: calculating..."
    )

    index_records = []
    total_msgs    = 0
    failed        = []
    t0            = time.time()

    for idx, dialog in enumerate(dialogs, 1):
        entity = dialog.entity
        dtype  = entity_type(entity)
        name   = dialog.name or "Unnamed"
        uname  = getattr(entity, "username", None) or ""
        eid    = getattr(entity, "id", None)
        folder = backup_dir / f"{idx:04d}_{safe_fname(name)}"

        try:
            msgs = await collect_messages(client, entity)
        except Exception as e:
            log.warning("Dialog '%s' failed: %s", name, e)
            failed.append(name)
            msgs = []

        if msgs:
            await loop.run_in_executor(None, write_dialog, folder, msgs)

        count      = len(msgs)
        total_msgs += count
        index_records.append({
            "name":          name,
            "username":      uname,
            "id":            eid,
            "type":          dtype,
            "message_count": count,
            "folder":        folder.name,
        })

        # ── Progress update ───────────────────────────────────────────────────
        if idx % PROGRESS_EVERY == 0 or idx == total:
            elapsed = time.time() - t0
            speed   = idx / elapsed if elapsed > 0 else 1
            eta     = (total - idx) / speed
            pct     = int(100 * idx / total)

            await edit(prog_id,
                f"📦 <b>Backup Progress</b>\n\n"
                f"<code>{pbar(idx, total)} {pct}%</code>\n"
                f"✅ <b>{idx} / {total}</b> chats done\n"
                f"💬 <b>{total_msgs:,}</b> messages saved\n"
                f"⏱ ETA: <b>{fmt_eta(eta)}</b>\n"
                f"📂 <i>{name[:45]}</i>"
                + (f"\n⚠️ {len(failed)} failed" if failed else "")
            )

    # ── Step 3: Write INDEX.json ──────────────────────────────────────────────
    me      = await client.get_me()
    my_name = (
        f"{me.first_name or ''} {me.last_name or ''}".strip()
        or me.username or str(me.id)
    )
    elapsed_total = time.time() - t0
    mins, secs    = divmod(int(elapsed_total), 60)

    index = {
        "owner_name":     my_name,
        "owner_id":       me.id,
        "owner_username": me.username or "",
        "backup_date":    utc_str(datetime.now(timezone.utc)),
        "total_dialogs":  total,
        "total_messages": total_msgs,
        "dialogs":        index_records,
    }
    with open(backup_dir / "INDEX.json", "w", encoding="utf-8") as f:
        json.dump(index, f, ensure_ascii=False, indent=2)

    await edit(prog_id,
        f"✅ <b>Backup Complete!</b>\n\n"
        f"<code>{pbar(total, total)} 100%</code>\n"
        f"📁 <b>{total}</b> chats\n"
        f"💬 <b>{total_msgs:,}</b> messages\n"
        f"⏱ Time: <b>{mins}m {secs}s</b>"
        + (f"\n⚠️ {len(failed)} chats skip hue" if failed else "")
    )

    # ── Step 4: Create ZIP ────────────────────────────────────────────────────
    zip_id   = await send("🗜 <b>ZIP file ban rahi hai...</b>")
    zip_path = BACKUP_ROOT / f"backup_{uid}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.zip"

    try:
        await loop.run_in_executor(None, create_zip, backup_dir, zip_path)
    except Exception as e:
        await edit(zip_id, f"❌ <b>ZIP nahi ban payi:</b> <code>{e}</code>")
        cleanup(uid)
        return

    zip_mb = zip_path.stat().st_size / 1_048_576
    await edit(zip_id,
        f"✅ <b>ZIP ready!</b> ({zip_mb:.1f} MB)\n📤 Send ho rahi hai...")

    # ── Step 5: Send ZIP ──────────────────────────────────────────────────────
    if zip_mb <= MAX_ZIP_MB:
        for attempt in range(3):
            try:
                await bot.send_chat_action(chat_id, ChatAction.UPLOAD_DOCUMENT)
                with open(zip_path, "rb") as zf:
                    await bot.send_document(
                        chat_id=chat_id,
                        document=zf,
                        filename=zip_path.name,
                        caption=(
                            f"🎉 <b>Aapka backup ready hai!</b>\n\n"
                            f"👤 <b>{my_name}</b>"
                            + (f" (@{me.username})" if me.username else "")
                            + f"\n📁 {total} chats\n"
                            f"💬 {total_msgs:,} messages\n"
                            f"📦 {zip_mb:.1f} MB\n"
                            f"⏱ {mins}m {secs}s"
                            + (f"\n⚠️ {len(failed)} chats skip hue" if failed else "")
                        ),
                        parse_mode=ParseMode.HTML,
                        read_timeout=120,
                        write_timeout=120,
                        connect_timeout=30,
                    )
                await edit(zip_id, "✅ <b>ZIP send ho gayi! Upar dekho ☝️</b>")
                break
            except (TimedOut, NetworkError) as e:
                if attempt == 2:
                    await edit(zip_id,
                        f"⚠️ <b>Network error, send nahi hua.</b>\n"
                        f"VPS pe ZIP hai:\n<code>{zip_path.resolve()}</code>")
                else:
                    await asyncio.sleep(5)
            except Exception as e:
                await edit(zip_id,
                    f"❌ <b>Send failed:</b> <code>{e}</code>\n\n"
                    f"VPS pe ZIP hai:\n<code>{zip_path.resolve()}</code>")
                break
    else:
        await edit(zip_id,
            f"⚠️ <b>ZIP {zip_mb:.1f} MB — Telegram limit 50 MB hai.</b>\n\n"
            f"VPS se manually download karo:\n"
            f"<code>scp user@YOUR_VPS_IP:{zip_path.resolve()} ~/Desktop/</code>\n\n"
            f"Ya SCP GUI (Cyberduck/WinSCP) use karo.")

    # ── Cleanup ───────────────────────────────────────────────────────────────
    try:
        shutil.rmtree(backup_dir)
    except Exception:
        pass
    await client.disconnect()
    cleanup(uid)
    log.info("Backup done for uid=%s", uid)


# ══════════════════════════════════════════════════════════════════════════════
#  CONVERSATION HANDLERS
# ══════════════════════════════════════════════════════════════════════════════

START_MSG = """👋 <b>Telegram Backup Bot mein swagat hai!</b>

Main aapke poore Telegram account ka backup lunga — saare chats, groups, channels — aur ek ZIP file de dunga.

━━━━━━━━━━━━━━━━━━━━
📋 <b>Kya backup hoga:</b>
✅ Private chats, Groups, Channels, Bots
✅ Saare text messages (purane bhi)
❌ Photos/Videos — sirf text note save hoga

🔐 <b>Security:</b>
• Session string sirf aapke VPS pe use hoti hai
• Koi bhi credential save nahi hota permanently
━━━━━━━━━━━━━━━━━━━━

<b>Step 1:</b> Pehle <code>session_gen.py</code> apne PHONE ya LOCAL PC pe chalao:
<pre>pip install telethon
python3 session_gen.py</pre>
Yeh ek lambi string dega — woh bot ko bhejni hai.

<b>Abhi apna API ID bhejo:</b>
<i>(my.telegram.org/apps pe milega)</i>"""


async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    uid = update.effective_user.id

    # Cancel any existing session
    if uid in USERS:
        old = USERS.pop(uid)
        c   = old.get("client")
        if c and c.is_connected():
            await c.disconnect()
        t = old.get("task")
        if t and not t.done():
            t.cancel()

    await update.message.reply_text(START_MSG, parse_mode=ParseMode.HTML)
    return S_API_ID


async def got_api_id(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    uid  = update.effective_user.id
    text = update.message.text.strip()

    try:
        api_id = int(text)
        if api_id <= 0:
            raise ValueError
    except ValueError:
        await update.message.reply_text(
            "❌ <b>API ID sirf positive number hona chahiye!</b>\n"
            "Example: <code>12345678</code>\n\nDobara bhejo:",
            parse_mode=ParseMode.HTML,
        )
        return S_API_ID

    USERS[uid] = {"api_id": api_id, "chat_id": update.effective_chat.id}
    await update.message.reply_text(
        f"✅ <b>API ID:</b> <code>{api_id}</code>\n\n"
        f"Ab apna <b>API Hash</b> bhejo:\n"
        f"<i>(32-character hex string — my.telegram.org/apps pe milega)</i>",
        parse_mode=ParseMode.HTML,
    )
    return S_API_HASH


async def got_api_hash(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    uid      = update.effective_user.id
    api_hash = update.message.text.strip()

    # Delete for security
    try:
        await update.message.delete()
    except Exception:
        pass

    if len(api_hash) != 32 or not all(c in "0123456789abcdefABCDEF" for c in api_hash):
        await ctx.bot.send_message(
            update.effective_chat.id,
            "❌ <b>API Hash galat hai!</b>\n"
            "32-character hex string hona chahiye.\n"
            "<i>(Message delete kar diya security ke liye)</i>\n\n"
            "Dobara sahi hash bhejo:",
            parse_mode=ParseMode.HTML,
        )
        return S_API_HASH

    USERS[uid]["api_hash"] = api_hash
    await ctx.bot.send_message(
        update.effective_chat.id,
        "✅ <b>API Hash saved!</b> <i>(deleted for security)</i>\n\n"
        "Ab apna <b>StringSession</b> bhejo.\n\n"
        "Agar abhi tak generate nahi kiya:\n"
        "<pre>pip install telethon\npython3 session_gen.py</pre>\n"
        "Woh lambi string yahan paste karo 👇",
        parse_mode=ParseMode.HTML,
    )
    return S_SESSION


async def got_session(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    uid        = update.effective_user.id
    session_str = update.message.text.strip()
    state      = USERS.get(uid, {})

    # Delete for security
    try:
        await update.message.delete()
    except Exception:
        pass

    if len(session_str) < 50:
        await ctx.bot.send_message(
            update.effective_chat.id,
            "❌ <b>Session string bahut choti hai!</b>\n"
            "<i>(Deleted for security)</i>\n\n"
            "session_gen.py se generate karo aur woh lambi string paste karo:",
            parse_mode=ParseMode.HTML,
        )
        return S_SESSION

    wait_id = (await ctx.bot.send_message(
        update.effective_chat.id,
        "🔐 <b>Session verify ho raha hai...</b>\n"
        "<i>(Connecting to Telegram)</i>",
        parse_mode=ParseMode.HTML,
    )).message_id

    api_id   = state["api_id"]
    api_hash = state["api_hash"]

    # Create client with StringSession
    try:
        client = TelegramClient(
            StringSession(session_str),
            api_id,
            api_hash,
            device_model="Desktop",
            system_version="Windows 10",
            app_version="4.8.1",
            lang_code="en",
            system_lang_code="en-US",
        )
        await client.connect()
    except Exception as e:
        await safe_edit(ctx.bot, update.effective_chat.id, wait_id,
            f"❌ <b>Client create karne mein error:</b>\n<code>{e}</code>\n\n"
            f"API ID/Hash sahi hain? /start se dobara try karo.")
        return ConversationHandler.END

    # Verify session is authorized
    for attempt in range(3):
        try:
            if not await client.is_user_authorized():
                await safe_edit(ctx.bot, update.effective_chat.id, wait_id,
                    "❌ <b>Session valid nahi hai ya expire ho gayi!</b>\n\n"
                    "session_gen.py dobara chalao aur nayi string bhejo:\n"
                    "<pre>python3 session_gen.py</pre>")
                await client.disconnect()
                return S_SESSION

            me      = await client.get_me()
            my_name = (
                f"{me.first_name or ''} {me.last_name or ''}".strip()
                or me.username or str(me.id)
            )

            # All good — save and start backup
            state["client"]      = client
            state["session_str"] = session_str

            ts_tag     = datetime.now().strftime("%Y%m%d_%H%M%S")
            backup_dir = BACKUP_ROOT / f"backup_{uid}_{ts_tag}"
            backup_dir.mkdir(parents=True, exist_ok=True)
            state["backup_dir"] = backup_dir

            await safe_edit(ctx.bot, update.effective_chat.id, wait_id,
                f"✅ <b>Login Verified!</b>\n\n"
                f"👤 <b>{my_name}</b>"
                + (f" (@{me.username})" if me.username else "")
                + f"\n🆔 ID: <code>{me.id}</code>\n\n"
                f"🚀 <b>Backup shuru ho raha hai!</b>\n"
                f"<i>Thodi der mein progress updates aayenge...</i>"
            )

            task = asyncio.create_task(run_backup(uid, ctx.application))
            state["task"] = task
            return ConversationHandler.END

        except errors.FloodWaitError as e:
            log.info("FloodWait %ss during verify", e.seconds)
            await asyncio.sleep(e.seconds + 2)
        except Exception as e:
            if attempt == 2:
                await safe_edit(ctx.bot, update.effective_chat.id, wait_id,
                    f"❌ <b>Verify failed:</b>\n<code>{e}</code>\n\n"
                    f"Session galat ya API credentials wrong hain.\n"
                    f"/start se dobara try karo.")
                await client.disconnect()
                return ConversationHandler.END
            await asyncio.sleep(3)

    return ConversationHandler.END


async def cmd_cancel(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    uid = update.effective_user.id
    t   = USERS.get(uid, {}).get("task")
    if t and not t.done():
        t.cancel()
    cleanup(uid)
    await update.message.reply_text(
        "❌ <b>Cancel kar diya.</b>\n/start se dobara shuru karo.",
        parse_mode=ParseMode.HTML,
    )
    return ConversationHandler.END


async def cmd_status(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid   = update.effective_user.id
    state = USERS.get(uid)
    if not state:
        await update.message.reply_text(
            "Koi backup nahi chal raha.\n/start se shuru karo.")
        return
    task = state.get("task")
    if task and not task.done():
        status = "⚡ <b>Chal raha hai...</b>"
    else:
        status = "✅ Done"
    await update.message.reply_text(
        f"📊 Status: {status}\n"
        f"📁 <code>{state.get('backup_dir', 'N/A')}</code>",
        parse_mode=ParseMode.HTML,
    )


async def cmd_help(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "📖 <b>Commands:</b>\n\n"
        "/start — Naya backup shuru karo\n"
        "/status — Current backup ka status\n"
        "/cancel — Backup band karo\n"
        "/help — Yeh message\n\n"
        "📌 <b>Pehli baar setup:</b>\n"
        "1. https://my.telegram.org/apps → API ID + Hash lo\n"
        "2. Apne phone pe <code>session_gen.py</code> chalao\n"
        "3. /start karo aur details bhejo\n\n"
        "❓ <b>Problem?</b> /cancel karke /start se dobara try karo.",
        parse_mode=ParseMode.HTML,
    )


async def unknown_msg(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Samajh nahi aaya. /help dekho ya /start se shuru karo.",
        parse_mode=ParseMode.HTML,
    )


# ══════════════════════════════════════════════════════════════════════════════
#  APP SETUP & MAIN
# ══════════════════════════════════════════════════════════════════════════════

def build_app() -> Application:
    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .read_timeout(30)
        .write_timeout(30)
        .connect_timeout(30)
        .pool_timeout(30)
        .build()
    )

    conv = ConversationHandler(
        entry_points=[CommandHandler("start", cmd_start)],
        states={
            S_API_ID:  [MessageHandler(filters.TEXT & ~filters.COMMAND, got_api_id)],
            S_API_HASH:[MessageHandler(filters.TEXT & ~filters.COMMAND, got_api_hash)],
            S_SESSION: [MessageHandler(filters.TEXT & ~filters.COMMAND, got_session)],
        },
        fallbacks=[
            CommandHandler("cancel", cmd_cancel),
            CommandHandler("start",  cmd_start),
        ],
        allow_reentry=True,
        per_user=True,
    )

    app.add_handler(conv)
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("help",   cmd_help))
    app.add_handler(CommandHandler("cancel", cmd_cancel))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, unknown_msg))

    return app


def main():
    if BOT_TOKEN == "YOUR_BOT_TOKEN_HERE":
        print("\n❌  BOT_TOKEN set nahi hai!")
        print("   Run:  export BOT_TOKEN='1234567890:AAFxxx...'")
        print("   Ya:   BOT_TOKEN='...' python3 bot.py\n")
        return

    log.info("🤖 Telegram Backup Bot v4.0 starting...")
    log.info("📁 Backup dir: %s", BACKUP_ROOT.resolve())
    log.info("📁 Session dir: %s", SESSION_DIR.resolve())

    app = build_app()
    log.info("✅ Bot is running — press Ctrl+C to stop\n")
    app.run_polling(
        allowed_updates=["message"],
        drop_pending_updates=True,
    )


if __name__ == "__main__":
    main()
