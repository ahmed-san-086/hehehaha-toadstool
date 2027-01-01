from datetime import date, datetime, timedelta
import html
from pyrogram import Client, enums, filters
from pyrogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from config import ADMINS
from database.db import db
from logger import LOGGER

logger = LOGGER(__name__)
RULE = "━━━━━━━━━━━━━━━━━━━━━━━━"


def _esc(val, fallback: str = "N/A", limit: int = 120) -> str:
    try:
        raw = fallback if val is None else str(val)
        return html.escape(raw.replace("\r", " ").replace("\n", " ").strip()[:limit])
    except Exception:
        return html.escape(fallback)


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


def _rail(used: int, total: int, width: int = 10) -> str:
    u = max(0, int(used or 0))
    t = int(total or 0)
    if t <= 0:
        return f"[{'═' * width}]"
    ratio = max(0.0, min(1.0, u / t))
    filled = round(ratio * width)
    return f"[{'═' * filled}{'─' * (width - filled)}]"


async def _build_plan_text(user_id: int, first_name: str = "User") -> str:
    if not await db.is_user_exist(user_id):
        await db.add_user(user_id, first_name)

    user_data = await db.col.find_one({"id": int(user_id)}) or {}
    is_premium = bool(user_data.get("is_premium", False))
    expiry = user_data.get("premium_expiry")
    daily_usage = int(user_data.get("daily_usage", 0) or 0)
    total_saves = int(user_data.get("total_saves", 0) or 0)

    if is_premium:
        if expiry:
            try:
                if isinstance(expiry, datetime):
                    exp_date = expiry.date()
                elif isinstance(expiry, date):
                    exp_date = expiry
                else:
                    exp_date = date.fromisoformat(str(expiry).split("T", 1)[0])
                days_left = max(0, (exp_date - date.today()).days)
                expiry_text = f"<code>{_esc(exp_date.isoformat())}</code> ({days_left} days left)"
            except Exception:
                expiry_text = "<code>Active</code>"
        else:
            expiry_text = "<code>Permanent</code>"

        return (
            f"<b>Premium Status: Active</b>\n"
            f"{RULE}\n"
            f"<b>Daily Quota:</b> <code>{_rail(daily_usage, 0)}</code> <code>{daily_usage}/∞ saves</code>\n"
            "<blockquote>"
            f"<b>Expiry:</b> {expiry_text}\n"
            f"<b>Batch Limit:</b> Unlimited\n"
            f"<b>Total Lifetime Saves:</b> <code>{total_saves}</code>"
            "</blockquote>\n"
            "<i>Thank you for supporting the bot.</i>"
        )

    daily_limit = 10
    tokens_left = max(0, daily_limit - daily_usage)
    pct = int(max(0.0, min(1.0, daily_usage / daily_limit)) * 100)
    return (
        f"<b>Plan: Free Tier</b>\n"
        f"{RULE}\n"
        f"<b>Daily Usage:</b> <code>{_rail(daily_usage, daily_limit)}</code> <code>{daily_usage}/{daily_limit} saves ({pct}%)</code>\n"
        "<blockquote>"
        f"<b>Remaining Today:</b> <code>{tokens_left}</code> saves\n"
        "<b>File Size Limit:</b> <code>2 GB</code>\n"
        f"<b>Total Lifetime Saves:</b> <code>{total_saves}</code>"
        "</blockquote>\n"
        "<i>Upgrade to Premium for unlimited daily saves.</i>"
    )


async def show_premium_plans(message_or_query):
    text = (
        f"<b>Premium Plans</b>\n"
        f"{RULE}\n"
        "<blockquote>"
        "<b>Included Benefits</b>\n"
        "• Unlimited daily saves\n"
        "• Large file support (4 GB+)\n"
        "• Priority processing queue\n"
        "• Custom thumbnails &amp; captions\n"
        "</blockquote>\n"
        "<b>Pricing</b>\n"
        "• <b>1 Month:</b> ₹50 / $1\n"
        "• <b>Lifetime:</b> ₹200 / $4\n\n"
        "<i>Tap below to contact the owner for activation.</i>"
    )
    buttons = InlineKeyboardMarkup([
        [InlineKeyboardButton("Buy Premium", url="https://t.me/DmOwner")],
        [InlineKeyboardButton("Back to My Plan", callback_data="myplan_back_btn")],
    ])
    try:
        if isinstance(message_or_query, Message):
            await message_or_query.reply_text(
                text,
                reply_markup=buttons,
                parse_mode=enums.ParseMode.HTML,
                disable_web_page_preview=True,
            )
        else:
            await message_or_query.edit_message_text(
                text,
                reply_markup=buttons,
                parse_mode=enums.ParseMode.HTML,
                disable_web_page_preview=True,
            )
    except Exception as e:
        logger.debug(f"show_premium_plans failed: {e}")


