from __future__ import annotations

import asyncio
from typing import Any

from pyrogram import Client, enums, filters
from pyrogram.errors import (
    PasswordHashInvalid,
    PhoneCodeExpired,
    PhoneCodeInvalid,
    PhoneNumberInvalid,
    SessionPasswordNeeded,
)
from pyrogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
)

from cantarella.session_vault import (
    decode_stored_session,
    encode_session_for_storage,
    vault_configured,
)
from config import API_HASH, API_ID
from database.db import db
from logger import LOGGER

logger = LOGGER(__name__)

LOGIN_STATE: dict[int, dict[str, Any]] = {}
cancel_keyboard = ReplyKeyboardMarkup([[KeyboardButton("Cancel")]], resize_keyboard=True)
remove_keyboard = ReplyKeyboardRemove()

PROGRESS_STEPS = {
    "WAITING_PHONE": "Phone Number -> Code -> Password",
    "WAITING_CODE": "Phone Number [OK] -> Code -> Password",
    "WAITING_PASSWORD": "Phone Number [OK] -> Code [OK] -> Password",
}

LOADING_FRAMES = [
    "Connecting ...",
    "Connecting ..o",
    "Connecting .oo",
    "Connecting ooo",
    "Connecting oo.",
    "Connecting o..",
]


def _session_mode_keyboard(encrypt_enabled: bool) -> InlineKeyboardMarkup:
    lock_label = "Vault Encrypted (ON)" if encrypt_enabled else "Enable Vault Encrypted"
    std_label = "Standard (OFF)" if not encrypt_enabled else "Switch to Standard"
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(lock_label, callback_data="sess_mode_vault"),
            InlineKeyboardButton(std_label, callback_data="sess_mode_std"),
        ],
        [InlineKeyboardButton("Logout (Clear Session)", callback_data="sess_logout_ask")],
    ])


async def animate_loading(message: Message, duration: int = 5) -> None:
    for _ in range(duration):
        for frame in LOADING_FRAMES:
            try:
                await message.edit_text(f"<b>{frame}</b>", parse_mode=enums.ParseMode.HTML)
                await asyncio.sleep(0.5)
            except Exception:
                return


async def get_session_meta(user_id: int) -> dict[str, Any]:
    doc = await db.get_user(int(user_id)) or {}
    raw = doc.get("session")
    decoded, status = decode_stored_session(raw)
    return {
        "has_session": bool(raw),
        "readable": bool(decoded),
        "decoder_status": status,
        "encrypt_session": bool(doc.get("encrypt_session", False)),
        "quarantined": bool(doc.get("session_quarantined", False)),
        "quarantine_reason": doc.get("session_quarantine_reason") or "none",
    }


@Client.on_message(filters.private & filters.command("passport"), group=1)
async def session_passport(client: Client, message: Message) -> None:
    if not message.from_user:
        return
    meta = await get_session_meta(message.from_user.id)
    mode_txt = "Vault Encrypted" if meta["encrypt_session"] else "Standard"
    q_txt = f"Quarantined ({meta['quarantine_reason']})" if meta["quarantined"] else "Healthy"
    text = (
        "<b>Session Passport</b>\n"
        f"* Login: <code>{'Connected' if meta['has_session'] else 'Not logged in'}</code>\n"
        f"* Storage Mode: <code>{mode_txt}</code>\n"
        f"* Status: <code>{q_txt}</code>"
    )
    await message.reply_text(
        text,
        reply_markup=_session_mode_keyboard(meta["encrypt_session"]),
        parse_mode=enums.ParseMode.HTML,
    )


@Client.on_callback_query(filters.regex(r"^sess_"), group=1)
async def session_callbacks(client: Client, cq: CallbackQuery) -> None:
    if not cq.from_user:
        return
    uid = int(cq.from_user.id)
    data = cq.data or ""
    if data in ("sess_mode_vault", "sess_mode_std"):
        enable_vault = data == "sess_mode_vault"
        if enable_vault and not vault_configured():
            await cq.answer("SESSION_ENC_KEY is not set on server yet.", show_alert=True)
            return
        doc = await db.get_user(uid) or {}
        plain, _ = decode_stored_session(doc.get("session"))
        new_stored = encode_session_for_storage(plain, encrypt=enable_vault) if plain else doc.get("session")
        await db.update_user_fields(uid, {"encrypt_session": enable_vault, "session": new_stored})
        meta = await get_session_meta(uid)
        if cq.message:
            try:
                await cq.message.edit_reply_markup(_session_mode_keyboard(meta["encrypt_session"]))
            except Exception:
                pass
        await cq.answer("Mode updated.", show_alert=True)
    elif data == "sess_logout_ask":
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton("Yes, Logout", callback_data="sess_logout_yes"),
            InlineKeyboardButton("Cancel", callback_data="sess_logout_no"),
        ]])
        if cq.message:
            await cq.message.reply_text("Clear your saved session? You will need /login again.", reply_markup=kb)
        await cq.answer()
    elif data == "sess_logout_yes":
        await db.update_user_fields(uid, {"session": None, "session_quarantined": False, "session_quarantine_reason": None})
        if cq.message:
            try:
                await cq.message.edit_text("Session cleared.")
            except Exception:
                pass
        await cq.answer()
    elif data == "sess_logout_no":
        if cq.message:
            try:
                await cq.message.delete()
            except Exception:
                pass
        await cq.answer()


