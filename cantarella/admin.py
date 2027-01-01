from __future__ import annotations

import html
from typing import Any

from pyrogram import Client, enums, filters
from pyrogram.types import Message

from config import ADMINS, DB_NAME, OWNER_ID
from database.db import db
from database.db_reliability import record_audit
from logger import LOGGER

logger = LOGGER(__name__)
RULE = "------------------------"


def _admin_ids() -> set[int]:
    ids: set[int] = set()
    try:
        if OWNER_ID:
            ids.add(int(OWNER_ID))
    except Exception:
        pass
    if isinstance(ADMINS, (list, tuple, set)):
        for item in ADMINS:
            try:
                if item:
                    ids.add(int(item))
            except Exception:
                pass
    elif ADMINS:
        try:
            ids.add(int(ADMINS))
        except Exception:
            pass
    return ids


def _is_admin(uid: int | None) -> bool:
    return uid is not None and int(uid) in _admin_ids()


def _esc(val: Any, fallback: str = "N/A", limit: int = 160) -> str:
    try:
        raw = fallback if val is None else str(val)
        return html.escape(raw.replace("\r", " ").replace("\n", " ").strip()[:limit])
    except Exception:
        return html.escape(fallback)


async def ban_user_account(user_id: int, reason: str = "admin_ban") -> None:
    await db.update_user_fields(int(user_id), {"is_banned": True, "ban_reason": str(reason)[:120]})


async def unban_user_account(user_id: int) -> None:
    await db.update_user_fields(int(user_id), {"is_banned": False, "ban_reason": None})


async def set_user_dump_chat(user_id: int, chat_id: int | str | None) -> None:
    if chat_id is None:
        await db.clear_dump_chat(int(user_id))
    else:
        await db.set_dump_chat(int(user_id), chat_id)


@Client.on_message(filters.command("ban_legacy") & filters.private, group=1)
async def ban_legacy_cmd(client: Client, message: Message) -> None:
    if not message.from_user or not _is_admin(message.from_user.id):
        return
    if len(message.command) < 2:
        await message.reply_text("Usage: /ban_legacy <user_id> [reason]")
        return
    try:
        target_id = int(message.command[1])
    except ValueError:
        await message.reply_text("Invalid user_id.")
        return
    reason = " ".join(message.command[2:]).strip() or "admin_ban"
    await ban_user_account(target_id, reason)
    await record_audit(
        getattr(db, "_client", None),
        actor_id=int(message.from_user.id),
        action="ban_user",
        target_id=target_id,
        detail=reason,
        db_name=DB_NAME,
    )
    await message.reply_text(
        f"<b>User Banned</b>\n{RULE}\nUser: <code>{target_id}</code>\nReason: <code>{_esc(reason)}</code>",
        parse_mode=enums.ParseMode.HTML,
    )


@Client.on_message(filters.command("unban_legacy") & filters.private, group=1)
async def unban_legacy_cmd(client: Client, message: Message) -> None:
    if not message.from_user or not _is_admin(message.from_user.id):
        return
    if len(message.command) < 2:
        await message.reply_text("Usage: /unban_legacy <user_id>")
        return
    try:
        target_id = int(message.command[1])
    except ValueError:
        await message.reply_text("Invalid user_id.")
        return
    await unban_user_account(target_id)
    await record_audit(
        getattr(db, "_client", None),
        actor_id=int(message.from_user.id),
        action="unban_user",
        target_id=target_id,
        detail="cleared",
        db_name=DB_NAME,
    )
    await message.reply_text(f"User <code>{target_id}</code> unbanned.", parse_mode=enums.ParseMode.HTML)
