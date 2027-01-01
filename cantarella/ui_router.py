from __future__ import annotations

import asyncio
import functools
import hashlib
import html
import logging
import os
import resource
import shutil
import time
from typing import TYPE_CHECKING, Any, Callable

from pyrogram import Client, enums, filters
from pyrogram.errors import MessageNotModified
from pyrogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from cantarella.session_vault import (
    decode_stored_session,
    encode_session_for_storage,
    vault_configured,
)
from config import DB_NAME, RENDER_RAM_LIMIT_MB
from database.db_reliability import ping_db_ms, record_audit

if TYPE_CHECKING:
    from cantarella.batch_runtime import BatchCoordinator

logger = logging.getLogger("cantarella.ui_router")

RULE = "━━━━━━━━━━━━━━━━━━━━━━━━"
RENDER_RAM_MB = float(RENDER_RAM_LIMIT_MB)
DB_PING_BUDGET_MS = 250.0

_LAST_TAP: dict[tuple[int, str], float] = {}
_LAST_HASH: dict[tuple[int, int], str] = {}
_PENDING_CONFIRM: dict[tuple[int, str], float] = {}


def _safe_int(val: Any, default: int = 0) -> int:
    try:
        return int(val)
    except Exception:
        return default


def _safe_float(val: Any, default: float = 0.0) -> float:
    try:
        num = float(val)
        return num if num == num else default
    except Exception:
        return default


def _esc(val: Any, fallback: str = "N/A", limit: int = 120) -> str:
    try:
        raw = fallback if val is None else str(val)
        cleaned = raw.replace("\r", " ").replace("\n", " ").strip()
        return html.escape((cleaned or fallback)[:limit])
    except Exception:
        return html.escape(fallback)


def _key_count() -> int:
    try:
        raw = (os.getenv("SESSION_ENC_KEY") or "").strip()
        if not raw:
            return 0
        return len([k.strip() for k in raw.split(",") if k.strip()])
    except Exception:
        return 0


def _token_fingerprint(raw_sess: Any) -> str:
    if not raw_sess:
        return "none"
    try:
        return hashlib.sha256(str(raw_sess).encode("utf-8", "ignore")).hexdigest()[:8]
    except Exception:
        return "err"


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


def _disk_free_gb() -> float:
    try:
        return round(shutil.disk_usage("/tmp").free / (1024**3), 2)
    except Exception:
        return 0.0


def _fmt_mb(num_bytes: int | float | None) -> float:
    val = _safe_float(num_bytes, 0.0)
    return round(val / (1024 * 1024), 1) if val > 0 else 0.0


def _fmt_eta(
    done_bytes: int | float | None,
    total_bytes: int | float | None,
    speed_bps: float | None,
) -> str:
    rem = max(0.0, _safe_float(total_bytes, 0.0) - _safe_float(done_bytes, 0.0))
    spd = _safe_float(speed_bps, 0.0)
    if rem <= 0 or spd <= 0:
        return "calculating"
    secs = int(rem / spd)
    if secs < 60:
        return f"~{secs}s"
    mins, rem_s = divmod(secs, 60)
    return f"~{mins}m {rem_s:02d}s"


def _fmt_elapsed(seconds: int | float | None) -> str:
    s = max(0, _safe_int(seconds, 0))
    m, rem = divmod(s, 60)
    h, m = divmod(m, 60)
    return f"{h:02d}:{m:02d}:{rem:02d}" if h else f"{m:02d}:{rem:02d}"


def _rail(used: float, total: float, width: int = 10) -> str:
    u = max(0.0, _safe_float(used, 0.0))
    t = _safe_float(total, 0.0)
    if t <= 0:
        return f"[{'═' * width}]"
    ratio = max(0.0, min(1.0, u / t))
    filled = round(ratio * width)
    return f"[{'═' * filled}{'─' * (width - filled)}]"


def _double_rail(
    primary_label: str,
    primary_used: float,
    primary_total: float,
    primary_unit: str,
    secondary_label: str,
    secondary_used: float,
    secondary_total: float,
    secondary_unit: str,
    *,
    primary_extra: str = "",
    secondary_extra: str = "",
) -> str:
    p_pct = int(max(0.0, min(1.0, primary_used / primary_total)) * 100) if primary_total > 0 else 0
    s_pct = int(max(0.0, min(1.0, secondary_used / secondary_total)) * 100) if secondary_total > 0 else 0

    if primary_total <= 0:
        p_nums = f"{primary_used:.0f}/∞ {primary_unit}"
    elif primary_unit in ("MB", "ms"):
        p_nums = f"{primary_used:.1f}/{primary_total:.1f} {primary_unit} ({p_pct}%)"
    else:
        p_nums = f"{int(primary_used)}/{int(primary_total)} {primary_unit} ({p_pct}%)"

    if secondary_total <= 0:
        s_nums = f"{secondary_used:.0f}/∞ {secondary_unit}"
    elif secondary_unit in ("MB", "ms"):
        s_nums = f"{secondary_used:.1f}/{secondary_total:.1f} {secondary_unit} ({s_pct}%)"
    else:
        s_nums = f"{int(secondary_used)}/{int(secondary_total)} {secondary_unit} ({s_pct}%)"

    p_tail = f" · {_esc(primary_extra, '', 40)}" if primary_extra else ""
    s_tail = f" · {_esc(secondary_extra, '', 40)}" if secondary_extra else ""

    return (
        f"<b>{_esc(primary_label, 'Primary', 16)}:</b> <code>{_rail(primary_used, primary_total)}</code> <code>{_esc(p_nums)}</code>{p_tail}\n"
        f"<b>{_esc(secondary_label, 'Secondary', 16)}:</b> <code>{_rail(secondary_used, secondary_total)}</code> <code>{_esc(s_nums)}</code>{s_tail}"
    )


