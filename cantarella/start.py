import asyncio
import datetime
import os
import random
import shutil
import time
from collections import deque

from pyrogram import Client, enums, filters
from pyrogram.errors import (
    AuthKeyUnregistered,
    FloodWait,
    UserDeactivated,
    UserDeactivatedBan,
)
from pyrogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    Message,
)

from cantarella.batch_runtime import BatchCoordinator
from cantarella.caption_presets import apply_caption_preset
from config import API_HASH, API_ID, LOG_CHANNEL
from database.db import db
from logger import LOGGER

logger = LOGGER(__name__)
COORDINATOR = BatchCoordinator(max_concurrent=1)
if not hasattr(COORDINATOR, "io_sem"):
    COORDINATOR.io_sem = asyncio.Semaphore(1)
if not hasattr(COORDINATOR, "register_task"):
    COORDINATOR.register_task = lambda uid, task: COORDINATOR.acquire(uid, f"task:{id(task)}")
if not hasattr(COORDINATOR, "release_task"):
    COORDINATOR.release_task = lambda uid: COORDINATOR.release(uid)

SUBSCRIPTION = os.environ.get("SUBSCRIPTION", "https://graph.org/file/242b7f1b52743938d81f1.jpg")
START_IMAGE_FALLBACK = os.environ.get("START_IMAGE_FALLBACK", "https://i.postimg.cc/kX9tjGXP/16.png")
FREE_LIMIT_SIZE = 2 * 1024 * 1024 * 1024
MAX_BATCH_RANGE = int(os.environ.get("MAX_BATCH_RANGE", "50"))
MAX_CONSECUTIVE_MISSES = 5
BLOCKED_EXTENSIONS = {".exe", ".bat", ".cmd", ".scr", ".msi", ".apk", ".sh"}
UPI_ID = os.environ.get("UPI_ID", "your_upi@oksbi")
QR_CODE = os.environ.get("QR_CODE", "https://graph.org/file/242b7f1b52743938d81f1.jpg")
REACTIONS = [
    "👍", "❤️", "🔥", "🥰", "👏", "😁", "🤔", "🤯", "😱", "🤬",
    "😢", "🎉", "🤩", "🤮", "💩", "🙏", "👌", "🕊", "🤡", "🥱",
    "🥴", "😍", "🐳", "❤️‍🔥", "🌚", "🌭", "💯", "🤣", "⚡", "🍌",
    "🏆", "💔", "🤨", "😐", "🍓", "🍾", "💋", "🖕", "😈", "😴",
    "😭", "🤓", "👻", "👨‍💻", "👀", "🎃", "🙈", "😇", "😨", "🤝",
    "✍", "🤗", "🫡", "🎅", "🎄", "☃", "💅", "🤪", "🗿", "🆒",
    "💘", "🙉", "🦄", "😘", "💊", "🙊", "😎", "👾", "🤷‍♂️", "🤷‍♀️",
    "😡",
]

dev_text = "👨‍💻 Owner:\n• @urr_sanji"
channels_text = "📢 Channel:\n• @urr_sanji\n\nStay updated for new features!"


def _resolve_log_channel():
    if not LOG_CHANNEL:
        return None
    try:
        return int(LOG_CHANNEL)
    except (TypeError, ValueError):
        return LOG_CHANNEL


class batch_temp(object):
    IS_BATCH = {}
    ACTIVE_TASKS = {}
    PACING = {"min_delay": 10.0, "max_delay": 15.0}
    FLOOD_STATS = {"hits": 0, "last_wait": 0.0}
    LOG_MODE = "header+copy"
    RECENT_KEYS = deque(maxlen=500)
    LAST_BATCH = {
        "user_id": None,
        "fetched": 0,
        "copied": 0,
        "skipped": 0,
        "reason": "none",
    }


def _seen_recently(key: tuple) -> bool:
    if key in batch_temp.RECENT_KEYS:
        return True
    batch_temp.RECENT_KEYS.append(key)
    return False


