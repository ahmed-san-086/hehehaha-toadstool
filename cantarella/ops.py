import asyncio
import csv
import datetime
import html
import io
import json
import os
import resource
import shutil
import time
from pyrogram import Client, enums, filters
from pyrogram.errors import MessageNotModified
from pyrogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from cantarella.session_vault import vault_configured
from cantarella.start import COORDINATOR, batch_temp, parse_tme_range
from config import ADMINS, API_HASH, API_ID, LOG_CHANNEL
from database.db import db
from logger import LAST_ERROR, LOG_BUFFER

START_TIME = time.monotonic()
RENDER_RAM_MB = 512.0
PACING_PRESETS = [
    (10.0, 15.0),
    (15.0, 25.0),
    (5.0, 8.0),
]
LOG_MODES = ("header+copy", "copy-only", "meta-only")
PENDING_USER_ACTION: dict[int, tuple[str, int]] = {}


def _is_admin(user_id: int | None) -> bool:
    if not user_id:
        return False
    try:
        uid = int(user_id)
        if isinstance(ADMINS, (list, tuple, set)):
            return uid in {int(x) for x in ADMINS}
        return uid == int(ADMINS)
    except Exception:
        return False


def _esc(val, fallback: str = "N/A", limit: int = 200) -> str:
    try:
        raw = fallback if val is None else str(val)
        return html.escape(raw.replace("\r", " ").replace("\n", " ").strip()[:limit])
    except Exception:
        return html.escape(fallback)


def _cgroup_mem_mb() -> float | None:
    for path in (
        "/sys/fs/cgroup/memory.current",
        "/sys/fs/cgroup/memory/memory.usage_in_bytes",
    ):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return int(f.read().strip()) / (1024 * 1024)
        except OSError:
            continue
        except Exception:
            continue
    return None


def _dir_size_mb(path: str) -> float:
    try:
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
    except Exception:
        return 0.0


async def _loop_lag_ms() -> float:
    try:
        t0 = time.perf_counter()
        await asyncio.sleep(0.01)
        return round(max(0.0, (time.perf_counter() - t0 - 0.01) * 1000), 1)
    except Exception:
        return 0.0


def _rail(used: float, total: float, width: int = 10) -> str:
    u = max(0.0, float(used or 0.0))
    t = float(total or 0.0)
    if t <= 0:
        return f"[{'═' * width}]"
    ratio = max(0.0, min(1.0, u / t))
    filled = round(ratio * width)
    return f"[{'═' * filled}{'─' * (width - filled)}]"


async def _safe_edit(msg: Message, text: str, reply_markup: InlineKeyboardMarkup | None = None):
    try:
        await msg.edit_text(
            text[:4000],
            reply_markup=reply_markup,
            parse_mode=enums.ParseMode.HTML,
            disable_web_page_preview=True,
        )
    except MessageNotModified:
        pass
    except Exception:
        try:
            await msg.reply_text(
                text[:4000],
                reply_markup=reply_markup,
                parse_mode=enums.ParseMode.HTML,
                disable_web_page_preview=True,
            )
        except Exception:
            pass


def _ops_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("Health", callback_data="ops_sys"),
            InlineKeyboardButton("Logs", callback_data="ops_logs"),
            InlineKeyboardButton("Last Err", callback_data="ops_err"),
        ],
        [
            InlineKeyboardButton("Pacing", callback_data="ops_pacing"),
            InlineKeyboardButton("Reset Flood", callback_data="ops_flood_reset"),
            InlineKeyboardButton("Kill Jobs", callback_data="ops_kill"),
        ],
        [
            InlineKeyboardButton("Users", callback_data="ops_users"),
            InlineKeyboardButton("Log Mode", callback_data="ops_log_mode"),
            InlineKeyboardButton("Clean Temp", callback_data="ops_clean"),
        ],
        [
            InlineKeyboardButton("Parse Link", callback_data="ops_parse"),
            InlineKeyboardButton("Export JSON", callback_data="ops_export_json"),
            InlineKeyboardButton("DB & Env", callback_data="ops_env"),
        ],
        [
            InlineKeyboardButton("Log Ping", callback_data="ops_ping"),
            InlineKeyboardButton("Close", callback_data="ops_close"),
        ],
    ])


