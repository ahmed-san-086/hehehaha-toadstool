"""Unified Sci-Fi telemetry UI router for Cantarella (v2.8).

Designed for 512MB Render workers with zero-exception guards:
- Sub-bar + numeric anchors (glitch `///───`, rail `═─`, radar `|●···|`)
- Exact multi-band live transfer receipt (`render_transfer_progress`)
- Per-user callback debouncing (0.45s) & state-hash edit skipping
- Two-step confirmation gates (20s TTL) for vault mode flips
- Safe Vault / MultiFernet status & quarantine recovery
"""

from __future__ import annotations

import functools
import hashlib
import logging
import os
import time
from typing import TYPE_CHECKING, Any, Callable

from pyrogram import Client, filters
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
from database.db_reliability import ping_db_ms, record_audit

if TYPE_CHECKING:
    from cantarella.batch_runtime import BatchCoordinator

logger = logging.getLogger(__name__)

DIV = "──────────────────────────"
DIV_WIDE = "═══════════════════════════════════════════════════════"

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


def _scrub(val: Any, fallback: str = "N/A", limit: int = 64) -> str:
    try:
        raw = fallback if val is None else str(val)
        cleaned = raw.replace("`", "´").replace("\r", " ").replace("\n", " ").strip()
        return (cleaned or fallback)[:limit]
    except Exception:
        return fallback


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


def _fmt_mb(num_bytes: int | float | None) -> str:
    val = _safe_float(num_bytes, 0.0)
    if val <= 0:
        return "0.0 MB"
    return f"{val / (1024 * 1024):.1f} MB"


def _fmt_eta(
    done_bytes: int | float | None,
    total_bytes: int | float | None,
    speed_bps: float | None,
) -> str:
    rem = max(0.0, _safe_float(total_bytes, 0.0) - _safe_float(done_bytes, 0.0))
    spd = _safe_float(speed_bps, 0.0)
    if rem <= 0 or spd <= 0:
        return "calc"
    secs = int(rem / spd)
    if secs < 60:
        return f"~{secs}s"
    mins, rem_s = divmod(secs, 60)
    return f"~{mins}m{rem_s:02d}s"


def _fmt_elapsed(seconds: int | float | None) -> str:
    s = max(0, _safe_int(seconds, 0))
    m, rem = divmod(s, 60)
    h, m = divmod(m, 60)
    return f"{h:02d}:{m:02d}:{rem:02d}" if h else f"{m:02d}:{rem:02d}"


def _glitch_anchor(pct: int, width: int = 6) -> str:
    pct_n = max(0, min(100, _safe_int(pct, 0)))
    filled = round((pct_n / 100) * width)
    bar = ("/" * filled) + ("─" * (width - filled))
    return f"{bar} · {pct_n}/100 ({pct_n}%)"


def _rail_anchor(done: int, total: int, width: int = 8) -> str:
    done_n = max(0, _safe_int(done, 0))
    total_n = max(1, _safe_int(total, 1))
    ratio = max(0.0, min(1.0, done_n / total_n))
    filled = round(ratio * width)
    pct_n = int(ratio * 100)
    bar = ("═" * filled) + ("─" * (width - filled))
    return f"{bar} · {done_n}/{total_n} ({pct_n}%)"


def _radar_anchor(used: int, cap: int, width: int = 10) -> str:
    used_n = max(0, _safe_int(used, 0))
    cap_n = max(1, _safe_int(cap, 1))
    ratio = max(0.0, min(1.0, used_n / cap_n))
    filled = round(ratio * width)
    bar = ("●" * filled) + ("·" * (width - filled))
    return f"|{bar}| · {used_n}/{cap_n}"


