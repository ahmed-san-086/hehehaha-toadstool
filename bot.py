from __future__ import annotations

import asyncio
import logging
import os
import signal
import sys

from pyrogram import Client, idle

from cantarella import (
    caption,
    ops,
    premium,
    settings,
    start,
    strings,
    thumbnail,
    ui_router,
    words,
)
from cantarella.batch_runtime import BatchCoordinator
from config import ADMINS, API_HASH, API_ID, BOT_TOKEN, OWNER_ID
from database.db import FREE_DAILY_LIMIT, db

try:
    from keep_alive import start_keep_alive
except Exception:
    start_keep_alive = None

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger("cantarella.bot")

MAX_BATCH_RANGE = int(os.environ.get("MAX_BATCH_RANGE", "50"))
MAX_CONCURRENT = int(os.environ.get("MAX_CONCURRENT", "1"))


def _parse_int(val: object, default: int = 0) -> int:
    try:
        return int(str(val).strip())
    except Exception:
        return default


def _admin_ids() -> set[int]:
    ids: set[int] = set()
    owner_int = _parse_int(OWNER_ID, 0)
    if owner_int:
        ids.add(owner_int)
    try:
        if isinstance(ADMINS, (list, tuple, set)):
            for item in ADMINS:
                parsed = _parse_int(item, 0)
                if parsed:
                    ids.add(parsed)
        elif ADMINS:
            parsed = _parse_int(ADMINS, 0)
            if parsed:
                ids.add(parsed)
    except Exception as exc:
        logger.debug("Failed to parse ADMINS: %s", exc)
    return ids


def _validate_env() -> None:
    missing = [name for name in ("API_ID", "API_HASH", "BOT_TOKEN") if not os.environ.get(name)]
    if missing and (not API_ID or not API_HASH or not BOT_TOKEN):
        logger.warning("Missing explicit env keys (%s); relying on config defaults.", ", ".join(missing))


def _install_signal_handlers(loop: asyncio.AbstractEventLoop, stop_event: asyncio.Event) -> None:
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass


async def _run_bot() -> None:
    _validate_env()

    if callable(start_keep_alive):
        try:
            start_keep_alive()
        except Exception as exc:
            logger.warning("Keep-alive server skipped: %s", exc)

    app = Client(
        name="cantarella_bot",
        api_id=_parse_int(API_ID, 0),
        api_hash=str(API_HASH or ""),
        bot_token=str(BOT_TOKEN or ""),
        plugins={"root": "cantarella"},
        workers=2,
        in_memory=True,
        sleep_threshold=60,
    )

    coordinator = getattr(start, "COORDINATOR", None)
    if not isinstance(coordinator, BatchCoordinator):
        coordinator = BatchCoordinator(
            max_concurrent=MAX_CONCURRENT,
            lease_ttl_sec=3600.0,
            io_concurrency=1,
        )

    admin_set = _admin_ids()
    owner_int = _parse_int(OWNER_ID, 0)

    ui_router.register_ui_handlers(
        app,
        db_client=db.db,
        users_col=db.col,
        audit_col=db.audit_col,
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

    await app.start()
    try:
        await db.ensure_indexes()
    except Exception as exc:
        logger.warning("Database index setup skipped: %s", exc)

    # Keep plugin module references active for static checks and registries.
    _ = (caption, ops, premium, settings, strings, thumbnail, words)
    logger.info(
        "Cantarella online | admins=%d | free_limit=%d | max_batch=%d | max_concurrent=%d",
        len(admin_set),
        FREE_DAILY_LIMIT,
        MAX_BATCH_RANGE,
        MAX_CONCURRENT,
    )

    try:
        idle_task = asyncio.create_task(idle())
        wait_task = asyncio.create_task(stop_event.wait())
        done, pending = await asyncio.wait(
            {idle_task, wait_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            task.cancel()
        for task in done:
            try:
                task.result()
            except Exception:
                pass
    finally:
        try:
            coordinator.sweep_stale()
        except Exception:
            pass
        try:
            await app.stop()
        except Exception as exc:
            logger.warning("Clean shutdown warning: %s", exc)


def main() -> None:
    try:
        asyncio.run(_run_bot())
    except KeyboardInterrupt:
        logger.info("Shutdown requested via keyboard interrupt.")
    except Exception as exc:
        logger.exception("Fatal bot error: %s", exc)
        sys.exit(1)


if __name__ == "__main__":
    main()
