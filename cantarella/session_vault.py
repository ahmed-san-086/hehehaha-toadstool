from __future__ import annotations

import base64
import hashlib
import logging
import os
from typing import Any

from cryptography.fernet import Fernet, InvalidToken

logger = logging.getLogger("cantarella.session_vault")

_PREFIX = "enc:"


def _parse_keys() -> list[bytes]:
    raw = (os.getenv("SESSION_ENC_KEY") or "").strip()
    if not raw:
        return []
    keys: list[bytes] = []
    for part in raw.split(","):
        token = part.strip()
        if not token:
            continue
        try:
            Fernet(token.encode("utf-8"))
            keys.append(token.encode("utf-8"))
        except Exception:
            digest = hashlib.sha256(token.encode("utf-8")).digest()
            keys.append(base64.urlsafe_b64encode(digest))
    return keys


def vault_configured() -> bool:
    return len(_parse_keys()) > 0


def encode_session_for_storage(session_str: str | None, *, encrypt: bool = False) -> str | None:
    if not session_str:
        return None
    raw = str(session_str)
    if not encrypt:
        return raw.removeprefix(_PREFIX)
    keys = _parse_keys()
    if not keys:
        logger.warning("Session vault encryption requested without SESSION_ENC_KEY; storing plaintext.")
        return raw.removeprefix(_PREFIX)
    plain = raw.removeprefix(_PREFIX).encode("utf-8")
    token = Fernet(keys[0]).encrypt(plain).decode("utf-8")
    return f"{_PREFIX}{token}"


def decode_stored_session(stored: Any) -> tuple[str | None, str]:
    if not stored:
        return None, "empty"
    raw = str(stored)
    if not raw.startswith(_PREFIX):
        return raw, "plaintext"
    keys = _parse_keys()
    if not keys:
        return None, "missing_key"
    payload = raw[len(_PREFIX) :].encode("utf-8")
    for idx, key in enumerate(keys):
        try:
            plain = Fernet(key).decrypt(payload).decode("utf-8")
            status = "decrypted" if idx == 0 else f"rotated_key_{idx}"
            return plain, status
        except InvalidToken:
            continue
        except Exception as exc:
            logger.debug("Session vault decrypt error on key[%s]: %s", idx, exc)
            continue
    return None, "invalid_token"