async def _loop_lag_ms() -> float:
    try:
        t0 = time.perf_counter()
        await asyncio.sleep(0.01)
        return round(max(0.0, (time.perf_counter() - t0 - 0.01) * 1000), 1)
    except Exception:
        return 0.0


def _collect_snapshot(coordinator: BatchCoordinator | None) -> dict[str, Any]:
    rss_mb = 0.0
    try:
        rss_mb = round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1)
    except Exception:
        rss_mb = 0.0
    cg_mb = _cgroup_mem_mb()
    mem_used = round(cg_mb if cg_mb is not None else rss_mb, 1)
    dl_mb = _dir_size_mb("downloads")
    disk_free = _disk_free_gb()

    pacing_min = 10.0
    pacing_max = 15.0
    flood_hits = 0
    last_wait = 0.0
    copied = 0
    skipped = 0
    fetched = 0
    last_reason = "none"
    try:
        from cantarella.start import batch_temp

        pacing_min = _safe_float(batch_temp.PACING.get("min_delay"), 10.0)
        pacing_max = _safe_float(batch_temp.PACING.get("max_delay"), 15.0)
        flood_hits = _safe_int(batch_temp.FLOOD_STATS.get("hits"), 0)
        last_wait = _safe_float(batch_temp.FLOOD_STATS.get("last_wait"), 0.0)
        last = dict(batch_temp.LAST_BATCH or {})
        copied = _safe_int(last.get("copied"), 0)
        skipped = _safe_int(last.get("skipped"), 0)
        fetched = _safe_int(last.get("fetched"), copied + skipped)
        last_reason = _esc(last.get("reason"), "none", 24)
    except Exception:
        pass

    slots_used = 0
    try:
        slots_used = len(getattr(coordinator, "slots", {}) or {})
    except Exception:
        slots_used = 0

    hit_rate = round((copied / fetched) * 100, 1) if fetched > 0 else 0.0
    return {
        "rss_mb": rss_mb,
        "mem_used_mb": mem_used,
        "mem_source": "cgroup" if cg_mb is not None else "RSS",
        "dl_mb": dl_mb,
        "disk_free_gb": disk_free,
        "slots_used": slots_used,
        "pacing_min": pacing_min,
        "pacing_max": pacing_max,
        "flood_hits": flood_hits,
        "last_wait": last_wait,
        "copied": copied,
        "skipped": skipped,
        "hit_rate": hit_rate,
        "last_reason": last_reason,
    }


def _kb_sig(kb: InlineKeyboardMarkup | None) -> str:
    if not kb or not kb.inline_keyboard:
        return ""
    return "|".join(
        ",".join(f"{b.text}:{b.callback_data}" for b in row)
        for row in kb.inline_keyboard
    )


def _debounce_ok(uid: int, data: str, window: float = 0.45) -> bool:
    now = time.monotonic()
    key = (uid, data)
    prev = _LAST_TAP.get(key, 0.0)
    _LAST_TAP[key] = now
    if len(_LAST_TAP) > 2048:
        cutoff = now - 30.0
        for k, ts in list(_LAST_TAP.items())[:512]:
            if ts < cutoff:
                _LAST_TAP.pop(k, None)
    return (now - prev) >= window


def _arm_confirm(uid: int, token: str, ttl: float = 20.0) -> bool:
    now = time.monotonic()
    key = (uid, token)
    exp = _PENDING_CONFIRM.get(key, 0.0)
    if exp > now:
        _PENDING_CONFIRM.pop(key, None)
        return True
    _PENDING_CONFIRM[key] = now + ttl
    return False


async def _safe_answer(query: CallbackQuery, text: str = "", alert: bool = False) -> None:
    try:
        await query.answer(text[:200] if text else None, show_alert=alert)
    except Exception:
        pass


