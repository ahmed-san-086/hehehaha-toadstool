from __future__ import annotations

from datetime import date, datetime, timedelta
import html
from typing import Any

from pyrogram import Client, enums, filters
from pyrogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from config import ADMINS, FREE_DAILY_LIMIT, OWNER_ID
from database.db import db
from logger import LOGGER

logger = LOGGER(__name__)
RULE = "------------------------"


def _esc(val: Any, fallback: str = "N/A", limit: int = 120) -> str:
    try:
        raw = fallback if val is None else str(val)
        return html.escape(raw.replace("\r", " ").replace("\n", " ").strip()[:limit])
    except Exception:
        return html.escape(fallback)


def _is_admin(user_id: int | None) -> bool:
    if not user_id:
        return False
    uid = int(user_id)
    if OWNER_ID and uid == int(OWNER_ID):
        return True
    if isinstance(ADMINS, (list, tuple, set)):
        return uid in {int(x) for x in ADMINS if x}
    return bool(ADMINS and uid == int(ADMINS))


def _rail(used: int, total: int, width: int = 10) -> str:
    u = max(0, int(used or 0))
    t = int(total or 0)
    if t <= 0:
        return f"[{'=' * width}]"
    ratio = max(0.0, min(1.0, u / t))
    filled = round(ratio * width)
    return f"[{'=' * filled}{'-' * (width - filled)}]"


async def _build_plan_text(user_id: int, first_name: str = "User") -> str:
    if not await db.is_user_exist(user_id):
        await db.add_user(user_id, first_name)
    quota = await db.get_quota_state(user_id, free_limit=FREE_DAILY_LIMIT)
    doc = await db.get_user(user_id) or {}
    is_premium = bool(quota["is_premium"])
    daily_usage = int(quota["used"])
    total_saves = int(doc.get("total_saves", 0) or 0)
    expiry = doc.get("premium_expiry")

    if is_premium:
        expiry_text = f"<code>{_esc(expiry)}</code>" if expiry else "<code>Permanent</code>"
        return (
            f"<b>Premium Status: Active</b>\n{RULE}\n"
            f"Daily Quota: <code>{_rail(daily_usage, 0)}</code> <code>{daily_usage}/inf saves</code>\n"
            f"Expiry: {expiry_text} | Total Saves: <code>{total_saves}</code>"
        )
    tokens_left = max(0, FREE_DAILY_LIMIT - daily_usage)
    return (
        f"<b>Plan: Free Tier</b>\n{RULE}\n"
        f"Daily Usage: <code>{_rail(daily_usage, FREE_DAILY_LIMIT)}</code> <code>{daily_usage}/{FREE_DAILY_LIMIT}</code>\n"
        f"Remaining Today: <code>{tokens_left}</code> | Total Saves: <code>{total_saves}</code>"
    )


async def show_premium_plans(message_or_query: Message | CallbackQuery) -> None:
    text = (
        f"<b>Premium Plans</b>\n{RULE}\n"
        "* Unlimited daily saves\n"
        "* Large file support\n"
        "* Custom thumbnails and captions"
    )
    buttons = InlineKeyboardMarkup([
        [InlineKeyboardButton("Back to My Plan", callback_data="myplan_back_btn")],
    ])
    try:
        if isinstance(message_or_query, Message):
            await message_or_query.reply_text(text, reply_markup=buttons, parse_mode=enums.ParseMode.HTML)
        else:
            await message_or_query.edit_message_text(text, reply_markup=buttons, parse_mode=enums.ParseMode.HTML)
    except Exception as exc:
        logger.debug("show_premium_plans failed: %s", exc)


@Client.on_message(filters.command("plans") & filters.private, group=1)
async def plans_cmd(client: Client, message: Message) -> None:
    await show_premium_plans(message)


@Client.on_callback_query(filters.regex(r"^premium_plans_btn$"), group=1)
async def premium_plans_callback(client: Client, callback_query: CallbackQuery) -> None:
    await show_premium_plans(callback_query)
    try:
        await callback_query.answer()
    except Exception:
        pass


@Client.on_callback_query(filters.regex(r"^myplan_back_btn$"), group=1)
async def myplan_back_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not callback_query.from_user:
        return
    text = await _build_plan_text(callback_query.from_user.id, callback_query.from_user.first_name or "User")
    buttons = InlineKeyboardMarkup([[InlineKeyboardButton("View Premium Plans", callback_data="premium_plans_btn")]])
    try:
        await callback_query.edit_message_text(text, reply_markup=buttons, parse_mode=enums.ParseMode.HTML)
    except Exception as exc:
        logger.debug("myplan_back_callback failed: %s", exc)
    try:
        await callback_query.answer()
    except Exception:
        pass
