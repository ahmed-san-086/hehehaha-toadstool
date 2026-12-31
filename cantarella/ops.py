import io
import os
import resource
import shutil
import time
from pyrogram import Client, enums, filters
from pyrogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from cantarella.start import batch_temp
from config import ADMINS
from database.db import db
from logger import LAST_ERROR, LOG_BUFFER

START_TIME = time.monotonic()
PACING_PRESETS = [
    (10.0, 15.0),
    (15.0, 25.0),
    (5.0, 8.0),
]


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


def _ops_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("📊 Health", callback_data="ops_sys"),
            InlineKeyboardButton("📜 Logs", callback_data="ops_logs"),
            InlineKeyboardButton("🚨 Last Err", callback_data="ops_err"),
        ],
        [
            InlineKeyboardButton("⏱ Pacing", callback_data="ops_pacing"),
            InlineKeyboardButton("🧹 Clean Temp", callback_data="ops_clean"),
            InlineKeyboardButton("🛑 Kill Jobs", callback_data="ops_kill"),
        ],
        [
            InlineKeyboardButton("🗄 DB & Env", callback_data="ops_env"),
            InlineKeyboardButton("❌ Close", callback_data="ops_close"),
        ],
    ])


async def _health_text() -> str:
    rss_mb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
    cg_mb = _cgroup_mem_mb()
    free_gb = shutil.disk_usage("/tmp").free / (1024**3)
    uptime = int(time.monotonic() - START_TIME)
    active = sum(1 for v in batch_temp.IS_BATCH.values() if v is False)
    try:
        users = await db.total_users_count()
    except Exception:
        users = "?"
    cg_str = f"{cg_mb:.1f} MB" if cg_mb is not None else "n/a"
    pacing = batch_temp.PACING
    return (
        "<b>🎛 Ops Hub — System Health</b>\n"
        f"• <b>Uptime:</b> <code>{uptime // 3600}h {(uptime % 3600) // 60}m</code>\n"
        f"• <b>Peak RSS:</b> <code>{rss_mb:.1f} MB</code>\n"
        f"• <b>Cgroup Mem:</b> <code>{cg_str}</code> / 512 MB\n"
        f"• <b>/tmp Free:</b> <code>{free_gb:.2f} GB</code>\n"
        f"• <b>Active Jobs:</b> <code>{active}</code>\n"
        f"• <b>DB Users:</b> <code>{users}</code>\n"
        f"• <b>Pacing:</b> <code>{pacing['min_delay']}-{pacing['max_delay']}s</code>"
    )


@Client.on_message(filters.command("ops") & filters.private)
async def ops_cmd(client: Client, message: Message):
    if not message.from_user or not _is_admin(message.from_user.id):
        return
    text = await _health_text()
    await message.reply_text(text, reply_markup=_ops_keyboard(), parse_mode=enums.ParseMode.HTML)


@Client.on_callback_query(filters.regex("^ops_"))
async def ops_callbacks(client: Client, cq: CallbackQuery):
    if not cq.from_user or not _is_admin(cq.from_user.id):
        return await cq.answer("Owner only.", show_alert=True)
    data = cq.data
    msg = cq.message
    if not msg:
        return

    if data == "ops_close":
        await msg.delete()
        return await cq.answer()

    if data == "ops_sys":
        await msg.edit_text(await _health_text(), reply_markup=_ops_keyboard(), parse_mode=enums.ParseMode.HTML)

    elif data == "ops_logs":
        lines = list(LOG_BUFFER)[-25:]
        payload = "\n".join(lines) if lines else "No buffered logs yet."
        if len(payload) <= 3200:
            await msg.edit_text(f"<pre>{payload}</pre>", reply_markup=_ops_keyboard(), parse_mode=enums.ParseMode.HTML)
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
        await msg.edit_text(text, reply_markup=_ops_keyboard(), parse_mode=enums.ParseMode.HTML)

    elif data == "ops_pacing":
        cur = (batch_temp.PACING["min_delay"], batch_temp.PACING["max_delay"])
        idx = PACING_PRESETS.index(cur) if cur in PACING_PRESETS else -1
        nxt = PACING_PRESETS[(idx + 1) % len(PACING_PRESETS)]
        batch_temp.PACING["min_delay"], batch_temp.PACING["max_delay"] = nxt
        await msg.edit_text(await _health_text(), reply_markup=_ops_keyboard(), parse_mode=enums.ParseMode.HTML)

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
        await cq.answer(f"Cleaned {removed} items ({freed / (1024*1024):.1f} MB)", show_alert=True)
        await msg.edit_text(await _health_text(), reply_markup=_ops_keyboard(), parse_mode=enums.ParseMode.HTML)

    elif data == "ops_kill":
        killed = 0
        for uid, task in list(batch_temp.ACTIVE_TASKS.items()):
            batch_temp.IS_BATCH[uid] = True
            if task and not task.done():
                task.cancel()
                killed += 1
            batch_temp.ACTIVE_TASKS.pop(uid, None)
        await cq.answer(f"Cancelled {killed} active job(s)", show_alert=True)
        await msg.edit_text(await _health_text(), reply_markup=_ops_keyboard(), parse_mode=enums.ParseMode.HTML)

    elif data == "ops_env":
        keys = ("API_ID", "API_HASH", "BOT_TOKEN", "LOG_CHANNEL", "DB_URI", "MONGO_URI")
        rows = [f"• <code>{k}</code>: {'✅' if os.getenv(k) else '❌'}" for k in keys]
        await msg.edit_text("<b>🔐 Env Audit</b>\n" + "\n".join(rows), reply_markup=_ops_keyboard(), parse_mode=enums.ParseMode.HTML)

    await cq.answer()
