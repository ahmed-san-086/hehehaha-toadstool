import asyncio
from pyrogram import Client, enums, filters
from pyrogram.errors import PasswordHashInvalid, PhoneCodeExpired, PhoneCodeInvalid, PhoneNumberInvalid, SessionPasswordNeeded
from pyrogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton, Message, ReplyKeyboardMarkup, ReplyKeyboardRemove
from cantarella.session_vault import vault_configured
from config import API_HASH, API_ID
from database.db import db

LOGIN_STATE = {}
cancel_keyboard = ReplyKeyboardMarkup([[KeyboardButton("❌ Cancel")]], resize_keyboard=True)
remove_keyboard = ReplyKeyboardRemove()

PROGRESS_STEPS = {
    "WAITING_PHONE": "🟢 Phone Number → 🔵 Code → 🔵 Password",
    "WAITING_CODE": "✅ Phone Number → 🟢 Code → 🔵 Password",
    "WAITING_PASSWORD": "✅ Phone Number → ✅ Code → 🟢 Password",
}

LOADING_FRAMES = [
    "🔄 Connecting •••", "🔄 Connecting ••○", "🔄 Connecting •○○",
    "🔄 Connecting ○○○", "🔄 Connecting ○○•", "🔄 Connecting ○••", "🔄 Connecting •••",
]


def _session_mode_keyboard(encrypt_enabled: bool) -> InlineKeyboardMarkup:
    lock_label = "✅ Vault Encrypted (ON)" if encrypt_enabled else "🔒 Enable Vault Encrypted"
    std_label = "✅ Standard (OFF)" if not encrypt_enabled else "📄 Switch to Standard"
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(lock_label, callback_data="sess_mode_vault"),
            InlineKeyboardButton(std_label, callback_data="sess_mode_std"),
        ],
        [InlineKeyboardButton("🚪 Logout (Clear Session)", callback_data="sess_logout_ask")],
    ])


async def animate_loading(message: Message, duration: int = 5):
    for _ in range(duration):
        for frame in LOADING_FRAMES:
            try:
                await message.edit_text(f"<b>{frame}</b>", parse_mode=enums.ParseMode.HTML)
                await asyncio.sleep(0.5)
            except Exception:
                return


@Client.on_message(filters.private & filters.command("session"))
async def session_passport(client: Client, message: Message):
    meta = await db.get_session_meta(message.from_user.id)
    mode_txt = "Vault Encrypted (server-managed)" if meta["encrypt_session"] else "Standard (plain in DB)"
    q_txt = f"⚠️ Quarantined ({meta['quarantine_reason']})" if meta["quarantined"] else "🟢 Healthy (offline batches OK)"
    text = (
        "<b>🪪 Session Passport</b>\n"
        f"• <b>Login:</b> <code>{'Connected' if meta['has_session'] else 'Not logged in'}</code>\n"
        f"• <b>Storage Mode:</b> <code>{mode_txt}</code>\n"
        f"• <b>Status:</b> {q_txt}\n\n"
        "<i>Vault Encrypted scrambles your session in MongoDB; both modes keep running offline and across redeploys.</i>"
    )
    await message.reply(text, reply_markup=_session_mode_keyboard(meta["encrypt_session"]), parse_mode=enums.ParseMode.HTML)


@Client.on_callback_query(filters.regex("^sess_"))
async def session_callbacks(client: Client, cq: CallbackQuery):
    uid = cq.from_user.id
    if cq.data in ("sess_mode_vault", "sess_mode_std"):
        enable_vault = cq.data == "sess_mode_vault"
        if enable_vault and not vault_configured():
            return await cq.answer("SESSION_ENC_KEY is not set on server yet.", show_alert=True)
        ok, state = await db.set_session_encryption_mode(uid, enable_vault)
        if not ok:
            return await cq.answer(f"Could not switch mode ({state}).", show_alert=True)
        meta = await db.get_session_meta(uid)
        await cq.message.edit_reply_markup(_session_mode_keyboard(meta["encrypt_session"]))
        await cq.answer(f"Mode updated: {state}", show_alert=True)
    elif cq.data == "sess_logout_ask":
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton("✅ Yes, Logout", callback_data="sess_logout_yes"),
            InlineKeyboardButton("Cancel", callback_data="sess_logout_no"),
        ]])
        await cq.message.reply("Clear your saved session? You'll need /login again.", reply_markup=kb)
        await cq.answer()
    elif cq.data == "sess_logout_yes":
        await db.set_session(uid, session=None, explicit_clear=True)
        await cq.message.edit_text("🚪 Session cleared.")
        await cq.answer()
    elif cq.data == "sess_logout_no":
        await cq.message.delete()
        await cq.answer()


@Client.on_message(filters.private & filters.command("login"))
async def login_start(client: Client, message: Message):
    user_id = message.from_user.id
    if await db.get_session(user_id):
        meta = await db.get_session_meta(user_id)
        return await message.reply(
            "<b>✅ You're already logged in!</b>\nUse /session to switch Vault/Standard or /logout first.",
            reply_markup=_session_mode_keyboard(meta["encrypt_session"]),
            parse_mode=enums.ParseMode.HTML,
        )
    LOGIN_STATE[user_id] = {"step": "WAITING_PHONE", "data": {}}
    await message.reply(
        f"<b>👋 Let's log you in</b>\n<i>Progress: {PROGRESS_STEPS['WAITING_PHONE']}</i>\n\nSend phone number with country code (e.g. +919876543210).",
        parse_mode=enums.ParseMode.HTML,
        reply_markup=cancel_keyboard,
    )


