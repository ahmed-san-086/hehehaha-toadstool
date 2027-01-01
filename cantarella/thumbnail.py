import html
import os
from pyrogram import Client, enums, filters
from pyrogram.types import Message
from database.db import db
from logger import LOGGER

logger = LOGGER(__name__)
RULE = "━━━━━━━━━━━━━━━━━━━━━━━━"


def _esc(val, fallback: str = "N/A", limit: int = 300) -> str:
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
        logger.debug(f"thumbnail ensure_user fallback: {e}")
    return uid


@Client.on_message(filters.command("set_thumb") & filters.private)
async def set_custom_thumbnail(client: Client, message: Message):
    user_id = await _ensure_user(message)
    if user_id is None:
        return

    if not message.reply_to_message or not message.reply_to_message.photo:
        try:
            await message.reply_text(
                "<b>Set Custom Thumbnail</b>\n"
                f"{RULE}\n"
                "<i>Reply to any photo with /set_thumb to use it as your default thumbnail.</i>\n\n"
                "<b>Usage:</b> Reply to a photo → <code>/set_thumb</code>",
                parse_mode=enums.ParseMode.HTML,
            )
        except Exception as e:
            logger.debug(f"set_thumb usage reply failed: {e}")
        return

    file_id = message.reply_to_message.photo.file_id
    try:
        await db.set_thumbnail(user_id, file_id)
        await message.reply_photo(
            photo=file_id,
            caption=(
                "<b>Custom Thumbnail Saved</b>\n"
                f"{RULE}\n"
                "<i>Applied to your future uploads.</i>\n"
                "<i>Use /view_thumb to preview · /del_thumb to remove</i>"
            ),
            parse_mode=enums.ParseMode.HTML,
        )
    except Exception as e:
        logger.error(f"set_thumb failed for {user_id}: {e}")
        try:
            await message.reply_text(
                f"<b>Failed to save thumbnail:</b> <code>{_esc(e, limit=200)}</code>",
                parse_mode=enums.ParseMode.HTML,
            )
        except Exception:
            pass


@Client.on_message(filters.command(["view_thumb", "see_thumb"]) & filters.private)
async def view_custom_thumbnail(client: Client, message: Message):
    user_id = await _ensure_user(message)
    if user_id is None:
        return

    try:
        thumb_id = await db.get_thumbnail(user_id)
        if not thumb_id:
            await message.reply_text(
                "<b>No Custom Thumbnail Found</b>\n"
                f"{RULE}\n"
                "<i>Reply to a photo with /set_thumb to add one.</i>",
                parse_mode=enums.ParseMode.HTML,
            )
            return

        if os.path.exists(str(thumb_id)):
            await message.reply_photo(
                photo=str(thumb_id),
                caption=(
                    "<b>Your Current Custom Thumbnail</b>\n"
                    f"{RULE}\n"
                    "<i>Applied to uploads. Use /del_thumb to remove.</i>"
                ),
                parse_mode=enums.ParseMode.HTML,
            )
            return

        await message.reply_photo(
            photo=thumb_id,
            caption=(
                "<b>Your Current Custom Thumbnail</b>\n"
                f"{RULE}\n"
                "<i>Applied to uploads. Use /del_thumb to remove.</i>"
            ),
            parse_mode=enums.ParseMode.HTML,
        )
    except Exception as e:
        logger.error(f"view_thumb failed for {user_id}: {e}")
        try:
            await message.reply_text(
                f"<b>Error loading thumbnail:</b> <code>{_esc(e, limit=200)}</code>\n"
                "<i>Please set a new one with /set_thumb.</i>",
                parse_mode=enums.ParseMode.HTML,
            )
        except Exception:
            pass


@Client.on_message(filters.command(["del_thumb", "delete_thumb"]) & filters.private)
async def delete_custom_thumbnail(client: Client, message: Message):
    user_id = await _ensure_user(message)
    if user_id is None:
        return

    try:
        thumb_id = await db.get_thumbnail(user_id)
        if not thumb_id:
            await message.reply_text(
                "<b>No Custom Thumbnail Set</b>\n"
                f"{RULE}\n"
                "<i>You do not have a custom thumbnail to delete.</i>",
                parse_mode=enums.ParseMode.HTML,
            )
            return

        await db.del_thumbnail(user_id)
        await message.reply_text(
            "<b>Custom Thumbnail Deleted</b>\n"
            f"{RULE}\n"
            "<i>Your uploads will now use the default video or file thumbnail.</i>",
            parse_mode=enums.ParseMode.HTML,
        )
    except Exception as e:
        logger.error(f"del_thumb failed for {user_id}: {e}")
        try:
            await message.reply_text(
                f"<b>Failed to delete thumbnail:</b> <code>{_esc(e, limit=200)}</code>",
                parse_mode=enums.ParseMode.HTML,
            )
        except Exception:
            pass


@Client.on_message(filters.command("thumb_mode") & filters.private)
async def thumbnail_status(client: Client, message: Message):
    user_id = await _ensure_user(message)
    if user_id is None:
        return

    try:
        thumb_id = await db.get_thumbnail(user_id)
        if thumb_id:
            status = "<b>Custom Thumbnail Active</b>"
            extra = "<i>Use /view_thumb to preview or /del_thumb to remove.</i>"
        else:
            status = "<b>No Custom Thumbnail</b>"
            extra = "<i>Reply to a photo with /set_thumb to enable.</i>"

        await message.reply_text(
            f"<b>Thumbnail Status</b>\n"
            f"{RULE}\n"
            f"{status}\n"
            f"{extra}",
            parse_mode=enums.ParseMode.HTML,
        )
    except Exception as e:
        logger.error(f"thumb_mode failed for {user_id}: {e}")
        try:
            await message.reply_text(
                f"<b>Unable to check thumbnail status:</b> <code>{_esc(e, limit=200)}</code>",
                parse_mode=enums.ParseMode.HTML,
            )
        except Exception:
            pass