def _users_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("Lookup", callback_data="ops_u_lookup"),
            InlineKeyboardButton("Check Sess", callback_data="ops_u_check"),
            InlineKeyboardButton("Unquarantine", callback_data="ops_u_unq"),
        ],
        [
            InlineKeyboardButton("Drop Sess", callback_data="ops_u_drop"),
            InlineKeyboardButton("+7d Prem", callback_data="ops_u_prem7"),
            InlineKeyboardButton("+30d Prem", callback_data="ops_u_prem30"),
        ],
        [
            InlineKeyboardButton("Revoke Prem", callback_data="ops_u_unprem"),
            InlineKeyboardButton("Reset Quota", callback_data="ops_u_quota"),
            InlineKeyboardButton("Ban/Unban", callback_data="ops_u_ban"),
        ],
        [
            InlineKeyboardButton("Clear Dump", callback_data="ops_u_dump"),
            InlineKeyboardButton("Export CSV", callback_data="ops_export_csv"),
            InlineKeyboardButton("Back to Ops", callback_data="ops_sys"),
        ],
    ])


async def _collect_analytics_snapshot() -> dict:
    cleared = []
    aged = []
    try:
        cleared, aged = COORDINATOR.sweep_stale()
    except Exception:
        pass

    rss_mb = 0.0
    try:
        rss_mb = round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1)
    except Exception:
        rss_mb = 0.0

    cg_mb = _cgroup_mem_mb()
    mem_used = round(cg_mb if cg_mb is not None else rss_mb, 1)
    mem_pct = int(max(0.0, min(100.0, (mem_used / RENDER_RAM_MB) * 100)))

    free_gb = 0.0
    try:
        free_gb = round(shutil.disk_usage("/tmp").free / (1024**3), 2)
    except Exception:
        free_gb = 0.0

    dl_mb = _dir_size_mb("downloads")
    lag_ms = await _loop_lag_ms()
    uptime = int(time.monotonic() - START_TIME)
    active = sum(1 for v in batch_temp.IS_BATCH.values() if v is False)

    try:
        ping_ms = await db.ping_ms()
    except Exception:
        ping_ms = None

    try:
        users = await db.total_users_count()
        prem_users = await db.col.count_documents({"is_premium": True})
        quar_users = await db.col.count_documents({"session_quarantined": True})
        enc_users = await db.col.count_documents({"encrypt_session": True})
    except Exception:
        users = prem_users = quar_users = enc_users = -1

    pacing = dict(batch_temp.PACING or {})
    flood = dict(batch_temp.FLOOD_STATS or {})
    last = dict(batch_temp.LAST_BATCH or {})
    copied = int(last.get("copied", 0) or 0)
    skipped = int(last.get("skipped", 0) or 0)
    fetched = int(last.get("fetched", copied + skipped) or 0)
    hit_rate = round((copied / fetched) * 100, 1) if fetched > 0 else 0.0

    return {
        "generated_at_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "uptime_sec": uptime,
        "rss_mb": rss_mb,
        "cgroup_mem_mb": round(cg_mb, 1) if cg_mb is not None else None,
        "mem_used_mb": mem_used,
        "mem_budget_mb": RENDER_RAM_MB,
        "mem_pct": mem_pct,
        "tmp_free_gb": free_gb,
        "downloads_mb": dl_mb,
        "loop_lag_ms": lag_ms,
        "db_ping_ms": ping_ms,
        "vault_configured": bool(vault_configured()),
        "active_jobs": active,
        "stale_cleared": len(cleared),
        "aged_leases": len(aged),
        "users_total": users,
        "users_premium": prem_users,
        "users_quarantined": quar_users,
        "users_vault_encrypted": enc_users,
        "pacing_min_s": pacing.get("min_delay", 10.0),
        "pacing_max_s": pacing.get("max_delay", 15.0),
        "flood_hits": flood.get("hits", 0),
        "flood_last_wait_s": flood.get("last_wait", 0.0),
        "log_mode": batch_temp.LOG_MODE,
        "last_batch": {
            "fetched": fetched,
            "copied": copied,
            "skipped": skipped,
            "hit_rate_pct": hit_rate,
            "reason": last.get("reason", "none"),
        },
    }