@Client.on_message(filters.private & filters.command("logout"))
async def logout(client: Client, message: Message):
    user_id = message.from_user.id
    LOGIN_STATE.pop(user_id, None)
    await db.set_session(user_id, session=None, explicit_clear=True)
    await message.reply("<b>🚪 Logout Successful!</b>", parse_mode=enums.ParseMode.HTML)


@Client.on_message(filters.private & filters.command(["cancel", "cancellogin"]))
async def cancel_login(client: Client, message: Message):
    user_id = message.from_user.id
    state = LOGIN_STATE.pop(user_id, None)
    if not state:
        return
    temp = state.get("data", {}).get("client")
    if temp:
        try:
            await temp.disconnect()
        except Exception:
            pass
    await message.reply("<b>❌ Login cancelled.</b>", parse_mode=enums.ParseMode.HTML, reply_markup=remove_keyboard)


def check_login_state(_, __, message):
    return message.from_user.id in LOGIN_STATE


login_state_filter = filters.create(check_login_state)


@Client.on_message(filters.private & filters.text & login_state_filter & ~filters.command(["cancel", "cancellogin"]))
async def login_handler(bot: Client, message: Message):
    user_id = message.from_user.id
    text = message.text
    state = LOGIN_STATE[user_id]
    step = state["step"]
    progress = PROGRESS_STEPS.get(step, "")

    if text.strip().lower() == "❌ cancel":
        temp = state.get("data", {}).get("client")
        if temp:
            try:
                await temp.disconnect()
            except Exception:
                pass
        LOGIN_STATE.pop(user_id, None)
        await message.reply("<b>❌ Login cancelled.</b>", parse_mode=enums.ParseMode.HTML, reply_markup=remove_keyboard)
        return

    if step == "WAITING_PHONE":
        phone_number = text.replace(" ", "")
        temp_client = Client(name=f"session_{user_id}", api_id=API_ID, api_hash=API_HASH, in_memory=True)
        status_msg = await message.reply(f"<b>🔄 Connecting...</b>\n<i>{progress}</i>", parse_mode=enums.ParseMode.HTML)
        anim = asyncio.create_task(animate_loading(status_msg))
        await temp_client.connect()
        anim.cancel()
        try:
            code = await temp_client.send_code(phone_number)
            state["data"].update({"client": temp_client, "phone": phone_number, "hash": code.phone_code_hash})
            state["step"] = "WAITING_CODE"
            await status_msg.edit(f"<b>📩 OTP Sent!</b>\n<i>{PROGRESS_STEPS['WAITING_CODE']}</i>\nSend code with spaces (e.g. <code>12 345</code>).", parse_mode=enums.ParseMode.HTML)
        except PhoneNumberInvalid:
            await status_msg.edit("❌ Invalid phone number.", parse_mode=enums.ParseMode.HTML)
            await temp_client.disconnect()
            LOGIN_STATE.pop(user_id, None)
        except Exception as e:
            await status_msg.edit(f"❌ Error: {e}", parse_mode=enums.ParseMode.HTML)
            await temp_client.disconnect()
            LOGIN_STATE.pop(user_id, None)

    elif step == "WAITING_CODE":
        phone_code = text.replace(" ", "")
        temp_client = state["data"]["client"]
        anim = asyncio.create_task(animate_loading(message, duration=2))
        try:
            await temp_client.sign_in(state["data"]["phone"], state["data"]["hash"], phone_code)
            anim.cancel()
            await finalize_login(message, temp_client, user_id)
        except PhoneCodeInvalid:
            anim.cancel()
            await message.reply("❌ Invalid OTP. Try again.")
        except PhoneCodeExpired:
            anim.cancel()
            await temp_client.disconnect()
            LOGIN_STATE.pop(user_id, None)
            await message.reply("⏰ OTP expired. Run /login again.")
        except SessionPasswordNeeded:
            anim.cancel()
            state["step"] = "WAITING_PASSWORD"
            await message.reply(f"<b>🔐 2FA Required</b>\n<i>{PROGRESS_STEPS['WAITING_PASSWORD']}</i>\nSend password.", parse_mode=enums.ParseMode.HTML)
        except Exception as e:
            anim.cancel()
            await temp_client.disconnect()
            LOGIN_STATE.pop(user_id, None)
            await message.reply(f"❌ {e}")

    elif step == "WAITING_PASSWORD":
        temp_client = state["data"]["client"]
        anim = asyncio.create_task(animate_loading(message, duration=2))
        try:
            await temp_client.check_password(password=text)
            anim.cancel()
            await finalize_login(message, temp_client, user_id)
        except PasswordHashInvalid:
            anim.cancel()
            await message.reply("❌ Wrong password. Try again.")
        except Exception as e:
            anim.cancel()
            await temp_client.disconnect()
            LOGIN_STATE.pop(user_id, None)
            await message.reply(f"❌ {e}")


async def finalize_login(status_msg: Message, temp_client, user_id):
    try:
        session_string = await temp_client.export_session_string()
        await temp_client.disconnect()
        await db.set_session(user_id, session=session_string)
        LOGIN_STATE.pop(user_id, None)
        meta = await db.get_session_meta(user_id)
        await status_msg.reply(
            "<b>🎉 Login Successful!</b>\nChoose your DB storage mode below (both stay logged in across redeploys & offline batches):",
            reply_markup=_session_mode_keyboard(meta["encrypt_session"]),
            parse_mode=enums.ParseMode.HTML,
        )
    except Exception as e:
        LOGIN_STATE.pop(user_id, None)
        await status_msg.reply(f"❌ Failed to save session: {e}", reply_markup=remove_keyboard)
