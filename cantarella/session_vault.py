from __future__ import annotations

import base64
import hashlib
import logging
import os
from typing import Any

from cryptography.fernet import Fernet, InvalidToken, MultiFernet

logger = logging.getLogger(__name__)

ENC_PREFIX = "enc:"


def _derive_fernet_key(raw: str) -> bytes:
    token = (raw or "").strip().encode("utf-8")
    try:
        Fernet(token)
        return token
    except Exception:
        digest = hashlib.sha256(token).digest()
        return base64.urlsafe_b64encode(digest)


def parse_vault_keys(raw_env: str | None = None) -> list[bytes]:
    raw = raw_env if raw_env is not None else os.getenv("SESSION_ENC_KEY", "")
    if not raw:
        return []
    keys: list[bytes] = []
    for part in str(raw).split(","):
        item = part.strip()
        if not item:
            continue
        try:
            key = _derive_fernet_key(item)
            Fernet(key)
            keys.append(key)
        except Exception as exc:
            logger.warning("Skipping invalid vault key entry: %s", exc)
    return keys


def vault_configured() -> bool:
    return len(parse_vault_keys()) > 0


def get_vault() -> MultiFernet | None:
    keys = parse_vault_keys()
    if not keys:
        return None
    try:
        return MultiFernet([Fernet(k) for k in keys])
    except Exception as exc:
        logger.error("Failed to initialize MultiFernet vault: %s", exc)
        return None


def encode_session_for_storage(session_str: str | None, *, encrypt: bool = False) -> str | None:
    if not session_str:
        return None
    raw = str(session_str)
    if raw.startswith(ENC_PREFIX):
        if not encrypt:
            decoded, status = decode_stored_session(raw)
            if status == "ok" and decoded:
                return decoded
            raise RuntimeError(f"Cannot downgrade encrypted session ({status})")
        return raw

    if not encrypt:
        return raw

    vault = get_vault()
    if vault is None:
        raise RuntimeError("SESSION_ENC_KEY is not configured or invalid")
    token = vault.encrypt(raw.encode("utf-8")).decode("utf-8")
    return f"{ENC_PREFIX}{token}"


def decode_stored_session(stored: Any) -> tuple[str | None, str]:
    if not stored:
        return None, "empty"
    raw = str(stored)
    if not raw.startswith(ENC_PREFIX):
        return raw, "plain"

    payload = raw[len(ENC_PREFIX) :].encode("utf-8")
    vault = get_vault()
    if vault is None:
        return None, "missing_key"
    try:
        plain = vault.decrypt(payload).decode("utf-8")
        return plain, "ok"
    except InvalidToken:
        return None, "key_mismatch"
    except Exception:
        return None, "decrypt_error"


def rotate_stored_session(stored: Any) -> tuple[str | None, str]:
    if not stored:
        return None, "empty"
    raw = str(stored)
    if not raw.startswith(ENC_PREFIX):
        return raw, "plain"
    vault = get_vault()
    if vault is None:
        return None, "missing_key"
    try:
        rotated = vault.rotate(raw[len(ENC_PREFIX) :].encode("utf-8")).decode("utf-8")
        return f"{ENC_PREFIX}{rotated}", "rotated"
    except InvalidToken:
        return None, "key_mismatch"
    except Exception:
        return None, "rotate_error"