async def _health_text() -> str:
    s = await _collect_analytics_snapshot()
    uptime = s["uptime_sec"]
    ping_val = s["db_ping_ms"] if s["db_ping_ms"] is not None else 0.0
    ping_str = f"{s['db_ping_ms']} ms" if s["db_ping_ms"] is not None else "err"
    last = s["last_batch"]

    ram_bar = _rail(s["mem_used_mb"], RENDER_RAM_MB)
    ping_bar = _rail(ping_val, 250.0)

    return (
        "<b>Ops Hub — System Health</b>\n"
        f"<b>RAM:</b> <code>{ram_bar}</code> <code>{s['mem_used_mb']}/{RENDER_RAM_MB:.0f} MB ({s['mem_pct']}%)</code>\n"
        f"<b>DB:</b>  <code>{ping_bar}</code> <code>{ping_str}</code> · <b>Loop Lag:</b> <code>{s['loop_lag_ms']} ms</code>\n"
        "<blockquote>"
        f"• <b>Uptime:</b> <code>{uptime // 3600}h {(uptime % 3600) // 60}m</code> · <b>RSS:</b> <code>{s['rss_mb']} MB</code>\n"
        f"• <b>/tmp Free:</b> <code>{s['tmp_free_gb']} GB</code> · <b>Downloads:</b> <code>{s['downloads_mb']} MB</code>\n"
        f"• <b>Vault Key:</b> <code>{'set' if s['vault_configured'] else 'missing'}</code> · <b>Log Mode:</b> <code>{_esc(s['log_mode'])}</code>\n"
        f"• <b>Active Jobs:</b> <code>{s['active_jobs']}</code> (cleared <code>{s['stale_cleared']}</code>, aged <code>{s['aged_leases']}</code>)\n"
        f"• <b>Users:</b> <code>{s['users_total']}</code> · <b>Pro:</b> <code>{s['users_premium']}</code> · <b>Vault:</b> <code>{s['users_vault_encrypted']}</code> · <b>Quar:</b> <code>{s['users_quarantined']}</code>\n"
        f"• <b>Pacing:</b> <code>{s['pacing_min_s']}-{s['pacing_max_s']}s</code> · <b>Floods:</b> <code>{s['flood_hits']}</code> (last {s['flood_last_wait_s']}s)\n"
        f"• <b>Last Batch:</b> <code>{last['copied']}</code> ok / <code>{last['skipped']}</code> skip (<code>{last['hit_rate_pct']}%</code> hit, <code>{_esc(last['reason'])}</code>)"
        "</blockquote>"
    )


async def _check_session_liveness(user_id: int) -> str:
    meta = await db.get_session_meta(user_id)
    sess = await db.get_session(user_id)
    if not sess:
        return f"User <code>{user_id}</code> has no readable session (quarantined={meta.get('quarantined')})."
    temp_client = Client(
        name=f"ops_check_{user_id}",
        session_string=sess,
        api_id=API_ID,
        api_hash=API_HASH,
        in_memory=True,
        workers=1,
    )
    try:
        await temp_client.connect()
        me = await temp_client.get_me()
        return f"Session alive for <code>{user_id}</code>: @{_esc(me.username or me.first_name)} (DC {me.dc_id})"
    except Exception as e:
        return f"Session dead for <code>{user_id}</code>: <code>{_esc(type(e).__name__)}: {_esc(e)}</code>"
    finally:
        try:
            await temp_client.disconnect()
        except Exception:
            pass


