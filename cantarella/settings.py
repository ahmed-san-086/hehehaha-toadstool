import html
import os
from pyrogram import Client, enums, filters
from pyrogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from cantarella.strings import COMMANDS_TXT
from database.db import db
from logger import LOGGER

logger = LOGGER(__name__)
RULE = "━━━━━━━━━━━━━━━━━━━━━━━━"
FREE_DAILY_LIMIT = 10


def _esc(val, fallback: str = "N/A", limit: int = 160) -> str:
    try:
        raw = fallback if val is None else str(val)
        return html.escape(raw.replace("\r", " ").replace("\n", " ").strip()[:limit])
    except Exception:
        return html.escape(fallback)


def _rail(used: int, total: int, width: int = 10) -> str:
    u = max(0, int(used or 0))
    t = max(1, int(total or 1))
    ratio = max(0.0, min(1.0, u / t))
    filled = round(ratio * width)
    return f"[{'═' * filled}{'─' * (width - filled)}]"


def _settings_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("Commands List", callback_data="cmd_list_btn")],
        [InlineKeyboardButton("My Usage Stats", callback_data="user_stats_btn")],
        [InlineKeyboardButton("Dump Chat", callback_data="dump_chat_btn")],
        [
            InlineKeyboardButton("Thumbnail", callback_data="thumb_btn"),
            InlineKeyboardButton("Caption", callback_data="caption_btn"),
        ],
        [InlineKeyboardButton("Close Menu", callback_data="close_btn")],
    ])


async def _build_settings_text(user_id: int, first_name: str = "User") -> str:
    try:
        if not await db.is_user_exist(user_id):
            await db.add_user(user_id, first_name)
    except Exception as e:
        logger.debug(f"settings ensure_user fallback: {e}")

    is_premium = False
    meta = {"encrypt_session": False}
    try:
        is_premium = bool(await db.check_premium(user_id))
        meta = await db.get_session_meta(user_id)
    except Exception as e:
        logger.debug(f"settings db lookup fallback: {e}")

    badge = "Premium Member" if is_premium else "Free User"
    vault_lbl = "Vault Encrypted" if meta.get("encrypt_session") else "Standard"
    return (
        f"<b>Settings Panel</b>\n"
        f"{RULE}\n"
        "<blockquote>"
        f"<b>Account:</b> {badge}\n"
        f"<b>Session Mode:</b> <code>{vault_lbl}</code>\n"
        f"<b>User ID:</b> <code>{int(user_id)}</code>"
        "</blockquote>\n"
        "<i>Select an option below to customize your preferences.</i>"
    )


@Client.on_message(filters.command("commands") & filters.private)
async def direct_commands(client: Client, message: Message):
    buttons = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("Open Settings", callback_data="settings_back_btn"),
            InlineKeyboardButton("Close", callback_data="close_btn"),
        ]
    ])
    try:
        await message.reply_text(
            COMMANDS_TXT,
            reply_markup=buttons,
            parse_mode=enums.ParseMode.HTML,
            disable_web_page_preview=True,
        )
    except Exception as e:
        logger.debug(f"/commands failed: {e}")


@Client.on_message(filters.command("setchat") & filters.private)
async def set_dump_chat(client: Client, message: Message):
    user = message.from_user
    if not user:
        return
    user_id = int(user.id)
    try:
        if not await db.is_user_exist(user_id):
            await db.add_user(user_id, user.first_name or "User")
    except Exception:
        pass

    if len(message.command) < 2:
        try:
            await message.reply_text(
                "<b>Set Dump Chat</b>\n\n"
                "<b>Usage:</b>\n"
                "<code>/setchat &lt;chat_id&gt;</code> — Set forward destination\n"
                "<code>/setchat clear</code> — Remove dump chat\n\n"
                "<i>Example:</i> <code>/setchat -1001234567890</code>",
                parse_mode=enums.ParseMode.HTML,
            )
        except Exception:
            pass
        return

    arg = message.command[1].strip().lower()
    if arg == "clear":
        try:
            await db.clear_dump_chat(user_id)
            await message.reply_text("<b>Dump Chat Cleared</b>", parse_mode=enums.ParseMode.HTML)
        except Exception as e:
            await message.reply_text(f"<b>Failed to clear dump chat:</b> <code>{_esc(e)}</code>", parse_mode=enums.ParseMode.HTML)
        return

    try:
        chat_id = int(arg)
        chat_title = "Unknown Chat"
        try:
            chat = await client.get_chat(chat_id)
            chat_title = chat.title or "Private Chat"
        except Exception:
            pass
        await db.set_dump_chat(user_id, chat_id)
        await message.reply_text(
            "<b>Dump Chat Saved</b>\n"
            f"{RULE}\n"
            f"<b>Forward To:</b> <code>{chat_id}</code>\n"
            f"<b>Title:</b> {_esc(chat_title)}",
            parse_mode=enums.ParseMode.HTML,
        )
    except ValueError:
        await message.reply_text(
            "<b>Invalid Chat ID</b>\n<i>Must be a numeric ID (e.g., -1001234567890).</i>",
            parse_mode=enums.ParseMode.HTML,
        )
    except Exception as e:
        await message.reply_text(
            f"<b>Unable to set dump chat:</b> <code>{_esc(e)}</code>",
            parse_mode=enums.ParseMode.HTML,
        )


