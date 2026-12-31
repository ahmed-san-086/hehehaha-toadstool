"""
Save Restricted Content Bot Configuration

Developed by: LastPerson07Xcantarella
Telegram: @cantarellabots X @THEUPDATEDGUYS

Please retain this credit if you use or modify this project.
"""

import os


def _env_int(name: str, default: int = 0) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


# ==============================
# Telegram Bot Credentials
# ==============================

BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
API_ID = _env_int("API_ID", 0)
API_HASH = os.environ.get("API_HASH", "").strip()


# ==============================
# Admin & Owner Configuration
# ==============================

# Add admin user IDs separated by commas in environment variables
ADMINS = [
    int(admin.strip())
    for admin in os.environ.get("ADMINS", "").split(",")
    if admin.strip().lstrip("-").isdigit()
]
OWNER_ID = _env_int("OWNER_ID", ADMINS[0] if ADMINS else 0)


# ==============================
# Database Configuration
# ==============================

DB_URI = (os.environ.get("DB_URI") or os.environ.get("MONGO_URI") or "").strip()
DB_NAME = os.environ.get("DB_NAME", "SaveRestricted2").strip() or "SaveRestricted2"


# ==============================
# Session Vault (Optional Server-Managed Encryption)
# ==============================

# Supports 1 Fernet key or comma-separated keys for rotation (newest first): NEW,OLD
SESSION_ENC_KEY = os.environ.get("SESSION_ENC_KEY", "").strip()
SESSION_ENC_KEYS = [k.strip() for k in SESSION_ENC_KEY.split(",") if k.strip()]
VAULT_ENABLED = len(SESSION_ENC_KEYS) > 0


# ==============================
# Batch & Render 512MB Guardrails
# ==============================

MAX_BATCH_RANGE = max(1, _env_int("MAX_BATCH_RANGE", 50))
MAX_CONCURRENT_TRANSFERS = max(1, _env_int("MAX_CONCURRENT_TRANSFERS", 1))
FREE_DAILY_LIMIT = max(1, _env_int("FREE_DAILY_LIMIT", 10))
DOWNLOADS_DIR = os.environ.get("DOWNLOADS_DIR", "downloads").strip() or "downloads"


# ==============================
# Logging Configuration
# ==============================

# Replace with your Telegram log channel ID (example: -1001234567890)
LOG_CHANNEL = _env_int("LOG_CHANNEL", 0)


# ==============================
# Error Handling
# ==============================

# Set to True to send error messages to users
ERROR_MESSAGE = os.environ.get("ERROR_MESSAGE", "True").strip().lower() == "true"


def validate_config() -> list[str]:
    """Return non-fatal warnings / missing config checks for startup diagnostics."""
    issues: list[str] = []
    if not BOT_TOKEN:
        issues.append("BOT_TOKEN missing")
    if not API_ID or not API_HASH:
        issues.append("API_ID/API_HASH missing")
    if not DB_URI:
        issues.append("DB_URI/MONGO_URI missing")
    if not VAULT_ENABLED:
        issues.append("SESSION_ENC_KEY unset (Vault Encrypted toggle will be disabled)")
    return issues
