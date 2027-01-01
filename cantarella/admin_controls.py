from __future__ import annotations

import datetime
import html
import logging
import re
from typing import Any

from pyrogram import Client, enums, filters
from pyrogram.types import Message

from config import ADMINS, DB_NAME, DB_URI, OWNER_ID
from database.db import db
from database.db_reliability import record_audit

logger = logging.getLogger("cantarella.admin_controls")


def _admin_ids() -> set[int]:
    ids: set[int] = set()
    try:
        if OWNER_ID:
            ids.add(int(OWNER_ID))
    except Exception:
        pass
    for raw in ADMINS or []:
        try:
            if raw:
                ids.add(int(raw))
        except Exception:
            pass
    return ids


def _is_admin(uid: int) -> bool:
    return int(uid) in _admin_ids()


def _is_owner(uid: int) -> bool:
    try:
        return bool(OWNER_ID) and int(uid) == int(OWNER_ID)
    except Exception:
        return False


def _esc(val: Any, limit: int = 120) -> str:
    raw = "" if val is None else str(val)
    return html.escape(raw.replace("\r", " ").replace("\n", " ").strip()[:limit])


def _parse_chat_target(raw: str) -> int | str | None:
    token = (raw or "").strip()
    if token.lower() in ("clear", "none", "reset", "dm"):
        return None
    if re.fullmatch(r"-?\d+", token):
        return int(token)
    if token.startswith("@") and len(token) > 1:
        return token
    return None


@Client.on_message(filters.command("ban") & filters.private, group=1)
async def ban_user_cmd(client: Client, message: Message) -> None:
    if not message.from_user or not _is_admin(message.from_user.id):
        await message.reply_text("Admin access required.")
        return
    parts = (message.text or "").split(None, 2)
    if len(parts) < 2 or not parts[1].lstrip("-").isdigit():
        await message.reply_text("Usage: <code>/ban &lt;user_id&gt; [reason]</code>", parse_mode=enums.ParseMode.HTML)
        return
    target_id = int(parts[1])
    reason = parts[2].strip()[:120] if len(parts) == 3 and parts[2].strip() else "admin_ban"
    await db.update_user_fields(target_id, {"is_banned": True, "ban_reason": reason})
    await record_audit(
        getattr(db, "_client", None),
        actor_id=int(message.from_user.id),
        action="ban_user",
        target_id=target_id,
        detail=reason,
        db_name=DB_NAME,
    )
    await message.reply_text(f"Banned user <code>{target_id}</code> ({_esc(reason, 64)}).", parse_mode=enums.ParseMode.HTML)


@Client.on_message(filters.command("unban") & filters.private, group=1)
async def unban_user_cmd(client: Client, message: Message) -> None:
    if not message.from_user or not _is_admin(message.from_user.id):
        await message.reply_text("Admin access required.")
        return
    parts = (message.text or "").split(None, 1)
    if len(parts) < 2 or not parts[1].lstrip("-").isdigit():
        await message.reply_text("Usage: <code>/unban &lt;user_id&gt;</code>", parse_mode=enums.ParseMode.HTML)
        return
    target_id = int(parts[1])
    await db.update_user_fields(target_id, {"is_banned": False, "ban_reason": None})
    await record_audit(
        getattr(db, "_client", None),
        actor_id=int(message.from_user.id),
        action="unban_user",
        target_id=target_id,
        detail="cleared",
        db_name=DB_NAME,
    )
    await message.reply_text(f"Unbanned user <code>{target_id}</code>.", parse_mode=enums.ParseMode.HTML)


@Client.on_message(filters.command("add_premium") & filters.private, group=1)
async def add_premium_cmd(client: Client, message: Message) -> None:
    if not message.from_user or not _is_admin(message.from_user.id):
        await message.reply_text("Admin access required.")
        return
    parts = (message.text or "").split()
    if len(parts) < 2 or not parts[1].isdigit():
        await message.reply_text("Usage: <code>/add_premium &lt;user_id&gt; [days]</code>", parse_mode=enums.ParseMode.HTML)
        return
    target_id = int(parts[1])
    days = int(parts[2]) if len(parts) >= 3 and parts[2].isdigit() else 30
    days = max(1, min(3650, days))
    expiry = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=days)).isoformat()
    await db.update_user_fields(target_id, {"is_premium": True, "premium_expiry": expiry})
    await record_audit(
        getattr(db, "_client", None),
        actor_id=int(message.from_user.id),
        action="add_premium",
        target_id=target_id,
        detail=f"days={days}",
        db_name=DB_NAME,
    )
    await message.reply_text(
        f"Granted premium to <code>{target_id}</code> for <code>{days}</code> days.",
        parse_mode=enums.ParseMode.HTML,
    )


@Client.on_message(filters.command("remove_premium") & filters.private, group=1)
async def remove_premium_cmd(client: Client, message: Message) -> None:
    if not message.from_user or not _is_admin(message.from_user.id):
        await message.reply_text("Admin access required.")
        return
    parts = (message.text or "").split()
    if len(parts) < 2 or not parts[1].isdigit():
        await message.reply_text("Usage: <code>/remove_premium &lt;user_id&gt;</code>", parse_mode=enums.ParseMode.HTML)
        return
    target_id = int(parts[1])
    await db.update_user_fields(target_id, {"is_premium": False, "premium_expiry": None})
    await record_audit(
        getattr(db, "_client", None),
        actor_id=int(message.from_user.id),
        action="remove_premium",
        target_id=target_id,
        detail="revoked",
        db_name=DB_NAME,
    )
    await message.reply_text(f"Removed premium from <code>{target_id}</code>.", parse_mode=enums.ParseMode.HTML)


@Client.on_message(filters.command("set_dump") & filters.private, group=1)
async def set_dump_cmd(client: Client, message: Message) -> None:
    if not message.from_user or not _is_admin(message.from_user.id):
        await message.reply_text("Admin access required.")
        return
    parts = (message.text or "").split()
    if len(parts) < 3 or not parts[1].isdigit():
        await message.reply_text(
            "Usage: <code>/set_dump &lt;user_id&gt; &lt;chat_id|clear&gt;</code>",
            parse_mode=enums.ParseMode.HTML,
        )
        return
    target_id = int(parts[1])
    dest = _parse_chat_target(parts[2])
    await db.update_user_fields(target_id, {"dump_chat": dest})
    await record_audit(
        getattr(db, "_client", None),
        actor_id=int(message.from_user.id),
        action="set_dump",
        target_id=target_id,
        detail=f"dump_chat={dest}",
        db_name=DB_NAME,
    )
    await message.reply_text(
        f"Updated dump chat for <code>{target_id}</code> to <code>{_esc(dest or 'DM', 48)}</code>.",
        parse_mode=enums.ParseMode.HTML,
    )


@Client.on_message(filters.command("dblink") & filters.private, group=1)
async def dblink_cmd(client: Client, message: Message) -> None:
    if not message.from_user or not _is_owner(message.from_user.id):
        await message.reply_text("Owner access required.")
        return
    await record_audit(
        getattr(db, "_client", None),
        actor_id=int(message.from_user.id),
        action="dblink_viewed",
        target_id=int(message.from_user.id),
        detail=f"db={DB_NAME}",
        db_name=DB_NAME,
    )
    await message.reply_text(
        f"<b>DB:</b> <code>{_esc(DB_NAME, 64)}</code>\n<code>{_esc(DB_URI, 300)}</code>",
        parse_mode=enums.ParseMode.HTML,
    )