async def _safe_edit(
    message: Message | None,
    text: str,
    kb: InlineKeyboardMarkup | None,
) -> None:
    if not message:
        return
    clipped = text[:4000]
    sig = hashlib.blake2b(
        f"{clipped}||{_kb_sig(kb)}".encode("utf-8", "ignore"),
        digest_size=8,
    ).hexdigest()
    msg_key = (
        _safe_int(getattr(getattr(message, "chat", None), "id", 0)),
        _safe_int(getattr(message, "id", 0)),
    )
    if _LAST_HASH.get(msg_key) == sig:
        return
    try:
        await message.edit_text(
            clipped,
            reply_markup=kb,
            parse_mode=enums.ParseMode.HTML,
            disable_web_page_preview=True,
        )
        _LAST_HASH[msg_key] = sig
    except MessageNotModified:
        _LAST_HASH[msg_key] = sig
    except Exception:
        try:
            await message.reply_text(
                clipped,
                reply_markup=kb,
                parse_mode=enums.ParseMode.HTML,
                disable_web_page_preview=True,
            )
        except Exception:
            pass


def safe_ui(func: Callable) -> Callable:
    @functools.wraps(func)
    async def wrapper(
        client: Client,
        event: Message | CallbackQuery,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        try:
            return await func(client, event, *args, **kwargs)
        except MessageNotModified:
            if isinstance(event, CallbackQuery):
                await _safe_answer(event, "Already up to date.")
        except Exception as exc:
            logger.exception("UI handler fault in %s", func.__name__)
            card = (
                f"<b>🛡️ Safe Fault Recovery</b>\n"
                f"{RULE}\n"
                f"<blockquote>"
                f"<b>What happened:</b> <code>{_esc(type(exc).__name__, 'Error', 48)}</code>\n"
                f"<b>Details:</b> {_esc(exc, 'Checkpoints and vault kept.', 140)}\n"
                f"<b>Data safety:</b> No saved sessions or checkpoints were lost."
                f"</blockquote>"
            )
            kb = InlineKeyboardMarkup(
                [[InlineKeyboardButton("🏠 Home", callback_data="ui:home:0")]]
            )
            if isinstance(event, CallbackQuery):
                await _safe_answer(event, "Recovered safely.", alert=True)
                await _safe_edit(event.message, card, kb)
            else:
                try:
                    await event.reply_text(
                        card,
                        reply_markup=kb,
                        parse_mode=enums.ParseMode.HTML,
                        disable_web_page_preview=True,
                    )
                except Exception:
                    pass

    return wrapper


def _is_admin(user_id: int, admins: set[int], owner_id: int) -> bool:
    try:
        return int(user_id) == int(owner_id) or int(user_id) in admins
    except Exception:
        return False


async def _set_user_fields(
    users_col: Any,
    uid: int,
    fields: dict[str, Any],
    *,
    upsert: bool = False,
) -> None:
    if users_col is None:
        return
    uid_int = int(uid)
    res = await users_col.update_one({"id": uid_int}, {"$set": fields})
    if getattr(res, "matched_count", 0) == 0:
        res2 = await users_col.update_one({"user_id": uid_int}, {"$set": fields})
        if getattr(res2, "matched_count", 0) == 0 and upsert:
            await users_col.update_one(
                {"id": uid_int},
                {"$setOnInsert": {"id": uid_int, "user_id": uid_int, **fields}},
                upsert=True,
            )


def render_transfer_progress(
    done: int,
    total: int,
    msg_id: int,
    pct: int,
    *,
    state_label: str = "IN-FLIGHT",
    source_ref: str = "t.me/c/1984/4821",
    dest_ref: str = "Dump",
    media_kind: str = "media",
    done_bytes: int | float | None = None,
    total_bytes: int | float | None = None,
    speed_bps: float | None = None,
    elapsed_sec: int | float | None = None,
    slot_used: int = 1,
    slot_cap: int = 1,
    lease_left_sec: int | None = None,
    lease_total_sec: int = 3600,
    last_ok_id: int | None = None,
    resume_enabled: bool = True,
    retry_cur: int = 0,
    retry_max: int = 3,
    ok_count: int = 0,
    skip_count: int = 0,
    fail_count: int = 0,
    fail_cap: int = 200,
    backoff_note: str = "none",
    quarantine_state: str = "CLEAR",
    filters_summary: str = "URL:ON · @ID:ON",
    caption_cap: int = 1024,
    thumb_mode: str = "Default",
    cleanup_note: str = "downloads/ temp unlink on finish",
    pace_sec: float = 3.5,
) -> str:
    try:
        msg_n = _safe_int(msg_id, 0)
        done_n = max(0, _safe_int(done, 0))
        total_n = max(1, _safe_int(total, 1))
        pct_n = max(0, min(100, _safe_int(pct, 0)))
        pace_f = max(0.5, _safe_float(pace_sec, 3.5))
        spd = _safe_float(speed_bps, 0.0)
        rate_str = f"{spd / (1024 * 1024):.1f} MB/s" if spd > 0 else "idle"

        if _safe_float(total_bytes, 0.0) > 0:
            done_mb = _fmt_mb(done_bytes)
            total_mb = _fmt_mb(total_bytes)
            file_extra = (
                f"{done_mb:.1f}/{total_mb:.1f} MB · {rate_str} · "
                f"ETA {_fmt_eta(done_bytes, total_bytes, speed_bps)}"
            )
        else:
            file_extra = f"{_esc(media_kind, 'media', 14)} · {rate_str}"

        batch_extra = f"OK {ok_count} · SKIP {skip_count} · FAIL {fail_count}"
        rails = _double_rail(
            "File",
            pct_n,
            100,
            "%",
            "Batch",
            done_n,
            total_n,
            "msgs",
            primary_extra=file_extra,
            secondary_extra=batch_extra,
        )
        ckpt = f"#{_safe_int(last_ok_id)}" if last_ok_id is not None else "Not saved yet"
        lease_left = lease_left_sec if lease_left_sec is not None else lease_total_sec
        mem_now = _cgroup_mem_mb()
        if mem_now is None:
            try:
                mem_now = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
            except Exception:
                mem_now = 0.0

        return (
            f"<b>📡 Saving Message #{msg_n}</b> — <code>{_esc(state_label, 'IN-FLIGHT', 20)}</code> <i>(every {pace_f:.1f}s)</i>\n"
            f"{RULE}\n"
            f"{rails}\n"
            f"<blockquote>"
            f"<b>From → To:</b> <code>{_esc(source_ref, 't.me/c/...', 36)}</code> → <code>{_esc(dest_ref, 'DM', 24)}</code>\n"
            f"<b>Elapsed:</b> <code>{_fmt_elapsed(elapsed_sec)}</code> · <b>RAM:</b> <code>{mem_now:.1f}/{RENDER_RAM_MB:.0f} MB</code>\n"
            f"<b>Worker Slots:</b> <code>{slot_used}/{slot_cap}</code> · <b>Lease Left:</b> <code>{max(0, _safe_int(lease_left))}s</code>\n"
            f"<b>Resume Point:</b> <code>{ckpt}</code> · Auto-Resume: <code>{'ON' if resume_enabled else 'OFF'}</code> · Retries: <code>{retry_cur}/{retry_max}</code>\n"
            f"<b>Caption Rules:</b> <code>{_esc(filters_summary, 'URL:ON · @ID:ON', 44)}</code> · Max <code>{caption_cap}</code> chars · Thumb: <code>{_esc(thumb_mode, 'Default', 12)}</code>\n"
            f"<b>Safety:</b> Errors <code>{fail_count}/{fail_cap}</code> · Wait <code>{_esc(backoff_note, 'none', 18)}</code> · Vault <code>{_esc(quarantine_state, 'CLEAR', 12)}</code>\n"
            f"<b>Disk Cleanup:</b> {_esc(cleanup_note, 'temp files deleted on finish', 48)}"
            f"</blockquote>\n"
            f"<i>Send /cancel to stop cleanly — already saved items stay safe.</i>"
        )[:4000]
    except Exception:
        return (
            f"<b>📡 Saving Message #{_safe_int(msg_id, 0)}</b> — <code>DEGRADED</code>\n"
            f"{RULE}\n"
            f"<i>Fallback progress active. Send /cancel to stop cleanly.</i>"
        )


def _render_home(
    user_name: str,
    doc: dict | None,
    coordinator: BatchCoordinator | None,
    max_concurrent: int,
    free_limit: int,
    is_admin: bool,
    user_id: int = 0,
) -> tuple[str, InlineKeyboardMarkup]:
    doc = doc or {}
    is_pro = bool(doc.get("is_premium", False))
    used = _safe_int(doc.get("daily_usage", 0), 0)
    snap = _collect_snapshot(coordinator)

    enc_on = bool(doc.get("encrypt_session", False))
    vault_ok = vault_configured()
    has_sess = bool(doc.get("session"))
    if enc_on and vault_ok:
        session_label = "Encrypted in Vault (safe)"
    elif has_sess:
        session_label = "Logged in (Standard mode)"
    else:
        session_label = "Not logged in (public links only)"

    dump_target = f"Chat <code>{_esc(doc.get('dump_chat'))}</code>" if doc.get("dump_chat") else "This DM"
    url_s = "ON" if doc.get("strip_links", True) else "OFF"
    id_s = "ON" if doc.get("strip_handles", True) else "OFF"
    thumb_s = _esc(doc.get("thumb_mode", "Default"), "Default", 16)

    rails = _double_rail(
        "Daily Quota",
        used,
        0 if is_pro else free_limit,
        "saves",
        "Render RAM",
        snap["mem_used_mb"],
        RENDER_RAM_MB,
        "MB",
        primary_extra="Unlimited" if is_pro else f"{max(0, free_limit - used)} left",
        secondary_extra=snap["mem_source"],
    )

    text = (
        f"<b>🏠 Home Dashboard</b> — <code>{'PREMIUM' if is_pro else 'FREE'}</code>\n"
        f"{RULE}\n"
        f"Hi <b>{_esc(user_name, 'User', 32)}</b> (ID: <code>{_safe_int(user_id)}</code>)\n\n"
        f"{rails}\n"
        f"<blockquote>"
        f"<b>Active Jobs:</b> <code>{snap['slots_used']}/{max_concurrent}</code> · <b>Temp Folder:</b> <code>{snap['dl_mb']} MB</code>\n"
        f"<b>Account Session:</b> {session_label}\n"
        f"<b>Forward Target:</b> {dump_target} · <b>Thumb:</b> <code>{thumb_s}</code>\n"
        f"<b>Text Cleanup:</b> Links <code>{url_s}</code> · @Handles <code>{id_s}</code> · <b>Keys:</b> <code>{_key_count()}</code>\n"
        f"<b>Last Batch:</b> <code>{snap['copied']}</code> ok, <code>{snap['skipped']}</code> skip (<code>{snap['hit_rate']}%</code> hit, <code>{snap['last_reason']}</code>)\n"
        f"<b>Pacing &amp; Floods:</b> <code>{snap['pacing_min']:.0f}-{snap['pacing_max']:.0f}s</code> · <code>{snap['flood_hits']}</code> hits"
        f"</blockquote>\n"
        f"<i>Send any <code>https://t.me/...</code> link or range (e.g. 100-110) to start.</i>"
    )

    rows = [
        [
            InlineKeyboardButton("🔐 Session & Login", callback_data="ui:session:view"),
            InlineKeyboardButton("⚙️ Cleanup & Rules", callback_data="ui:settings:view"),
        ],
        [
            InlineKeyboardButton("💎 Quota & Plan", callback_data="ui:plan:view"),
            InlineKeyboardButton("📘 How It Works", callback_data="ui:help:view"),
        ],
    ]
    if is_admin:
        rows.append([InlineKeyboardButton("🛰️ Server Health & Ops", callback_data="ui:ops:view")])
    return text, InlineKeyboardMarkup(rows)


def _render_session(doc: dict | None, armed: str | None = None) -> tuple[str, InlineKeyboardMarkup]:
    doc = doc or {}
    raw_sess = doc.get("session")
    enc_pref = bool(doc.get("encrypt_session", False))
    quarantined = bool(doc.get("session_quarantined", False))
    try:
        decoded, status = decode_stored_session(raw_sess)
    except Exception:
        decoded, status = None, "decoder_error"

    if quarantined:
        state_txt = "⛔ Quarantined (paused for safety)"
    elif decoded:
        state_txt = "🟢 Connected & readable"
    elif raw_sess:
        state_txt = "🟡 Key mismatch (session kept safe)"
    else:
        state_txt = "⚪ Not logged in"

    arm_note = (
        f"\n<b>⚠️ Confirm:</b> Tap again within 20s to switch to <b>{armed.upper()}</b>."
        if armed
        else ""
    )
    text = (
        f"<b>🔐 Session &amp; Vault</b>\n{RULE}\n"
        f"<blockquote>"
        f"<b>Status:</b> {state_txt}\n"
        f"<b>Storage Mode:</b> <code>{'Encrypted (enc:)' if enc_pref else 'Standard'}</code> · <b>Keys:</b> <code>{_key_count()}</code>\n"
        f"<b>Decoder:</b> <code>{_esc(status, 'idle', 24)}</code> · <b>Fingerprint:</b> <code>{_token_fingerprint(raw_sess)}</code>\n"
        f"<b>Quarantine Note:</b> {_esc(doc.get('session_quarantine_reason') or 'None', 'None', 80)}"
        f"</blockquote>{arm_note}"
    )
    swap_cb = "ui:session:std" if enc_pref else "ui:session:enc"
    swap_lbl = (
        "⚠️ Confirm Standard"
        if armed == "std"
        else ("⚠️ Confirm Vault" if armed == "enc" else ("⇄ Standard Mode" if enc_pref else "⇄ Vault Encryption"))
    )
    rows = [[InlineKeyboardButton(swap_lbl, callback_data=swap_cb)]]
    if quarantined:
        rows.append([InlineKeyboardButton("🩹 Clear Quarantine", callback_data="ui:session:unq")])
    rows.append(
        [
            InlineKeyboardButton("🔄 Refresh", callback_data="ui:session:view"),
            InlineKeyboardButton("🏠 Home", callback_data="ui:home:0"),
        ]
    )
    return text, InlineKeyboardMarkup(rows)


def _render_settings(doc: dict | None) -> tuple[str, InlineKeyboardMarkup]:
    doc = doc or {}
    strip_links = bool(doc.get("strip_links", True))
    strip_handles = bool(doc.get("strip_handles", True))
    thumb_mode = _esc(doc.get("thumb_mode", "Default"), "Default", 20)
    dump_chat = _esc(doc.get("dump_chat") or "Current DM", "Current DM", 32)
    del_n = len(doc.get("delete_words") or [])
    rep_n = len(doc.get("replace_words") or {})
    text = (
        f"<b>⚙️ Cleanup &amp; Rules</b>\n{RULE}\n"
        f"<blockquote>"
        f"<b>Remove Links:</b> <code>{'ON' if strip_links else 'OFF'}</code> · <b>Remove @Handles:</b> <code>{'ON' if strip_handles else 'OFF'}</code>\n"
        f"<b>Thumbnail:</b> <code>{thumb_mode}</code> · <b>Forward To:</b> <code>{dump_chat}</code>\n"
        f"<b>Word Lists:</b> <code>{del_n}</code> delete rules · <code>{rep_n}</code> replace rules"
        f"</blockquote>"
    )
    rows = [
        [
            InlineKeyboardButton(f"Links: {'ON' if strip_links else 'OFF'}", callback_data="ui:settings:toggle_links"),
            InlineKeyboardButton(f"@Handles: {'ON' if strip_handles else 'OFF'}", callback_data="ui:settings:toggle_handles"),
        ],
        [InlineKeyboardButton("🖼️ Toggle Thumb Mode", callback_data="ui:settings:toggle_thumb")],
        [InlineKeyboardButton("🏠 Home", callback_data="ui:home:0")],
    ]
    return text, InlineKeyboardMarkup(rows)


def _render_plan(doc: dict | None, free_limit: int, max_batch: int) -> tuple[str, InlineKeyboardMarkup]:
    doc = doc or {}
    is_pro = bool(doc.get("is_premium", False))
    used = _safe_int(doc.get("daily_usage", 0), 0)
    expiry = _esc(doc.get("premium_expiry") or ("Active" if is_pro else "Free Tier"), "Free Tier", 48)
    rails = _double_rail(
        "Daily Quota",
        used,
        0 if is_pro else free_limit,
        "saves",
        "Batch Cap",
        max_batch,
        max(max_batch, 50),
        "msgs",
        primary_extra="Unlimited" if is_pro else f"{max(0, free_limit - used)} left",
        secondary_extra="per range",
    )
    text = (
        f"<b>💎 Quota &amp; Plan</b>\n{RULE}\n{rails}\n"
        f"<blockquote><b>Tier:</b> <code>{'PREMIUM' if is_pro else 'FREE'}</code> · <b>Expiry:</b> <code>{expiry}</code></blockquote>"
    )
    return text, InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🔄 Refresh", callback_data="ui:plan:view"),
                InlineKeyboardButton("🏠 Home", callback_data="ui:home:0"),
            ]
        ]
    )


