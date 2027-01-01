from __future__ import annotations

import asyncio
import logging
import os
import shutil
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Awaitable, Callable

from pyrogram import Client, enums, filters
from pyrogram.types import Message

from cantarella.batch_runtime import (
    DEFAULT_PACING_KEY,
    PACING_PRESETS,
    normalize_pacing_key,
    pacing_label,
    wait_random_pacing,
)
from cantarella.log_buffer import record_lifecycle
from config import DOWNLOADS_DIR, MAX_TEMP_FILE_MB
from database.db import db

logger = logging.getLogger("cantarella.start")

ACTIVE_TASKS: dict[int, asyncio.Task[Any]] = {}
CANCEL_FLAGS: set[int] = set()

MAX_BATCH_RANGE = max(1, int((os.environ.get("MAX_BATCH_RANGE") or "50").strip() or 50))
FREE_DAILY_LIMIT = max(1, int((os.environ.get("FREE_DAILY_LIMIT") or "10").strip() or 10))

_default_low, _default_high = PACING_PRESETS[DEFAULT_PACING_KEY]
batch_temp = SimpleNamespace(
    PACING={"min_delay": _default_low, "max_delay": _default_high},
    FLOOD_STATS={"hits": 0, "last_wait": 0.0},
    LAST_BATCH={"copied": 0, "skipped": 0, "fetched": 0, "reason": "none"},
)

ItemProcessor = Callable[[int, int, int], Awaitable[Any]]


def _get_coordinator(client: Client) -> Any:
    coord = getattr(client, "coordinator", None)
    if coord is not None:
        return coord
    try:
        import bot as bot_mod

        return getattr(bot_mod, "coordinator", None)
    except Exception:
        return None


def is_batch_cancelled(user_id: int) -> bool:
    uid = int(user_id)
    task = ACTIVE_TASKS.get(uid)
    return uid in CANCEL_FLAGS or (task is not None and task.cancelled())


def cleanup_user_downloads(user_id: int, base_dir: str = DOWNLOADS_DIR) -> int:
    """Remove per-user staging directory under downloads/ to protect 512 MB RAM/disk."""
    uid = int(user_id)
    root = Path(base_dir or "downloads").resolve()
    target = (root / f"u_{uid}").resolve()
    if root not in target.parents or not target.exists():
        return 0
    removed = 0
    for item in target.rglob("*"):
        if item.is_file() or item.is_symlink():
            try:
                removed += item.stat().st_size
            except OSError:
                pass
    try:
        shutil.rmtree(target, ignore_errors=True)
    except OSError as exc:
        logger.warning("Failed to clean downloads for uid=%s: %s", uid, exc)
    return removed


def verify_downloaded_file(file_path: str | os.PathLike[str], *, min_bytes: int = 1) -> int:
    """Verify file exists, meets minimum byte threshold, and stays within temp budget."""
    path = Path(file_path)
    if not path.exists() or not path.is_file():
        raise FileNotFoundError(f"Downloaded file missing: {path}")
    size = path.stat().st_size
    if size < min_bytes:
        raise ValueError(f"Truncated or empty file ({size} bytes): {path}")
    max_bytes = int(float(MAX_TEMP_FILE_MB) * 1024 * 1024)
    if size > max_bytes:
        raise ValueError(f"File exceeds MAX_TEMP_FILE_MB ({size} > {max_bytes}): {path}")
    return size


def record_flood_wait(wait_seconds: float) -> None:
    sec = max(0.0, float(wait_seconds))
    batch_temp.FLOOD_STATS["hits"] = int(batch_temp.FLOOD_STATS.get("hits", 0)) + 1
    batch_temp.FLOOD_STATS["last_wait"] = round(sec, 2)


async def get_user_pacing_key(user_id: int) -> str:
    uid = int(user_id)
    doc = await db.get_user(uid) or {}
    return normalize_pacing_key(doc.get("pacing_range", DEFAULT_PACING_KEY))


async def _increment_usage_counters(user_id: int, copied: int) -> None:
    if copied <= 0:
        return
    await db.increment_daily_usage(int(user_id), int(copied))


