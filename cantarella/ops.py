from __future__ import annotations

import asyncio
import html
import io
import json
import logging
import os
import resource
import shutil
import time
from typing import Any

from pyrogram import Client, enums, filters
from pyrogram.errors import FloodWait, InputUserDeactivated, PeerIdInvalid, UserIsBlocked
from pyrogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from cantarella.batch_runtime import BatchCoordinator
from cantarella.log_buffer import export_logs_json, get_recent_logs, record_lifecycle
from config import (
    ADMINS,
    DB_NAME,
    FREE_DAILY_LIMIT,
    MAX_BATCH_RANGE,
    MAX_CONCURRENT,
    OWNER_ID,
    RENDER_RAM_LIMIT_MB,
)
from database.db import db
from database.db_reliability import ensure_audit_ttl_index, ping_db_ms, record_audit

logger = logging.getLogger("cantarella.ops")

RULE = "------------------------"
_OPS_STARTED_MONO = time.monotonic()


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


def _esc(val: Any, fallback: str = "N/A", limit: int = 120) -> str:
    raw = fallback if val is None else str(val)
    cleaned = raw.replace("\r", " ").replace("\n", " ").strip() or fallback
    return html.escape(cleaned[:limit])


def _get_coordinator(client: Client) -> BatchCoordinator | None:
    coord = getattr(client, "coordinator", None)
    if coord is not None:
        return coord
    try:
        import bot as bot_mod

        return getattr(bot_mod, "coordinator", None)
    except Exception:
        return None


def _rss_mb() -> float:
    for path in (
        "/sys/fs/cgroup/memory.current",
        "/sys/fs/cgroup/memory/memory.usage_in_bytes",
    ):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                return round(int(fh.read().strip()) / (1024 * 1024), 1)
        except OSError:
            continue
    try:
        return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1)
    except Exception:
        return 0.0


def _dir_size_mb(path: str = "downloads") -> float:
    if not path or not os.path.isdir(path):
        return 0.0
    total = 0
    for root, _, files in os.walk(path):
        for fn in files:
            try:
                total += os.path.getsize(os.path.join(root, fn))
            except OSError:
                continue
    return round(total / (1024 * 1024), 2)


def _disk_free_gb() -> float:
    try:
        return round(shutil.disk_usage("/tmp").free / (1024**3), 2)
    except Exception:
        return 0.0


def _ops_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("Stats", callback_data="ops_stats"),
                InlineKeyboardButton("Sweep Slots", callback_data="ops_sweep"),
            ],
            [
                InlineKeyboardButton("Errors", callback_data="ops_errors"),
                InlineKeyboardButton("Export JSON", callback_data="ops_export"),
            ],
            [
                InlineKeyboardButton("TTL Index", callback_data="ops_ttl"),
                InlineKeyboardButton("Refresh", callback_data="ops_refresh"),
            ],
        ]
    )


async def _build_ops_text(client: Client) -> str:
    coord = _get_coordinator(client)
    snap = coord.snapshot() if coord is not None else {"active_count": 0, "max_concurrent": MAX_CONCURRENT}
    ping_ms = await ping_db_ms(getattr(db, "_client", None))
    uptime_sec = max(0, int(time.monotonic() - _OPS_STARTED_MONO))
    uptime_m, uptime_s = divmod(uptime_sec, 60)
    uptime_h, uptime_m = divmod(uptime_m, 60)

    try:
        total_users = await db.col.count_documents({})
        pro_users = await db.col.count_documents({"is_premium": True})
        blocked_users = await db.col.count_documents({"bot_blocked": True})
    except Exception:
        total_users = pro_users = blocked_users = -1

    mem_mb = _rss_mb()
    dl_mb = _dir_size_mb("downloads")
    free_gb = _disk_free_gb()
    ping_str = f"{ping_ms} ms" if ping_ms is not None else "err"

    return (
        f"<b>Cantarella Ops Panel</b>\n"
        f"{RULE}\n"
        f"<blockquote>"
        f"<b>Uptime:</b> <code>{uptime_h:02d}:{uptime_m:02d}:{uptime_s:02d}</code> . <b>DB Ping:</b> <code>{_esc(ping_str)}</code>\n"
        f"<b>RAM:</b> <code>{mem_mb:.1f}/{RENDER_RAM_LIMIT_MB:.0f} MB</code> . <b>/tmp Free:</b> <code>{free_gb:.2f} GB</code>\n"
        f"<b>Downloads:</b> <code>{dl_mb:.2f} MB</code> . <b>Slots:</b> <code>{snap['active_count']}/{snap['max_concurrent']}</code>\n"
        f"<b>Users:</b> <code>{total_users}</code> . <b>Pro:</b> <code>{pro_users}</code> . <b>Blocked:</b> <code>{blocked_users}</code>\n"
        f"<b>Limits:</b> Batch <code>{MAX_BATCH_RANGE}</code> . Free Daily <code>{FREE_DAILY_LIMIT}</code>"
        f"</blockquote>"
    )