@Client.on_message(filters.private & filters.command("phone_login"), group=1)
async def login_start(client: Client, message: Message) -> None:
    if not message.from_user:
        return
    user_id = int(message.from_user.id)
    meta = await get_session_meta(user_id)
    if meta["has_session"]:
        await message.reply_text(
            "<b>You are already logged in.</b>\nUse /passport to switch Vault/Standard or /logout first.",
            reply_markup=_session_mode_keyboard(meta["encrypt_session"]),
            parse_mode=enums.ParseMode.HTML,
        )
        return
    LOGIN_STATE[user_id] = {"step": "WAITING_PHONE", "data": {}}
    await message.reply_text(
        f"<b>Phone Login</b>\n<i>{PROGRESS_STEPS['WAITING_PHONE']}</i>\n\nSend phone number with country code.",
        parse_mode=enums.ParseMode.HTML,
        reply_markup=cancel_keyboard,
    )


def check_login_state(_, __, message: Message) -> bool:
    return bool(message.from_user and message.from_user.id in LOGIN_STATE)


login_state_filter = filters.create(check_login_state)


@Client.on_message(filters.private & filters.text & login_state_filter & ~filters.command(["cancel", "cancellogin"]), group=1)
async def login_handler(bot: Client, message: Message) -> None:
    if not message.from_user or not message.text:
        return
    user_id = int(message.from_user.id)
    text = message.text.strip()
    state = LOGIN_STATE.get(user_id)
    if not state:
        return
    step = state["step"]

    if text.lower() == "cancel":
        temp = state.get("data", {}).get("client")
        if temp:
            try:
                await temp.disconnect()
            except Exception:
                pass
        LOGIN_STATE.pop(user_id, None)
        await message.reply_text("Login cancelled.", reply_markup=remove_keyboard)
        return

    if step == "WAITING_PHONE":
        phone_number = text.replace(" ", "")
        temp_client = Client(name=f"session_{user_id}", api_id=int(API_ID), api_hash=str(API_HASH), in_memory=True)
        status_msg = await message.reply_text(f"<b>Connecting...</b>\n<i>{PROGRESS_STEPS['WAITING_PHONE']}</i>", parse_mode=enums.ParseMode.HTML)
        anim = asyncio.create_task(animate_loading(status_msg, duration=2))
        await temp_client.connect()
        anim.cancel()
        try:
            code = await temp_client.send_code(phone_number)
            state["data"].update({"client": temp_client, "phone": phone_number, "hash": code.phone_code_hash})
            state["step"] = "WAITING_CODE"
            await status_msg.edit_text(
                f"<b>OTP Sent</b>\n<i>{PROGRESS_STEPS['WAITING_CODE']}</i>\nSend code with spaces (e.g. <code>12 345</code>).",
                parse_mode=enums.ParseMode.HTML,
            )
        except PhoneNumberInvalid:
            await status_msg.edit_text("Invalid phone number.")
            await temp_client.disconnect()
            LOGIN_STATE.pop(user_id, None)
        except Exception as exc:
            await status_msg.edit_text(f"Error: {exc}")
            await temp_client.disconnect()
            LOGIN_STATE.pop(user_id, None)
    elif step == "WAITING_CODE":
        phone_code = text.replace(" ", "")
        temp_client = state["data"]["client"]
        try:
            await temp_client.sign_in(state["data"]["phone"], state["data"]["hash"], phone_code)
            await finalize_login(message, temp_client, user_id)
        except PhoneCodeInvalid:
            await message.reply_text("Invalid OTP. Try again.")
        except PhoneCodeExpired:
            await temp_client.disconnect()
            LOGIN_STATE.pop(user_id, None)
            await message.reply_text("OTP expired. Run /phone_login again.")
        except SessionPasswordNeeded:
            state["step"] = "WAITING_PASSWORD"
            await message.reply_text(f"<b>2FA Required</b>\n<i>{PROGRESS_STEPS['WAITING_PASSWORD']}</i>\nSend password.", parse_mode=enums.ParseMode.HTML)
        except Exception as exc:
            await temp_client.disconnect()
            LOGIN_STATE.pop(user_id, None)
            await message.reply_text(f"Error: {exc}")
    elif step == "WAITING_PASSWORD":
        temp_client = state["data"]["client"]
        try:
            await temp_client.check_password(password=text)
            await finalize_login(message, temp_client, user_id)
        except PasswordHashInvalid:
            await message.reply_text("Wrong password. Try again.")
        except Exception as exc:
            await temp_client.disconnect()
            LOGIN_STATE.pop(user_id, None)
            await message.reply_text(f"Error: {exc}")


async def finalize_login(status_msg: Message, temp_client: Client, user_id: int) -> None:
    try:
        session_string = await temp_client.export_session_string()
        await temp_client.disconnect()
        doc = await db.get_user(user_id) or {}
        want_enc = bool(doc.get("encrypt_session", False)) and vault_configured()
        stored = encode_session_for_storage(session_string, encrypt=want_enc)
        await db.update_user_fields(user_id, {"session": stored, "encrypt_session": want_enc, "session_quarantined": False})
        LOGIN_STATE.pop(user_id, None)
        await status_msg.reply_text(
            "<b>Login Successful</b>",
            reply_markup=_session_mode_keyboard(want_enc),
            parse_mode=enums.ParseMode.HTML,
        )
    except Exception as exc:
        LOGIN_STATE.pop(user_id, None)
        await status_msg.reply_text(f"Failed to save session: {exc}", reply_markup=remove_keyboard)
