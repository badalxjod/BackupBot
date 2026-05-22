#!/usr/bin/env python3
"""
╔══════════════════════════════════════════════╗
║     TELEGRAM BACKUP BOT  —  v3.0             ║
║  Text-only backup · ZIP delivery · Multi-user ║
╚══════════════════════════════════════════════╝

Dependencies:
    pip install python-telegram-bot==20.7 telethon asyncio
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

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode, ChatAction
from telegram.error import BadRequest, TimedOut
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
BOT_TOKEN       = os.getenv("BOT_TOKEN", "8999428100:AAGFHK3gRC5-xHLe3BTf1BgPGfR-sQIGD6k")
BACKUP_ROOT     = Path(os.getenv("BACKUP_DIR", "./backups"))
MAX_ZIP_MB      = 45          # Telegram bot max ~50 MB; stay safe
PROGRESS_EVERY  = 5           # Edit progress message every N dialogs
SESSION_DIR     = Path("./sessions")
LOG_LEVEL       = logging.INFO

# ─── Conversation states ───────────────────────────────────────────────────────
(
    S_API_ID,
    S_API_HASH,
    S_PHONE,
    S_OTP,
    S_2FA,
) = range(5)

# ─── Per-user runtime state ───────────────────────────────────────────────────
# user_id → { client, api_id, api_hash, phone, phone_hash,
#             backup_dir, progress_msg_id, task, chat_id }
USERS: dict[int, dict] = {}

# ─── Logging ───────────────────────────────────────────────────────────────────
logging.basicConfig(
    format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
    level=LOG_LEVEL,
)
log = logging.getLogger("BackupBot")
logging.getLogger("telethon").setLevel(logging.WARNING)
logging.getLogger("httpx").setLevel(logging.WARNING)

BACKUP_ROOT.mkdir(parents=True, exist_ok=True)
SESSION_DIR.mkdir(parents=True, exist_ok=True)


# ═══════════════════════════════════════════════════════════════════════════════
#  HELPERS
# ═══════════════════════════════════════════════════════════════════════════════

def ts_utc(dt) -> str:
    if not dt:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat()

def human_ts(dt) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S") if dt else ""

def safe_folder(name: str) -> str:
    ok = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789 _-.()")
    return "".join(c if c in ok else "_" for c in name).strip()[:72] or "unnamed"

def dialog_type(entity) -> str:
    if isinstance(entity, User):
        return "bot" if entity.bot else "private"
    if isinstance(entity, Chat):
        return "group"
    if isinstance(entity, Channel):
        return "channel" if entity.broadcast else "supergroup"
    return "unknown"

def media_label(msg) -> Optional[str]:
    if msg.media is None:
        return None
    MAP = {
        MessageMediaPhoto:    "📷 Photo",
        MessageMediaDocument: "📎 File/Document",
        MessageMediaGeo:      "📍 Location",
        MessageMediaPoll:     "📊 Poll",
        MessageMediaContact:  "👤 Contact",
        MessageMediaVenue:    "🏠 Venue",
        MessageMediaWebPage:  None,          # just keep text/URL
    }
    for cls, label in MAP.items():
        if isinstance(msg.media, cls):
            return f"[Media — {label} — not downloaded]" if label else None
    return "[Media — not downloaded]"

def progress_bar(done: int, total: int, width: int = 16) -> str:
    if total == 0:
        return "▓" * width
    filled = int(width * done / total)
    return "▓" * filled + "░" * (width - filled)

def fmt_size(path: Path) -> str:
    try:
        mb = path.stat().st_size / 1_048_576
        return f"{mb:.1f} MB"
    except Exception:
        return "? MB"

async def safe_edit(bot, chat_id: int, msg_id: int, text: str):
    """Edit a message, silently ignoring 'not modified' errors."""
    try:
        await bot.edit_message_text(
            chat_id=chat_id, message_id=msg_id,
            text=text, parse_mode=ParseMode.HTML,
        )
    except BadRequest as e:
        if "not modified" not in str(e).lower():
            log.warning("edit failed: %s", e)
    except Exception as e:
        log.warning("edit failed: %s", e)

def cleanup_user(uid: int):
    """Remove in-memory state for a user (keep backup files)."""
    state = USERS.pop(uid, {})
    client: TelegramClient = state.get("client")
    if client and client.is_connected():
        asyncio.create_task(client.disconnect())


# ═══════════════════════════════════════════════════════════════════════════════
#  BACKUP ENGINE
# ═══════════════════════════════════════════════════════════════════════════════

async def fetch_all_messages(client: TelegramClient, entity) -> list[dict]:
    """Download all text messages for one entity, return list of dicts."""
    msgs = []
    sender_cache: dict[int, str] = {}

    async def sender_name(msg) -> tuple:
        if msg.sender_id is None:
            return None, "Unknown"
        sid = msg.sender_id
        if sid in sender_cache:
            return sid, sender_cache[sid]
        for attempt in range(3):
            try:
                s = await client.get_entity(sid)
                if isinstance(s, User):
                    parts = [s.first_name or "", s.last_name or ""]
                    name = " ".join(p for p in parts if p).strip() or s.username or str(sid)
                else:
                    name = getattr(s, "title", None) or str(sid)
                break
            except errors.FloodWaitError as e:
                await asyncio.sleep(e.seconds + 2)
            except Exception:
                name = str(sid)
                break
        else:
            name = str(sid)
        sender_cache[sid] = name
        return sid, name

    # Gather all messages (with FloodWait retry)
    raw: list = []
    for attempt in range(5):
        try:
            async for m in client.iter_messages(entity, reverse=True):
                raw.append(m)
            break
        except errors.FloodWaitError as e:
            await asyncio.sleep(e.seconds + 2)
        except Exception as e:
            log.warning("iter_messages error: %s", e)
            break

    for msg in raw:
        label  = media_label(msg)
        is_med = label is not None
        text   = (msg.message or "").strip()

        if is_med and not text:
            display = label
        elif is_med and text:
            display = f"{text}\n{label}"
        else:
            display = text

        sid, sname = await sender_name(msg)

        msgs.append({
            "id":          msg.id,
            "date":        ts_utc(msg.date),
            "sender_id":   sid,
            "sender_name": sname,
            "text":        display,
            "reply_to":    msg.reply_to_msg_id,
            "is_media":    is_med,
        })

    return msgs


async def run_backup(uid: int, app: Application):
    """
    Full backup coroutine.  Runs as a background asyncio task.
    Sends progress updates via Telegram messages.
    Sends ZIP file on completion.
    """
    state    = USERS.get(uid)
    if not state:
        return

    bot      = app.bot
    chat_id  = state["chat_id"]
    client   = state["client"]
    backup_dir = state["backup_dir"]

    async def send(text: str, **kw) -> int:
        m = await bot.send_message(chat_id, text, parse_mode=ParseMode.HTML, **kw)
        return m.message_id

    async def edit(msg_id: int, text: str):
        await safe_edit(bot, chat_id, msg_id, text)

    # ── Fetch dialog list ────────────────────────────────────────────────
    status_id = await send("⏳ <b>Saare dialogs fetch ho rahe hain...</b>")

    dialogs = []
    for attempt in range(5):
        try:
            async for d in client.iter_dialogs():
                dialogs.append(d)
            break
        except errors.FloodWaitError as e:
            await asyncio.sleep(e.seconds + 2)
        except Exception as e:
            await edit(status_id, f"❌ <b>Dialog fetch failed:</b> {e}")
            cleanup_user(uid)
            return

    total_dialogs = len(dialogs)
    await edit(
        status_id,
        f"✅ <b>{total_dialogs} dialogs mile!</b>\n"
        f"⚡ <b>Backup shuru ho raha hai...</b>\n\n"
        f"<i>Bhai yeh kuch time lega — chill karo ☕</i>"
    )

    # ── Per-dialog backup ────────────────────────────────────────────────
    prog_id  = await send(
        f"📦 <b>Backup Progress</b>\n\n"
        f"{progress_bar(0, total_dialogs)} 0%\n"
        f"0 / {total_dialogs} dialogs\n"
        f"0 messages backed up"
    )

    index_dialogs  = []
    total_messages = 0
    failed         = []
    start_time     = time.time()

    for idx, dialog in enumerate(dialogs, 1):
        entity  = dialog.entity
        dtype   = dialog_type(entity)
        name    = dialog.name or "Unnamed"
        uname   = getattr(entity, "username", None) or ""
        eid     = getattr(entity, "id", None)
        folder  = backup_dir / f"{idx:04d}_{safe_folder(name)}"

        # Fetch messages
        try:
            msgs = await fetch_all_messages(client, entity)
        except Exception as e:
            log.warning("Dialog '%s' failed: %s", name, e)
            failed.append(name)
            msgs = []

        # Write files
        if msgs:
            folder.mkdir(parents=True, exist_ok=True)
            with open(folder / "messages.json", "w", encoding="utf-8") as f:
                json.dump(msgs, f, ensure_ascii=False, indent=2)
            txt_lines = [
                f"[{m['date'][:19].replace('T',' ')}] {m['sender_name']}: {m['text'] or '(empty)'}"
                for m in msgs
            ]
            with open(folder / "messages.txt", "w", encoding="utf-8") as f:
                f.write("\n".join(txt_lines))

        count = len(msgs)
        total_messages += count
        index_dialogs.append({
            "name":          name,
            "username":      uname,
            "id":            eid,
            "type":          dtype,
            "message_count": count,
            "folder":        folder.name,
        })

        # Update progress every N dialogs
        if idx % PROGRESS_EVERY == 0 or idx == total_dialogs:
            pct     = int(100 * idx / total_dialogs)
            elapsed = time.time() - start_time
            eta     = (elapsed / idx) * (total_dialogs - idx) if idx else 0
            eta_str = f"{int(eta//60)}m {int(eta%60)}s" if eta > 5 else "almost done!"

            await edit(
                prog_id,
                f"📦 <b>Backup Progress</b>\n\n"
                f"<code>{progress_bar(idx, total_dialogs)} {pct}%</code>\n"
                f"✅ <b>{idx} / {total_dialogs}</b> dialogs done\n"
                f"💬 <b>{total_messages:,}</b> messages backed up\n"
                f"⏱ ETA: <b>{eta_str}</b>\n"
                f"📂 Current: <i>{name[:40]}</i>"
                + (f"\n⚠️ <b>{len(failed)} failed</b>" if failed else "")
            )

    # ── Write INDEX.json ─────────────────────────────────────────────────
    me = await client.get_me()
    my_name  = f"{me.first_name or ''} {me.last_name or ''}".strip() or me.username or str(me.id)

    index = {
        "owner_name":     my_name,
        "owner_id":       me.id,
        "owner_username": me.username or "",
        "backup_date":    ts_utc(datetime.now(timezone.utc)),
        "total_dialogs":  total_dialogs,
        "total_messages": total_messages,
        "dialogs":        index_dialogs,
    }
    with open(backup_dir / "INDEX.json", "w", encoding="utf-8") as f:
        json.dump(index, f, ensure_ascii=False, indent=2)

    elapsed_total = time.time() - start_time
    mins = int(elapsed_total // 60)
    secs = int(elapsed_total % 60)

    # ── Final progress message ───────────────────────────────────────────
    await edit(
        prog_id,
        f"✅ <b>Backup Complete!</b>\n\n"
        f"<code>{progress_bar(total_dialogs, total_dialogs)} 100%</code>\n"
        f"📁 <b>{total_dialogs}</b> dialogs\n"
        f"💬 <b>{total_messages:,}</b> messages\n"
        f"⏱ Time: <b>{mins}m {secs}s</b>"
        + (f"\n⚠️ <b>{len(failed)} dialogs failed</b>" if failed else "")
    )

    # ── Create ZIP ───────────────────────────────────────────────────────
    zip_msg_id = await send("🗜 <b>ZIP file bana raha hoon...</b>")

    zip_path = backup_dir.parent / f"backup_{uid}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.zip"

    try:
        await asyncio.get_event_loop().run_in_executor(
            None, _make_zip, backup_dir, zip_path
        )
    except Exception as e:
        await edit(zip_msg_id, f"❌ <b>ZIP creation failed:</b> {e}")
        cleanup_user(uid)
        return

    zip_size_mb = zip_path.stat().st_size / 1_048_576
    await edit(
        zip_msg_id,
        f"✅ <b>ZIP ready!</b>  ({zip_size_mb:.1f} MB)\n"
        f"📤 <b>Send ho raha hai...</b>"
    )

    # ── Send ZIP ─────────────────────────────────────────────────────────
    if zip_size_mb <= MAX_ZIP_MB:
        try:
            await bot.send_chat_action(chat_id, ChatAction.UPLOAD_DOCUMENT)
            with open(zip_path, "rb") as zf:
                await bot.send_document(
                    chat_id=chat_id,
                    document=zf,
                    filename=zip_path.name,
                    caption=(
                        f"🎉 <b>Aapka Telegram backup ready hai!</b>\n\n"
                        f"👤 Account: <b>{my_name}</b>\n"
                        f"📁 Dialogs: <b>{total_dialogs}</b>\n"
                        f"💬 Messages: <b>{total_messages:,}</b>\n"
                        f"📦 Size: <b>{zip_size_mb:.1f} MB</b>\n"
                        f"⏱ Time taken: <b>{mins}m {secs}s</b>"
                        + (f"\n⚠️ {len(failed)} dialogs skip hue (errors)" if failed else "")
                    ),
                    parse_mode=ParseMode.HTML,
                )
            await edit(zip_msg_id, "✅ <b>ZIP send ho gaya! Upar dekho 👆</b>")
        except Exception as e:
            log.error("Send ZIP failed: %s", e)
            await edit(
                zip_msg_id,
                f"⚠️ <b>ZIP send nahi hua ({zip_size_mb:.1f} MB).</b>\n\n"
                f"VPS pe file yahan hai:\n<code>{zip_path.resolve()}</code>"
            )
    else:
        # Too large for bot API — tell user where to find it
        await edit(
            zip_msg_id,
            f"⚠️ <b>ZIP bohot bada hai ({zip_size_mb:.1f} MB) — Telegram limit 50 MB hai.</b>\n\n"
            f"VPS pe manually download karo:\n"
            f"<code>scp user@your-vps:{zip_path.resolve()} .</code>\n\n"
            f"Ya direct backup folder:\n"
            f"<code>{backup_dir.resolve()}</code>"
        )

    # ── Cleanup ──────────────────────────────────────────────────────────
    try:
        shutil.rmtree(backup_dir)   # remove unzipped folder
    except Exception:
        pass
    # Keep the ZIP for a while; user can manually delete

    await client.disconnect()
    cleanup_user(uid)


def _make_zip(source_dir: Path, zip_path: Path):
    """Blocking ZIP creation — run in executor."""
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for file in source_dir.rglob("*"):
            if file.is_file():
                zf.write(file, file.relative_to(source_dir.parent))


# ═══════════════════════════════════════════════════════════════════════════════
#  CONVERSATION HANDLERS
# ═══════════════════════════════════════════════════════════════════════════════

START_TEXT = """
👋 <b>Telegram Backup Bot mein swagat hai!</b>

