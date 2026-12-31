import datetime as dt
import logging
import os
from cryptography.fernet import Fernet, InvalidToken, MultiFernet

logger = logging.getLogger(__name__)

AUTH_DEAD_CODES = (
    "AUTH_KEY_UNREGISTERED",
    "SESSION_REVOKED",
    "SESSION_EXPIRED",
    "USER_DEACTIVATED",
    "USER_DEACTIVATED_BAN",
)


def _load_vault() -> MultiFernet | None:
    raw = os.getenv("SESSION_ENC_KEY", "").strip()
    if not raw:
        return None
    keys = []
    for part in raw.split(","):
        k = part.strip()
        if not k:
            continue
        try:
            keys.append(Fernet(k.encode("utf-8")))
        except Exception as exc:
            logger.warning("Ignoring invalid SESSION_ENC_KEY entry: %s", exc)
    return MultiFernet(keys) if keys else None


_VAULT = _load_vault()


def vault_configured() -> bool:
    return _VAULT is not None


def encode_for_mode(raw_session: str, encrypt_enabled: bool) -> tuple[str, str]:
    val = (raw_session or "").strip()
    if not encrypt_enabled or _VAULT is None:
        return val, "plain"
    if val.startswith("enc:"):
        return val, "encrypted"
    token = _VAULT.encrypt(val.encode("utf-8")).decode("utf-8")
    return f"enc:{token}", "encrypted"


def encode_session_for_storage(raw_session: str, *, encrypt: bool = False) -> str:
    encoded, _ = encode_for_mode(raw_session, encrypt)
    return encoded


def decode_stored_session(stored: str | None) -> tuple[str | None, str]:
    if not stored:
        return None, "missing"
    if not stored.startswith("enc:"):
        return stored, "plain"
    if _VAULT is None:
        return None, "missing_key"
    try:
        return _VAULT.decrypt(stored[4:].encode("utf-8")).decode("utf-8"), "encrypted"
    except InvalidToken:
        return None, "key_mismatch"


async def toggle_server_vault(users_col, user_id: int, enable_vault: bool) -> tuple[bool, str]:
    if enable_vault and _VAULT is None:
        return False, "missing_key"
    doc = await users_col.find_one({"id": int(user_id)}, {"session": 1}) or {}
    current = doc.get("session")
    updates: dict = {
        "encrypt_session": bool(enable_vault),
        "session_mode_updated_at": dt.datetime.now(dt.timezone.utc),
    }
    if current:
        plain_session, status = decode_stored_session(current)
        if status in ("missing_key", "key_mismatch") or not plain_session:
            return False, status
        encoded, state = encode_for_mode(plain_session, bool(enable_vault))
        updates["session"] = encoded
    else:
        state = "vault_on" if enable_vault else "standard_off"
    await users_col.update_one({"id": int(user_id)}, {"$set": updates}, upsert=True)
    return True, state


async def maybe_quarantine_session(users_col, user_id: int, err: Exception) -> bool:
    text = f"{type(err).__name__}: {err}"
    if not any(code in text for code in AUTH_DEAD_CODES):
        return False
    await users_col.update_one(
        {"id": int(user_id)},
        {
            "$set": {
                "session_quarantined": True,
                "session_quarantine_reason": text[:160],
                "session_quarantined_at": dt.datetime.now(dt.timezone.utc),
            }
        },
    )
    return True
