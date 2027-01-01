from __future__ import annotations

import os
from pyrogram import Client, enums, filters
from pyrogram.types import Message

from database.db import db
from logger import LOGGER

logger = LOGGER(__name__)
RULE = "------------------------"


async def _ensure_user(message: Message) -> int | None:
    user = message.from_user
    if not user:
        return None
    uid = int(user.id)
    try:
        if not await db.is_user_exist(uid):
            await db.add_user(uid, user.first_name or "User")
    except Exception as exc:
        logger.debug("thumbnail ensure_user fallback: %s", exc)
    return uid


@Client.on_message(filters.command("set_thumb") & filters.private, group=1)
async def set_custom_thumbnail(client: Client, message: Message) -> None:
    user_id = await _ensure_user(message)
    if user_id is None:
        return
    if not message.reply_to_message or not message.reply_to_message.photo:
        await message.reply_text("Reply to a photo with /set_thumb.")
        return
    file_id = message.reply_to_message.photo.file_id
    await db.set_thumbnail(user_id, file_id)
    await message.reply_photo(photo=file_id, caption="Custom Thumbnail Saved.")


@Client.on_message(filters.command(["view_thumb", "see_thumb"]) & filters.private, group=1)
async def view_custom_thumbnail(client: Client, message: Message) -> None:
    user_id = await _ensure_user(message)
    if user_id is None:
        return
    thumb_id = await db.get_thumbnail(user_id)
    if not thumb_id:
        await message.reply_text("No Custom Thumbnail Found.")
        return
    await message.reply_photo(photo=str(thumb_id), caption="Your Current Custom Thumbnail.")


@Client.on_message(filters.command(["del_thumb", "delete_thumb"]) & filters.private, group=1)
async def delete_custom_thumbnail(client: Client, message: Message) -> None:
    user_id = await _ensure_user(message)
    if user_id is None:
        return
    await db.del_thumbnail(user_id)
    await message.reply_text("Custom Thumbnail Deleted.")


@Client.on_message(filters.command("thumb_mode") & filters.private, group=1)
async def thumbnail_status(client: Client, message: Message) -> None:
    user_id = await _ensure_user(message)
    if user_id is None:
        return
    thumb_id = await db.get_thumbnail(user_id)
    status = "Custom Thumbnail Active" if thumb_id else "No Custom Thumbnail"
    await message.reply_text(f"<b>Thumbnail Status</b>\n{RULE}\n{status}", parse_mode=enums.ParseMode.HTML)
