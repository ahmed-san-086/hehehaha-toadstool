from __future__ import annotations

import asyncio
import datetime
import io
import json
import time
from typing import Any

from pyrogram import Client, filters
from pyrogram.errors import FloodWait, InputUserDeactivated, PeerIdInvalid, UserIsBlocked
from pyrogram.types import Message

from config import ADMINS, OWNER_ID
from database.db import db
from logger import LOGGER

logger = LOGGER(__name__)


def _is_admin(user_id: int | None) -> bool:
    if not user_id:
        return False
    uid = int(user_id)
    if OWNER_ID and uid == int(OWNER_ID):
        return True
    if isinstance(ADMINS, (list, tuple, set)):
        return uid in {int(x) for x in ADMINS if x}
    return bool(ADMINS and uid == int(ADMINS))


async def broadcast_messages(user_id: int, message: Message) -> tuple[bool, str]:
    try:
        await message.copy(chat_id=int(user_id))
        return True, "Success"
    except FloodWait as fw:
        await asyncio.sleep(float(fw.value) + 1.0)
        return await broadcast_messages(user_id, message)
    except InputUserDeactivated:
        await db.delete_user(int(user_id))
        return False, "Deleted"
    except UserIsBlocked:
        await db.delete_user(int(user_id))
        return False, "Blocked"
    except PeerIdInvalid:
        await db.delete_user(int(user_id))
        return False, "Error"
    except Exception as exc:
        logger.error("Broadcast error for %s: %s", user_id, exc)
        return False, "Error"


@Client.on_message(filters.command("broadcast_legacy") & filters.private, group=1)
async def broadcast_legacy_cmd(bot: Client, message: Message) -> None:
    if not message.from_user or not _is_admin(message.from_user.id):
        return
    b_msg = message.reply_to_message
    if not b_msg:
        await message.reply_text("Reply to this command with the message you want to broadcast.", quote=True)
        return

    users = await db.get_all_users()
    sts = await message.reply_text("Broadcasting your message...", quote=True)
    start_time = time.time()
    total_users = await db.total_users_count()
    done = blocked = deleted = failed = success = 0

    async for user in users:
        user_id = user.get("id") or user.get("user_id")
        if user_id:
            ok, status = await broadcast_messages(int(user_id), b_msg)
            if ok:
                success += 1
            elif status == "Blocked":
                blocked += 1
            elif status == "Deleted":
                deleted += 1
            else:
                failed += 1
        else:
            failed += 1
        done += 1
        if done % 20 == 0:
            try:
                await sts.edit_text(
                    f"Broadcast In Progress: {done}/{total_users} | OK: {success} | Blocked: {blocked} | Deleted: {deleted}"
                )
            except Exception:
                pass

    elapsed = datetime.timedelta(seconds=int(time.time() - start_time))
    await sts.edit_text(
        f"Broadcast Completed in {elapsed}\nTotal: {total_users} | OK: {success} | Blocked: {blocked} | Deleted: {deleted} | Failed: {failed}"
    )


@Client.on_message(filters.command("users_export") & filters.private, group=1)
async def users_export_cmd(bot: Client, message: Message) -> None:
    if not message.from_user or not _is_admin(message.from_user.id):
        return
    users_cursor = await db.get_all_users()
    users_list: list[dict[str, Any]] = []
    async for user in users_cursor:
        users_list.append({
            "name": user.get("name", "None"),
            "username": user.get("username", "None"),
            "id": user.get("id") or user.get("user_id"),
        })
    bio = io.BytesIO(json.dumps(users_list, indent=2, ensure_ascii=False).encode("utf-8"))
    bio.name = "SaveRestricted.json"
    await message.reply_document(document=bio, caption=f"Recorded {len(users_list)} Users")
