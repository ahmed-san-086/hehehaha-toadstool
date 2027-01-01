from __future__ import annotations

import os
from typing import Final

DEFAULT_DB_NAME: Final[str] = "cantarella_bot"
DEFAULT_DOWNLOADS_DIR: Final[str] = "downloads"


def _env_str(name: str, default: str = "") -> str:
    raw = os.environ.get(name)
    if raw is None:
        return default
    cleaned = raw.strip()
    return cleaned if cleaned else default


def _env_int(name: str, default: int = 0) -> int:
    raw = _env_str(name, "")
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _env_float(name: str, default: float = 0.0) -> float:
    raw = _env_str(name, "")
    if not raw:
        return default
    try:
        value = float(raw)
        return value if value == value else default
    except ValueError:
        return default


def _env_bool(name: str, default: bool = False) -> bool:
    raw = _env_str(name, "").lower()
    if not raw:
        return default
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    return default


def _parse_int_list(raw: str) -> list[int]:
    result: list[int] = []
    seen: set[int] = set()
    for part in raw.split(","):
        token = part.strip()
        if not token:
            continue
        if token.lstrip("-").isdigit():
            try:
                uid = int(token)
            except ValueError:
                continue
            if uid != 0 and uid not in seen:
                seen.add(uid)
                result.append(uid)
    return result


# ==========================================
# Telegram Bot Credentials
# ==========================================
BOT_TOKEN: str = _env_str("BOT_TOKEN", "")
API_ID: int = _env_int("API_ID", 0)
API_HASH: str = _env_str("API_HASH", "")
WORKERS: int = max(1, min(8, _env_int("PYROGRAM_WORKERS", 2)))


# ==========================================
# Owner & Admin Access Control
# ==========================================
ADMINS: list[int] = _parse_int_list(_env_str("ADMINS", ""))
OWNER_ID: int = _env_int("OWNER_ID", ADMINS[0] if ADMINS else 0)
if OWNER_ID != 0 and OWNER_ID not in ADMINS:
    ADMINS.insert(0, OWNER_ID)


# ==========================================
# MongoDB & Audit Storage
# ==========================================
DB_URI: str = _env_str("DB_URI", "") or _env_str("MONGO_URI", "")
DB_NAME: str = _env_str("DB_NAME", DEFAULT_DB_NAME)
USERS_COLLECTION: str = _env_str("USERS_COLLECTION", "users")
AUDIT_COLLECTION: str = _env_str("AUDIT_COLLECTION", "audit_logs")
AUDIT_TTL_DAYS: int = max(1, _env_int("AUDIT_TTL_DAYS", 30))


# ==========================================
# Session Vault (Fernet Rotation Support)
# ==========================================
SESSION_ENC_KEY: str = _env_str("SESSION_ENC_KEY", "")
SESSION_ENC_KEYS: list[str] = [k.strip() for k in SESSION_ENC_KEY.split(",") if k.strip()]
VAULT_ENABLED: bool = len(SESSION_ENC_KEYS) > 0


# ==========================================
# Render 512 MB & Batch Guardrails
# ==========================================
RENDER_RAM_LIMIT_MB: float = max(128.0, _env_float("RENDER_RAM_LIMIT_MB", 512.0))
PORT: int = _env_int("PORT", 10000)
if not (1 <= PORT <= 65535):
    PORT = 10000

MAX_BATCH_RANGE: int = max(1, _env_int("MAX_BATCH_RANGE", 50))
MAX_CONCURRENT_TRANSFERS: int = max(
    1,
    _env_int("MAX_CONCURRENT_TRANSFERS", _env_int("MAX_CONCURRENT", 1)),
)
MAX_CONCURRENT: int = MAX_CONCURRENT_TRANSFERS
FREE_DAILY_LIMIT: int = max(1, _env_int("FREE_DAILY_LIMIT", 10))
BATCH_LEASE_TTL_SEC: float = max(60.0, _env_float("BATCH_LEASE_TTL_SEC", 3600.0))
PROGRESS_MIN_INTERVAL_SEC: float = max(0.5, _env_float("PROGRESS_MIN_INTERVAL_SEC", 3.5))
DOWNLOADS_DIR: str = _env_str("DOWNLOADS_DIR", DEFAULT_DOWNLOADS_DIR)
MAX_TEMP_FILE_MB: float = max(10.0, _env_float("MAX_TEMP_FILE_MB", 350.0))


# ==========================================
# Logging & Channels
# ==========================================
LOG_LEVEL: str = _env_str("LOG_LEVEL", "INFO").upper()
LOG_CHANNEL: int = _env_int("LOG_CHANNEL", 0)
ERROR_MESSAGE: bool = _env_bool("ERROR_MESSAGE", True)


def validate_config() -> list[str]:
    warnings: list[str] = []
    if not BOT_TOKEN:
        warnings.append("BOT_TOKEN is missing")
    if API_ID <= 0 or not API_HASH:
        warnings.append("API_ID or API_HASH is missing")
    if not DB_URI:
        warnings.append("DB_URI / MONGO_URI is missing")
    if OWNER_ID == 0 and not ADMINS:
        warnings.append("OWNER_ID and ADMINS are both empty")
    if not VAULT_ENABLED:
        warnings.append("SESSION_ENC_KEY is unset; Vault encryption toggle is disabled")
    return warnings
