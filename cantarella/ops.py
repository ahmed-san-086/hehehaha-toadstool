import csv
import datetime
import io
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
    if isinstance(ADMINS, (list, tuple, set)):
        return int(user_id) in {int(x) for x in ADMINS}
    return int(user_id) == int(ADMINS)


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
    return None


async def _safe_edit(msg: Message, text: str, reply_markup: InlineKeyboardMarkup | None = None):
    try:
        await msg.edit_text(
            text,
            reply_markup=reply_markup,
            parse_mode=enums.ParseMode.HTML,
        )
    except MessageNotModified:
        pass


def _ops_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("📊 Health", callback_data="ops_sys"),
            InlineKeyboardButton("📜 Logs", callback_data="ops_logs"),
            InlineKeyboardButton("🚨 Last Err", callback_data="ops_err"),
        ],
        [
            InlineKeyboardButton("⏱ Pacing", callback_data="ops_pacing"),
            InlineKeyboardButton("🧊 Reset Flood", callback_data="ops_flood_reset"),
            InlineKeyboardButton("🛑 Kill Jobs", callback_data="ops_kill"),
        ],
        [
            InlineKeyboardButton("👤 Users", callback_data="ops_users"),
            InlineKeyboardButton("🧾 Log Mode", callback_data="ops_log_mode"),
            InlineKeyboardButton("🧹 Clean Temp", callback_data="ops_clean"),
        ],
        [
            InlineKeyboardButton("🔎 Parse Link", callback_data="ops_parse"),
            InlineKeyboardButton("📡 Log Ping", callback_data="ops_ping"),
            InlineKeyboardButton("🗄 DB & Env", callback_data="ops_env"),
        ],
        [InlineKeyboardButton("❌ Close", callback_data="ops_close")],
    ])


def _users_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🔍 Lookup", callback_data="ops_u_lookup"),
            InlineKeyboardButton("🩺 Check Sess", callback_data="ops_u_check"),
            InlineKeyboardButton("🔓 Unquarantine", callback_data="ops_u_unq"),
        ],
        [
            InlineKeyboardButton("🗑 Drop Sess", callback_data="ops_u_drop"),
            InlineKeyboardButton("💎 +7d Prem", callback_data="ops_u_prem7"),
            InlineKeyboardButton("💎 +30d Prem", callback_data="ops_u_prem30"),
        ],
        [
            InlineKeyboardButton("✖️ Revoke Prem", callback_data="ops_u_unprem"),
            InlineKeyboardButton("🔄 Reset Quota", callback_data="ops_u_quota"),
            InlineKeyboardButton("🚫 Ban/Unban", callback_data="ops_u_ban"),
        ],
        [
            InlineKeyboardButton("🧹 Clear Dump", callback_data="ops_u_dump"),
            InlineKeyboardButton("📤 Export CSV", callback_data="ops_export_csv"),
            InlineKeyboardButton("⬅️ Back to Ops", callback_data="ops_sys"),
        ],
    ])


async def _health_text() -> str:
    cleared, aged = COORDINATOR.sweep_stale()
    rss_mb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
    cg_mb = _cgroup_mem_mb()
    free_gb = shutil.disk_usage("/tmp").free / (1024**3)
    uptime = int(time.monotonic() - START_TIME)
    active = sum(1 for v in batch_temp.IS_BATCH.values() if v is False)
    ping_ms = await db.ping_ms()
    try:
        users = await db.total_users_count()
    except Exception:
        users = "?"
    cg_str = f"{cg_mb:.1f} MB" if cg_mb is not None else "n/a"
    ping_str = f"{ping_ms} ms" if ping_ms is not None else "err"
    pacing = batch_temp.PACING
    flood = batch_temp.FLOOD_STATS
    last = batch_temp.LAST_BATCH
    return (
        "<b>🎛 Ops Hub — System Health</b>\n"
        f"• <b>Uptime:</b> <code>{uptime // 3600}h {(uptime % 3600) // 60}m</code>\n"
        f"• <b>Peak RSS:</b> <code>{rss_mb:.1f} MB</code>\n"
        f"• <b>Cgroup Mem:</b> <code>{cg_str}</code> / 512 MB\n"
        f"• <b>/tmp Free:</b> <code>{free_gb:.2f} GB</code>\n"
        f"• <b>DB Ping:</b> <code>{ping_str}</code> | <b>Vault Key:</b> <code>{'set' if vault_configured() else 'missing'}</code>\n"
        f"• <b>Active Jobs:</b> <code>{active}</code> (stale cleared: <code>{len(cleared)}</code>, aged: <code>{len(aged)}</code>)\n"
        f"• <b>DB Users:</b> <code>{users}</code>\n"
        f"• <b>Pacing:</b> <code>{pacing['min_delay']}-{pacing['max_delay']}s</code>\n"
        f"• <b>Flood Hits:</b> <code>{flood['hits']}</code> (last {flood['last_wait']}s)\n"
        f"• <b>Log Mode:</b> <code>{batch_temp.LOG_MODE}</code>\n"
        f"• <b>Last Batch:</b> <code>{last['copied']} ok / {last['skipped']} skip ({last['reason']})</code>"
    )