@Client.on_message(filters.command("add_premium") & filters.user(ADMINS) & filters.private)
async def add_premium_admin(client: Client, message: Message):
    if len(message.command) < 3:
        return await message.reply_text(
            "<b>Admin Usage:</b>\n"
            "<code>/add_premium &lt;user_id&gt; &lt;days&gt;</code>\n\n"
            "<i>Use 0 for permanent premium.</i>",
            parse_mode=enums.ParseMode.HTML,
        )
    try:
        user_id = int(message.command[1])
        days = int(message.command[2])
        if days == 0:
            expiry_date = None
            duration_text = "Permanent"
        else:
            expiry_date = (date.today() + timedelta(days=days)).isoformat()
            duration_text = f"{days} days (until {expiry_date})"

        await db.add_premium(user_id, expiry_date)
        await message.reply_text(
            f"<b>Premium Added Successfully</b>\n"
            f"{RULE}\n"
            f"<b>User ID:</b> <code>{user_id}</code>\n"
            f"<b>Duration:</b> {_esc(duration_text)}",
            parse_mode=enums.ParseMode.HTML,
        )
    except ValueError:
        await message.reply_text("<b>Error:</b> User ID and Days must be numbers.", parse_mode=enums.ParseMode.HTML)
    except Exception as e:
        await message.reply_text(f"<b>Error:</b> <code>{_esc(e)}</code>", parse_mode=enums.ParseMode.HTML)


@Client.on_message(filters.command("remove_premium") & filters.user(ADMINS) & filters.private)
async def remove_premium_admin(client: Client, message: Message):
    if len(message.command) < 2:
        return await message.reply_text(
            "<b>Usage:</b> <code>/remove_premium &lt;user_id&gt;</code>",
            parse_mode=enums.ParseMode.HTML,
        )
    try:
        user_id = int(message.command[1])
        await db.remove_premium(user_id)
        await message.reply_text(
            f"Premium removed from <code>{user_id}</code>.",
            parse_mode=enums.ParseMode.HTML,
        )
    except ValueError:
        await message.reply_text("<b>Error:</b> User ID must be a number.", parse_mode=enums.ParseMode.HTML)
    except Exception as e:
        await message.reply_text(f"<b>Error:</b> <code>{_esc(e)}</code>", parse_mode=enums.ParseMode.HTML)


@Client.on_callback_query(filters.regex("^premium_plans_btn$"))
async def premium_plans_callback(client: Client, callback_query: CallbackQuery):
    try:
        await show_premium_plans(callback_query)
    except Exception as e:
        logger.debug(f"premium_plans_callback failed: {e}")
    try:
        await callback_query.answer()
    except Exception:
        pass


@Client.on_callback_query(filters.regex("^myplan_back_btn$"))
async def myplan_back_callback(client: Client, callback_query: CallbackQuery):
    user = callback_query.from_user
    if not user:
        return
    try:
        text = await _build_plan_text(user.id, user.first_name or "User")
        buttons = InlineKeyboardMarkup([
            [InlineKeyboardButton("View Premium Plans", callback_data="premium_plans_btn")],
            [InlineKeyboardButton("Contact Admin", url="https://t.me/about_zani")],
        ])
        await callback_query.edit_message_text(
            text,
            reply_markup=buttons,
            parse_mode=enums.ParseMode.HTML,
            disable_web_page_preview=True,
        )
    except Exception as e:
        logger.debug(f"myplan_back_callback failed: {e}")
    try:
        await callback_query.answer()
    except Exception:
        pass
