from __future__ import annotations

import asyncio
import html
import logging
import re
import time
from pathlib import Path
from typing import Any

from pyrogram import Client, enums, filters
from pyrogram.errors import FloodWait
from pyrogram.types import Message

from cantarella.batch_runtime import BatchCoordinator
from cantarella.log_buffer import record_lifecycle
from cantarella.session_vault import (
    decode_stored_session,
    encode_session_for_storage,
    vault_configured,
)
from cantarella.start import (
    cleanup_user_downloads,
    record_flood_wait,
    run_coordinated_batch,
    verify_downloaded_file,
)
from config import (
    API_HASH,
    API_ID,
    DB_NAME,
    DOWNLOADS_DIR,
    FREE_DAILY_LIMIT,
    MAX_BATCH_RANGE,
    MAX_TEMP_FILE_MB,
)
from database.db import db
from database.db_reliability import record_audit

logger = logging.getLogger("cantarella.handlers")

_PRIVATE_LINK_RE = re.compile(
    r"https?://t\.me/c/(?P<channel_id>\d+)/(?P<start_id>\d+)(?:-(?P<end_id>\d+))?",
    re.IGNORECASE,
)
_PUBLIC_LINK_RE = re.compile(
    r"https?://t\.me/(?!c/)(?P<username>[A-Za-z0-9_]+)/(?P<start_id>\d+)(?:-(?P<end_id>\d+))?",
    re.IGNORECASE,
)

_PENDING_RANGE: dict[int, tuple[int | str, int]] = {}
_PENDING_LOGIN: dict[int, float] = {}
_LOGIN_TTL_SEC = 180.0

IGNORED_COMMANDS = [
    "start",
    "help",
    "session",
    "settings",
    "myplan",
    "premium",
    "login",
    "logout",
    "cancel",
    "ops",
    "dblinks",
    "dblink",
    "users",
    "premium_users",
    "broadcast",
    "set_caption",
    "see_caption",
    "del_caption",
    "set_thumb",
    "view_thumb",
    "del_thumb",
    "thumb_mode",
    "set_del_word",
    "rem_del_word",
    "set_repl_word",
    "rem_repl_word",
    "setchat",
    "ban",
    "unban",
    "add_premium",
    "remove_premium",
    "set_dump",
]


def _esc(val: Any, limit: int = 120) -> str:
    raw = "" if val is None else str(val)
    return html.escape(raw.replace("\r", " ").replace("\n", " ").strip()[:limit])


def _parse_tme_link(text: str) -> tuple[int | str, int, int] | None:
    raw = (text or "").strip()
    m_priv = _PRIVATE_LINK_RE.search(raw)
    if m_priv:
        chat_id = int(f"-100{m_priv.group('channel_id')}")
        start_id = int(m_priv.group("start_id"))
        end_id = int(m_priv.group("end_id") or start_id)
        if end_id < start_id:
            start_id, end_id = end_id, start_id
        return chat_id, start_id, end_id

    m_pub = _PUBLIC_LINK_RE.search(raw)
    if m_pub:
        username = m_pub.group("username")
        start_id = int(m_pub.group("start_id"))
        end_id = int(m_pub.group("end_id") or start_id)
        if end_id < start_id:
            start_id, end_id = end_id, start_id
        return username, start_id, end_id

    return None


def _parse_range_only(text: str) -> tuple[int, int] | None:
    m = re.fullmatch(r"\s*(\d+)\s*-\s*(\d+)\s*", text or "")
    if not m:
        return None
    a, b = int(m.group(1)), int(m.group(2))
    return (a, b) if a <= b else (b, a)


