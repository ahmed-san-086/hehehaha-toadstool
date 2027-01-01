from __future__ import annotations

import html
from typing import Any

from pyrogram import Client, enums, filters
from pyrogram.types import Message

from database.db import db
from logger import LOGGER

logger = LOGGER(__name__)
RULE = "------------------------"


def _esc(val: Any, fallback: str = "N/A", limit: int = 800) -> str:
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
    except Exception as exc:
        logger.debug("caption ensure_user fallback: %s", exc)
    return uid


@Client.on_message(filters.command("set_caption") & filters.private, group=1)
async def set_caption(client: Client, message: Message) -> None:
    user_id = await _ensure_user(message)
    if user_id is None:
        return
    if len(message.command) < 2:
        await message.reply_text("Usage: /set_caption <text> (supports {filename}, {size})")
        return
    caption = (message.text or "").split(" ", 1)[1].strip()
    await db.set_caption(user_id, caption)
    await message.reply_text(f"<b>Custom Caption Saved</b>\n{RULE}\n<code>{_esc(caption)}</code>", parse_mode=enums.ParseMode.HTML)


@Client.on_message(filters.command("see_caption") & filters.private, group=1)
async def see_caption(client: Client, message: Message) -> None:
    user_id = await _ensure_user(message)
    if user_id is None:
        return
    caption = await db.get_caption(user_id)
    if caption:
        await message.reply_text(f"<b>Your Custom Caption</b>\n{RULE}\n<code>{_esc(caption)}</code>", parse_mode=enums.ParseMode.HTML)
    else:
        await message.reply_text("No Caption Set.")


@Client.on_message(filters.command("del_caption") & filters.private, group=1)
async def del_caption(client: Client, message: Message) -> None:
    user_id = await _ensure_user(message)
    if user_id is None:
        return
    await db.del_caption(user_id)
    await message.reply_text("Custom Caption Removed.")
