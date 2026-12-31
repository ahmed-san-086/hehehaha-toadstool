import os
import asyncio
import random
import time
import shutil
from collections import deque
from pyrogram import Client, filters, enums
from pyrogram.errors import (
    FloodWait,
    AuthKeyUnregistered,
    UserDeactivated,
    UserDeactivatedBan,
)
from pyrogram.types import (
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    Message,
    CallbackQuery,
    InputMediaPhoto,
)
from config import API_ID, API_HASH, LOG_CHANNEL
from database.db import db
from logger import LOGGER

logger = LOGGER(__name__)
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
    LOG_MODE = "header+copy"  # "header+copy" | "copy-only" | "meta-only"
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


async def apply_text_filters(user_id: int, text: str) -> str:
    if not text:
        return ""
    out = text
    try:
        del_words = await db.get_delete_words(user_id) or []
        for w in del_words:
            if w:
                out = out.replace(w, "")
        repl_words = await db.get_replace_words(user_id) or {}
        for old, new in repl_words.items():
            if old:
                out = out.replace(old, str(new))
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
            await client.copy_message(
                chat_id=target_log,
                from_chat_id=message.chat.id,
                message_id=message.id,
            )
        else:
            await client.send_message(target_log, header, parse_mode=enums.ParseMode.HTML)
            await client.copy_message(
                chat_id=target_log,
                from_chat_id=message.chat.id,
                message_id=message.id,
            )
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
• Use <code>/login</code> to connect your Telegram account.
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
    ext = os.path.splitext(msg.document.file_name.lower())[1]
    return ext in BLOCKED_EXTENSIONS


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


async def _safe_fetch_message(acc: Client, chat_target, msgid: int):
    for _ in range(3):
        try:
            return await acc.get_messages(chat_target, msgid)
        except FloodWait as e:
            wait_s = float(getattr(e, "value", 30)) + random.uniform(5.0, 15.0)
            batch_temp.FLOOD_STATS["hits"] += 1
            batch_temp.FLOOD_STATS["last_wait"] = round(wait_s, 1)
            logger.warning(f"FloodWait {e.value}s on {chat_target}/{msgid}; backing off {wait_s:.1f}s")
            if batch_temp.PACING["max_delay"] < 20.0:
                batch_temp.PACING["min_delay"] = 15.0
                batch_temp.PACING["max_delay"] = 25.0
            await asyncio.sleep(wait_s)
        except (AuthKeyUnregistered, UserDeactivated, UserDeactivatedBan) as e:
            logger.error(f"Session dead ({type(e).__name__}): {e}")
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
        chat_id=message.chat.id,
        text=script.HELP_TXT,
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
        chat_id=message.chat.id,
        photo=SUBSCRIPTION,
        caption=script.PREMIUM_TEXT.format(UPI_ID, QR_CODE),
        reply_markup=InlineKeyboardMarkup(buttons),
        parse_mode=enums.ParseMode.HTML,
    )


@Client.on_message(filters.command(["cancel"]))
async def send_cancel(client: Client, message: Message):
    batch_temp.IS_BATCH[message.from_user.id] = True
    task = batch_temp.ACTIVE_TASKS.get(message.from_user.id)
    if task and not task.done():
        task.cancel()
    await message.reply_text("❌ Batch Process Cancelled Successfully.")


