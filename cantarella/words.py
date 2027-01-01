import html
from pyrogram import Client, enums, filters
from pyrogram.types import Message
from database.db import db
from logger import LOGGER

logger = LOGGER(__name__)
RULE = "━━━━━━━━━━━━━━━━━━━━━━━━"


def _esc(val, fallback: str = "N/A", limit: int = 200) -> str:
    try:
        raw = fallback if val is None else str(val)
        return html.escape(raw.replace("\r", " ").replace("\n", " ").strip()[:limit])
    except Exception:
        return html.escape(fallback)


async def _ensure_user(message: Message) -> int | None:
    user = message.from_user
    if not user:
        return None
    uid = int(user.id)
    try:
        if not await db.is_user_exist(uid):
            await db.add_user(uid, user.first_name or "User")
    except Exception as e:
        logger.debug(f"words ensure_user fallback: {e}")
    return uid


@Client.on_message(filters.command("set_del_word") & filters.private)
async def set_del_word(client: Client, message: Message):
    user_id = await _ensure_user(message)
    if user_id is None:
        return

    if len(message.command) < 2:
        try:
            await message.reply_text(
                "<b>Add Delete Words</b>\n"
                f"{RULE}\n"
                "<b>Usage:</b> <code>/set_del_word word1 word2 ...</code>\n"
                "<i>These words are automatically removed from captions and filenames.</i>",
                parse_mode=enums.ParseMode.HTML,
            )
        except Exception as e:
            logger.debug(f"set_del_word usage reply failed: {e}")
        return

    words = [w.strip() for w in message.command[1:] if w.strip()]
    if not words:
        return

    try:
        await db.set_delete_words(user_id, words)
        await message.reply_text(
            "<b>Delete Words Added</b>\n"
            f"{RULE}\n"
            f"Added <code>{len(words)}</code> word(s) to your delete list.",
            parse_mode=enums.ParseMode.HTML,
        )
    except Exception as e:
        logger.error(f"set_del_word failed for {user_id}: {e}")
        try:
            await message.reply_text(
                f"<b>Failed to add delete words:</b> <code>{_esc(e)}</code>",
                parse_mode=enums.ParseMode.HTML,
            )
        except Exception:
            pass


@Client.on_message(filters.command("rem_del_word") & filters.private)
async def rem_del_word(client: Client, message: Message):
    user_id = await _ensure_user(message)
    if user_id is None:
        return

    if len(message.command) < 2:
        try:
            await message.reply_text(
                "<b>Remove Delete Words</b>\n"
                f"{RULE}\n"
                "<b>Usage:</b> <code>/rem_del_word word1 word2 ...</code>",
                parse_mode=enums.ParseMode.HTML,
            )
        except Exception as e:
            logger.debug(f"rem_del_word usage reply failed: {e}")
        return

    words = [w.strip() for w in message.command[1:] if w.strip()]
    if not words:
        return

    try:
        await db.remove_delete_words(user_id, words)
        await message.reply_text(
            "<b>Delete Words Removed</b>\n"
            f"{RULE}\n"
            f"Removed <code>{len(words)}</code> word(s) from your delete list.",
            parse_mode=enums.ParseMode.HTML,
        )
    except Exception as e:
        logger.error(f"rem_del_word failed for {user_id}: {e}")
        try:
            await message.reply_text(
                f"<b>Failed to remove delete words:</b> <code>{_esc(e)}</code>",
                parse_mode=enums.ParseMode.HTML,
            )
        except Exception:
            pass


@Client.on_message(filters.command("set_repl_word") & filters.private)
async def set_repl_word(client: Client, message: Message):
    user_id = await _ensure_user(message)
    if user_id is None:
        return

    if len(message.command) < 3:
        try:
            await message.reply_text(
                "<b>Add Replacement Rule</b>\n"
                f"{RULE}\n"
                "<b>Usage:</b> <code>/set_repl_word target replacement</code>\n"
                "<i>Example:</i> <code>/set_repl_word @OldChannel @NewChannel</code>",
                parse_mode=enums.ParseMode.HTML,
            )
        except Exception as e:
            logger.debug(f"set_repl_word usage reply failed: {e}")
        return

    target = message.command[1].strip()
    replacement = message.command[2].strip()

    try:
        await db.set_replace_words(user_id, {target: replacement})
        await message.reply_text(
            "<b>Replacement Rule Saved</b>\n"
            f"{RULE}\n"
            f"<code>{_esc(target)}</code> → <code>{_esc(replacement)}</code>",
            parse_mode=enums.ParseMode.HTML,
        )
    except Exception as e:
        logger.error(f"set_repl_word failed for {user_id}: {e}")
        try:
            await message.reply_text(
                f"<b>Failed to save replacement:</b> <code>{_esc(e)}</code>",
                parse_mode=enums.ParseMode.HTML,
            )
        except Exception:
            pass


@Client.on_message(filters.command("rem_repl_word") & filters.private)
async def rem_repl_word(client: Client, message: Message):
    user_id = await _ensure_user(message)
    if user_id is None:
        return

    if len(message.command) < 2:
        try:
            await message.reply_text(
                "<b>Remove Replacement Rule</b>\n"
                f"{RULE}\n"
                "<b>Usage:</b> <code>/rem_repl_word target</code>",
                parse_mode=enums.ParseMode.HTML,
            )
        except Exception as e:
            logger.debug(f"rem_repl_word usage reply failed: {e}")
        return

    target = message.command[1].strip()

    try:
        await db.remove_replace_words(user_id, [target])
        await message.reply_text(
            "<b>Replacement Rule Removed</b>\n"
            f"{RULE}\n"
            f"Removed rule for <code>{_esc(target)}</code>.",
            parse_mode=enums.ParseMode.HTML,
        )
    except Exception as e:
        logger.error(f"rem_repl_word failed for {user_id}: {e}")
        try:
            await message.reply_text(
                f"<b>Failed to remove replacement:</b> <code>{_esc(e)}</code>",
                parse_mode=enums.ParseMode.HTML,
            )
        except Exception:
            pass