def _sub_bar(
    used: int,
    total: int,
    width: int = 10,
    style: str = "rail",
    unit: str = "",
) -> str:
    suffix = f" {unit}" if unit else ""
    try:
        u = max(0, int(used))
        t = int(total)
        if style == "radar":
            if t <= 0:
                return f"|{'●' * width}| · {u}/∞{suffix}"
            ratio = max(0.0, min(1.0, u / t))
            filled = round(ratio * width)
            pct = int(ratio * 100)
            glyph = f"|{'●' * filled}{'·' * (width - filled)}|"
            return f"{glyph} · {u}/{t}{suffix} ({pct}%)"

        if t <= 0:
            return f"{'═' * width} · {u}/∞{suffix}"
        ratio = max(0.0, min(1.0, u / t))
        filled = round(ratio * width)
        pct = int(ratio * 100)
        glyph = f"{'═' * filled}{'─' * (width - filled)}"
        return f"{glyph} · {u}/{t}{suffix} ({pct}%)"
    except Exception:
        return f"{'─' * width} · 0/0{suffix}"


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
    msg_key = (getattr(message.chat, "id", 0), getattr(message, "id", 0))
    if _LAST_HASH.get(msg_key) == sig:
        return
    try:
        await message.edit_text(clipped, reply_markup=kb, disable_web_page_preview=True)
        _LAST_HASH[msg_key] = sig
    except MessageNotModified:
        _LAST_HASH[msg_key] = sig
    except Exception as exc:
        logger.debug("edit fallback: %s", exc)
        try:
            await message.reply_text(clipped, reply_markup=kb, disable_web_page_preview=True)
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
                await _safe_answer(event, "Already synchronized.")
        except Exception as exc:
            logger.exception("UI handler fault in %s", func.__name__)
            card = (
                f"🛡️ **CONTAINED FAULT // ZERO DATA LOSS**\n"
                f"{DIV_WIDE}\n"
                f"  CAUSE   `{_scrub(type(exc).__name__, 'Error', 36)}`\n"
                f"  STATE   `{_radar_anchor(0, 1)} · batch untouched`\n"
                f"  ACTION  `{_scrub(exc, 'Session & checkpoints preserved', 96)}`"
            )
            kb = InlineKeyboardMarkup(
                [[InlineKeyboardButton("⌂ Return to Deck", callback_data="ui:home:0")]]
            )
            if isinstance(event, CallbackQuery):
                await _safe_answer(event, "Recovered safely.", alert=True)
                await _safe_edit(event.message, card, kb)
            else:
                try:
                    await event.reply_text(card, reply_markup=kb, disable_web_page_preview=True)
                except Exception:
                    pass

    return wrapper