@Client.on_callback_query(
    filters.regex(
        r"^(cmd_list_btn|dump_chat_btn|thumb_btn|caption_btn|user_stats_btn|settings_back_btn|close_btn)$"
    )
)
async def settings_callbacks(client: Client, callback_query: CallbackQuery):
    data = callback_query.data or ""
    user = callback_query.from_user
    if not user or not callback_query.message:
        return
    user_id = int(user.id)
    back_close = [
        [
            InlineKeyboardButton("Back", callback_data="settings_back_btn"),
            InlineKeyboardButton("Close", callback_data="close_btn"),
        ]
    ]

    try:
        if data == "cmd_list_btn":
            await callback_query.message.edit_text(
                COMMANDS_TXT,
                reply_markup=InlineKeyboardMarkup(back_close),
                parse_mode=enums.ParseMode.HTML,
                disable_web_page_preview=True,
            )
        elif data == "dump_chat_btn":
            current = await db.get_dump_chat(user_id)
            if current:
                title = "Unknown (Inaccessible)"
                try:
                    chat = await client.get_chat(int(current))
                    title = chat.title or "Private Chat"
                except Exception:
                    pass
                text = (
                    "<b>Current Dump Chat</b>\n"
                    f"{RULE}\n"
                    f"<b>Chat ID:</b> <code>{_esc(current)}</code>\n"
                    f"<b>Title:</b> {_esc(title)}\n\n"
                    "<i>Use /setchat to change or /setchat clear to remove.</i>"
                )
            else:
                text = (
                    "<b>No Dump Chat Set</b>\n"
                    f"{RULE}\n"
                    "<i>Saved items stay in this chat. Use /setchat &lt;chat_id&gt; to forward.</i>"
                )
            await callback_query.message.edit_text(
                text,
                reply_markup=InlineKeyboardMarkup(back_close),
                parse_mode=enums.ParseMode.HTML,
            )
        elif data == "thumb_btn":
            thumb = await db.get_thumbnail(user_id)
            if thumb and os.path.exists(str(thumb)):
                await callback_query.message.reply_photo(
                    thumb,
                    caption="<b>Current Custom Thumbnail</b>\n<i>Reply to a photo with /set_thumb to replace or /del_thumb to remove.</i>",
                    parse_mode=enums.ParseMode.HTML,
                )
                await callback_query.answer("Thumbnail preview sent below.")
                return
            await callback_query.message.edit_text(
                "<b>No Custom Thumbnail Set</b>\n"
                f"{RULE}\n"
                "<i>Reply to a photo with /set_thumb to set one.</i>",
                reply_markup=InlineKeyboardMarkup(back_close),
                parse_mode=enums.ParseMode.HTML,
            )
        elif data == "caption_btn":
            caption = await db.get_caption(user_id)
            if caption:
                try:
                    preview = caption.format(filename="Video_File_2027.mp4", size="1.2 GB")
                except Exception:
                    preview = caption
                text = (
                    "<b>Current Custom Caption</b>\n"
                    f"{RULE}\n"
                    f"<code>{_esc(caption, limit=600)}</code>\n\n"
                    f"<b>Preview:</b>\n{_esc(preview, limit=600)}\n\n"
                    "<i>Placeholders: {filename}, {size}</i>"
                )
            else:
                text = (
                    "<b>No Custom Caption Set</b>\n"
                    f"{RULE}\n"
                    "<i>Use /set_caption &lt;text&gt; with {filename} and {size}.</i>"
                )
            await callback_query.message.edit_text(
                text,
                reply_markup=InlineKeyboardMarkup(back_close),
                parse_mode=enums.ParseMode.HTML,
            )
        elif data == "user_stats_btn":
            is_premium = bool(await db.check_premium(user_id))
            user_data = await db.col.find_one({"id": user_id}) or {}
            used = int(user_data.get("daily_usage", 0) or 0)
            total_saves = int(user_data.get("total_saves", 0) or 0)
            if is_premium:
                quota_line = f"<code>{_rail(used, 0)}</code> <code>{used}/∞ saves</code>"
                limit_line = "Unlimited"
            else:
                pct = int(max(0.0, min(1.0, used / FREE_DAILY_LIMIT)) * 100)
                quota_line = f"<code>{_rail(used, FREE_DAILY_LIMIT)}</code> <code>{used}/{FREE_DAILY_LIMIT} saves ({pct}%)</code>"
                limit_line = f"{FREE_DAILY_LIMIT} saves / 24h"
            text = (
                "<b>My Usage Statistics</b>\n"
                f"{RULE}\n"
                f"<b>Daily Quota:</b> {quota_line}\n"
                "<blockquote>"
                f"<b>Plan:</b> {'Premium' if is_premium else 'Free'}\n"
                f"<b>Limit:</b> <code>{limit_line}</code>\n"
                f"<b>Lifetime Saves:</b> <code>{total_saves}</code>"
                "</blockquote>"
            )
            await callback_query.message.edit_text(
                text,
                reply_markup=InlineKeyboardMarkup(back_close),
                parse_mode=enums.ParseMode.HTML,
            )
        elif data == "settings_back_btn":
            text = await _build_settings_text(user_id, user.first_name or "User")
            await callback_query.message.edit_text(
                text,
                reply_markup=_settings_keyboard(),
                parse_mode=enums.ParseMode.HTML,
            )
        elif data == "close_btn":
            await callback_query.message.delete()
    except Exception as e:
        logger.debug(f"settings callback fallback: {e}")

    try:
        await callback_query.answer()
    except Exception:
        pass