async def apply_text_filters(user_id: int, text: str, meta: dict[str, str] | None = None) -> str:
    if not text:
        return ""
    out = text
    try:
        del_words = await db.get_delete_words(user_id) or []
        for w in del_words:
            if w:
                out = out.replace(w, "")
        repl_words = await db.get_replace_words(user_id) or {}
        word_pairs = [(k, str(v)) for k, v in repl_words.items() if k]
        out = apply_caption_preset(
            out,
            meta=meta or {"chat_title": "", "msg_id": "", "date": "", "ext": ""},
            strip_handles=False,
            strip_links=False,
            word_replacements=word_pairs,
        )
    except Exception:
        pass
    return out.strip()


def parse_tme_range(text: str):
    parts = text.strip().split("/")
    if len(parts) < 5 or "https://t.me/" not in text:
        return None
    tail = parts[-1].split("?")[0]
    rng = tail.split("-")
    from_id = int(rng[0].strip())
    to_id = int(rng[1].strip()) if len(rng) > 1 else from_id
    if to_id < from_id:
        from_id, to_id = to_id, from_id
    is_private = "https://t.me/c/" in text
    is_batch = "https://t.me/b/" in text
    if is_private:
        chat_target = int("-100" + parts[4])
        mode = "private"
    elif is_batch:
        chat_target = parts[4]
        mode = "batch"
    else:
        chat_target = parts[3]
        mode = "public"
    return mode, chat_target, from_id, to_id


_MEDIA_LOG_FILTER = (
    filters.private
    & ~filters.service
    & (
        filters.document
        | filters.video
        | filters.audio
        | filters.photo
        | filters.animation
        | filters.voice
        | filters.video_note
    )
)


@Client.on_message(_MEDIA_LOG_FILTER, group=2)
async def auto_log_user_upload(client: Client, message: Message):
    target_log = _resolve_log_channel()
    if not target_log or not message.from_user:
        return
    mode = batch_temp.LOG_MODE
    user = message.from_user
    group_tag = f" | Album <code>{message.media_group_id}</code>" if message.media_group_id else ""
    header = (
        "<b>📤 User Upload Log</b>\n"
        f"• <b>User:</b> {user.mention} (<code>{user.id}</code>)\n"
        f"• <b>Msg ID:</b> <code>{message.id}</code>{group_tag}"
    )
    try:
        if mode == "meta-only":
            await client.send_message(target_log, header, parse_mode=enums.ParseMode.HTML)
        elif mode == "copy-only":
            await client.copy_message(target_log, message.chat.id, message.id)
        else:
            await client.send_message(target_log, header, parse_mode=enums.ParseMode.HTML)
            await client.copy_message(target_log, message.chat.id, message.id)
    except Exception as e:
        logger.warning(f"Auto log copy failed for {user.id}: {e}")


class script(object):
    START_TXT = """<b>👋 Hello {},</b>
<b>🤖 I am <a href=https://t.me/{}>{}</a></b>
<i>Restricted Content Saver Bot.</i>
<blockquote><b>🚀 Status: 🟢 Online</b>
<b>⚡ Mode: Controlled Low-RAM Processing</b>
<b>🛡 Anti-Ban: Paced Session Guard</b></blockquote>
<b>👇 Select an Option Below to Get Started:</b>
"""
    HELP_TXT = """<b>📚 Help & User Guide</b>
<blockquote><b>1️⃣ Public Channels</b></blockquote>
• Send the post link directly (e.g., <code>https://t.me/channel/123</code>).
<blockquote><b>2️⃣ Private / Restricted Channels</b></blockquote>
• Use <code>/login</code> to connect your Telegram account (<code>/session</code> for Vault/Standard toggle).
• Send <code>t.me/c/123...</code> or a batch range like <code>100-105</code> (max 50 per batch).
<blockquote><b>🛑 Free User Limits:</b></blockquote>
• <b>Daily Quota:</b> 10 Files / 24 Hours
• <b>File Size Cap:</b> 2GB Maximum
"""
    ABOUT_TXT = """<b>ℹ️ About This Bot</b>
<blockquote><b>╭────[ 🧩 Technical Stack ]────⍟</b>
<b>├⍟ 🤖 Bot : <a href=https://t.me/urr_sanji>Saver Bot</a></b>
<b>├⍟ 👨‍💻 Owner : <a href=https://t.me/urr_sanji>Aasif Ahmed</a></b>
<b>├⍟ 📚 Library : Pyrofork Async</b>
<b>├⍟ 🗄 Database : MongoDB Atlas</b>
<b>╰───────────────⍟</b></blockquote>
"""
    PREMIUM_TEXT = """<b>💎 Premium Membership Plans</b>
<b>💸 UPI ID:</b> <code>{}</code>
<b>📸 QR Code:</b> <a href='{}'>Scan to Pay</a>
<i>After Payment: Send Screenshot to @urr_sanji for Activation.</i>
"""
    PROGRESS_BAR = """\
<b>⚡ Processing Task...</b>
<blockquote>
<b>Progress: {bar} {percentage:.1f}%</b>
<b>🚀 Speed:</b> <code>{speed}/s</code>
<b>💾 Size:</b> <code>{current} of {total}</code>
<b>⏱ Elapsed:</b> <code>{elapsed}</code>
<b>⏳ ETA:</b> <code>{eta}</code>
</blockquote>
"""
    CAPTION = ""
    LIMIT_REACHED = """<b>🚫 Daily Limit Exceeded</b>
<b>Your 10 free saves for today have been used.</b>
"""
    SIZE_LIMIT = """<b>⚠️ File Size Exceeded</b>
<b>Free tier limited to 2GB per file.</b>
"""