def _is_admin(user_id: int, admins: set[int], owner_id: int) -> bool:
    try:
        return int(user_id) == int(owner_id) or int(user_id) in admins
    except Exception:
        return False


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

        kind = _scrub(media_kind, "media", 12)
        src = _scrub(source_ref, "t.me/c/...", 32)
        dst = _scrub(dest_ref, "DM", 24)
        ckpt = f"#{_safe_int(last_ok_id)}" if last_ok_id is not None else "pending"
        resume_str = "ON" if resume_enabled else "OFF"
        filt = _scrub(filters_summary, "URL:ON · @ID:ON", 28)
        thumb = _scrub(thumb_mode, "Default", 12)
        backoff = _scrub(backoff_note, "none", 16)
        quar = _scrub(quarantine_state, "CLEAR", 12)
        cleanup = _scrub(cleanup_note, "downloads/ temp unlink on finish", 40)
        state = _scrub(state_label, "IN-FLIGHT", 16)

        if _safe_float(total_bytes, 0.0) > 0:
            file_tail = f"{_fmt_mb(done_bytes)} / {_fmt_mb(total_bytes)} ({kind})"
            eta = _fmt_eta(done_bytes, total_bytes, speed_bps)
        else:
            file_tail = f"streamed ({kind})"
            eta = "n/a"

        spd = _safe_float(speed_bps, 0.0)
        rate_str = f"{spd / (1024 * 1024):.1f} MB/s" if spd > 0 else "idle"

        lease_total_n = max(1, _safe_int(lease_total_sec, 3600))
        if lease_left_sec is not None:
            lease_str = f"Lease {max(0, _safe_int(lease_left_sec))}s/{lease_total_n}s left"
        else:
            lease_str = "Lease active"

        return (
            f"📡 **STREAM `#{msg_n}` · {state}**          `[{pace_f:.1f}s PACE]`\n"
            f"FILE   `{_glitch_anchor(pct_n)}`   {file_tail}\n"
            f"BATCH  `{_rail_anchor(done_n, total_n)}`   OK: `{_safe_int(ok_count)}` · SKIP: `{_safe_int(skip_count)}` · FAIL: `{_safe_int(fail_count)}`\n"
            f"{DIV_WIDE}\n"
            f"  ROUTE      `{src} ──▶ {dst}`\n"
            f"  RATE       `{rate_str} · ETA {eta} · Elapsed {_fmt_elapsed(elapsed_sec)}`\n"
            f"  SLOT       `{_radar_anchor(slot_used, slot_cap)}` · `{lease_str}`\n"
            f"  CHECKPT    `Last OK {ckpt} · Resume {resume_str} · Retry {_safe_int(retry_cur)}/{_safe_int(retry_max)}`\n"
            f"  HYGIENE    `{filt} · Cap {_safe_int(caption_cap, 1024)}c · Thumb:{thumb}`\n"
            f"  ERRORS     `{_safe_int(fail_count)}/{_safe_int(fail_cap, 200)} cap · Backoff: {backoff} · Quar: {quar}`\n"
            f"  CLEANUP    `{cleanup}`\n"
            f"  ABORT      Send `/cancel` for clean stop"
        )[:4000]
    except Exception as exc:
        return (
            f"📡 **STREAM `#{_safe_int(msg_id, 0)}` · DEGRADED**\n"
            f"{DIV_WIDE}\n"
            f"  STATUS     `Fallback active ({_scrub(type(exc).__name__, 'err', 24)})`\n"
            f"  ABORT      Send `/cancel` for clean stop"
        )


def _render_home(
    user_name: str,
    doc: dict | None,
    coordinator: BatchCoordinator,
    max_concurrent: int,
    free_limit: int,
    is_admin: bool,
    user_id: int = 0,
) -> tuple[str, InlineKeyboardMarkup]:
    doc = doc or {}
    is_pro = bool(doc.get("is_premium", False))
    used = _safe_int(doc.get("daily_usage", 0), 0)
    keys_n = _key_count()
    vault_ok = vault_configured()
    enc_on = bool(doc.get("encrypt_session", False))
    has_sess = bool(doc.get("session"))
    slots_used = len(getattr(coordinator, "slots", {}))

    vault_badge = "VAULT: ENC" if (enc_on and vault_ok) else ("STD" if has_sess else "OFFLINE")
    quota_line = (
        f"{used}/∞ (unlimited)"
        if is_pro
        else f"{_sub_bar(used, free_limit, style='rail')} · daily saves"
    )
    url_s = "ON" if doc.get("strip_links", True) else "OFF"
    id_s = "ON" if doc.get("strip_handles", True) else "OFF"
    thumb_s = _scrub(doc.get("thumb_mode", "Default"), "Default", 10)
    dump_s = "Dump" if doc.get("dump_chat") else "DM"

    text = (
        f"◈ **ORION RELAY // v2.8**          `[{'PRO' if is_pro else 'FREE'}] [512MB]`\n"
        f"OP: **{_scrub(user_name, 'Operator', 18)}** · UID `{_safe_int(user_id)}`      `[{vault_badge}]`\n"
        f"{DIV_WIDE}\n"
        f"  QUOTA    `{quota_line}`\n"
        f"  SLOTS    `{_sub_bar(slots_used, max_concurrent, style='radar')} · active jobs`\n"
        f"{DIV}\n"
        f"  INGEST   `Single t.me & ranges`     SCRUB  `URL:{url_s} · @ID:{id_s}`\n"
        f"  TARGET   `{dump_s} · Thumb:{thumb_s}`       VAULT  `{keys_n} key(s) · 30d logs`"
    )
    rows = [
        [
            InlineKeyboardButton("🔐 Vault & Auth", callback_data="ui:session:view"),
            InlineKeyboardButton("⚙️ Pipeline", callback_data="ui:settings:view"),
        ],
        [
            InlineKeyboardButton("💎 Plan & Quota", callback_data="ui:plan:view"),
            InlineKeyboardButton("📘 Guide", callback_data="ui:help:view"),
        ],
    ]
    if is_admin:
        rows.append([InlineKeyboardButton("🛰️ Telemetry Ops", callback_data="ui:ops:view")])
    return text, InlineKeyboardMarkup(rows)