async def settings_panel(client, callback_query):
    user_id = callback_query.from_user.id
    is_premium = await db.check_premium(user_id)
    badge = "💎 Premium Member" if is_premium else "👤 Standard User"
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
        f"<b>User ID:</b> <code>{user_id}</code>\n\n"
        f"<i>Customize and manage your bot preferences below:</i>"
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

    if hasattr(db, "is_banned") and await db.is_banned(user_id):
        return

    parsed = parse_tme_range(message.text)
    if not parsed:
        return
    mode, chat_target, fromID, toID = parsed

    if (toID - fromID + 1) > MAX_BATCH_RANGE:
        return await message.reply_text(
            f"<b>⚠️ Batch Range Capped</b>\nMaximum <code>{MAX_BATCH_RANGE}</code> messages per request to protect your session.",
            parse_mode=enums.ParseMode.HTML,
        )

    if await db.check_limit(user_id):
        btn = InlineKeyboardMarkup([[InlineKeyboardButton("💎 Upgrade to Premium", callback_data="buy_premium")]])
        return await message.reply_photo(
            photo=SUBSCRIPTION,
            caption=script.LIMIT_REACHED,
            reply_markup=btn,
            parse_mode=enums.ParseMode.HTML,
        )

    if batch_temp.IS_BATCH.get(user_id) is False:
        return await message.reply_text(
            "<b>⚠️ A Task is Currently Processing.</b>\n<i>Please wait for completion or use /cancel to stop.</i>",
            parse_mode=enums.ParseMode.HTML,
        )

    batch_temp.IS_BATCH[user_id] = False
    batch_temp.ACTIVE_TASKS[user_id] = asyncio.current_task()
    stats = {"user_id": user_id, "fetched": 0, "copied": 0, "skipped": 0, "reason": "completed"}

    acc = None
    consecutive_misses = 0
    try:
        msg_ids = list(range(fromID, toID + 1))
        for idx, msgid in enumerate(msg_ids):
            if batch_temp.IS_BATCH.get(user_id):
                stats["reason"] = "cancelled"
                break

            dedup_key = (user_id, str(chat_target), msgid)
            if _seen_recently(dedup_key):
                stats["skipped"] += 1
                continue

            if mode == "public":
                try:
                    copied = await client.copy_message(
                        chat_id=message.chat.id,
                        from_chat_id=chat_target,
                        message_id=msgid,
                        reply_to_message_id=message.id,
                    )
                    stats["fetched"] += 1
                    stats["copied"] += 1
                    consecutive_misses = 0
                    await db.add_traffic(user_id)
                    await _forward_to_dump(client, user_id, copied)
                    if idx < len(msg_ids) - 1:
                        await asyncio.sleep(random.uniform(
                            batch_temp.PACING["min_delay"],
                            batch_temp.PACING["max_delay"],
                        ))
                    continue
                except Exception:
                    pass

            if acc is None:
                user_data = await db.get_session(user_id)
                if user_data is None:
                    stats["reason"] = "no_session"
                    await message.reply(
                        "<b>🔒 Authentication Required</b>\n\n"
                        "<i>Use /login to securely authorize your account.</i>",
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
            elif outcome == "skipped":
                stats["fetched"] += 1
                stats["skipped"] += 1
                consecutive_misses = 0
            else:
                consecutive_misses += 1
                if consecutive_misses >= MAX_CONSECUTIVE_MISSES:
                    stats["reason"] = "circuit_breaker"
                    await message.reply_text("🛑 Circuit breaker tripped after repeated empty/unavailable items.")
                    break

            if idx < len(msg_ids) - 1:
                await asyncio.sleep(random.uniform(
                    batch_temp.PACING["min_delay"],
                    batch_temp.PACING["max_delay"],
                ))
                if (idx + 1) % 15 == 0:
                    await asyncio.sleep(random.uniform(25.0, 45.0))
    except SessionDeadError:
        stats["reason"] = "session_dead"
        await message.reply_text(
            "<b>❌ Session Revoked / Deactivated</b>\nPlease run <code>/logout</code> and <code>/login</code> with a fresh session.",
            parse_mode=enums.ParseMode.HTML,
        )
    except asyncio.CancelledError:
        stats["reason"] = "cancelled"
        await message.reply_text("🛑 Batch cancelled.")
    finally:
        batch_temp.LAST_BATCH = stats
        batch_temp.IS_BATCH[user_id] = True
        batch_temp.ACTIVE_TASKS.pop(user_id, None)
        if acc is not None:
            try:
                await acc.disconnect()
            except Exception:
                pass


async def handle_restricted_content(client: Client, acc, message: Message, chat_target, msgid) -> str:
    user_id = message.from_user.id
    msg = await _safe_fetch_message(acc, chat_target, msgid)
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
        await client.send_message(message.chat.id, script.SIZE_LIMIT, reply_markup=btn, parse_mode=enums.ParseMode.HTML)
        return "skipped"

    if msg_type == "Text":
        try:
            clean_txt = await apply_text_filters(user_id, msg.text or "")
            sent_txt = await client.send_message(message.chat.id, clean_txt, parse_mode=enums.ParseMode.HTML)
            await _forward_to_dump(client, user_id, sent_txt)
        except Exception:
            pass
        return "copied"

    await db.add_traffic(user_id)
    smsg = await client.send_message(message.chat.id, "<b>⬇️ Starting Download...</b>", reply_to_message_id=message.id, parse_mode=enums.ParseMode.HTML)

    temp_dir = f"downloads/{message.id}_{msgid}"
    down_status_file = f"{message.id}downstatus.txt"
    up_status_file = f"{message.id}upstatus.txt"
    os.makedirs(temp_dir, exist_ok=True)
    down_task = None
    up_task = None
    sent_msg = None

    try:
        down_task = asyncio.create_task(downstatus(client, down_status_file, smsg, message.chat.id))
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

        up_task = asyncio.create_task(upstatus(client, up_status_file, smsg, message.chat.id))
        ph_path = None
        thumb_id = await db.get_thumbnail(user_id)
        if thumb_id:
            try:
                ph_path = await client.download_media(thumb_id, file_name=f"{temp_dir}/custom_thumb.jpg")
            except Exception as e:
                logger.error(f"Failed to download custom thumb: {e}")

        if not ph_path:
            try:
                if msg_type == "Video" and msg.video.thumbs:
                    ph_path = await acc.download_media(msg.video.thumbs[0].file_id, file_name=f"{temp_dir}/thumb.jpg")
                elif msg_type == "Document" and msg.document.thumbs:
                    ph_path = await acc.download_media(msg.document.thumbs[0].file_id, file_name=f"{temp_dir}/thumb.jpg")
            except Exception:
                pass

        filename = os.path.basename(file)
        custom_caption = await db.get_caption(user_id)
        if custom_caption:
            try:
                final_caption = custom_caption.format(filename=filename, size=humanbytes(file_size))
            except Exception:
                final_caption = custom_caption
        else:
            final_caption = msg.caption or ""
        final_caption = await apply_text_filters(user_id, final_caption)

        if msg_type == "Document":
            sent_msg = await client.send_document(message.chat.id, file, thumb=ph_path, caption=final_caption, progress=progress, progress_args=[message, "up"])
        elif msg_type == "Video":
            sent_msg = await client.send_video(message.chat.id, file, duration=msg.video.duration, width=msg.video.width, height=msg.video.height, thumb=ph_path, caption=final_caption, progress=progress, progress_args=[message, "up"])
        elif msg_type == "Audio":
            sent_msg = await client.send_audio(message.chat.id, file, thumb=ph_path, caption=final_caption, progress=progress, progress_args=[message, "up"])
        elif msg_type == "Photo":
            sent_msg = await client.send_photo(message.chat.id, file, caption=final_caption)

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
            chat_id=message.chat.id,
            message_id=message.id,
            media=InputMediaPhoto(media=SUBSCRIPTION, caption=script.PREMIUM_TEXT.format(UPI_ID, QR_CODE)),
            reply_markup=InlineKeyboardMarkup(buttons),
        )
    elif data == "help_btn":
        buttons = [[InlineKeyboardButton("⬅️ Back to Home", callback_data="start_btn")]]
        await client.edit_message_caption(chat_id=message.chat.id, message_id=message.id, caption=script.HELP_TXT, reply_markup=InlineKeyboardMarkup(buttons), parse_mode=enums.ParseMode.HTML)
    elif data == "about_btn":
        buttons = [[InlineKeyboardButton("⬅️ Back to Home", callback_data="start_btn")]]
        await client.edit_message_caption(chat_id=message.chat.id, message_id=message.id, caption=script.ABOUT_TXT, reply_markup=InlineKeyboardMarkup(buttons), parse_mode=enums.ParseMode.HTML)
    elif data == "start_btn":
        bot = await client.get_me()
        buttons = [
            [InlineKeyboardButton("💎 Buy Premium", callback_data="buy_premium"), InlineKeyboardButton("🆘 Help & Guide", callback_data="help_btn")],
            [InlineKeyboardButton("⚙️ Settings Panel", callback_data="settings_btn"), InlineKeyboardButton("ℹ️ About Bot", callback_data="about_btn")],
            [InlineKeyboardButton("📢 Channels", callback_data="channels_info"), InlineKeyboardButton("👨‍💻 Owner", callback_data="dev_info")],
        ]
        await client.edit_message_media(
            chat_id=message.chat.id,
            message_id=message.id,
            media=InputMediaPhoto(media=START_IMAGE_FALLBACK, caption=script.START_TXT.format(callback_query.from_user.mention, bot.username, bot.first_name)),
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
