from __future__ import annotations

import html
import os
from typing import Any

from pyrogram import Client, enums, filters
from pyrogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from cantarella.strings import COMMANDS_TXT
from config import FREE_DAILY_LIMIT
from database.db import db
from logger import LOGGER

logger = LOGGER(__name__)
RULE = "------------------------"


def _esc(val: Any, fallback: str = "N/A", limit: int = 160) -> str:
    try:
        raw = fallback if val is None else str(val)
        return html.escape(raw.replace("\r", " ").replace("\n", " ").strip()[:limit])
    except Exception:
        return html.escape(fallback)


def _rail(used: int, total: int, width: int = 10) -> str:
    u = max(0, int(used or 0))
    t = max(1, int(total or 1))
    ratio = max(0.0, min(1.0, u / t))
    filled = round(ratio * width)
    return f"[{'=' * filled}{'-' * (width - filled)}]"


def _settings_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("Commands List", callback_data="cmd_list_btn")],
        [InlineKeyboardButton("My Usage Stats", callback_data="user_stats_btn")],
        [InlineKeyboardButton("Dump Chat", callback_data="dump_chat_btn")],
        [
            InlineKeyboardButton("Thumbnail", callback_data="thumb_btn"),
            InlineKeyboardButton("Caption", callback_data="caption_btn"),
        ],
        [InlineKeyboardButton("Close Menu", callback_data="close_btn")],
    ])


async def _build_settings_text(user_id: int, first_name: str = "User") -> str:
    try:
        if not await db.is_user_exist(user_id):
            await db.add_user(user_id, first_name)
    except Exception as exc:
        logger.debug("settings ensure_user fallback: %s", exc)

    doc = await db.get_user(user_id) or {}
    is_premium = bool(doc.get("is_premium", False))
    vault_lbl = "Vault Encrypted" if doc.get("encrypt_session") else "Standard"
    return (
        "<b>Settings Panel</b>\n"
        f"{RULE}\n"
        "<blockquote>"
        f"<b>Account:</b> {'Premium Member' if is_premium else 'Free User'}\n"
        f"<b>Session Mode:</b> <code>{vault_lbl}</code>\n"
        f"<b>User ID:</b> <code>{int(user_id)}</code>"
        "</blockquote>\n"
        "<i>Select an option below to customize your preferences.</i>"
    )


@Client.on_message(filters.command("commands") & filters.private, group=1)
async def direct_commands(client: Client, message: Message) -> None:
    buttons = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("Open Settings", callback_data="settings_back_btn"),
            InlineKeyboardButton("Close", callback_data="close_btn"),
        ]
    ])
    await message.reply_text(
        COMMANDS_TXT,
        reply_markup=buttons,
        parse_mode=enums.ParseMode.HTML,
        disable_web_page_preview=True,
    )


@Client.on_message(filters.command("setchat_legacy") & filters.private, group=1)
async def set_dump_chat_legacy(client: Client, message: Message) -> None:
    if not message.from_user:
        return
    user_id = int(message.from_user.id)
    if len(message.command) < 2:
        await message.reply_text("Usage: /setchat_legacy <chat_id> or clear")
        return
    arg = message.command[1].strip().lower()
    if arg == "clear":
        await db.clear_dump_chat(user_id)
        await message.reply_text("Dump Chat Cleared")
        return
    try:
        chat_id = int(arg)
        await db.set_dump_chat(user_id, chat_id)
        await message.reply_text(f"Dump Chat Saved: <code>{chat_id}</code>", parse_mode=enums.ParseMode.HTML)
    except ValueError:
        await message.reply_text("Invalid Chat ID.")


@Client.on_callback_query(
    filters.regex(r"^(cmd_list_btn|dump_chat_btn|thumb_btn|caption_btn|user_stats_btn|settings_back_btn|close_btn)$"),
    group=1,
)
async def settings_callbacks(client: Client, callback_query: CallbackQuery) -> None:
    if not callback_query.from_user or not callback_query.message:
        return
    data = callback_query.data or ""
    user_id = int(callback_query.from_user.id)
    back_close = [[
        InlineKeyboardButton("Back", callback_data="settings_back_btn"),
        InlineKeyboardButton("Close", callback_data="close_btn"),
    ]]
    try:
        if data == "cmd_list_btn":
            await callback_query.message.edit_text(COMMANDS_TXT, reply_markup=InlineKeyboardMarkup(back_close), parse_mode=enums.ParseMode.HTML)
        elif data == "dump_chat_btn":
            current = await db.get_dump_chat(user_id)
            text = f"<b>Dump Chat</b>\n{RULE}\nCurrent: <code>{_esc(current or 'Current DM')}</code>"
            await callback_query.message.edit_text(text, reply_markup=InlineKeyboardMarkup(back_close), parse_mode=enums.ParseMode.HTML)
        elif data == "thumb_btn":
            thumb = await db.get_thumbnail(user_id)
            if thumb and os.path.exists(str(thumb)):
                await callback_query.message.reply_photo(thumb, caption="Current Custom Thumbnail")
            else:
                await callback_query.message.edit_text("No Custom Thumbnail Set.", reply_markup=InlineKeyboardMarkup(back_close))
        elif data == "caption_btn":
            caption = await db.get_caption(user_id)
            await callback_query.message.edit_text(f"<b>Caption</b>\n{RULE}\n<code>{_esc(caption or 'None')}</code>", reply_markup=InlineKeyboardMarkup(back_close), parse_mode=enums.ParseMode.HTML)
        elif data == "user_stats_btn":
            quota = await db.get_quota_state(user_id, free_limit=FREE_DAILY_LIMIT)
            doc = await db.get_user(user_id) or {}
            used = int(quota["used"])
            total_saves = int(doc.get("total_saves", 0) or 0)
            line = f"{used}/inf saves" if quota["is_premium"] else f"{_rail(used, FREE_DAILY_LIMIT)} {used}/{FREE_DAILY_LIMIT}"
            await callback_query.message.edit_text(f"<b>Usage</b>\n{RULE}\nDaily: <code>{line}</code>\nTotal: <code>{total_saves}</code>", reply_markup=InlineKeyboardMarkup(back_close), parse_mode=enums.ParseMode.HTML)
        elif data == "settings_back_btn":
            text = await _build_settings_text(user_id, callback_query.from_user.first_name or "User")
            await callback_query.message.edit_text(text, reply_markup=_settings_keyboard(), parse_mode=enums.ParseMode.HTML)
        elif data == "close_btn":
            await callback_query.message.delete()
    except Exception as exc:
        logger.debug("settings callback fallback: %s", exc)
    try:
        await callback_query.answer()
    except Exception:
        pass