async def _check_session_liveness(user_id: int) -> str:
    meta = await db.get_session_meta(user_id)
    sess = await db.get_session(user_id)
    if not sess:
        return f"🩺 User <code>{user_id}</code> has no readable session (quarantined={meta['quarantined']})."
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
        return f"🩺 Session alive for <code>{user_id}</code>: @{me.username or me.first_name} (DC {me.dc_id})"
    except Exception as e:
        return f"🩺 Session dead for <code>{user_id}</code>: <code>{type(e).__name__}: {e}</code>"
    finally:
        try:
            await temp_client.disconnect()
        except Exception:
            pass


@Client.on_message(filters.command("ops") & filters.private)
async def ops_cmd(client: Client, message: Message):
    if not message.from_user or not _is_admin(message.from_user.id):
        return
    await message.reply_text(await _health_text(), reply_markup=_ops_keyboard(), parse_mode=enums.ParseMode.HTML)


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
            status = "❌ Could not parse link."
        else:
            mode, target, f_id, t_id = parsed
            status = (
                "<b>🔎 Link Dry-Run</b>\n"
                f"• Mode: <code>{mode}</code>\n"
                f"• Target: <code>{target}</code>\n"
                f"• Range: <code>{f_id}-{t_id}</code> (<code>{t_id - f_id + 1}</code> items)"
            )
        try:
            await client.edit_message_text(message.chat.id, panel_msg_id, status, reply_markup=_ops_keyboard(), parse_mode=enums.ParseMode.HTML)
        except Exception:
            await message.reply_text(status, reply_markup=_ops_keyboard(), parse_mode=enums.ParseMode.HTML)
        return

    try:
        target_id = int(raw)
    except ValueError:
        await message.reply_text("❌ Send a valid numeric Telegram user ID.")
        return

    status = "Done."
    if action == "lookup":
        exists = await db.is_user_exist(target_id)
        prem = await db.check_premium(target_id)
        meta = await db.get_session_meta(target_id)
        dump = await db.get_dump_chat(target_id)
        banned = await db.is_banned(target_id)
        cp, failed_ids = await db.get_batch_checkpoint(target_id)
        status = (
            f"<b>👤 User {target_id}</b>\n"
            f"• Exists: <code>{exists}</code> | Banned: <code>{banned}</code>\n"
            f"• Premium Expiry: <code>{prem}</code>\n"
            f"• Session: <code>{'set' if meta['has_session'] else 'none'}</code> | Vault: <code>{meta['encrypt_session']}</code>\n"
            f"• Quarantined: <code>{meta['quarantined']}</code> ({meta['quarantine_reason']})\n"
            f"• Checkpoint: <code>{cp}</code> | Failed IDs: <code>{len(failed_ids)}</code>\n"
            f"• Dump Chat: <code>{dump}</code>"
        )
    elif action == "check":
        status = await _check_session_liveness(target_id)
    elif action == "unq":
        await db.unquarantine_session(target_id)
        await db.audit(user.id, "unquarantine_session", target_id)
        status = f"🔓 Unquarantined session for <code>{target_id}</code>."
    elif action == "drop":
        await db.set_session(target_id, None, explicit_clear=True)
        await db.audit(user.id, "drop_session", target_id)
        status = f"🗑 Dropped session for <code>{target_id}</code>."
    elif action in ("prem7", "prem30"):
        days = 7 if action == "prem7" else 30
        expiry = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=days)
        await db.add_premium(target_id, expiry)
        await db.audit(user.id, f"grant_prem_{days}d", target_id)
        status = f"💎 Granted {days}-day premium to <code>{target_id}</code>."
    elif action == "unprem":
        await db.remove_premium(target_id)
        await db.audit(user.id, "revoke_prem", target_id)
        status = f"✖️ Revoked premium for <code>{target_id}</code>."
    elif action == "quota":
        await db.reset_traffic(target_id)
        await db.audit(user.id, "reset_quota", target_id)
        status = f"🔄 Reset quota for <code>{target_id}</code>."
    elif action == "ban":
        banned = await db.is_banned(target_id)
        await db.set_ban(target_id, not banned)
        await db.audit(user.id, "toggle_ban", target_id, detail=str(not banned))
        status = f"🚫 Ban state for <code>{target_id}</code>: <code>{not banned}</code>."
    elif action == "dump":
        await db.clear_dump_chat(target_id)
        await db.audit(user.id, "clear_dump", target_id)
        status = f"🧹 Cleared dump_chat for <code>{target_id}</code>."

    try:
        await client.edit_message_text(message.chat.id, panel_msg_id, status, reply_markup=_users_keyboard(), parse_mode=enums.ParseMode.HTML)
    except Exception:
        await message.reply_text(status, reply_markup=_users_keyboard(), parse_mode=enums.ParseMode.HTML)