def humanbytes(size):
    if not size:
        return "0B"
    power = 2**10
    n = 0
    Dic_powerN = {0: " ", 1: "K", 2: "M", 3: "G", 4: "T"}
    while size > power:
        size /= power
        n += 1
    return str(round(size, 2)) + " " + Dic_powerN[n] + "B"


def TimeFormatter(milliseconds: int) -> str:
    seconds, milliseconds = divmod(int(milliseconds), 1000)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    days, hours = divmod(hours, 24)
    tmp = (
        ((str(days) + "d, ") if days else "")
        + ((str(hours) + "h, ") if hours else "")
        + ((str(minutes) + "m, ") if minutes else "")
        + ((str(seconds) + "s, ") if seconds else "")
    )
    return tmp[:-2] if tmp else "0s"


class SessionDeadError(Exception):
    pass


def get_message_type(msg):
    if getattr(msg, "document", None):
        return "Document"
    if getattr(msg, "video", None):
        return "Video"
    if getattr(msg, "photo", None):
        return "Photo"
    if getattr(msg, "audio", None):
        return "Audio"
    if getattr(msg, "text", None):
        return "Text"
    return None


def _get_media_size(msg, msg_type: str) -> int:
    if msg_type == "Document" and msg.document:
        return int(msg.document.file_size or 0)
    if msg_type == "Video" and msg.video:
        return int(msg.video.file_size or 0)
    if msg_type == "Audio" and msg.audio:
        return int(msg.audio.file_size or 0)
    return 0


def _is_blocked_file(msg, msg_type: str) -> bool:
    if msg_type != "Document" or not msg.document or not msg.document.file_name:
        return False
    return os.path.splitext(msg.document.file_name.lower())[1] in BLOCKED_EXTENSIONS


def _safe_remove(path: str):
    try:
        if path and os.path.exists(path):
            os.remove(path)
    except OSError:
        pass


def _safe_rmtree(path: str):
    try:
        if path and os.path.isdir(path):
            shutil.rmtree(path, ignore_errors=True)
    except OSError:
        pass


async def downstatus(client, statusfile, message, chat):
    while not os.path.exists(statusfile):
        await asyncio.sleep(3)
    while os.path.exists(statusfile):
        try:
            with open(statusfile, "r", encoding="utf-8") as downread:
                txt = downread.read()
            await client.edit_message_text(chat, message.id, f"{txt}")
            await asyncio.sleep(5)
        except asyncio.CancelledError:
            break
        except Exception:
            await asyncio.sleep(5)


async def upstatus(client, statusfile, message, chat):
    while not os.path.exists(statusfile):
        await asyncio.sleep(3)
    while os.path.exists(statusfile):
        try:
            with open(statusfile, "r", encoding="utf-8") as upread:
                txt = upread.read()
            await client.edit_message_text(chat, message.id, f"{txt}")
            await asyncio.sleep(5)
        except asyncio.CancelledError:
            break
        except Exception:
            await asyncio.sleep(5)


