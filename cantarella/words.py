from __future__ import annotations

import html
from typing import Any

from pyrogram import Client, enums, filters
from pyrogram.types import Message

from database.db import db
from logger import LOGGER

logger = LOGGER(__name__)
RULE = "------------------------"


def _esc(val: Any, fallback: str = "N/A", limit: int = 200) -> str:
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
        logger.debug("words ensure_user fallback: %s", exc)
    return uid


@Client.on_message(filters.command("set_del_word") & filters.private, group=1)
async def set_del_word(client: Client, message: Message) -> None:
    user_id = await _ensure_user(message)
    if user_id is None:
        return
    words = [w.strip() for w in message.command[1:] if w.strip()]
    if not words:
        await message.reply_text("Usage: /set_del_word word1 word2")
        return
    await db.set_delete_words(user_id, words)
    await message.reply_text(f"Added {len(words)} delete word(s).")


@Client.on_message(filters.command("rem_del_word") & filters.private, group=1)
async def rem_del_word(client: Client, message: Message) -> None:
    user_id = await _ensure_user(message)
    if user_id is None:
        return
    words = [w.strip() for w in message.command[1:] if w.strip()]
    if not words:
        await message.reply_text("Usage: /rem_del_word word1 word2")
        return
    await db.remove_delete_words(user_id, words)
    await message.reply_text(f"Removed {len(words)} delete word(s).")


@Client.on_message(filters.command("set_repl_word") & filters.private, group=1)
async def set_repl_word(client: Client, message: Message) -> None:
    user_id = await _ensure_user(message)
    if user_id is None:
        return
    if len(message.command) < 3:
        await message.reply_text("Usage: /set_repl_word target replacement")
        return
    target = message.command[1].strip()
    replacement = message.command[2].strip()
    await db.set_replace_words(user_id, {target: replacement})
    await message.reply_text(f"Saved: <code>{_esc(target)}</code> -> <code>{_esc(replacement)}</code>", parse_mode=enums.ParseMode.HTML)


@Client.on_message(filters.command("rem_repl_word") & filters.private, group=1)
async def rem_repl_word(client: Client, message: Message) -> None:
    user_id = await _ensure_user(message)
    if user_id is None:
        return
    if len(message.command) < 2:
        await message.reply_text("Usage: /rem_repl_word target")
        return
    target = message.command[1].strip()
    await db.remove_replace_words(user_id, [target])
    await message.reply_text(f"Removed rule for <code>{_esc(target)}</code>.", parse_mode=enums.ParseMode.HTML)