@Client.on_message(filters.command("ops") & filters.private, group=1)
async def ops_panel_cmd(client: Client, message: Message) -> None:
    if not message.from_user or not _is_admin(message.from_user.id):
        await message.reply_text("Admin access required.")
        return
    await message.reply_text(
        await _build_ops_text(client),
        reply_markup=_ops_keyboard(),
        parse_mode=enums.ParseMode.HTML,
        disable_web_page_preview=True,
    )


@Client.on_message(filters.command("dblinks") & filters.private, group=1)
async def dblinks_cmd(client: Client, message: Message) -> None:
    if not message.from_user or not _is_admin(message.from_user.id):
        await message.reply_text("Admin access required.")
        return
    await db.ensure_indexes()
    await ensure_audit_ttl_index(getattr(db, "_client", None), db_name=DB_NAME)
    await record_audit(
        getattr(db, "_client", None),
        actor_id=int(message.from_user.id),
        action="dblinks_sync",
        detail=f"db={DB_NAME}",
    )
    await message.reply_text(f"Verified indexes on <code>{_esc(DB_NAME)}</code>.", parse_mode=enums.ParseMode.HTML)


@Client.on_message(filters.command("users") & filters.private, group=1)
async def users_count_cmd(client: Client, message: Message) -> None:
    if not message.from_user or not _is_admin(message.from_user.id):
        await message.reply_text("Admin access required.")
        return
    total = await db.total_users_count()
    active = await db.col.count_documents({"bot_blocked": {"$ne": True}})
    await message.reply_text(
        f"<b>Users:</b> <code>{total}</code> total . <code>{active}</code> reachable",
        parse_mode=enums.ParseMode.HTML,
    )

    users_list = []
    async for doc in db.col.find({}, {"id": 1, "user_id": 1, "name": 1, "username": 1}).limit(2000):
        users_list.append(
            {
                "id": doc.get("id") or doc.get("user_id"),
                "name": doc.get("name", "User"),
                "username": doc.get("username", ""),
            }
        )
    bio = io.BytesIO(json.dumps(users_list, indent=2, ensure_ascii=False).encode("utf-8"))
    bio.name = "cantarella_users.json"
    await message.reply_document(bio, caption=f"Recorded {len(users_list)} users")


@Client.on_message(filters.command("premium_users") & filters.private, group=1)
async def premium_users_cmd(client: Client, message: Message) -> None:
    if not message.from_user or not _is_admin(message.from_user.id):
        await message.reply_text("Admin access required.")
        return
    cursor = db.col.find({"is_premium": True}, {"id": 1, "user_id": 1, "name": 1}).limit(25)
    docs = [doc async for doc in cursor]
    if not docs:
        await message.reply_text("No active premium users found.")
        return
    lines = [
        f"* <code>{doc.get('id') or doc.get('user_id')}</code> - {_esc(doc.get('name'), 'User', 32)}"
        for doc in docs
    ]
    await message.reply_text(
        "<b>Premium Users (up to 25)</b>\n" + "\n".join(lines),
        parse_mode=enums.ParseMode.HTML,
    )