def progress(current, total, message, type):
    if batch_temp.IS_BATCH.get(message.from_user.id):
        raise Exception("Cancelled")
    if not hasattr(progress, "cache"):
        progress.cache = {}
    if not hasattr(progress, "start_time"):
        progress.start_time = {}

    now = time.time()
    task_id = f"{message.id}{type}"
    last_time = progress.cache.get(task_id, 0)
    if task_id not in progress.start_time:
        progress.start_time[task_id] = now

    if (now - last_time) > 5 or current == total:
        try:
            percentage = current * 100 / total if total else 0
            elapsed = now - progress.start_time[task_id]
            speed = current / elapsed if elapsed > 0 else 0
            eta = (total - current) / speed if speed > 0 else 0
            filled_length = int(percentage / 5)
            bar = "█" * filled_length + " " * (20 - filled_length)
            status = script.PROGRESS_BAR.format(
                bar=bar,
                percentage=percentage,
                current=humanbytes(current),
                total=humanbytes(total),
                speed=humanbytes(speed),
                elapsed=TimeFormatter(elapsed * 1000),
                eta=TimeFormatter(eta * 1000),
            )
            with open(f"{message.id}{type}status.txt", "w", encoding="utf-8") as fileup:
                fileup.write(status)
            progress.cache[task_id] = now
            if current == total:
                progress.start_time.pop(task_id, None)
                progress.cache.pop(task_id, None)
        except Exception:
            pass


async def _forward_to_dump(client: Client, user_id: int, sent_msg: Message | None):
    if not sent_msg:
        return
    dump_chat = await db.get_dump_chat(user_id)
    if not dump_chat:
        return
    try:
        await sent_msg.copy(chat_id=int(dump_chat))
    except Exception as e:
        logger.warning(f"Dump chat copy failed for user {user_id} -> {dump_chat}: {e}")


async def _safe_fetch_message(acc: Client, user_id: int, chat_target, msgid: int):
    for _ in range(3):
        try:
            return await acc.get_messages(chat_target, msgid)
        except FloodWait as e:
            wait_s = float(getattr(e, "value", 30)) + random.uniform(5.0, 15.0)
            batch_temp.FLOOD_STATS["hits"] += 1
            batch_temp.FLOOD_STATS["last_wait"] = round(wait_s, 1)
            if batch_temp.PACING["max_delay"] < 20.0:
                batch_temp.PACING["min_delay"] = 15.0
                batch_temp.PACING["max_delay"] = 25.0
            await asyncio.sleep(wait_s)
        except (AuthKeyUnregistered, UserDeactivated, UserDeactivatedBan) as e:
            await db.quarantine_session(user_id, e)
            raise SessionDeadError(str(e)) from e
        except Exception as e:
            logger.error(f"Error fetching message {chat_target}/{msgid}: {e}")
            await asyncio.sleep(random.uniform(3.0, 7.0))
    return None


@Client.on_message(filters.command(["start"]))
async def send_start(client: Client, message: Message):
    if not await db.is_user_exist(message.from_user.id):
        await db.add_user(message.from_user.id, message.from_user.first_name)
    try:
        await message.react(emoji=random.choice(REACTIONS), big=True)
    except Exception:
        pass
    buttons = [
        [
            InlineKeyboardButton("💎 Buy Premium", callback_data="buy_premium"),
            InlineKeyboardButton("🆘 Help & Guide", callback_data="help_btn"),
        ],
        [
            InlineKeyboardButton("⚙️ Settings Panel", callback_data="settings_btn"),
            InlineKeyboardButton("ℹ️ About Bot", callback_data="about_btn"),
        ],
        [
            InlineKeyboardButton("📢 Channels", callback_data="channels_info"),
            InlineKeyboardButton("👨‍💻 Owner", callback_data="dev_info"),
        ],
    ]
    bot = await client.get_me()
    await client.send_photo(
        chat_id=message.chat.id,
        photo=START_IMAGE_FALLBACK,
        caption=script.START_TXT.format(message.from_user.mention, bot.username, bot.first_name),
        reply_markup=InlineKeyboardMarkup(buttons),
        reply_to_message_id=message.id,
        parse_mode=enums.ParseMode.HTML,
    )


@Client.on_message(filters.command(["help"]))
async def send_help(client: Client, message: Message):
    buttons = [[InlineKeyboardButton("❌ Close Menu", callback_data="close_btn")]]
    await client.send_message(
        message.chat.id,
        script.HELP_TXT,
        reply_markup=InlineKeyboardMarkup(buttons),
        parse_mode=enums.ParseMode.HTML,
    )