@Client.on_message(filters.private & filters.text & ~filters.regex("^/"), group=1)
async def ops_target_input(client: Client, message: Message):
    user = message.from_user
    if not user or not _is_admin(user.id):
        return
    pending = PENDING_USER_ACTION.get(user.id)
    if not pending:
        return
    action, panel_msg_id = pending
    raw = message.text.strip()
    PENDING_USER_ACTION.pop(user.id, None)

    if action == "parse":
        parsed = parse_tme_range(raw)
        if not parsed:
            status = "Could not parse link."
        else:
            mode, target, f_id, t_id = parsed
            status = (
                "<b>Link Dry-Run</b>\n"
                f"• Mode: <code>{_esc(mode)}</code>\n"
                f"• Target: <code>{_esc(target)}</code>\n"
                f"• Range: <code>{f_id}-{t_id}</code> (<code>{t_id - f_id + 1}</code> items)"
            )
        await _safe_edit_or_reply(client, message, panel_msg_id, status, _ops_keyboard())
        return

    try:
        target_id = int(raw)
    except ValueError:
        try:
            await message.reply_text("Send a valid numeric Telegram user ID.")
        except Exception:
            pass
        return

    status = "Done."
    try:
        if action == "lookup":
            exists = await db.is_user_exist(target_id)
            prem = await db.check_premium(target_id)
            meta = await db.get_session_meta(target_id)
            dump = await db.get_dump_chat(target_id)
            banned = await db.is_banned(target_id)
            cp, failed_ids = await db.get_batch_checkpoint(target_id)
            status = (
                f"<b>User {target_id}</b>\n"
                f"• Exists: <code>{exists}</code> | Banned: <code>{banned}</code>\n"
                f"• Premium Expiry: <code>{_esc(prem)}</code>\n"
                f"• Session: <code>{'set' if meta.get('has_session') else 'none'}</code> | Vault: <code>{meta.get('encrypt_session')}</code>\n"
                f"• Quarantined: <code>{meta.get('quarantined')}</code> ({_esc(meta.get('quarantine_reason'))})\n"
                f"• Checkpoint: <code>{_esc(cp)}</code> | Failed IDs: <code>{len(failed_ids)}</code>\n"
                f"• Dump Chat: <code>{_esc(dump)}</code>"
            )
        elif action == "check":
            status = await _check_session_liveness(target_id)
        elif action == "unq":
            await db.unquarantine_session(target_id)
            await db.audit(user.id, "unquarantine_session", target_id)
            status = f"Unquarantined session for <code>{target_id}</code>."
        elif action == "drop":
            await db.set_session(target_id, None, explicit_clear=True)
            await db.audit(user.id, "drop_session", target_id)
            status = f"Dropped session for <code>{target_id}</code>."
        elif action in ("prem7", "prem30"):
            days = 7 if action == "prem7" else 30
            expiry = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=days)
            await db.add_premium(target_id, expiry)
            await db.audit(user.id, f"grant_prem_{days}d", target_id)
            status = f"Granted {days}-day premium to <code>{target_id}</code>."
        elif action == "unprem":
            await db.remove_premium(target_id)
            await db.audit(user.id, "revoke_prem", target_id)
            status = f"Revoked premium for <code>{target_id}</code>."
        elif action == "quota":
            await db.reset_traffic(target_id)
            await db.audit(user.id, "reset_quota", target_id)
            status = f"Reset quota for <code>{target_id}</code>."
        elif action == "ban":
            banned = await db.is_banned(target_id)
            await db.set_ban(target_id, not banned)
            await db.audit(user.id, "toggle_ban", target_id, detail=str(not banned))
            status = f"Ban state for <code>{target_id}</code>: <code>{not banned}</code>."
        elif action == "dump":
            await db.clear_dump_chat(target_id)
            await db.audit(user.id, "clear_dump", target_id)
            status = f"Cleared dump_chat for <code>{target_id}</code>."
    except Exception as e:
        status = f"Action failed: <code>{_esc(e)}</code>"

    await _safe_edit_or_reply(client, message, panel_msg_id, status, _users_keyboard())


