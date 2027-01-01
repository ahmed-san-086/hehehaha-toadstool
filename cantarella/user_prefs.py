from __future__ import annotations

import html
import logging
import os
import re
from pathlib import Path
from typing import Any

from pyrogram import Client, enums, filters
from pyrogram.types import Message

from config import DB_NAME, DOWNLOADS_DIR, MAX_TEMP_FILE_MB
from database.db import db
from database.db_reliability import record_audit

logger = logging.getLogger("cantarella.user_prefs")

_CAPTION_MAX_LEN = 1024
_WORD_LIST_MAX = 50


def _esc(val: Any, limit: int = 120) -> str:
    raw = "" if val is None else str(val)
    return html.escape(raw.replace("\r", " ").replace("\n", " ").strip()[:limit])


def _thumb_path(user_id: int) -> Path:
    root = Path(DOWNLOADS_DIR or "downloads").resolve()
    return (root / f"u_{int(user_id)}" / "thumb.jpg").resolve()


def _parse_chat_target(raw: str) -> int | str | None:
    token = (raw or "").strip()
    if not token:
        return None
    if token.lower() in ("me", "dm", "self", "clear", "none", "reset"):
        return None
    if re.fullmatch(r"-?\d+", token):
        return int(token)
    if token.startswith("@") and len(token) > 1:
        return token
    match = re.search(r"t\.me/([A-Za-z0-9_]+)", token, re.IGNORECASE)
    if match and match.group(1).lower() != "c":
        return f"@{match.group(1)}"
    return None


def _split_words(raw: str) -> list[str]:
    parts = [p.strip() for p in re.split(r"[,\n]+", raw or "") if p.strip()]
    seen: list[str] = []
    for item in parts:
        if item not in seen:
            seen.append(item[:64])
    return seen


def _parse_replace_pair(raw: str) -> tuple[str, str] | None:
    text = (raw or "").strip()
    if "=>" in text:
        old, new = text.split("=>", 1)
    elif "=" in text:
        old, new = text.split("=", 1)
    elif "::" in text:
        old, new = text.split("::", 1)
    else:
        return None
    old_clean = old.strip()[:64]
    new_clean = new.strip()[:128]
    if not old_clean:
        return None
    return old_clean, new_clean


@Client.on_message(filters.command("set_caption") & filters.private, group=1)
async def set_caption_cmd(client: Client, message: Message) -> None:
    if not message.from_user:
        return
    uid = int(message.from_user.id)
    parts = (message.text or "").split(None, 1)
    if len(parts) < 2 or not parts[1].strip():
        await message.reply_text("Usage: <code>/set_caption &lt;text&gt;</code>", parse_mode=enums.ParseMode.HTML)
        return
    cap = parts[1].strip()[:_CAPTION_MAX_LEN]
    await db.update_user_fields(uid, {"custom_caption": cap})
    await message.reply_text(f"Custom caption saved (<code>{len(cap)}</code> chars).", parse_mode=enums.ParseMode.HTML)


@Client.on_message(filters.command("see_caption") & filters.private, group=1)
async def see_caption_cmd(client: Client, message: Message) -> None:
    if not message.from_user:
        return
    doc = await db.get_user(int(message.from_user.id)) or {}
    cap = doc.get("custom_caption")
    if not cap:
        await message.reply_text("No custom caption set.")
        return
    await message.reply_text(
        f"<b>Custom Caption</b>\n<blockquote>{_esc(cap, _CAPTION_MAX_LEN)}</blockquote>",
        parse_mode=enums.ParseMode.HTML,
    )


@Client.on_message(filters.command("del_caption") & filters.private, group=1)
async def del_caption_cmd(client: Client, message: Message) -> None:
    if not message.from_user:
        return
    await db.update_user_fields(int(message.from_user.id), {"custom_caption": None})
    await message.reply_text("Custom caption deleted.")