async def run_coordinated_batch(
    client: Client,
    user_id: int,
    item_ids: list[int],
    process_item: ItemProcessor,
    *,
    label: str = "batch",
    status_message: Message | None = None,
    count_toward_quota: bool = True,
) -> dict[str, int]:
    """Run a bounded batch with slot acquisition, /cancel support, pacing, and cleanup."""
    uid = int(user_id)
    current_task = asyncio.current_task()
    coord = _get_coordinator(client)

    CANCEL_FLAGS.discard(uid)
    if current_task is not None:
        ACTIVE_TASKS[uid] = current_task

    acquired = True
    if coord is not None:
        acquired = coord.acquire(uid, label=label, task=current_task)
        if not acquired:
            return {"total": len(item_ids), "done": 0, "failed": 0, "cancelled": 0, "busy": 1}
        coord.register_task(uid, current_task)

    total = len(item_ids)
    done = 0
    failed = 0
    cancelled = 0
    pacing_key = await get_user_pacing_key(uid)
    low, high = PACING_PRESETS[pacing_key]
    batch_temp.PACING["min_delay"] = low
    batch_temp.PACING["max_delay"] = high
    started_mono = time.monotonic()

    try:
        for idx, item_id in enumerate(item_ids, start=1):
            if is_batch_cancelled(uid):
                cancelled = 1
                break

            item_t0 = time.monotonic()
            try:
                if coord is not None and getattr(coord, "io_semaphore", None) is not None:
                    async with coord.io_semaphore:
                        result = await process_item(item_id, idx, total)
                else:
                    result = await process_item(item_id, idx, total)

                done += 1
                elapsed_ms = int((time.monotonic() - item_t0) * 1000)
                size_bytes = int(result) if isinstance(result, (int, float)) and result > 0 else 0
                logger.info(
                    "Batch item ok uid=%s item=%s idx=%s/%s bytes=%s elapsed_ms=%s",
                    uid,
                    item_id,
                    idx,
                    total,
                    size_bytes,
                    elapsed_ms,
                )
                if coord is not None:
                    coord.heartbeat(
                        uid,
                        done_items=done,
                        total_items=total,
                        last_ok_id=int(item_id),
                    )
            except asyncio.CancelledError:
                cancelled = 1
                raise
            except Exception as exc:
                failed += 1
                logger.warning("Batch item failed uid=%s item=%s: %s", uid, item_id, exc)

            if idx < total:
                if is_batch_cancelled(uid):
                    cancelled = 1
                    break
                delay = await wait_random_pacing(pacing_key)
                if coord is not None:
                    coord.heartbeat(uid, last_pacing_delay=delay)

        if count_toward_quota and done > 0:
            try:
                await _increment_usage_counters(uid, done)
            except Exception as exc:
                logger.warning("Usage counter update failed uid=%s: %s", uid, exc)

        reason = "cancelled" if cancelled else ("partial_fail" if failed else "ok")
        batch_temp.LAST_BATCH = {
            "copied": done,
            "skipped": failed,
            "fetched": total,
            "reason": reason,
        }

        if status_message is not None:
            state = "Cancelled" if cancelled else "Completed"
            elapsed_sec = round(time.monotonic() - started_mono, 1)
            await status_message.edit_text(
                f"<b>Batch {state}</b> ({pacing_label(pacing_key)})\n"
                f"Done: <code>{done}/{total}</code> · Failed: <code>{failed}</code> · Time: <code>{elapsed_sec}s</code>",
                parse_mode=enums.ParseMode.HTML,
            )
        return {"total": total, "done": done, "failed": failed, "cancelled": cancelled, "busy": 0}
    finally:
        CANCEL_FLAGS.discard(uid)
        if ACTIVE_TASKS.get(uid) is current_task:
            ACTIVE_TASKS.pop(uid, None)
        freed_bytes = cleanup_user_downloads(uid)
        if freed_bytes:
            logger.info("Cleaned %s bytes in downloads/u_%s", freed_bytes, uid)
        if coord is not None and acquired:
            coord.release(uid)


@Client.on_message(filters.private, group=2)
async def auto_refresh_user_profile(client: Client, message: Message) -> None:
    user = message.from_user
    if not user:
        return
    full_name = " ".join(p for p in (user.first_name, user.last_name) if p).strip() or "User"
    try:
        await db.refresh_user_profile(
            int(user.id),
            name=full_name,
            username=user.username or "",
            clear_blocked=True,
        )
    except Exception as exc:
        logger.debug("Profile refresh skipped uid=%s: %s", user.id, exc)


@Client.on_message(filters.command("cancel") & filters.private, group=1)
async def cancel_batch_cmd(client: Client, message: Message) -> None:
    if not message.from_user:
        return
    uid = int(message.from_user.id)
    CANCEL_FLAGS.add(uid)

    task = ACTIVE_TASKS.get(uid)
    coord = _get_coordinator(client)
    cancelled_task = False

    if task is not None and not task.done():
        task.cancel()
        cancelled_task = True

    if coord is not None:
        coord.release(uid)

    freed_bytes = cleanup_user_downloads(uid)
    record_lifecycle(
        "BATCH_CANCEL",
        f"uid={uid} task_cancelled={cancelled_task} freed_bytes={freed_bytes}",
    )
    if cancelled_task:
        await message.reply_text("Batch cancellation requested. Cleaning temp files and releasing slot.")
    else:
        await message.reply_text("No active batch found; cleared stale slot lock and temp files.")