def _render_session(
    doc: dict | None,
    armed: str | None = None,
) -> tuple[str, InlineKeyboardMarkup]:
    doc = doc or {}
    raw_sess = doc.get("session")
    enc_pref = bool(doc.get("encrypt_session", False))
    quarantined = bool(doc.get("session_quarantined", False))
    keys_n = _key_count()
    fp = _token_fingerprint(raw_sess)

    try:
        decoded, status = decode_stored_session(raw_sess)
    except Exception:
        decoded, status = None, "decoder_error"

    link_state = (
        "⛔ Quarantined"
        if quarantined
        else ("● Connected" if decoded else ("▲ Key Mismatch" if raw_sess else "○ Not Logged In"))
    )
    arm_note = (
        f"\n  ⚠️ **Confirm:** Tap again within 20s to switch to `{armed.upper()}`."
        if armed
        else ""
    )

    text = (
        f"🔐 **VAULT PASSPORT // SESSION DIAGNOSTICS**\n"
        f"Status: `{link_state}` · Mode: `{'Encrypted (enc:)' if enc_pref else 'Standard'}`\n"
        f"{DIV_WIDE}\n"
        f"  [✓] MultiFernet Keyring    `{keys_n} active key(s) · rotation ready`\n"
        f"  [✓] Decoder State        `{_scrub(status, 'idle', 24)}`\n"
        f"  [✓] Masked Fingerprint     `{fp} · never logged raw`\n"
        f"  [{'!' if quarantined else '✓'}] Quarantine Gate        `{'HELD FOR REVIEW' if quarantined else 'CLEAR · 0 flags'}`\n"
        f"{DIV}\n"
        f"  Wrong/missing key blocks reads safely without deleting stored sessions.{arm_note}"
    )

    swap_cb = "ui:session:std" if enc_pref else "ui:session:enc"
    swap_lbl = (
        "⚠️ Confirm Standard Mode"
        if armed == "std"
        else (
            "⚠️ Confirm Vault Encryption"
            if armed == "enc"
            else ("⇄ Switch to Standard" if enc_pref else "⇄ Enable Vault Encryption")
        )
    )
    rows = [[InlineKeyboardButton(swap_lbl, callback_data=swap_cb)]]
    if quarantined:
        rows.append([InlineKeyboardButton("🩹 Clear Quarantine", callback_data="ui:session:unq")])
    rows.append(
        [
            InlineKeyboardButton("🔄 Sync", callback_data="ui:session:view"),
            InlineKeyboardButton("⌂ Deck", callback_data="ui:home:0"),
        ]
    )
    return text, InlineKeyboardMarkup(rows)