@Client.on_message(filters.command(["plan", "myplan", "premium"]))
async def send_plan(client: Client, message: Message):
    buttons = [
        [InlineKeyboardButton("📸 Send Payment Proof", url="https://t.me/urr_sanji")],
        [InlineKeyboardButton("❌ Close Menu", callback_data="close_btn")],
    ]
    await client.send_photo(
        message.chat.id,
        SUBSCRIPTION,
        caption=script.PREMIUM_TEXT.format(UPI_ID, QR_CODE),
        reply_markup=InlineKeyboardMarkup(buttons),
        parse_mode=enums.ParseMode.HTML,
    )


@Client.on_message(filters.command(["cancel"]))
async def send_cancel(client: Client, message: Message):
    uid = message.from_user.id
    batch_temp.IS_BATCH[uid] = True
    task = batch_temp.ACTIVE_TASKS.get(uid)
    if task and not task.done():
        task.cancel()
    COORDINATOR.release_task(uid)
    await message.reply_text("❌ Batch Process Cancelled Successfully.")


async def settings_panel(client, callback_query):
    user_id = callback_query.from_user.id
    is_premium = await db.check_premium(user_id)
    meta = await db.get_session_meta(user_id)
    badge = "💎 Premium Member" if is_premium else "👤 Standard User"
    vault_lbl = "Vault ON" if meta["encrypt_session"] else "Standard"
    buttons = InlineKeyboardMarkup([
        [InlineKeyboardButton("📜 Command List", callback_data="cmd_list_btn")],
        [InlineKeyboardButton("📊 Usage Stats", callback_data="user_stats_btn")],
        [InlineKeyboardButton("🗑 Dump Chat Settings", callback_data="dump_chat_btn")],
        [InlineKeyboardButton("🖼 Manage Thumbnail", callback_data="thumb_btn")],
        [InlineKeyboardButton("📝 Edit Caption", callback_data="caption_btn")],
        [InlineKeyboardButton("⬅️ Return to Home", callback_data="start_btn")],
    ])
    text = (
        f"<b>⚙️ Settings Dashboard</b>\n\n"
        f"<b>Account Status:</b> {badge}\n"
        f"<b>Session Mode:</b> <code>{vault_lbl}</code>\n"
        f"<b>User ID:</b> <code>{user_id}</code>"
    )
    await callback_query.edit_message_caption(
        caption=text,
        reply_markup=buttons,
        parse_mode=enums.ParseMode.HTML,
    )