async def _safe_edit_or_reply(
    client: Client,
    message: Message,
    panel_msg_id: int,
    text: str,
    markup: InlineKeyboardMarkup,
):
    try:
        await client.edit_message_text(
            message.chat.id,
            panel_msg_id,
            text[:4000],
            reply_markup=markup,
            parse_mode=enums.ParseMode.HTML,
            disable_web_page_preview=True,
        )
    except Exception:
        try:
            await message.reply_text(
                text[:4000],
                reply_markup=markup,
                parse_mode=enums.ParseMode.HTML,
                disable_web_page_preview=True,
            )
        except Exception:
            pass


@Client.on_callback_query(filters.regex("^ops_"))
async def ops_callbacks(client: Client, cq: CallbackQuery):
    if not cq.from_user or not _is_admin(cq.from_user.id):
        try:
            return await cq.answer("Owner only.", show_alert=True)
        except Exception:
            return
    data = cq.data or ""
    msg = cq.message
    if not msg:
        return

    try:
        if data == "ops_close":
            try:
                await msg.delete()
            except Exception:
                pass
            await cq.answer()
            return

        if data == "ops_sys":
            await _safe_edit(msg, await _health_text(), _ops_keyboard())
        elif data == "ops_logs":
            lines = list(LOG_BUFFER)[-25:]
            payload = "\n".join(lines) if lines else "No buffered logs yet."
            if len(payload) <= 3200:
                await _safe_edit(msg, f"<pre>{_esc(payload, limit=3200)}</pre>", _ops_keyboard())
            else:
                buf = io.BytesIO(payload.encode("utf-8", errors="replace"))
                buf.name = "ops_logs.txt"
                await client.send_document(msg.chat.id, buf, caption="Last buffered logs")
        elif data == "ops_err":
            text = (
                "<b>Last Error</b>\n"
                f"<b>Time:</b> <code>{_esc(LAST_ERROR.get('time'))}</code>\n"
                f"<pre>{_esc(LAST_ERROR.get('text'), limit=2800)}</pre>"
            )
            await _safe_edit(msg, text, _ops_keyboard())
        elif data == "ops_pacing":
            cur = (batch_temp.PACING.get("min_delay"), batch_temp.PACING.get("max_delay"))
            idx = PACING_PRESETS.index(cur) if cur in PACING_PRESETS else -1
            nxt = PACING_PRESETS[(idx + 1) % len(PACING_PRESETS)]
            batch_temp.PACING["min_delay"], batch_temp.PACING["max_delay"] = nxt
            await _safe_edit(msg, await _health_text(), _ops_keyboard())
        elif data == "ops_flood_reset":
            batch_temp.FLOOD_STATS["hits"] = 0
            batch_temp.FLOOD_STATS["last_wait"] = 0.0
            batch_temp.PACING["min_delay"], batch_temp.PACING["max_delay"] = 10.0, 15.0
            await cq.answer("Flood stats reset & pacing restored to 10-15s.", show_alert=True)
            await _safe_edit(msg, await _health_text(), _ops_keyboard())
            return
        elif data == "ops_log_mode":
            idx = LOG_MODES.index(batch_temp.LOG_MODE) if batch_temp.LOG_MODE in LOG_MODES else -1
            batch_temp.LOG_MODE = LOG_MODES[(idx + 1) % len(LOG_MODES)]
            await _safe_edit(msg, await _health_text(), _ops_keyboard())
        elif data == "ops_parse":
            PENDING_USER_ACTION[cq.from_user.id] = ("parse", msg.id)
            await _safe_edit(msg, "Send a <code>t.me/...</code> link or range to dry-run parse:", _ops_keyboard())
        elif data == "ops_clean":
            removed = 0
            freed = 0
            for folder in ("/tmp", "downloads"):
                if not os.path.isdir(folder):
                    continue
                for entry in os.scandir(folder):
                    if entry.name.endswith((".session", ".session-journal")):
                        continue
                    try:
                        if entry.is_file():
                            freed += entry.stat().st_size
                            os.remove(entry.path)
                            removed += 1
                        elif entry.is_dir() and folder == "downloads":
                            for root, _, files in os.walk(entry.path):
                                for fn in files:
                                    fp = os.path.join(root, fn)
                                    freed += os.path.getsize(fp)
                            shutil.rmtree(entry.path, ignore_errors=True)
                            removed += 1
                    except OSError:
                        continue
            try:
                await db.audit(cq.from_user.id, "clean_temp", detail=f"removed={removed}")
            except Exception:
                pass
            await cq.answer(f"Cleaned {removed} items ({freed / (1024*1024):.1f} MB)", show_alert=True)
            await _safe_edit(msg, await _health_text(), _ops_keyboard())
            return
        elif data == "ops_kill":
            killed = 0
            for uid, task in list(batch_temp.ACTIVE_TASKS.items()):
                batch_temp.IS_BATCH[uid] = True
                if task and not task.done():
                    task.cancel()
                    killed += 1
                batch_temp.ACTIVE_TASKS.pop(uid, None)
                try:
                    COORDINATOR.release_task(uid)
                except Exception:
                    pass
            try:
                await db.audit(cq.from_user.id, "kill_jobs", detail=f"killed={killed}")
            except Exception:
                pass
            await cq.answer(f"Cancelled {killed} active job(s)", show_alert=True)
            await _safe_edit(msg, await _health_text(), _ops_keyboard())
            return
        elif data == "ops_users":
            await _safe_edit(msg, "<b>User Controls</b>\nSelect an action, then send the target user ID.", _users_keyboard())
        elif data.startswith("ops_u_"):
            action = data.replace("ops_u_", "", 1)
            PENDING_USER_ACTION[cq.from_user.id] = (action, msg.id)
            await _safe_edit(msg, f"Send numeric user ID for <b>{_esc(action)}</b>:", _users_keyboard())
        elif data == "ops_export_json":
            snap = await _collect_analytics_snapshot()
            payload = json.dumps(snap, indent=2, ensure_ascii=False).encode("utf-8")
            buf = io.BytesIO(payload)
            buf.name = "render_analytics.json"
            await client.send_document(msg.chat.id, buf, caption="Render 512MB analytics snapshot")
        elif data == "ops_export_csv":
            rows = await db.get_users_export_rows()
            sio = io.StringIO()
            writer = csv.DictWriter(
                sio,
                fieldnames=[
                    "id", "name", "is_premium", "premium_expiry", "daily_usage",
                    "is_banned", "dump_chat", "has_session", "encrypt_session", "session_quarantined",
                ],
            )
            writer.writeheader()
            writer.writerows(rows)
            buf = io.BytesIO(sio.getvalue().encode("utf-8"))
            buf.name = "users_export.csv"
            await client.send_document(msg.chat.id, buf, caption=f"Exported {len(rows)} users")
        elif data == "ops_ping":
            try:
                target = int(LOG_CHANNEL)
            except Exception:
                target = LOG_CHANNEL
            try:
                await client.send_message(target, "<b>Ops Log Ping</b> — channel reachable.", parse_mode=enums.ParseMode.HTML)
                await cq.answer("Log channel ping OK.", show_alert=True)
                return
            except Exception as e:
                await cq.answer(f"Ping failed: {e}", show_alert=True)
                return
        elif data == "ops_env":
            keys = ("API_ID", "API_HASH", "BOT_TOKEN", "LOG_CHANNEL", "DB_URI", "MONGO_URI", "SESSION_ENC_KEY")
            rows = [f"• <code>{k}</code>: {'SET' if os.getenv(k) else 'MISSING'}" for k in keys]
            await _safe_edit(msg, "<b>Env Audit</b>\n" + "\n".join(rows), _ops_keyboard())
    except Exception as e:
        try:
            await cq.answer(f"Ops error: {e}"[:200], show_alert=True)
            return
        except Exception:
            pass

    try:
        await cq.answer()
    except Exception:
        pass