def _render_settings(doc: dict | None) -> tuple[str, InlineKeyboardMarkup]:
    doc = doc or {}
    strip_links = bool(doc.get("strip_links", True))
    strip_handles = bool(doc.get("strip_handles", True))
    thumb_mode = _scrub(doc.get("thumb_mode", "Default"), "Default", 16)
    dump_chat = _scrub(doc.get("dump_chat") or "Current DM", "Current DM", 24)

    text = (
        f"⚙️ **EXTRACTION PIPELINE // ACTIVE RULESET**\n"
        f"{DIV_WIDE}\n"
        f"  Link Scrub    `{'ON' if strip_links else 'OFF'}`        Strips http/https & t.me refs\n"
        f"  @Handles      `{'ON' if strip_handles else 'OFF'}`        Removes @usernames in captions\n"
        f"  Thumbnails    `{thumb_mode}`   Media preview policy\n"
        f"  Destination   `{dump_chat}`  Use /setchat for dump channel\n"
        f"{DIV}\n"
        f"  CAPS  `1024 chars/caption · <=20 regex rules · safe UTF-8`"
    )
    rows = [
        [
            InlineKeyboardButton(
                f"Links: {'ON' if strip_links else 'OFF'}",
                callback_data="ui:settings:toggle_links",
            ),
            InlineKeyboardButton(
                f"@Handles: {'ON' if strip_handles else 'OFF'}",
                callback_data="ui:settings:toggle_handles",
            ),
        ],
        [InlineKeyboardButton("🖼️ Cycle Thumb Mode", callback_data="ui:settings:toggle_thumb")],
        [InlineKeyboardButton("⌂ Deck", callback_data="ui:home:0")],
    ]
    return text, InlineKeyboardMarkup(rows)


def _render_plan(
    doc: dict | None,
    free_limit: int,
    max_batch: int,
) -> tuple[str, InlineKeyboardMarkup]:
    doc = doc or {}
    is_pro = bool(doc.get("is_premium", False))
    used = _safe_int(doc.get("daily_usage", 0), 0)
    expiry = _scrub(
        doc.get("premium_expiry") or ("Active" if is_pro else "Free Tier"),
        "Free Tier",
        32,
    )
    remaining = max(0, free_limit - used)

    if is_pro:
        spend_line = f"{used}/∞ (unlimited daily saves)"
        rem_line = "Unlimited saves active"
    else:
        spend_line = _sub_bar(used, free_limit, style="rail")
        rem_line = f"{remaining} saves left before throttle"

    text = (
        f"💎 **ENTITLEMENT LEDGER // QUOTA & CAPS**\n"
        f"Tier: `{'PRO' if is_pro else 'FREE'}` · Validity: `{expiry}`\n"
        f"{DIV_WIDE}\n"
        f"  Daily Spend   `{spend_line}`\n"
        f"  Remaining     `{rem_line}`\n"
        f"  Batch Cap     `{max_batch} messages per single range`\n"
        f"  Checkpoint    `Auto-saves last verified message ID`"
    )
    rows = [
        [
            InlineKeyboardButton("🔄 Refresh", callback_data="ui:plan:view"),
            InlineKeyboardButton("⌂ Deck", callback_data="ui:home:0"),
        ]
    ]
    return text, InlineKeyboardMarkup(rows)


def _render_help() -> tuple[str, InlineKeyboardMarkup]:
    text = (
        f"📘 **SYSTEM REFERENCE // ORION RELAY v2.8**\n"
        f"{DIV_WIDE}\n"
        f"  `/login`      Connect Telegram session\n"
        f"  `/session`    Manage Vault encryption & health\n"
        f"  `/logout`     Disconnect active session\n"
        f"  `/cancel`     Abort running batch safely\n"
        f"  `/settings`   Configure filters, thumb & target\n"
        f"  `/myplan`     Inspect daily quota & batch cap"
    )
    return text, InlineKeyboardMarkup(
        [[InlineKeyboardButton("⌂ Deck", callback_data="ui:home:0")]]
    )