@Client.on_message(filters.command("broadcast") & filters.private, group=1)
async def broadcast_cmd(client: Client, message: Message) -> None:
    if not message.from_user or not _is_admin(message.from_user.id):
        await message.reply_text("Admin access required.")
        return

    reply_msg = message.reply_to_message
    parts = (message.text or "").split(None, 1)
    payload = parts[1].strip()[:2000] if len(parts) == 2 and parts[1].strip() else ""

    if reply_msg is None and not payload:
        await message.reply_text("Reply to a post or run <code>/broadcast &lt;message&gt;</code>.", parse_mode=enums.ParseMode.HTML)
        return

    sent = failed = blocked = deleted = 0
    cursor = db.col.find({"bot_blocked": {"$ne": True}}, {"id": 1, "user_id": 1})
    async for doc in cursor:
        uid = doc.get("id") or doc.get("user_id")
        if not uid:
            continue
        try:
            if reply_msg is not None:
                await reply_msg.copy(chat_id=int(uid))
            else:
                await client.send_message(int(uid), payload, disable_web_page_preview=True)
            sent += 1
        except FloodWait as fw:
            await asyncio.sleep(float(fw.value) + 1.0)
            try:
                if reply_msg is not None:
                    await reply_msg.copy(chat_id=int(uid))
                else:
                    await client.send_message(int(uid), payload, disable_web_page_preview=True)
                sent += 1
            except Exception:
                failed += 1
        except UserIsBlocked:
            blocked += 1
            await db.update_user_fields(int(uid), {"bot_blocked": True, "blocked_reason": "user_blocked"})
        except (InputUserDeactivated, PeerIdInvalid):
            deleted += 1
            await db.update_user_fields(int(uid), {"is_deleted": True})
        except Exception:
            failed += 1
        await asyncio.sleep(0.08)

    await record_audit(
        getattr(db, "_client", None),
        actor_id=int(message.from_user.id),
        action="broadcast",
        detail=f"sent={sent} blocked={blocked} deleted={deleted} failed={failed}",
    )
    await message.reply_text(
        f"Broadcast complete: <code>{sent}</code> sent, <code>{blocked}</code> blocked, "
        f"<code>{deleted}</code> deleted, <code>{failed}</code> failed.",
        parse_mode=enums.ParseMode.HTML,
    )


@Client.on_callback_query(filters.regex(r"^ops_"), group=1)
async def ops_callbacks(client: Client, query: CallbackQuery) -> None:
    if not query.from_user or not _is_admin(query.from_user.id):
        await query.answer("Admin access required.", show_alert=True)
        return

    uid = int(query.from_user.id)
    data = query.data or ""
    coord = _get_coordinator(client)

    if data == "ops_sweep":
        expired, finished = coord.sweep_stale() if coord is not None else ([], [])
        await record_audit(
            getattr(db, "_client", None),
            actor_id=uid,
            action="ops_sweep",
            detail=f"expired={len(expired)} finished={len(finished)}",
        )
        await query.answer(f"Swept {len(expired)} expired, {len(finished)} finished.")
    elif data == "ops_errors":
        errs = get_recent_logs(limit=12, errors_only=True)
        if not errs:
            await query.answer("No recent errors in buffer.", show_alert=True)
            return
        lines = [f"* <code>{_esc(e.get('ts'), '', 19)}</code> {_esc(e.get('msg'), '', 180)}" for e in errs]
        if query.message:
            await query.message.reply_text(
                "<b>Recent Errors</b>\n" + "\n".join(lines),
                parse_mode=enums.ParseMode.HTML,
                disable_web_page_preview=True,
            )
        await query.answer("Posted recent errors.")
        return
    elif data == "ops_export":
        raw_bytes = export_logs_json(limit=200, errors_only=False)
        bio = io.BytesIO(raw_bytes)
        bio.name = "cantarella_logs.json"
        if query.message:
            await query.message.reply_document(bio, caption="Recent Cantarella log export")
        await query.answer("Exported logs.")
        return
    elif data == "ops_ttl":
        await ensure_audit_ttl_index(getattr(db, "_client", None), db_name=DB_NAME)
        record_lifecycle("OPS_TTL_ENSURED", f"db={DB_NAME}")
        await query.answer("Audit TTL index verified.", show_alert=True)
        return
    else:
        await query.answer("Refreshed.")

    if query.message:
        try:
            await query.message.edit_text(
                await _build_ops_text(client),
                reply_markup=_ops_keyboard(),
                parse_mode=enums.ParseMode.HTML,
                disable_web_page_preview=True,
            )
        except Exception:
            pass