def _clean_caption(caption: str | None, doc: dict[str, Any]) -> str:
    text = caption or ""
    if doc.get("strip_links", True):
        text = re.sub(r"https?://\S+|t\.me/\S+", "", text)
    if doc.get("strip_handles", True):
        text = re.sub(r"@[A-Za-z0-9_]+", "", text)

    for word in doc.get("delete_words") or []:
        if word:
            text = text.replace(str(word), "")

    replace_map = doc.get("replace_words") or {}
    if isinstance(replace_map, dict):
        for old, new in replace_map.items():
            if old:
                text = text.replace(str(old), str(new or ""))

    custom_cap = (doc.get("custom_caption") or "").strip()
    if custom_cap:
        text = f"{text}\n\n{custom_cap}".strip() if text else custom_cap

    return re.sub(r"\n{3,}", "\n\n", text).strip()[:1024]


def _resolve_dest_chat(user_id: int, doc: dict[str, Any]) -> int | str:
    dump_chat = doc.get("dump_chat")
    if dump_chat is None or str(dump_chat).strip() == "":
        return int(user_id)
    raw = str(dump_chat).strip()
    if raw.lstrip("-").isdigit():
        return int(raw)
    return raw


def _looks_like_session_string(raw: str) -> bool:
    token = raw.strip()
    if len(token) < 60 or any(ch.isspace() for ch in token):
        return False
    return bool(re.fullmatch(r"[A-Za-z0-9+/=_-]+", token))


async def _validate_session_string(user_id: int, session_str: str) -> tuple[bool, str]:
    if not API_ID or not API_HASH:
        return False, "API_ID or API_HASH missing"
    probe = Client(
        name=f"cantarella_probe_{int(user_id)}_{int(time.monotonic() * 1000)}",
        api_id=int(API_ID),
        api_hash=str(API_HASH),
        session_string=session_str,
        in_memory=True,
        no_updates=True,
    )
    try:
        await probe.start()
        me = await probe.get_me()
        label = getattr(me, "username", None) or getattr(me, "first_name", None) or str(getattr(me, "id", "ok"))
        return True, str(label)
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"[:120]
    finally:
        try:
            if probe.is_initialized:
                await probe.stop()
        except Exception:
            pass


async def _save_login_session(client: Client, message: Message, user_id: int, raw_session: str) -> bool:
    token = raw_session.strip()
    if not _looks_like_session_string(token):
        await message.reply_text("Invalid session string format. Send a valid Pyrogram string session or run /login again.")
        return False

    ok, detail = await _validate_session_string(user_id, token)
    if not ok:
        await message.reply_text(
            f"Session check failed: <code>{_esc(detail, 120)}</code>",
            parse_mode=enums.ParseMode.HTML,
        )
        return False

    doc = await db.get_user(user_id) or {}
    want_encrypt = bool(doc.get("encrypt_session", False)) and vault_configured()
    stored = encode_session_for_storage(token, encrypt=want_encrypt)

    await db.update_user_fields(
        user_id,
        {
            "session": stored,
            "encrypt_session": want_encrypt,
            "session_quarantined": False,
            "session_quarantine_reason": None,
        },
    )
    _PENDING_LOGIN.pop(user_id, None)

    try:
        await message.delete()
    except Exception:
        pass

    await record_audit(
        getattr(db, "_client", None),
        actor_id=user_id,
        action="session_login",
        target_id=user_id,
        detail=f"encrypted={want_encrypt} account={detail}",
        db_name=DB_NAME,
    )
    mode_label = "Encrypted vault (enc:)" if want_encrypt else "Standard mode"
    await client.send_message(
        user_id,
        f"Logged in as <b>{_esc(detail, 48)}</b>. Storage: <code>{mode_label}</code>.",
        parse_mode=enums.ParseMode.HTML,
    )
    return True


