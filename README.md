# 🍄 Hehehaha-toadstool — SaaS Restricted Content Saver Bot

<p align="center">
  <img src="https://img.shields.io/badge/Python-3.10%2B-3776AB?style=for-the-badge&logo=python&logoColor=white" alt="Python" />
  <img src="https://img.shields.io/badge/Framework-Pyrofork-0088CC?style=for-the-badge&logo=telegram&logoColor=white" alt="Pyrofork" />
  <img src="https://img.shields.io/badge/Database-MongoDB%20Atlas-47A248?style=for-the-badge&logo=mongodb&logoColor=white" alt="MongoDB" />
  <img src="https://img.shields.io/badge/Vault-Fernet%20%2F%20MultiFernet-D97706?style=for-the-badge&logo=letsencrypt&logoColor=white" alt="Vault" />
  <img src="https://img.shields.io/badge/Runtime-Render%20512MB%20Safe-111827?style=for-the-badge" alt="Render 512MB" />
</p>

> **Built for zero-relogin persistence, offline-safe batch execution, user-controlled Vault encryption, and tight 512 MB RAM discipline** across Android, iOS, Windows, macOS, and Linux.

---

## 🧭 End-to-End Lifecycle (Boot → Active Batches → Shutdown)

1. **Startup & Orphan Sweep (`bot.py`, `cantarella/batch_runtime.py`)**
   - Purges leftover `downloads/*` folders/files from prior crashes before accepting traffic.
   - Starts the optional `keep_alive.py` server for Render/UptimeRobot health checks.
   - Connects the Pyrofork bot client with `FloodWait` retry loops and installs `SIGINT` / `SIGTERM` drain handlers.
2. **Database Reliability Bootstrap (`database/db.py`, `database/db_reliability.py`)**
   - Ensures idempotent indexes on `users.id` (unique) and `is_premium` (background), plus a 30-day TTL index on `admin_audit`.
   - Exposes `ping_db_ms()` and bounded checkpoint/failed-ID persistence (`MAX_FAILED_IDS = 200`).
3. **Onboarding & Session Vault (`cantarella/session.py`, `cantarella/session_vault.py`)**
   - Interactive OTP + 2FA login flow with loading animations and safe `disconnect()` cleanup.
   - User-toggleable **Vault Encrypted** (`enc:` via `SESSION_ENC_KEY` + `MultiFernet`) vs. **Standard** (plain in MongoDB) storage—both stay logged in across redeploys and finish batches while the user is offline.
   - Quarantine guard (`AUTH_DEAD_CODES`) that isolates genuinely revoked sessions without wiping logins on `FloodWait` or restarts.
4. **Batch Execution & Anti-Ban Pacing (`cantarella/start.py`, `cantarella/batch_runtime.py`)**
   - Parses `t.me` single links, private `/c/` links, batch `/b/` links, and normalized ranges (`MAX_BATCH_RANGE`).
   - Enforces per-user task locks, stale `BatchSlot` watchdogs, and a global `BatchCoordinator.io_sem` semaphore to stay inside Render's 512 MB ceiling.
   - Applies adaptive `FloodWait` slowdown, circuit breakers after consecutive misses, deduplication keys, dump-channel forwarding, and per-item checkpoints.
5. **Caption Presets & Filters (`cantarella/caption_presets.py`, `cantarella/start.py`)**
   - Combines user delete/replace word rules with optional `@handle` / URL stripping, guarded regex compilation (rejecting nested quantifiers), and `{chat_title}`, `{msg_id}`, `{date}`, `{ext}`, and `{caption}` templates.
6. **Admin Operations Hub (`cantarella/ops.py`)**
   - Live health dashboard (RSS, cgroup memory, `/tmp` free space, DB ping, Vault key status, stale/aged slot counts, pacing, flood stats), user lookup/liveness checks, unquarantine, quota resets, CSV exports, log-channel pings, and 2-step-safe job kills with audit logging.
7. **Graceful Drain & Shutdown (`bot.py`)**
   - Captures `SIGTERM`/`SIGINT`, stops new batch progression, awaits active tasks up to a timeout, sweeps slots, flushes tail logs to `LOG_CHANNEL`, and stops cleanly.

---

## 🗂️ Repository Structure

```text
Hehehaha-toadstool/
├── bot.py                          # 🚀 Entry point, orphan sweep, SIGTERM drain, commands
├── config.py                       # ⚙️ Environment variables & credentials
├── logger.py                       # 📝 Buffered logging & LAST_ERROR tracking
├── keep_alive.py                   # ☁️ HTTP keep-alive endpoint for Render/UptimeRobot
├── requirement.txt                 # 📦 Dependencies (add `cryptography` for Vault mode)
├── cantarella/
│   ├── __init__.py
│   ├── start.py                    # ⚡ /start, /help, /plan, /cancel, batch runner, callbacks
│   ├── session.py                  # 🔐 /login, /logout, /session passport & Vault/Standard UI
│   ├── session_vault.py            # 🛡️ MultiFernet encryption, lazy migration, quarantine
│   ├── caption_presets.py          # ✍️ Link/handle stripping, guarded regex, templates
│   ├── batch_runtime.py            # 🎛️ BatchCoordinator, semaphore, watchdog, orphan purge
│   ├── ops.py                      # 🛠️ /ops dashboard, user controls, unquarantine, CSV export
│   ├── settings.py                 # ⚙️ Settings menu & target/dump configuration
│   ├── caption.py                  # 📝 Caption commands
│   ├── thumbnail.py                # 🖼️ Thumbnail management
│   ├── words.py                    # 🔤 Delete/replace word filters
│   ├── premium.py                  # 💎 Plan & expiry helpers
│   ├── admin.py                    # 👑 Admin utilities
│   ├── broadcast.py                # 📢 Broadcast tooling
│   └── strings.py                  # 💬 Shared copy & templates
└── database/
    ├── __init__.py
    ├── db.py                       # 🗄️ Motor wrapper with safe session & checkpoint hooks
    └── db_reliability.py           # 🩺 Ping, indexes, 30-day TTL audit log, checkpoints
