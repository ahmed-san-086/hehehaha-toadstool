from __future__ import annotations

import asyncio
import functools
import logging
import os
import signal
import sys
import traceback
from typing import Any

from pyrogram import Client, idle
from pyrogram.handlers import MessageHandler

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

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(line_buffering=True)
    except Exception:
        pass

logging.basicConfig(
    level=getattr(logging, str(LOG_LEVEL or "INFO").upper(), logging.INFO),
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    stream=sys.stdout,
    force=True,
)
install_log_capture(level=getattr(logging, str(LOG_LEVEL or "INFO").upper(), logging.INFO))
logger = logging.getLogger("cantarella.bot")


def _emit(msg: str) -> None:
    print(msg, file=sys.stdout, flush=True)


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


def _wrap_handler_diagnostics(client: Client) -> None:
    dispatcher = getattr(client, "dispatcher", None)
    groups = getattr(dispatcher, "groups", None)
    if not isinstance(groups, dict):
        return

    for group_id, handlers in groups.items():
        for handler in handlers:
            orig_cb = getattr(handler, "callback", None)
            if orig_cb is None or getattr(orig_cb, "_cantarella_diag_wrapped", False):
                continue

            @functools.wraps(orig_cb)
            async def _wrapped_cb(cli: Client, update: Any, _cb=orig_cb, _grp=group_id) -> Any:
                uid = getattr(getattr(update, "from_user", None), "id", None)
                text = getattr(update, "text", None)
                if text and str(text).startswith("/"):
                    _emit(f"[DIAG] recv group={_grp} uid={uid} cmd={str(text).splitlines()[0][:64]}")
                try:
                    return await _cb(cli, update)
                except Exception as exc:
                    _emit(f"[DIAG_ERR] group={_grp} uid={uid} {type(exc).__name__}: {exc}")
                    traceback.print_exc(file=sys.stdout)
                    sys.stdout.flush()
                    raise

            _wrapped_cb._cantarella_diag_wrapped = True
            handler.callback = _wrapped_cb


async def _raw_probe(cli: Client, msg: Any) -> None:
    uid = getattr(getattr(msg, "from_user", None), "id", None)
    chat_id = getattr(getattr(msg, "chat", None), "id", None)
    text = getattr(msg, "text", None)
    _emit(f"[RAW_PROBE] chat={chat_id} from={uid} text={text!r}")


def _install_signal_handlers(loop: asyncio.AbstractEventLoop, stop_event: asyncio.Event) -> None:
    def _trigger_stop() -> None:
        record_lifecycle("BOT_STOPPING", "signal_received", level=logging.WARNING)
        _emit("[STOP] Signal received, shutting down.")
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

    _emit(
        f"[BOOT] pid={os.getpid()} api_id_set={bool(_parse_int(API_ID, 0))} "
        f"token_set={bool(BOT_TOKEN)} owner={owner_int} admins={len(admin_set)}"
    )

    for warning in validate_config():
        logger.warning("Config check: %s", warning)
        record_lifecycle("CONFIG_WARNING", warning, level=logging.WARNING)
        _emit(f"[CONFIG_WARN] {warning}")

    record_lifecycle("BOT_STARTING", f"pid={os.getpid()} max_concurrent={MAX_CONCURRENT}")
    start_keep_alive()
    _emit("[KEEP_ALIVE] Started web server.")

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
    _emit("[UI] Registered UI handlers.")

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    _install_signal_handlers(loop, stop_event)

    try:
        _emit("[START] Connecting Telegram client...")
        await app.start()
        app.coordinator = coordinator
        app.add_handler(MessageHandler(_raw_probe), group=-1)
        _wrap_handler_diagnostics(app)

        me = await app.get_me()
        _emit(
            f"[TELEGRAM_CONNECTED] id={getattr(me, 'id', None)} "
            f"username=@{getattr(me, 'username', '')}"
        )

        try:
            await db.ensure_indexes()
            _emit("[DB] ensure_indexes OK.")
        except Exception as exc:
            _emit(f"[DB_WARN] ensure_indexes failed: {type(exc).__name__}: {exc}")

        try:
            await ensure_audit_ttl_index(db_client, db_name=DB_NAME, collection_name=AUDIT_COLLECTION)
            _emit("[DB] audit TTL index OK.")
        except Exception as exc:
            _emit(f"[DB_WARN] audit TTL index failed: {type(exc).__name__}: {exc}")

        record_lifecycle(
            "BOT_ONLINE",
            f"admins={len(admin_set)} max_batch={MAX_BATCH_RANGE} free_limit={FREE_DAILY_LIMIT}",
        )
        _emit(f"[BOT_ONLINE] Ready for updates (max_batch={MAX_BATCH_RANGE}).")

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
        _emit("[STOP] Task cancelled.")
    except Exception as exc:
        record_lifecycle("BOT_CRASHED", f"{type(exc).__name__}: {exc}", level=logging.CRITICAL)
        _emit(f"[FATAL_STARTUP] {type(exc).__name__}: {exc}")
        traceback.print_exc(file=sys.stdout)
        sys.stdout.flush()
        raise
    finally:
        record_lifecycle("BOT_STOPPING", "shutdown_cleanup", level=logging.WARNING)
        _emit("[CLEANUP] Stopping client and web server...")
        try:
            if app.is_initialized:
                await app.stop()
        except Exception as exc:
            _emit(f"[CLEANUP_WARN] app.stop error: {type(exc).__name__}: {exc}")
        stop_keep_alive()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        record_lifecycle("BOT_STOPPING", "keyboard_interrupt", level=logging.WARNING)
        _emit("[STOP] KeyboardInterrupt.")
        sys.exit(0)