async def _open_user_client(user_id: int, doc: dict[str, Any]) -> Client | None:
    stored = doc.get("session")
    if not stored or not API_ID or not API_HASH:
        return None

    session_str, status = decode_stored_session(stored)
    if not session_str:
        if status in ("missing_key", "invalid_token", "decoder_error"):
            await db.update_user_fields(
                int(user_id),
                {
                    "session_quarantined": True,
                    "session_quarantine_reason": f"vault_{status}",
                },
            )
        return None

    user_client = Client(
        name=f"cantarella_user_{int(user_id)}",
        api_id=int(API_ID),
        api_hash=str(API_HASH),
        session_string=session_str,
        in_memory=True,
        no_updates=True,
    )
    await user_client.start()
    return user_client


async def _fetch_source_message(
    bot_client: Client,
    user_client: Client | None,
    chat_id: int | str,
    msg_id: int,
) -> Message | None:
    if user_client is not None:
        try:
            msg = await user_client.get_messages(chat_id, msg_id)
            if msg is not None and not getattr(msg, "empty", False):
                return msg
        except FloodWait as fw:
            record_flood_wait(float(fw.value))
            await asyncio.sleep(float(fw.value) + 1.0)
            msg = await user_client.get_messages(chat_id, msg_id)
            if msg is not None and not getattr(msg, "empty", False):
                return msg
        except Exception as exc:
            logger.debug("User client fetch failed chat=%s msg=%s: %s", chat_id, msg_id, exc)

    try:
        msg = await bot_client.get_messages(chat_id, msg_id)
        if msg is not None and not getattr(msg, "empty", False):
            return msg
    except FloodWait as fw:
        record_flood_wait(float(fw.value))
        await asyncio.sleep(float(fw.value) + 1.0)
        return await bot_client.get_messages(chat_id, msg_id)
    except Exception as exc:
        logger.debug("Bot client fetch failed chat=%s msg=%s: %s", chat_id, msg_id, exc)
    return None


def _media_size_bytes(msg: Message) -> int:
    for attr in ("video", "document", "audio", "animation", "voice", "video_note", "photo"):
        media = getattr(msg, attr, None)
        if media is None:
            continue
        if attr == "photo" and getattr(media, "sizes", None):
            return int(getattr(media.sizes[-1], "file_size", 0) or 0)
        size = getattr(media, "file_size", 0)
        if size:
            return int(size)
    return 0


