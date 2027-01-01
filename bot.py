from __future__ import annotations

import asyncio
import logging
import os
import signal
import sys
from typing import Any

from pyrogram import Client, idle

from cantarella.batch_runtime import BatchCoordinator
from cantarella.log_buffer import install_log_capture, record_lifecycle
from cantarella.ui_router import register_ui_handlers
from config import (
    ADMINS,
    API_HASH,
    API_ID,
    AUDIT_COLLECTION,
    BATCH_LEASE_TTL_SEC,
    BOT_TOKEN,
    DB_NAME,
    FREE_DAILY_LIMIT,
    LOG_LEVEL,
    MAX_BATCH_RANGE,
    MAX_CONCURRENT,
    OWNER_ID,
    PROGRESS_MIN_INTERVAL_SEC,
    WORKERS,
    validate_config,
)
from database.db import db
from database.db_reliability import ensure_audit_ttl_index
from keep_alive import start_keep_alive, stop_keep_alive

install_log_capture(level=getattr(logging, LOG_LEVEL, logging.INFO))
logger = logging.getLogger("cantarella.bot")


def _parse_int(value: Any, default: int = 0) -> int:
    try:
        return int(str(value).strip())
    except Exception:
        return default


def _build_admin_set() -> set[int]:
    admins: set[int] = set()
    owner = _parse_int(OWNER_ID, 0)
    if owner:
        admins.add(owner)
    if isinstance(ADMINS, (list, tuple, set)):
        for item in ADMINS:
            uid = _parse_int(item, 0)
            if uid:
                admins.add(uid)
    elif ADMINS:
        uid = _parse_int(ADMINS, 0)
        if uid:
            admins.add(uid)
    return admins


coordinator = BatchCoordinator(
    max_concurrent=MAX_CONCURRENT,
    lease_ttl_sec=BATCH_LEASE_TTL_SEC,
    io_concurrency=MAX_CONCURRENT,
    min_progress_interval_sec=PROGRESS_MIN_INTERVAL_SEC,
)

app = Client(
    name="cantarella_bot",
    api_id=_parse_int(API_ID, 0),
    api_hash=str(API_HASH),
    bot_token=str(BOT_TOKEN),
    workers=WORKERS,
    plugins={"root": "cantarella"},
)
app.coordinator = coordinator


def _install_signal_handlers(loop: asyncio.AbstractEventLoop, stop_event: asyncio.Event) -> None:
    def _trigger_stop() -> None:
        record_lifecycle("BOT_STOPPING", "signal_received", level=logging.WARNING)
        if not stop_event.is_set():
            stop_event.set()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, _trigger_stop)
        except NotImplementedError:
            pass


async def main() -> None:
    admin_set = _build_admin_set()
    owner_int = _parse_int(OWNER_ID, 0)

    for warning in validate_config():
        logger.warning("Config check: %s", warning)
        record_lifecycle("CONFIG_WARNING", warning, level=logging.WARNING)

    record_lifecycle("BOT_STARTING", f"pid={os.getpid()} max_concurrent={MAX_CONCURRENT}")
    start_keep_alive()

    db_client = getattr(db, "_client", None)
    audit_col = db_client[DB_NAME][AUDIT_COLLECTION] if db_client is not None else None

    register_ui_handlers(
        app,
        db_client=db_client,
        users_col=db.col,
        audit_col=audit_col,
        coordinator=coordinator,
        admins=admin_set,
        owner_id=owner_int,
        free_limit=FREE_DAILY_LIMIT,
        max_batch=MAX_BATCH_RANGE,
        max_concurrent=MAX_CONCURRENT,
    )

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    _install_signal_handlers(loop, stop_event)

    try:
        await app.start()
        app.coordinator = coordinator

        await db.ensure_indexes()
        await ensure_audit_ttl_index(db_client, db_name=DB_NAME, collection_name=AUDIT_COLLECTION)

        record_lifecycle(
            "BOT_ONLINE",
            f"admins={len(admin_set)} max_batch={MAX_BATCH_RANGE} free_limit={FREE_DAILY_LIMIT}",
        )
        logger.info("Cantarella online (admins=%s, max_batch=%s)", len(admin_set), MAX_BATCH_RANGE)

        idle_task = asyncio.create_task(idle())
        wait_task = asyncio.create_task(stop_event.wait())
        _, pending = await asyncio.wait(
            {idle_task, wait_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
    except asyncio.CancelledError:
        record_lifecycle("BOT_STOPPING", "task_cancelled", level=logging.WARNING)
    except Exception as exc:
        record_lifecycle("BOT_CRASHED", f"{type(exc).__name__}: {exc}", level=logging.CRITICAL)
        logger.exception("Fatal error in Cantarella main loop")
        raise
    finally:
        record_lifecycle("BOT_STOPPING", "shutdown_cleanup", level=logging.WARNING)
        try:
            if app.is_initialized:
                await app.stop()
        except Exception as exc:
            logger.warning("Error stopping Pyrogram client: %s", exc)
        stop_keep_alive()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        record_lifecycle("BOT_STOPPING", "keyboard_interrupt", level=logging.WARNING)
        sys.exit(0)