@Client.on_message(filters.text & filters.private & ~filters.regex("^/"))
async def save(client: Client, message: Message):
    if "https://t.me/" not in message.text:
        return
    user_id = message.from_user.id
    if await db.is_banned(user_id):
        return

    parsed = parse_tme_range(message.text)
    if not parsed:
        return
    mode, chat_target, fromID, toID = parsed

    if (toID - fromID + 1) > MAX_BATCH_RANGE:
        return await message.reply_text(
            f"<b>⚠️ Batch Range Capped</b>\nMaximum <code>{MAX_BATCH_RANGE}</code> messages per request.",
            parse_mode=enums.ParseMode.HTML,
        )

    if await db.check_limit(user_id):
        btn = InlineKeyboardMarkup([[InlineKeyboardButton("💎 Upgrade to Premium", callback_data="buy_premium")]])
        return await message.reply_photo(
            SUBSCRIPTION,
            caption=script.LIMIT_REACHED,
            reply_markup=btn,
            parse_mode=enums.ParseMode.HTML,
        )

    COORDINATOR.sweep_stale()
    if batch_temp.IS_BATCH.get(user_id) is False or user_id in COORDINATOR.slots:
        return await message.reply_text(
            "<b>⚠️ A Task is Currently Processing.</b>",
            parse_mode=enums.ParseMode.HTML,
        )

    current_task = asyncio.current_task()
    batch_temp.IS_BATCH[user_id] = False
    batch_temp.ACTIVE_TASKS[user_id] = current_task
    if current_task:
        COORDINATOR.register_task(user_id, current_task)

    stats = {"user_id": user_id, "fetched": 0, "copied": 0, "skipped": 0, "reason": "completed"}
    acc = None
    consecutive_misses = 0
    try:
        msg_ids = list(range(fromID, toID + 1))
        for idx, msgid in enumerate(msg_ids):
            if batch_temp.IS_BATCH.get(user_id):
                stats["reason"] = "cancelled"
                break

            if _seen_recently((user_id, str(chat_target), msgid)):
                stats["skipped"] += 1
                continue

            if mode == "public":
                try:
                    async with COORDINATOR.io_sem:
                        copied = await client.copy_message(
                            message.chat.id,
                            chat_target,
                            msgid,
                            reply_to_message_id=message.id,
                        )
                    stats["fetched"] += 1
                    stats["copied"] += 1
                    consecutive_misses = 0
                    await db.add_traffic(user_id)
                    await db.save_batch_checkpoint(user_id, chat_target, msgid)
                    await _forward_to_dump(client, user_id, copied)
                    if idx < len(msg_ids) - 1:
                        await asyncio.sleep(
                            random.uniform(
                                batch_temp.PACING["min_delay"],
                                batch_temp.PACING["max_delay"],
                            )
                        )
                    continue
                except Exception:
                    pass

            if acc is None:
                meta = await db.get_session_meta(user_id)
                if meta["quarantined"]:
                    stats["reason"] = "quarantined"
                    await message.reply_text(
                        "<b>⚠️ Session Quarantined</b>\nUse /session or ask admin to unquarantine.",
                        parse_mode=enums.ParseMode.HTML,
                    )
                    return
                user_data = await db.get_session(user_id)
                if not user_data:
                    stats["reason"] = "no_session"
                    await message.reply(
                        "<b>🔒 Authentication Required</b>\nUse /login.",
                        parse_mode=enums.ParseMode.HTML,
                    )
                    return
                acc = Client(
                    name=f"saverestricted_{user_id}",
                    session_string=user_data,
                    api_hash=API_HASH,
                    api_id=API_ID,
                    in_memory=True,
                    workers=2,
                    max_concurrent_transmissions=1,
                    sleep_threshold=60,
                )
                try:
                    await acc.connect()
                except Exception as e:
                    await db.quarantine_session(user_id, e)
                    stats["reason"] = "auth_failed"
                    await message.reply(
                        f"<b>❌ Authentication Failed</b>\n<code>{e}</code>",
                        parse_mode=enums.ParseMode.HTML,
                    )
                    return

            outcome = await handle_restricted_content(client, acc, message, chat_target, msgid)
            if outcome == "copied":
                stats["fetched"] += 1
                stats["copied"] += 1
                consecutive_misses = 0
                await db.save_batch_checkpoint(user_id, chat_target, msgid)
            elif outcome == "skipped":
                stats["fetched"] += 1
                stats["skipped"] += 1
                consecutive_misses = 0
                await db.save_batch_checkpoint(user_id, chat_target, msgid)
            else:
                consecutive_misses += 1
                await db.save_batch_checkpoint(
                    user_id,
                    chat_target,
                    max(fromID - 1, msgid - 1),
                    failed_msgid=msgid,
                )
                if consecutive_misses >= MAX_CONSECUTIVE_MISSES:
                    stats["reason"] = "circuit_breaker"
                    await message.reply_text(
                        "🛑 Circuit breaker tripped after repeated empty/unavailable items."
                    )
                    break

            if idx < len(msg_ids) - 1:
                await asyncio.sleep(
                    random.uniform(
                        batch_temp.PACING["min_delay"],
                        batch_temp.PACING["max_delay"],
                    )
                )
                if (idx + 1) % 15 == 0:
                    await asyncio.sleep(random.uniform(25.0, 45.0))
    except SessionDeadError:
        stats["reason"] = "session_dead"
        await message.reply_text(
            "<b>❌ Session Quarantined</b>\nUse /session or contact admin before re-logging in.",
            parse_mode=enums.ParseMode.HTML,
        )
    except asyncio.CancelledError:
        stats["reason"] = "cancelled"
        await message.reply_text("🛑 Batch cancelled.")
    finally:
        batch_temp.LAST_BATCH = stats
        batch_temp.IS_BATCH[user_id] = True
        batch_temp.ACTIVE_TASKS.pop(user_id, None)
        COORDINATOR.release_task(user_id)
        if acc is not None:
            try:
                await acc.disconnect()
            except Exception:
                pass