async def _transfer_single_message(
    bot_client: Client,
    user_client: Client | None,
    *,
    user_id: int,
    doc: dict[str, Any],
    source_chat: int | str,
    msg_id: int,
    dest_chat: int | str,
) -> int:
    source_msg = await _fetch_source_message(bot_client, user_client, source_chat, msg_id)
    if source_msg is None:
        raise RuntimeError(f"Message {msg_id} not accessible")

    caption = _clean_caption(getattr(source_msg, "caption", None) or getattr(source_msg, "text", None), doc)
    media_type = getattr(source_msg, "media", None)

    if media_type is None:
        if not caption:
            raise RuntimeError(f"Message {msg_id} has no text or media")
        await bot_client.send_message(dest_chat, caption, disable_web_page_preview=True)
        return len(caption.encode("utf-8"))

    expected_size = _media_size_bytes(source_msg)
    max_bytes = int(float(MAX_TEMP_FILE_MB) * 1024 * 1024)
    if expected_size > max_bytes:
        raise ValueError(f"Media exceeds MAX_TEMP_FILE_MB ({expected_size} > {max_bytes})")

    stage_dir = Path(DOWNLOADS_DIR or "downloads") / f"u_{int(user_id)}" / f"m_{int(msg_id)}"
    stage_dir.mkdir(parents=True, exist_ok=True)
    downloader = user_client if user_client is not None else bot_client

    downloaded_path: str | None = None
    try:
        try:
            downloaded_path = await downloader.download_media(source_msg, file_name=str(stage_dir) + "/")
        except FloodWait as fw:
            record_flood_wait(float(fw.value))
            await asyncio.sleep(float(fw.value) + 1.0)
            downloaded_path = await downloader.download_media(source_msg, file_name=str(stage_dir) + "/")

        if not downloaded_path:
            raise RuntimeError(f"Download returned empty path for message {msg_id}")

        actual_bytes = verify_downloaded_file(downloaded_path, min_bytes=1)
        if expected_size > 0 and actual_bytes < int(expected_size * 0.95):
            raise ValueError(f"Truncated download ({actual_bytes}/{expected_size} bytes)")

        thumb_path: str | None = None
        if doc.get("thumb_mode") == "Custom":
            candidate = Path(DOWNLOADS_DIR or "downloads") / f"u_{int(user_id)}" / "thumb.jpg"
            if candidate.is_file():
                thumb_path = str(candidate)

        if media_type == enums.MessageMediaType.PHOTO:
            await bot_client.send_photo(dest_chat, downloaded_path, caption=caption or None)
        elif media_type == enums.MessageMediaType.VIDEO:
            video = source_msg.video
            await bot_client.send_video(
                dest_chat,
                downloaded_path,
                caption=caption or None,
                duration=getattr(video, "duration", 0) or 0,
                width=getattr(video, "width", 0) or 0,
                height=getattr(video, "height", 0) or 0,
                thumb=thumb_path,
                supports_streaming=True,
            )
        elif media_type == enums.MessageMediaType.AUDIO:
            audio = source_msg.audio
            await bot_client.send_audio(
                dest_chat,
                downloaded_path,
                caption=caption or None,
                duration=getattr(audio, "duration", 0) or 0,
                performer=getattr(audio, "performer", None),
                title=getattr(audio, "title", None),
                thumb=thumb_path,
            )
        elif media_type == enums.MessageMediaType.ANIMATION:
            await bot_client.send_animation(dest_chat, downloaded_path, caption=caption or None)
        elif media_type == enums.MessageMediaType.VOICE:
            await bot_client.send_voice(dest_chat, downloaded_path, caption=caption or None)
        else:
            await bot_client.send_document(
                dest_chat,
                downloaded_path,
                caption=caption or None,
                thumb=thumb_path,
            )
        return actual_bytes
    finally:
        for file_obj in stage_dir.glob("*"):
            if file_obj.is_file() or file_obj.is_symlink():
                try:
                    file_obj.unlink()
                except OSError:
                    pass
        try:
            stage_dir.rmdir()
        except OSError:
            pass


@Client.on_message(filters.command("login") & filters.private, group=1)
async def login_cmd(client: Client, message: Message) -> None:
    if not message.from_user:
        return
    uid = int(message.from_user.id)
    parts = (message.text or "").split(None, 1)
    if len(parts) == 2 and parts[1].strip():
        await _save_login_session(client, message, uid, parts[1])
        return

    _PENDING_LOGIN[uid] = time.monotonic() + _LOGIN_TTL_SEC
    vault_note = (
        "Vault encryption is available via /session."
        if vault_configured()
        else "SESSION_ENC_KEY is not set; standard mode will be used."
    )
    await message.reply_text(
        f"Send your Pyrogram string session within {int(_LOGIN_TTL_SEC)}s. "
        f"The message will be deleted after validation. {vault_note}",
    )


@Client.on_message(filters.command("logout") & filters.private, group=1)
async def logout_cmd(client: Client, message: Message) -> None:
    if not message.from_user:
        return
    uid = int(message.from_user.id)
    _PENDING_LOGIN.pop(uid, None)
    await db.update_user_fields(
        uid,
        {
            "session": None,
            "session_quarantined": False,
            "session_quarantine_reason": None,
        },
    )
    await record_audit(
        getattr(db, "_client", None),
        actor_id=uid,
        action="session_logout",
        target_id=uid,
        detail="cleared_session",
        db_name=DB_NAME,
    )
    await message.reply_text("Session removed and quarantine flags cleared.")