def _render_help() -> tuple[str, InlineKeyboardMarkup]:
    text = (
        f"<b>📘 How It Works</b>\n{RULE}\n"
        "<blockquote>"
        "<b>1. Public posts:</b> Send any <code>https://t.me/...</code> link.\n"
        "<b>2. Private/restricted:</b> Run <code>/login</code>, then send a link or range like <code>100-110</code>.\n"
        "<b>3. Controls:</b> <code>/session</code> · <code>/settings</code> · <code>/setchat</code> · <code>/myplan</code> · <code>/cancel</code> · <code>/ops</code>"
        "</blockquote>"
    )
    return text, InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Home", callback_data="ui:home:0")]])


async def _render_ops(
    db_client: Any,
    users_col: Any,
    audit_col: Any,
    coordinator: BatchCoordinator | None,
    max_concurrent: int,
    mode: str = "view",
) -> tuple[str, InlineKeyboardMarkup]:
    snap = _collect_snapshot(coordinator)
    lag_ms = await _loop_lag_ms()
    try:
        latency = await ping_db_ms(db_client) if db_client is not None else None
    except Exception:
        latency = None
    try:
        total_users = await users_col.count_documents({}) if users_col is not None else -1
        prem_users = await users_col.count_documents({"is_premium": True}) if users_col is not None else -1
        q_count = await users_col.count_documents({"session_quarantined": True}) if users_col is not None else -1
        enc_users = await users_col.count_documents({"encrypt_session": True}) if users_col is not None else -1
    except Exception:
        total_users = prem_users = q_count = enc_users = -1

    enc_pct = round((enc_users / total_users) * 100, 1) if total_users > 0 and enc_users >= 0 else 0.0
    ping_val = latency if latency is not None else 0.0
    rails = _double_rail(
        "Render RAM",
        snap["mem_used_mb"],
        RENDER_RAM_MB,
        "MB",
        "DB Ping",
        ping_val,
        DB_PING_BUDGET_MS,
        "ms",
        primary_extra=f"RSS {snap['rss_mb']} · /tmp {snap['disk_free_gb']} GB free",
        secondary_extra="OK" if latency is not None else "err",
    )

    if mode == "analytics":
        text = (
            f"<b>📈 Render Analytics</b>\n{RULE}\n{rails}\n"
            f"<blockquote>"
            f"<b>Event Loop Lag:</b> <code>{lag_ms} ms</code> · <b>Downloads:</b> <code>{snap['dl_mb']} MB</code>\n"
            f"<b>Vault Coverage:</b> <code>{enc_users}/{total_users}</code> ({enc_pct}%) · <b>Quarantined:</b> <code>{q_count}</code>\n"
            f"<b>Pacing:</b> <code>{snap['pacing_min']:.0f}-{snap['pacing_max']:.0f}s</code> · <b>Flood Hits:</b> <code>{snap['flood_hits']}</code> (last {snap['last_wait']}s)\n"
            f"<b>Last Batch:</b> <code>{snap['copied']}</code> ok / <code>{snap['skipped']}</code> skip (<code>{snap['hit_rate']}%</code> hit, <code>{snap['last_reason']}</code>)"
            f"</blockquote>"
        )
        return text, InlineKeyboardMarkup(
            [[InlineKeyboardButton("◀ Back to Ops", callback_data="ui:ops:view")]]
        )

    if mode == "audit" and audit_col is not None:
        try:
            entries = [d async for d in audit_col.find().sort("_id", -1).limit(6)]
            lines = (
                "\n".join(
                    f"• <code>{_esc(e.get('action'), 'event', 24)}</code> · "
                    f"actor <code>{_esc(e.get('actor_id'), '0', 16)}</code> · "
                    f"target <code>{_esc(e.get('target_id') or '-', '0', 16)}</code>"
                    for e in entries
                )
                or "• No recent audit events."
            )
        except Exception:
            lines = "• Unable to read audit log."
        return (
            f"<b>🧾 Audit Log (30d TTL)</b>\n{RULE}\n<blockquote>{lines}</blockquote>",
            InlineKeyboardMarkup([[InlineKeyboardButton("◀ Back to Ops", callback_data="ui:ops:view")]]),
        )

    text = (
        f"<b>🛰️ Server Health &amp; Ops</b>\n{RULE}\n{rails}\n"
        f"<blockquote>"
        f"<b>Slots:</b> <code>{snap['slots_used']}/{max_concurrent}</code> · <b>Loop Lag:</b> <code>{lag_ms} ms</code>\n"
        f"<b>Users:</b> <code>{total_users}</code> · <b>Pro:</b> <code>{prem_users}</code> · <b>Vault:</b> <code>{enc_pct}%</code> · <b>Quar:</b> <code>{q_count}</code>"
        f"</blockquote>"
    )
    rows = [
        [
            InlineKeyboardButton("📈 Analytics", callback_data="ui:ops:analytics"),
            InlineKeyboardButton("🧹 Sweep Slots", callback_data="ui:ops:sweep"),
        ],
        [
            InlineKeyboardButton("🧾 Audit Log", callback_data="ui:ops:audit"),
            InlineKeyboardButton("🔄 Refresh", callback_data="ui:ops:view"),
        ],
        [InlineKeyboardButton("🏠 Home", callback_data="ui:home:0")],
    ]
    return text, InlineKeyboardMarkup(rows)