async def handle_restricted_content(client: Client, acc, message: Message, chat_target, msgid) -> str:
    user_id = message.from_user.id
    msg = await _safe_fetch_message(acc, user_id, chat_target, msgid)
    if not msg or msg.empty:
        return "miss"

    msg_type = get_message_type(msg)
    if not msg_type:
        return "miss"
    if _is_blocked_file(msg, msg_type):
        return "skipped"

    file_size = _get_media_size(msg, msg_type)
    if file_size > FREE_LIMIT_SIZE and not await db.check_premium(user_id):
        btn = InlineKeyboardMarkup([[InlineKeyboardButton("💎 Upgrade to Premium", callback_data="buy_premium")]])
        await client.send_message(
            message.chat.id,
            script.SIZE_LIMIT,
            reply_markup=btn,
            parse_mode=enums.ParseMode.HTML,
        )
        return "skipped"

    meta = {
        "chat_title": str(getattr(msg.chat, "title", "") or chat_target),
        "msg_id": str(msgid),
        "date": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d"),
        "ext": os.path.splitext(getattr(getattr(msg, "document", None), "file_name", "") or "")[1],
    }

    if msg_type == "Text":
        try:
            clean_txt = await apply_text_filters(user_id, msg.text or "", meta=meta)
            sent_txt = await client.send_message(
                message.chat.id,
                clean_txt,
                parse_mode=enums.ParseMode.HTML,
            )
            await _forward_to_dump(client, user_id, sent_txt)
        except Exception:
            pass
        return "copied"

    await db.add_traffic(user_id)
    smsg = await client.send_message(
        message.chat.id,
        "<b>⬇️ Starting Download...</b>",
        reply_to_message_id=message.id,
        parse_mode=enums.ParseMode.HTML,
    )

    temp_dir = f"downloads/{message.id}_{msgid}"
    down_status_file = f"{message.id}downstatus.txt"
    up_status_file = f"{message.id}upstatus.txt"
    os.makedirs(temp_dir, exist_ok=True)
    down_task = None
    up_task = None
    sent_msg = None

    try:
        async with COORDINATOR.io_sem:
            down_task = asyncio.create_task(
                downstatus(client, down_status_file, smsg, message.chat.id)
            )
            file = await acc.download_media(
                msg,
                file_name=f"{temp_dir}/",
                progress=progress,
                progress_args=[message, "down"],
            )
            _safe_remove(down_status_file)
            if down_task:
                down_task.cancel()
            if not file:
                return "miss"

            up_task = asyncio.create_task(
                upstatus(client, up_status_file, smsg, message.chat.id)
            )
            ph_path = None
            thumb_id = await db.get_thumbnail(user_id)
            if thumb_id:
                try:
                    ph_path = await client.download_media(
                        thumb_id, file_name=f"{temp_dir}/custom_thumb.jpg"
                    )
                except Exception as e:
                    logger.error(f"Failed to download custom thumb: {e}")

            if not ph_path:
                try:
                    if msg_type == "Video" and msg.video.thumbs:
                        ph_path = await acc.download_media(
                            msg.video.thumbs[0].file_id, file_name=f"{temp_dir}/thumb.jpg"
                        )
                    elif msg_type == "Document" and msg.document.thumbs:
                        ph_path = await acc.download_media(
                            msg.document.thumbs[0].file_id, file_name=f"{temp_dir}/thumb.jpg"
                        )
                except Exception:
                    pass

            filename = os.path.basename(file)
            meta["ext"] = os.path.splitext(filename)[1]
            custom_caption = await db.get_caption(user_id)
            if custom_caption:
                try:
                    final_caption = custom_caption.format(
                        filename=filename, size=humanbytes(file_size)
                    )
                except Exception:
                    final_caption = custom_caption
            else:
                final_caption = msg.caption or ""
            final_caption = await apply_text_filters(user_id, final_caption, meta=meta)

            if msg_type == "Document":
                sent_msg = await client.send_document(
                    message.chat.id,
                    file,
                    thumb=ph_path,
                    caption=final_caption,
                    progress=progress,
                    progress_args=[message, "up"],
                )
            elif msg_type == "Video":
                sent_msg = await client.send_video(
                    message.chat.id,
                    file,
                    duration=msg.video.duration,
                    width=msg.video.width,
                    height=msg.video.height,
                    thumb=ph_path,
                    caption=final_caption,
                    progress=progress,
                    progress_args=[message, "up"],
                )
            elif msg_type == "Audio":
                sent_msg = await client.send_audio(
                    message.chat.id,
                    file,
                    thumb=ph_path,
                    caption=final_caption,
                    progress=progress,
                    progress_args=[message, "up"],
                )
            elif msg_type == "Photo":
                sent_msg = await client.send_photo(
                    message.chat.id,
                    file,
                    caption=final_caption,
                )

        await _forward_to_dump(client, user_id, sent_msg)
        return "copied"
    except Exception as e:
        if batch_temp.IS_BATCH.get(user_id) or "Cancelled" in str(e):
            await smsg.edit("❌ Task Cancelled")
        else:
            await smsg.edit(f"Upload Failed: {e}")
        return "miss"
    finally:
        for t in (down_task, up_task):
            if t and not t.done():
                t.cancel()
        _safe_remove(down_status_file)
        _safe_remove(up_status_file)
        _safe_rmtree(temp_dir)
        try:
            await client.delete_messages(message.chat.id, [smsg.id])
        except Exception:
            pass


