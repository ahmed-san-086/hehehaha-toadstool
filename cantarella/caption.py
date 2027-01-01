
import html
from pyrogram import Client, enums, filters
from pyrogram.types import Message
from database.db import db
from logger import LOGGER

logger = LOGGER(__name__)
RULE = "━━━━━━━━━━━━━━━━━━━━━━━━"


def _esc(val, fallback: str = "N/A", limit: int = 800) -> str:
    try:
        raw = fallback if val is None else str(val)
        return html.escape(raw.replace("\r", " ").replace("\n", " ").strip()[:limit])
    except Exception:
        return html.escape(fallback)


async def _ensure_user(message: Message) -> int | None:
    user = message.from_user
    if not user:
        return None
    uid = int(user.id)
    try:
        if not await db.is_user_exist(uid):
            await db.add_user(uid, user.first_name or "User")
    except Exception as e:
        logger.debug(f"caption ensure_user fallback: {e}")
    return uid


@Client.on_message(filters.command("set_caption") & filters.private)
async def set_caption(client: Client, message: Message):
    user_id = await _ensure_user(message)
    if user_id is None:
        return

    if len(message.command) < 2:
        try:
            await message.reply_text(
                "<b>Usage Error</b>\n"
                f"{RULE}\n"
                "Please provide the caption text after the command.\n\n"
                "<b>Format:</b> <code>/set_caption Your Caption Here</code>\n"
                "<b>Placeholders:</b>\n"
                "• <code>{filename}</code> : Original file name\n"
                "• <code>{size}</code> : File size\n\n"
                "<i>Example:</i> <code>/set_caption File: {filename} | Size: {size}</code>",
                parse_mode=enums.ParseMode.HTML,
            )
        except Exception as e:
            logger.debug(f"set_caption usage reply failed: {e}")
        return

    caption = message.text.split(" ", 1)[1].strip()
    try:
        await db.set_caption(user_id, caption)
        await message.reply_text(
            "<b>Custom Caption Saved</b>\n"
            f"{RULE}\n"
            f"<b>Preview:</b>\n<code>{_esc(caption, limit=800)}</code>\n\n"
            "<i>Applied to your future downloads.</i>",
            parse_mode=enums.ParseMode.HTML,
        )
    except Exception as e:
        logger.error(f"set_caption failed for {user_id}: {e}")
        try:
            await message.reply_text(
                f"<b>Failed to save caption:</b> <code>{_esc(e, limit=200)}</code>",
                parse_mode=enums.ParseMode.HTML,
            )
        except Exception:
            pass


@Client.on_message(filters.command("see_caption") & filters.private)
async def see_caption(client: Client, message: Message):
    user_id = await _ensure_user(message)
    if user_id is None:
        return

    try:
        caption = await db.get_caption(user_id)
        if caption:
            await message.reply_text(
                "<b>Your Custom Caption</b>\n"
                f"{RULE}\n"
                f"<code>{_esc(caption, limit=800)}</code>\n\n"
                "<i>Use /del_caption to remove it.</i>",
                parse_mode=enums.ParseMode.HTML,
            )
        else:
            await message.reply_text(
                "<b>No Caption Set</b>\n"
                f"{RULE}\n"
                "<i>Using the default caption. Use /set_caption to customize it.</i>",
                parse_mode=enums.ParseMode.HTML,
            )
    except Exception as e:
        logger.error(f"see_caption failed for {user_id}: {e}")
        try:
            await message.reply_text(
                f"<b>Unable to load caption:</b> <code>{_esc(e, limit=200)}</code>",
                parse_mode=enums.ParseMode.HTML,
            )
        except Exception:
            pass


@Client.on_message(filters.command("del_caption") & filters.private)
async def del_caption(client: Client, message: Message):
    user_id = await _ensure_user(message)
    if user_id is None:
        return

    try:
        caption = await db.get_caption(user_id)
        if not caption:
            await message.reply_text(
                "<b>No Caption Found</b>\n"
                f"{RULE}\n"
                "<i>You do not have a custom caption set.</i>",
                parse_mode=enums.ParseMode.HTML,
            )
            return

        await db.del_caption(user_id)
        await message.reply_text(
            "<b>Custom Caption Removed</b>\n"
            f"{RULE}\n"
            "<i>Your uploads will now use the default caption.</i>",
            parse_mode=enums.ParseMode.HTML,
        )
    except Exception as e:
        logger.error(f"del_caption failed for {user_id}: {e}")
        try:
            await message.reply_text(
                f"<b>Failed to delete caption:</b> <code>{_esc(e, limit=200)}</code>",
                parse_mode=enums.ParseMode.HTML,
            )
        except Exception:
            pass