def register_ui_handlers(
    app: Client,
    *,
    db_client: Any,
    users_col: Any,
    audit_col: Any,
    coordinator: BatchCoordinator | None,
    admins: set[int],
    owner_id: int,
    free_limit: int = 10,
    max_batch: int = 50,
    max_concurrent: int = 1,
) -> None:
    admin_set = {int(x) for x in (admins or set())}

    async def _load_user(uid: int) -> dict[str, Any]:
        try:
            if users_col is None:
                return {"id": uid, "user_id": uid, "encrypt_session": False, "strip_links": True, "strip_handles": True}
            doc = await users_col.find_one({"id": uid})
            if doc is None:
                doc = await users_col.find_one({"user_id": uid})
            if not doc:
                doc = {"id": uid, "user_id": uid, "encrypt_session": False, "strip_links": True, "strip_handles": True}
                await users_col.update_one({"id": uid}, {"$setOnInsert": doc}, upsert=True)
            return doc
        except Exception:
            return {"id": uid, "user_id": uid, "encrypt_session": False, "strip_links": True, "strip_handles": True}

    @app.on_message(
        filters.private
        & filters.command(["start", "help", "session", "settings", "myplan", "premium"]),
        group=1,
    )
    @safe_ui
    async def ui_command_router(client: Client, message: Message) -> None:
        user = message.from_user
        if not user:
            return
        uid = int(user.id)
        cmd = (message.command[0] if message.command else "start").lower()
        doc = await _load_user(uid)
        is_adm = _is_admin(uid, admin_set, owner_id)

        if cmd == "start":
            text, kb = _render_home(user.first_name or "User", doc, coordinator, max_concurrent, free_limit, is_adm, uid)
        elif cmd == "help":
            text, kb = _render_help()
        elif cmd == "session":
            text, kb = _render_session(doc)
        elif cmd == "settings":
            text, kb = _render_settings(doc)
        elif cmd in ("myplan", "premium"):
            text, kb = _render_plan(doc, free_limit, max_batch)
        else:
            text, kb = _render_home(user.first_name or "User", doc, coordinator, max_concurrent, free_limit, is_adm, uid)

        await message.reply_text(
            text,
            reply_markup=kb,
            parse_mode=enums.ParseMode.HTML,
            disable_web_page_preview=True,
        )

    @app.on_callback_query(filters.regex(r"^ui:"), group=1)
    @safe_ui
    async def ui_callback_router(client: Client, query: CallbackQuery) -> None:
        user = query.from_user
        if not user:
            return
        uid = int(user.id)
        raw_data = query.data or "ui:home:0"
        if not _debounce_ok(uid, raw_data):
            await _safe_answer(query)
            return

        parts = raw_data.split(":", 2)
        section = parts[1] if len(parts) > 1 else "home"
        action = parts[2] if len(parts) > 2 else "view"
        doc = await _load_user(uid)
        is_adm = _is_admin(uid, admin_set, owner_id)

        if section == "home":
            text, kb = _render_home(user.first_name or "User", doc, coordinator, max_concurrent, free_limit, is_adm, uid)
            await _safe_answer(query, "Home synced.")
        elif section == "help":
            text, kb = _render_help()
            await _safe_answer(query)
        elif section == "session":
            armed = None
            if action in ("enc", "std"):
                target_enc = action == "enc"
                if target_enc and not vault_configured():
                    await _safe_answer(query, "Set SESSION_ENC_KEY first.", alert=True)
                    return
                if doc.get("session") and not _arm_confirm(uid, f"sess:{action}"):
                    armed = action
                    await _safe_answer(query, "Tap again within 20s to confirm.")
                else:
                    plain, _ = decode_stored_session(doc.get("session"))
                    new_stored = (
                        encode_session_for_storage(plain, encrypt=target_enc)
                        if plain
                        else doc.get("session")
                    )
                    await _set_user_fields(users_col, uid, {"encrypt_session": target_enc, "session": new_stored})
                    doc["encrypt_session"] = target_enc
                    doc["session"] = new_stored
                    await _safe_answer(query, f"Switched to {'Encrypted' if target_enc else 'Standard'}.")
            elif action == "unq":
                await _set_user_fields(
                    users_col,
                    uid,
                    {"session_quarantined": False, "session_quarantine_reason": None},
                )
                doc["session_quarantined"] = False
                doc["session_quarantine_reason"] = None
                await _safe_answer(query, "Quarantine cleared.")
            else:
                await _safe_answer(query)
            text, kb = _render_session(doc, armed=armed)
        elif section == "settings":
            field_map = {
                "toggle_links": ("strip_links", not bool(doc.get("strip_links", True))),
                "toggle_handles": ("strip_handles", not bool(doc.get("strip_handles", True))),
                "toggle_thumb": (
                    "thumb_mode",
                    "Custom" if doc.get("thumb_mode", "Default") == "Default" else "Default",
                ),
            }
            if action in field_map:
                field, val = field_map[action]
                await _set_user_fields(users_col, uid, {field: val})
                doc[field] = val
                await _safe_answer(query, "Setting saved.")
            else:
                await _safe_answer(query)
            text, kb = _render_settings(doc)
        elif section == "plan":
            text, kb = _render_plan(doc, free_limit, max_batch)
            await _safe_answer(query, "Quota refreshed.")
        elif section == "ops":
            if not is_adm:
                await _safe_answer(query, "Admin access required.", alert=True)
                return
            mode = "view"
            if action == "sweep":
                cleared = []
                if coordinator is not None and hasattr(coordinator, "sweep_stale"):
                    cleared, _ = coordinator.sweep_stale()
                if db_client is not None and hasattr(db_client, "command"):
                    await record_audit(
                        db_client,
                        actor_id=uid,
                        action="ops_sweep",
                        detail=f"cleared={len(cleared)}",
                        db_name=DB_NAME,
                    )
                await _safe_answer(query, f"Swept {len(cleared)} stale slots.")
            elif action == "audit":
                mode = "audit"
                await _safe_answer(query)
            elif action == "analytics":
                mode = "analytics"
                await _safe_answer(query, "Analytics computed.")
            else:
                await _safe_answer(query, "Refreshed.")
            text, kb = await _render_ops(db_client, users_col, audit_col, coordinator, max_concurrent, mode=mode)
        else:
            text, kb = _render_home(user.first_name or "User", doc, coordinator, max_concurrent, free_limit, is_adm, uid)
            await _safe_answer(query)

        await _safe_edit(query.message, text, kb)