@Client.on_callback_query(filters.regex("^ops_"))
async def ops_callbacks(client: Client, cq: CallbackQuery):
    if not cq.from_user or not _is_admin(cq.from_user.id):
        return await cq.answer("Owner only.", show_alert=True)
    data = cq.data
    msg = cq.message
    if not msg:
        return

    if data == "ops_close":
        try:
            await msg.delete()
        except Exception:
            pass
        return await cq.answer()

    if data == "ops_sys":
        await _safe_edit(msg, await _health_text(), _ops_keyboard())
    elif data == "ops_logs":
        lines = list(LOG_BUFFER)[-25:]
        payload = "\n".join(lines) if lines else "No buffered logs yet."
        if len(payload) <= 3200:
            await _safe_edit(msg, f"<pre>{payload}</pre>", _ops_keyboard())
        else:
            buf = io.BytesIO(payload.encode("utf-8", errors="replace"))
            buf.name = "ops_logs.txt"
            await client.send_document(msg.chat.id, buf, caption="Last buffered logs")
    elif data == "ops_err":
        text = (
            "<b>🚨 Last Error</b>\n"
            f"<b>Time:</b> <code>{LAST_ERROR['time']}</code>\n"
            f"<pre>{LAST_ERROR['text']}</pre>"
        )
        await _safe_edit(msg, text, _ops_keyboard())
    elif data == "ops_pacing":
        cur = (batch_temp.PACING["min_delay"], batch_temp.PACING["max_delay"])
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
        await db.audit(cq.from_user.id, "clean_temp", detail=f"removed={removed}")
        await cq.answer(f"Cleaned {removed} items ({freed / (1024*1024):.1f} MB)", show_alert=True)
        await _safe_edit(msg, await _health_text(), _ops_keyboard())
    elif data == "ops_kill":
        killed = 0
        for uid, task in list(batch_temp.ACTIVE_TASKS.items()):
            batch_temp.IS_BATCH[uid] = True
            if task and not task.done():
                task.cancel()
                killed += 1
            batch_temp.ACTIVE_TASKS.pop(uid, None)
            COORDINATOR.release_task(uid)
        await db.audit(cq.from_user.id, "kill_jobs", detail=f"killed={killed}")
        await cq.answer(f"Cancelled {killed} active job(s)", show_alert=True)
        await _safe_edit(msg, await _health_text(), _ops_keyboard())
    elif data == "ops_users":
        await _safe_edit(msg, "<b>👤 User Controls</b>\nSelect an action, then send the target user ID.", _users_keyboard())
    elif data.startswith("ops_u_"):
        action = data.replace("ops_u_", "", 1)
        PENDING_USER_ACTION[cq.from_user.id] = (action, msg.id)
        await _safe_edit(msg, f"Send numeric user ID for <b>{action}</b>:", _users_keyboard())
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
            await client.send_message(target, "📡 <b>Ops Log Ping</b> — channel reachable.")
            await cq.answer("Log channel ping OK.", show_alert=True)
        except Exception as e:
            await cq.answer(f"Ping failed: {e}", show_alert=True)
    elif data == "ops_env":
        keys = ("API_ID", "API_HASH", "BOT_TOKEN", "LOG_CHANNEL", "DB_URI", "MONGO_URI", "SESSION_ENC_KEY")
        rows = [f"• <code>{k}</code>: {'✅' if os.getenv(k) else '❌'}" for k in keys]
        await _safe_edit(msg, "<b>🔐 Env Audit</b>\n" + "\n".join(rows), _ops_keyboard())

    await cq.answer()