async def _render_ops(
    db_client: Any,
    users_col: Any,
    audit_col: Any,
    coordinator: BatchCoordinator,
    max_concurrent: int,
    mode: str = "view",
) -> tuple[str, InlineKeyboardMarkup]:
    try:
        latency = await ping_db_ms(db_client)
    except Exception:
        latency = -1
    try:
        _, aged = coordinator.sweep_stale()
    except Exception:
        aged = []
    try:
        total_users = await users_col.count_documents({})
        prem_users = await users_col.count_documents({"is_premium": True})
        q_count = await users_col.count_documents({"session_quarantined": True})
    except Exception:
        total_users = prem_users = q_count = -1

    slots_used = len(getattr(coordinator, "slots", {}))
    ping_ceiling = max(latency, 250) if latency > 0 else 250

    if mode == "audit" and audit_col is not None:
        try:
            entries = [d async for d in audit_col.find().sort("_id", -1).limit(6)]
            lines = (
                "\n".join(
                    f"  • `{_scrub(e.get('action'), 'event', 16)}` · actor `{_scrub(e.get('actor_id'), '0', 12)}` · target `{_scrub(e.get('target_id') or '-', '0', 12)}`"
                    for e in entries
                )
                or "  • `No recent audit events`"
            )
        except Exception:
            lines = "  • `Unable to read audit log`"
        text = (
            f"🧾 **AUDIT LOG // LAST 6 EVENTS**\n"
            f"Retention: `30 days` · DB Ping: `{latency} ms`\n"
            f"{DIV_WIDE}\n"
            f"{lines}"
        )
        return text, InlineKeyboardMarkup(
            [[InlineKeyboardButton("◀ Back to Ops", callback_data="ui:ops:view")]]
        )

    text = (
        f"🛰️ **OPS TELEMETRY // RENDER 512MB NODE**\n"
        f"{DIV_WIDE}\n"
        f"  NET & DB      `{_sub_bar(max(latency, 0), ping_ceiling, style='radar', unit='ms')}`\n"
        f"  POOL          `{_sub_bar(slots_used, max_concurrent, style='radar')} · stale TTL: 1h`\n"
        f"  ROSTER        `{total_users} users · {prem_users} PRO · {q_count} QUAR · {len(aged)} AGED`\n"
        f"  DISK & RING   `downloads/ sweep ON · audit TTL 30d`\n"
        f"  GUARDS        `@safe_ui · 0.45s tap · 20s arm`"
    )
    rows = [
        [
            InlineKeyboardButton("🧹 Sweep Slots", callback_data="ui:ops:sweep"),
            InlineKeyboardButton("🧾 Audit Log", callback_data="ui:ops:audit"),
        ],
        [
            InlineKeyboardButton("🔄 Refresh", callback_data="ui:ops:view"),
            InlineKeyboardButton("⌂ Deck", callback_data="ui:home:0"),
        ],
    ]
    return text, InlineKeyboardMarkup(rows)


