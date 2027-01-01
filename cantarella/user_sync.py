from __future__ import annotations

import logging
from typing import Any

from pyrogram import Client, filters
from pyrogram.types import Message

from database.db import db

logger = logging.getLogger("cantarella.user_sync")


def _format_display_name(first_name: str | None, last_name: str | None) -> str:
    parts = [p.strip() for p in (first_name or "", last_name or "") if p and p.strip()]
    return " ".join(parts)[:80] or "User"


@Client.on_message(filters.private, group=3)
async def sync_private_user_profile(client: Client, message: Message) -> None:
    user = getattr(message, "from_user", None)
    if user is None:
        return

    uid = int(user.id)
    name = _format_display_name(user.first_name, user.last_name)
    username = (user.username or "").strip()

    try:
        await db.refresh_user_profile(
            uid,
            name=name,
            username=username,
            clear_blocked=True,
        )
    except Exception as exc:
        logger.debug("User profile sync skipped uid=%s: %s", uid, exc)


async def mark_user_blocked(user_id: int, reason: str = "bot_blocked") -> None:
    uid = int(user_id)
    clean_reason = (reason or "bot_blocked").strip()[:80]
    try:
        await db.update_user_fields(
            uid,
            {
                "bot_blocked": True,
                "blocked_reason": clean_reason,
            },
        )
    except Exception as exc:
        logger.debug("Failed to mark user blocked uid=%s: %s", uid, exc)


async def get_user_snapshot(user_id: int) -> dict[str, Any]:
    uid = int(user_id)
    doc = await db.get_user(uid)
    return doc or {"id": uid, "user_id": uid}