@Client.on_message(filters.command("set_thumb") & filters.private, group=1)
async def set_thumb_cmd(client: Client, message: Message) -> None:
    if not message.from_user:
        return
    uid = int(message.from_user.id)
    reply = message.reply_to_message
    if reply is None or not getattr(reply, "photo", None):
        await message.reply_text("Reply to a photo with <code>/set_thumb</code>.", parse_mode=enums.ParseMode.HTML)
        return

    dest = _thumb_path(uid)
    dest.parent.mkdir(parents=True, exist_ok=True)
    saved = await client.download_media(reply, file_name=str(dest))
    if not saved or not Path(saved).is_file():
        await message.reply_text("Failed to save thumbnail.")
        return

    size_mb = Path(saved).stat().st_size / (1024 * 1024)
    if size_mb > float(MAX_TEMP_FILE_MB):
        Path(saved).unlink(missing_ok=True)
        await message.reply_text("Thumbnail exceeds temp size limit.")
        return

    if Path(saved).resolve() != dest:
        if dest.exists():
            dest.unlink(missing_ok=True)
        os.replace(saved, dest)

    await db.update_user_fields(uid, {"thumb_mode": "Custom", "custom_thumb_path": str(dest)})
    await message.reply_text(
        "Custom thumbnail saved and <code>thumb_mode</code> set to <code>Custom</code>.",
        parse_mode=enums.ParseMode.HTML,
    )


@Client.on_message(filters.command("view_thumb") & filters.private, group=1)
async def view_thumb_cmd(client: Client, message: Message) -> None:
    if not message.from_user:
        return
    uid = int(message.from_user.id)
    dest = _thumb_path(uid)
    if not dest.is_file():
        await message.reply_text("No custom thumbnail stored.")
        return
    await client.send_photo(uid, str(dest), caption="Your saved custom thumbnail.")


@Client.on_message(filters.command("del_thumb") & filters.private, group=1)
async def del_thumb_cmd(client: Client, message: Message) -> None:
    if not message.from_user:
        return
    uid = int(message.from_user.id)
    dest = _thumb_path(uid)
    if dest.exists():
        dest.unlink(missing_ok=True)
    await db.update_user_fields(uid, {"thumb_mode": "Default", "custom_thumb_path": None})
    await message.reply_text("Custom thumbnail removed; reverted to <code>Default</code>.", parse_mode=enums.ParseMode.HTML)


@Client.on_message(filters.command("thumb_mode") & filters.private, group=1)
async def thumb_mode_cmd(client: Client, message: Message) -> None:
    if not message.from_user:
        return
    uid = int(message.from_user.id)
    doc = await db.get_user(uid) or {}
    parts = (message.text or "").split(None, 1)
    if len(parts) == 2 and parts[1].strip().lower() in ("custom", "default"):
        new_mode = "Custom" if parts[1].strip().lower() == "custom" else "Default"
    else:
        new_mode = "Default" if doc.get("thumb_mode", "Default") == "Custom" else "Custom"
    await db.update_user_fields(uid, {"thumb_mode": new_mode})
    await message.reply_text(f"Thumbnail mode: <code>{new_mode}</code>", parse_mode=enums.ParseMode.HTML)


@Client.on_message(filters.command("set_del_word") & filters.private, group=1)
async def set_del_word_cmd(client: Client, message: Message) -> None:
    if not message.from_user:
        return
    uid = int(message.from_user.id)
    parts = (message.text or "").split(None, 1)
    if len(parts) < 2:
        await message.reply_text("Usage: <code>/set_del_word word1, word2</code>", parse_mode=enums.ParseMode.HTML)
        return
    doc = await db.get_user(uid) or {}
    existing = list(doc.get("delete_words") or [])
    for w in _split_words(parts[1]):
        if w not in existing and len(existing) < _WORD_LIST_MAX:
            existing.append(w)
    await db.update_user_fields(uid, {"delete_words": existing})
    await message.reply_text(f"Delete list updated (<code>{len(existing)}</code> words).", parse_mode=enums.ParseMode.HTML)