@Client.on_callback_query()
async def button_callbacks(client: Client, callback_query: CallbackQuery):
    data = callback_query.data
    message = callback_query.message
    if not message:
        return
    if data == "dev_info":
        await callback_query.answer(text=dev_text, show_alert=True)
    elif data == "channels_info":
        await callback_query.answer(text=channels_text, show_alert=True)
    elif data == "settings_btn":
        await settings_panel(client, callback_query)
    elif data == "buy_premium":
        buttons = [
            [InlineKeyboardButton("📸 Send Payment Proof", url="https://t.me/urr_sanji")],
            [InlineKeyboardButton("⬅️ Back to Home", callback_data="start_btn")],
        ]
        await client.edit_message_media(
            message.chat.id,
            message.id,
            InputMediaPhoto(
                media=SUBSCRIPTION,
                caption=script.PREMIUM_TEXT.format(UPI_ID, QR_CODE),
            ),
            reply_markup=InlineKeyboardMarkup(buttons),
        )
    elif data == "help_btn":
        buttons = [[InlineKeyboardButton("⬅️ Back to Home", callback_data="start_btn")]]
        await client.edit_message_caption(
            message.chat.id,
            message.id,
            caption=script.HELP_TXT,
            reply_markup=InlineKeyboardMarkup(buttons),
            parse_mode=enums.ParseMode.HTML,
        )
    elif data == "about_btn":
        buttons = [[InlineKeyboardButton("⬅️ Back to Home", callback_data="start_btn")]]
        await client.edit_message_caption(
            message.chat.id,
            message.id,
            caption=script.ABOUT_TXT,
            reply_markup=InlineKeyboardMarkup(buttons),
            parse_mode=enums.ParseMode.HTML,
        )
    elif data == "start_btn":
        bot = await client.get_me()
        buttons = [
            [
                InlineKeyboardButton("💎 Buy Premium", callback_data="buy_premium"),
                InlineKeyboardButton("🆘 Help & Guide", callback_data="help_btn"),
            ],
            [
                InlineKeyboardButton("⚙️ Settings Panel", callback_data="settings_btn"),
                InlineKeyboardButton("ℹ️ About Bot", callback_data="about_btn"),
            ],
            [
                InlineKeyboardButton("📢 Channels", callback_data="channels_info"),
                InlineKeyboardButton("👨‍💻 Owner", callback_data="dev_info"),
            ],
        ]
        await client.edit_message_media(
            message.chat.id,
            message.id,
            InputMediaPhoto(
                media=START_IMAGE_FALLBACK,
                caption=script.START_TXT.format(
                    callback_query.from_user.mention, bot.username, bot.first_name
                ),
            ),
            reply_markup=InlineKeyboardMarkup(buttons),
        )
    elif data == "close_btn":
        try:
            await message.delete()
        except Exception:
            pass
    elif data in ["cmd_list_btn", "user_stats_btn", "dump_chat_btn", "thumb_btn", "caption_btn"]:
        pass
    await callback_query.answer()