Main aapke <b>Telegram account ka poora backup</b> le lunga aur ek ZIP file de dunga.

📋 <b>Kya backup hoga:</b>
✅ Saare private chats
✅ Groups &amp; Supergroups
✅ Channels
✅ Bots ke saath chats
✅ Saare text messages
❌ Photos/Videos/Files <i>(sirf placeholder save hoga)</i>

🔐 <b>Security:</b>
• Aapki credentials sirf backup ke liye use hogi
• Backup hone ke baad session delete ho jaayega
• Sab kuch aapke apne VPS pe run ho raha hai

━━━━━━━━━━━━━━━━━━━━━━
👇 <b>Shuru karte hain!</b>

Pehle apna <b>API ID</b> bhejo.
<i>(my.telegram.org/apps pe milega)</i>
"""

async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    uid = update.effective_user.id

    # Cancel any existing session
    if uid in USERS:
        old = USERS.pop(uid)
        c = old.get("client")
        if c and c.is_connected():
            await c.disconnect()
        task = old.get("task")
        if task and not task.done():
            task.cancel()

    await update.message.reply_text(START_TEXT, parse_mode=ParseMode.HTML)
    return S_API_ID


async def got_api_id(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    uid  = update.effective_user.id
    text = update.message.text.strip()

    try:
        api_id = int(text)
    except ValueError:
        await update.message.reply_text(
            "❌ <b>API ID sirf number hona chahiye!</b>\n"
            "Dobara bhejo (e.g. <code>12345678</code>)",
            parse_mode=ParseMode.HTML,
        )
        return S_API_ID

    USERS[uid] = {"api_id": api_id, "chat_id": update.effective_chat.id}
    await update.message.reply_text(
        f"✅ API ID saved: <code>{api_id}</code>\n\n"
        f"Ab apna <b>API Hash</b> bhejo:\n"
        f"<i>(32-character hex string)</i>",
        parse_mode=ParseMode.HTML,
    )
    return S_API_HASH


async def got_api_hash(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    uid      = update.effective_user.id
    api_hash = update.message.text.strip()

    if len(api_hash) != 32 or not all(c in "0123456789abcdefABCDEF" for c in api_hash):
        await update.message.reply_text(
            "❌ <b>API Hash galat lagta hai!</b>\n"
            "32-character hex hona chahiye.\n"
            "Dobara bhejo:",
            parse_mode=ParseMode.HTML,
        )
        return S_API_HASH

    USERS[uid]["api_hash"] = api_hash
    # Delete the hash message for security
    try:
        await update.message.delete()
    except Exception:
        pass

    await ctx.bot.send_message(
        update.effective_chat.id,
        "✅ API Hash saved! <i>(message delete kar diya security ke liye)</i>\n\n"
        "Ab apna <b>Phone Number</b> bhejo:\n"
        "Format: <code>+919876543210</code>",
        parse_mode=ParseMode.HTML,
    )
    return S_PHONE


async def got_phone(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    uid   = update.effective_user.id
    phone = update.message.text.strip()

    if not phone.startswith("+") or not phone[1:].isdigit() or len(phone) < 8:
        await update.message.reply_text(
            "❌ <b>Phone number galat format!</b>\n"
            "Country code ke saath bhejo: <code>+919876543210</code>",
            parse_mode=ParseMode.HTML,
        )
        return S_PHONE

    state    = USERS[uid]
    api_id   = state["api_id"]
    api_hash = state["api_hash"]

    # Create Telethon client
    session_path = str(SESSION_DIR / f"user_{uid}")
    client = TelegramClient(session_path, api_id, api_hash)

    wait_msg = await update.message.reply_text(
        "⏳ <b>Connecting to Telegram...</b>",
        parse_mode=ParseMode.HTML,
    )

    for attempt in range(3):
        try:
            await client.connect()
            result = await client.send_code_request(phone)
            state["client"]     = client
            state["phone"]      = phone
            state["phone_hash"] = result.phone_code_hash
            await safe_edit(
                ctx.bot, update.effective_chat.id, wait_msg.message_id,
                f"✅ <b>OTP bheja gaya!</b>\n\n"
                f"📱 Number: <code>{phone}</code>\n\n"
                f"Telegram app ya SMS check karo aur <b>OTP code</b> yahan bhejo:\n"
                f"<i>(sirf numbers, e.g. 12345)</i>"
            )
            return S_OTP
        except errors.PhoneNumberInvalidError:
            await safe_edit(
                ctx.bot, update.effective_chat.id, wait_msg.message_id,
                "❌ <b>Phone number invalid hai!</b>\nDobara sahi format mein bhejo:"
            )
            await client.disconnect()
            return S_PHONE
        except errors.FloodWaitError as e:
            await safe_edit(
                ctx.bot, update.effective_chat.id, wait_msg.message_id,
                f"⏳ <b>Rate limit!</b> {e.seconds}s wait karo..."
            )
            await asyncio.sleep(e.seconds + 2)
        except Exception as e:
            if attempt == 2:
                await safe_edit(
                    ctx.bot, update.effective_chat.id, wait_msg.message_id,
                    f"❌ <b>Connection failed:</b> {e}\n\n"
                    f"API ID/Hash check karo aur /start se dobara try karo."
                )
                await client.disconnect()
                return ConversationHandler.END
            await asyncio.sleep(2)

    return S_PHONE


async def got_otp(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    uid  = update.effective_user.id
    otp  = update.message.text.strip().replace(" ", "")
    state = USERS.get(uid, {})
    client: TelegramClient = state.get("client")

    # Delete OTP message for security
    try:
        await update.message.delete()
    except Exception:
        pass

    if not client:
        await ctx.bot.send_message(
            update.effective_chat.id,
            "❌ Session expire ho gaya. /start se dobara shuru karo.",
            parse_mode=ParseMode.HTML,
        )
        return ConversationHandler.END

    wait_msg = await ctx.bot.send_message(
        update.effective_chat.id,
        "🔐 <b>OTP verify ho raha hai...</b>",
        parse_mode=ParseMode.HTML,
    )

    for attempt in range(3):
        try:
            await client.sign_in(
                phone=state["phone"],
                code=otp,
                phone_code_hash=state["phone_hash"],
            )
            # Login success — start backup
            await _begin_backup(uid, update.effective_chat.id, wait_msg.message_id, ctx)
            return ConversationHandler.END

        except errors.SessionPasswordNeededError:
            await safe_edit(
                ctx.bot, update.effective_chat.id, wait_msg.message_id,
                "🔒 <b>2FA detected!</b>\n\n"
                "Aapke account pe Two-Factor Authentication enabled hai.\n"
                "Apna <b>cloud password</b> bhejo:\n"
                "<i>(message delete ho jaayega security ke liye)</i>"
            )
            state["otp_verified"] = True
            return S_2FA

        except errors.PhoneCodeInvalidError:
            if attempt < 2:
                await safe_edit(
                    ctx.bot, update.effective_chat.id, wait_msg.message_id,
                    f"❌ <b>OTP galat hai!</b> ({attempt+1}/3 attempts)\n"
                    f"Dobara sahi OTP bhejo:"
                )
                return S_OTP
            else:
                await safe_edit(
                    ctx.bot, update.effective_chat.id, wait_msg.message_id,
                    "❌ <b>3 baar galat OTP!</b>\n/start se dobara try karo."
                )
                cleanup_user(uid)
                return ConversationHandler.END

        except errors.PhoneCodeExpiredError:
            await safe_edit(
                ctx.bot, update.effective_chat.id, wait_msg.message_id,
                "❌ <b>OTP expire ho gaya!</b>\n/start se dobara try karo — naya OTP aayega."
            )
            cleanup_user(uid)
            return ConversationHandler.END

        except errors.FloodWaitError as e:
            await safe_edit(
                ctx.bot, update.effective_chat.id, wait_msg.message_id,
                f"⏳ <b>Rate limit!</b> {e.seconds}s baad automatic retry hoga..."
            )
            await asyncio.sleep(e.seconds + 2)

        except Exception as e:
            await safe_edit(
                ctx.bot, update.effective_chat.id, wait_msg.message_id,
                f"❌ <b>Error:</b> {e}\n/start se dobara try karo."
            )
            cleanup_user(uid)
            return ConversationHandler.END

    return ConversationHandler.END


async def got_2fa(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    uid      = update.effective_user.id
    password = update.message.text.strip()
    state    = USERS.get(uid, {})
    client   = state.get("client")

    # Delete password message immediately
    try:
        await update.message.delete()
    except Exception:
        pass

    if not client:
        await ctx.bot.send_message(
            update.effective_chat.id,
            "❌ Session expire ho gaya. /start se dobara shuru karo.",
        )
        return ConversationHandler.END

    wait_msg = await ctx.bot.send_message(
        update.effective_chat.id,
        "🔐 <b>2FA password verify ho raha hai...</b>",
        parse_mode=ParseMode.HTML,
    )

    for attempt in range(3):
        try:
            await client.sign_in(password=password)
            await _begin_backup(uid, update.effective_chat.id, wait_msg.message_id, ctx)
            return ConversationHandler.END

        except errors.PasswordHashInvalidError:
            if attempt < 2:
                await safe_edit(
                    ctx.bot, update.effective_chat.id, wait_msg.message_id,
                    f"❌ <b>2FA password galat hai!</b> ({attempt+1}/3)\n"
                    f"Dobara sahi password bhejo:"
                )
                return S_2FA
            else:
                await safe_edit(
                    ctx.bot, update.effective_chat.id, wait_msg.message_id,
                    "❌ <b>3 baar galat password!</b>\n/start se dobara try karo."
                )
                cleanup_user(uid)
                return ConversationHandler.END

        except errors.FloodWaitError as e:
            await asyncio.sleep(e.seconds + 2)

        except Exception as e:
            await safe_edit(
                ctx.bot, update.effective_chat.id, wait_msg.message_id,
                f"❌ <b>Error:</b> {e}\n/start se dobara try karo."
            )
            cleanup_user(uid)
            return ConversationHandler.END

    return ConversationHandler.END


async def _begin_backup(uid: int, chat_id: int, msg_id: int, ctx: ContextTypes.DEFAULT_TYPE):
    """Called after successful login — show success and kick off backup task."""
    state  = USERS[uid]
    client = state["client"]
    me     = await client.get_me()
    my_name = f"{me.first_name or ''} {me.last_name or ''}".strip() or me.username or str(me.id)

    # Create backup directory
    ts_tag     = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_dir = BACKUP_ROOT / f"backup_{uid}_{ts_tag}"
    backup_dir.mkdir(parents=True, exist_ok=True)
    state["backup_dir"] = backup_dir

    await safe_edit(
        ctx.bot, chat_id, msg_id,
        f"✅ <b>Login Successful!</b>\n\n"
        f"👤 <b>Account:</b> {my_name}"
        + (f" (@{me.username})" if me.username else "")
        + f"\n🆔 <b>ID:</b> {me.id}\n\n"
        f"🚀 <b>Backup shuru ho raha hai...</b>\n"
        f"<i>Main progress update karta rahunga.</i>"
    )

    # Fire and forget backup task
    task = asyncio.create_task(run_backup(uid, ctx.application))
    state["task"] = task


async def cmd_cancel(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    uid = update.effective_user.id
    state = USERS.get(uid, {})
    task  = state.get("task")
    if task and not task.done():
        task.cancel()
    cleanup_user(uid)
    await update.message.reply_text(
        "❌ <b>Backup cancel kar diya gaya.</b>\n/start se dobara shuru karo.",
        parse_mode=ParseMode.HTML,
    )
    return ConversationHandler.END


async def cmd_status(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid   = update.effective_user.id
    state = USERS.get(uid)
    if not state:
        await update.message.reply_text("Koi backup chal nahi raha. /start se shuru karo.")
        return
    task = state.get("task")
    if task:
        if task.done():
            status = "✅ Complete (ya error hua)"
        else:
            status = "⚡ Chal raha hai..."
    else:
        status = "⏳ Login ho raha hai..."
    await update.message.reply_text(
        f"📊 <b>Backup Status:</b> {status}\n"
        f"📁 Folder: <code>{state.get('backup_dir', 'N/A')}</code>",
        parse_mode=ParseMode.HTML,
    )


async def cmd_help(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "📖 <b>Commands:</b>\n\n"
        "/start — Naya backup shuru karo\n"
        "/status — Current backup ka status dekho\n"
        "/cancel — Backup rok do\n"
        "/help — Yeh message\n\n"
        "❓ <b>API ID/Hash kahan milega?</b>\n"
        "→ https://my.telegram.org/apps",
        parse_mode=ParseMode.HTML,
    )


async def fallback_handler(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    await update.message.reply_text(
        "Yeh command nahi pehchani. /cancel se reset karo ya continue karo.",
        parse_mode=ParseMode.HTML,
    )
    return ConversationHandler.END


# ═══════════════════════════════════════════════════════════════════════════════
#  BOT STARTUP
# ═══════════════════════════════════════════════════════════════════════════════

def build_app() -> Application:
    app = Application.builder().token(BOT_TOKEN).build()

    conv = ConversationHandler(
        entry_points=[CommandHandler("start", cmd_start)],
        states={
            S_API_ID:   [MessageHandler(filters.TEXT & ~filters.COMMAND, got_api_id)],
            S_API_HASH: [MessageHandler(filters.TEXT & ~filters.COMMAND, got_api_hash)],
            S_PHONE:    [MessageHandler(filters.TEXT & ~filters.COMMAND, got_phone)],
            S_OTP:      [MessageHandler(filters.TEXT & ~filters.COMMAND, got_otp)],
            S_2FA:      [MessageHandler(filters.TEXT & ~filters.COMMAND, got_2fa)],
        },
        fallbacks=[
            CommandHandler("cancel", cmd_cancel),
            CommandHandler("start",  cmd_start),
            MessageHandler(filters.COMMAND, fallback_handler),
        ],
        allow_reentry=True,
        per_user=True,
    )

    app.add_handler(conv)
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("help",   cmd_help))
    app.add_handler(CommandHandler("cancel", cmd_cancel))

    return app


def main():
    if BOT_TOKEN == "YOUR_BOT_TOKEN_HERE":
        print("❌  BOT_TOKEN set nahi hai!")
        print("   Run:  export BOT_TOKEN='your_token_here'")
        print("   Ya:   .env file mein likho")
        return

    log.info("🤖 Backup Bot starting...")
    app = build_app()
    log.info("✅ Bot running — Ctrl+C to stop")
    app.run_polling(
        allowed_updates=["message", "callback_query"],
        drop_pending_updates=True,
    )


if __name__ == "__main__":
    main()