@Client.on_message(
    filters.private & filters.text & ~filters.command(IGNORED_COMMANDS),
    group=4,
)
async def handle_tme_batch_input(client: Client, message: Message) -> None:
    if not message.from_user or not message.text:
        return

    uid = int(message.from_user.id)
    text = message.text.strip()

    login_exp = _PENDING_LOGIN.get(uid)
    if login_exp is not None:
        if time.monotonic() <= login_exp:
            await _save_login_session(client, message, uid, text)
            return
        _PENDING_LOGIN.pop(uid, None)

    parsed = _parse_tme_link(text)
    if parsed is not None:
        source_chat, start_id, end_id = parsed
        _PENDING_RANGE[uid] = (source_chat, start_id)
    else:
        rng = _parse_range_only(text)
        anchor = _PENDING_RANGE.get(uid)
        if rng is None or anchor is None:
            return
        source_chat, _ = anchor
        start_id, end_id = rng

    if (end_id - start_id + 1) > MAX_BATCH_RANGE:
        await message.reply_text(
            f"Range exceeds <code>MAX_BATCH_RANGE</code> (<code>{MAX_BATCH_RANGE}</code>).",
            parse_mode=enums.ParseMode.HTML,
        )
        return

    doc = await db.get_user(uid) or {}
    if doc.get("is_banned"):
        await message.reply_text("Your account is restricted.")
        return
    if doc.get("session_quarantined"):
        await message.reply_text(
            "Your saved session is quarantined. Open <code>/session</code> to inspect or clear it.",
            parse_mode=enums.ParseMode.HTML,
        )
        return

    item_ids = list(range(start_id, end_id + 1))
    quota = await db.get_quota_state(uid, free_limit=FREE_DAILY_LIMIT)
    is_pro = bool(quota["is_premium"])
    if not is_pro:
        remaining = int(quota["remaining"])
        if remaining <= 0:
            await message.reply_text(
                f"Daily free limit reached for <code>{_esc(quota['usage_day'], 16)}</code> "
                f"(<code>{FREE_DAILY_LIMIT}/{FREE_DAILY_LIMIT}</code>). Use <code>/myplan</code>.",
                parse_mode=enums.ParseMode.HTML,
            )
            return
        if len(item_ids) > remaining:
            item_ids = item_ids[:remaining]

    coord: BatchCoordinator | None = getattr(client, "coordinator", None)
    if coord is not None:
        coord.sweep_stale()
        if len(coord.slots) >= coord.max_concurrent and uid not in coord.slots:
            await message.reply_text(
                "Worker slot is busy. Wait for the active batch or use <code>/cancel</code>.",
                parse_mode=enums.ParseMode.HTML,
            )
            return

    status_msg = await message.reply_text(
        f"Queued <code>{len(item_ids)}</code> message(s) from <code>{_esc(source_chat, 32)}</code>...",
        parse_mode=enums.ParseMode.HTML,
    )

    dest_chat = _resolve_dest_chat(uid, doc)
    user_client: Client | None = None
    try:
        user_client = await _open_user_client(uid, doc)
    except Exception as exc:
        logger.warning("User session start failed uid=%s: %s", uid, exc)

    record_lifecycle("BATCH_START", f"uid={uid} items={len(item_ids)} dest={dest_chat}")

    async def _process_item(item_id: int, idx: int, total: int) -> int:
        return await _transfer_single_message(
            client,
            user_client,
            user_id=uid,
            doc=doc,
            source_chat=source_chat,
            msg_id=item_id,
            dest_chat=dest_chat,
        )

    try:
        result = await run_coordinated_batch(
            client,
            uid,
            item_ids,
            _process_item,
            label="tme_batch",
            status_message=status_msg,
            count_toward_quota=not is_pro,
        )
        record_lifecycle(
            "BATCH_FINISH",
            f"uid={uid} done={result.get('done', 0)}/{result.get('total', 0)} failed={result.get('failed', 0)}",
        )
    finally:
        if user_client is not None:
            try:
                await user_client.stop()
            except Exception:
                pass
        cleanup_user_downloads(uid)