@Client.on_message(filters.command("rem_del_word") & filters.private, group=1)
async def rem_del_word_cmd(client: Client, message: Message) -> None:
    if not message.from_user:
        return
    uid = int(message.from_user.id)
    parts = (message.text or "").split(None, 1)
    if len(parts) < 2:
        await message.reply_text("Usage: <code>/rem_del_word word1, word2</code>", parse_mode=enums.ParseMode.HTML)
        return
    doc = await db.get_user(uid) or {}
    remove_set = set(_split_words(parts[1]))
    remaining = [w for w in (doc.get("delete_words") or []) if w not in remove_set]
    await db.update_user_fields(uid, {"delete_words": remaining})
    await message.reply_text(f"Delete list now has <code>{len(remaining)}</code> words.", parse_mode=enums.ParseMode.HTML)


@Client.on_message(filters.command("set_repl_word") & filters.private, group=1)
async def set_repl_word_cmd(client: Client, message: Message) -> None:
    if not message.from_user:
        return
    uid = int(message.from_user.id)
    parts = (message.text or "").split(None, 1)
    pair = _parse_replace_pair(parts[1]) if len(parts) == 2 else None
    if pair is None:
        await message.reply_text("Usage: <code>/set_repl_word old=new</code>", parse_mode=enums.ParseMode.HTML)
        return
    old, new = pair
    doc = await db.get_user(uid) or {}
    mapping = dict(doc.get("replace_words") or {})
    if old not in mapping and len(mapping) >= _WORD_LIST_MAX:
        await message.reply_text(f"Replace list full (max <code>{_WORD_LIST_MAX}</code>).", parse_mode=enums.ParseMode.HTML)
        return
    mapping[old] = new
    await db.update_user_fields(uid, {"replace_words": mapping})
    await message.reply_text(
        f"Replace rule saved: <code>{_esc(old, 32)}</code> to <code>{_esc(new, 32)}</code>.",
        parse_mode=enums.ParseMode.HTML,
    )


@Client.on_message(filters.command("rem_repl_word") & filters.private, group=1)
async def rem_repl_word_cmd(client: Client, message: Message) -> None:
    if not message.from_user:
        return
    uid = int(message.from_user.id)
    parts = (message.text or "").split(None, 1)
    if len(parts) < 2 or not parts[1].strip():
        await message.reply_text("Usage: <code>/rem_repl_word old</code>", parse_mode=enums.ParseMode.HTML)
        return
    key = parts[1].strip()
    doc = await db.get_user(uid) or {}
    mapping = dict(doc.get("replace_words") or {})
    mapping.pop(key, None)
    await db.update_user_fields(uid, {"replace_words": mapping})
    await message.reply_text(f"Removed replace rule for <code>{_esc(key, 32)}</code>.", parse_mode=enums.ParseMode.HTML)


@Client.on_message(filters.command("setchat") & filters.private, group=1)
async def setchat_cmd(client: Client, message: Message) -> None:
    if not message.from_user:
        return
    uid = int(message.from_user.id)
    parts = (message.text or "").split(None, 1)
    if len(parts) < 2:
        await message.reply_text("Usage: <code>/setchat -1001234567890</code> or <code>/setchat clear</code>", parse_mode=enums.ParseMode.HTML)
        return
    target = _parse_chat_target(parts[1])
    await db.update_user_fields(uid, {"dump_chat": target})
    await record_audit(
        getattr(db, "_client", None),
        actor_id=uid,
        action="setchat",
        target_id=target if target is not None else uid,
        detail="user_dump_chat",
        db_name=DB_NAME,
    )
    label = "Current DM" if target is None else str(target)
    await message.reply_text(f"Forward target set to <code>{_esc(label, 48)}</code>.", parse_mode=enums.ParseMode.HTML)