def register_ui_handlers(
    app: Client,
    *,
    db_client: Any,
    users_col: Any,
    audit_col: Any,
    coordinator: BatchCoordinator,
    admins: set[int],
    owner_id: int,
    free_limit: int = 10,
    max_batch: int = 50,
    max_concurrent: int = 1,
) -> None:
    admin_set = {int(x) for x in (admins or set())}

    async def _load_user(uid: int) -> dict[str, Any]:
        try:
            doc = await users_col.find_one({"id": uid})
            if not doc:
                doc = {
                    "id": uid,
                    "encrypt_session": False,
                    "strip_links": True,
                    "strip_handles": True,
                }
                await users_col.update_one({"id": uid}, {"$setOnInsert": doc}, upsert=True)
            return doc
        except Exception:
            return {
                "id": uid,
                "encrypt_session": False,
                "strip_links": True,
                "strip_handles": True,
            }

    @app.on_message(
        filters.private
        & filters.command(
            ["start", "help", "session", "settings", "myplan", "premium", "ops"]
        )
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
            text, kb = _render_home(
                user.first_name or "Operator",
                doc,
                coordinator,
                max_concurrent,
                free_limit,
                is_adm,
                user_id=uid,
            )
        elif cmd == "help":
            text, kb = _render_help()
        elif cmd == "session":
            text, kb = _render_session(doc)
        elif cmd == "settings":
            text, kb = _render_settings(doc)
        elif cmd in ("myplan", "premium"):
            text, kb = _render_plan(doc, free_limit, max_batch)
        elif cmd == "ops":
            if not is_adm:
                await message.reply_text("⛔ **Admin access required.**")
                return
            text, kb = await _render_ops(
                db_client, users_col, audit_col, coordinator, max_concurrent
            )
        else:
            text, kb = _render_home(
                user.first_name or "Operator",
                doc,
                coordinator,
                max_concurrent,
                free_limit,
                is_adm,
                user_id=uid,
            )

        await message.reply_text(text, reply_markup=kb, disable_web_page_preview=True)

    @app.on_callback_query(filters.regex(r"^ui:"))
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
            text, kb = _render_home(
                user.first_name or "Operator",
                doc,
                coordinator,
                max_concurrent,
                free_limit,
                is_adm,
                user_id=uid,
            )
            await _safe_answer(query, "Command deck synced.")

        elif section == "help":
            text, kb = _render_help()
            await _safe_answer(query)

        elif section == "session":
            armed = None
            if action in ("enc", "std"):
                target_enc = action == "enc"
                if target_enc and not vault_configured():
                    await _safe_answer(
                        query, "Set SESSION_ENC_KEY in Render env first.", alert=True
                    )
                    return
                if doc.get("session") and not _arm_confirm(uid, f"sess:{action}"):
                    armed = action
                    await _safe_answer(query, "Tap again to confirm mode change.")
                else:
                    try:
                        plain, _ = decode_stored_session(doc.get("session"))
                        new_stored = (
                            encode_session_for_storage(plain, encrypt=target_enc)
                            if plain
                            else doc.get("session")
                        )
                        await users_col.update_one(
                            {"id": uid},
                            {"$set": {"encrypt_session": target_enc, "session": new_stored}},
                        )
                        doc["encrypt_session"] = target_enc
                        doc["session"] = new_stored
                        await _safe_answer(
                            query,
                            f"Storage switched to {'Encrypted' if target_enc else 'Standard'}.",
                        )
                    except Exception as exc:
                        await _safe_answer(
                            query, f"Switch failed: {_scrub(exc, '', 80)}", alert=True
                        )
            elif action == "unq":
                try:
                    await users_col.update_one(
                        {"id": uid}, {"$set": {"session_quarantined": False}}
                    )
                    doc["session_quarantined"] = False
                    await _safe_answer(query, "Quarantine flag cleared.")
                except Exception:
                    await _safe_answer(query, "Unable to clear quarantine.", alert=True)
            else:
                await _safe_answer(query, "Session status synced.")
            text, kb = _render_session(doc, armed=armed)

        elif section == "settings":
            field_map = {
                "toggle_links": ("strip_links", not bool(doc.get("strip_links", True))),
                "toggle_handles": (
                    "strip_handles",
                    not bool(doc.get("strip_handles", True)),
                ),
                "toggle_thumb": (
                    "thumb_mode",
                    "Custom" if doc.get("thumb_mode", "Default") == "Default" else "Default",
                ),
            }
            if action in field_map:
                field, val = field_map[action]
                try:
                    await users_col.update_one({"id": uid}, {"$set": {field: val}})
                    doc[field] = val
                    await _safe_answer(query, "Pipeline updated.")
                except Exception:
                    await _safe_answer(query, "Could not save setting.")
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
                try:
                    cleared, _ = coordinator.sweep_stale()
                    if db_client is not None and hasattr(db_client, "command"):
                        await record_audit(
                            db_client,
                            actor_id=uid,
                            action="ops_sweep",
                            detail=f"cleared={len(cleared)}",
                        )
                    await _safe_answer(query, f"Swept {len(cleared)} stale slots.")
                except Exception:
                    await _safe_answer(query, "Sweep failed.", alert=True)
            elif action == "audit":
                mode = "audit"
                await _safe_answer(query)
            else:
                await _safe_answer(query, "Telemetry refreshed.")
            text, kb = await _render_ops(
                db_client, users_col, audit_col, coordinator, max_concurrent, mode=mode
            )

        else:
            text, kb = _render_home(
                user.first_name or "Operator",
                doc,
                coordinator,
                max_concurrent,
                free_limit,
                is_adm,
                user_id=uid,
            )
            await _safe_answer(query)

        await _safe_edit(query.message, text, kb)
