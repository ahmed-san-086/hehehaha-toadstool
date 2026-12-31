# hehehaha-toadstool

Low-memory Pyrofork + MongoDB Telegram content-saver bot tuned for **Render free-tier (512 MB RAM)** with a single `/ops` control hub, server-side `LOG_CHANNEL` file archiving, and anti-ban session guardrails.

## Credits & Ownership
* **Owner / Maintainer:** **Aasif Ahmed** (`@urr_sanji`)
* **Base Architecture:** Pyrofork async plugin structure (`cantarella/`)

## Key Features
* **Single `/ops` Control Hub (`cantarella/ops.py`):**
  * **Health:** Peak RSS, cgroup memory vs. 512 MB, `/tmp` free space, uptime, active jobs, DB user count, pacing window, and `FloodWait` counter.
  * **Logs & Last Err:** Bounded `100`-entry ring buffer (`logger.py`) with inline view or `.log` export, plus last recorded error.
  * **Pacing & Jobs:** Live cycle between `10–15s`, `15–25s`, and `5–8s` delays, temp/orphan cleanup, and instant active-batch cancellation.
  * **User Controls:** On-demand user lookup, session drop, quota reset, and ban/unban hooks.
  * **Log Ping & Env Audit:** Verify `LOG_CHANNEL` permissions and required environment variables without paid Render API keys.
  * **Safe Edits:** Silences Telegram `400 MESSAGE_NOT_MODIFIED` errors on repeated button taps.
* **Server-Side `LOG_CHANNEL` Archiving (`cantarella/start.py`):**
  * Uses `copy_message` (no re-download/re-upload RAM spike) in `group=2` for private media uploads, including owner/admin uploads.
* **Anti-Ban Session Guardrails:**
  * Single `acc` connection per batch with `disconnect()` in `finally`.
  * Batch range cap (`MAX_BATCH_RANGE`, default `50`) and idle breaks every 15 items.
  * Adaptive `FloodWait` backoff that bumps pacing automatically.
  * Circuit breaker on repeated empty/unavailable IDs and immediate stop on revoked/deactivated sessions.

## Required Environment Variables (Render)
* `API_ID`, `API_HASH`, `BOT_TOKEN`
* `ADMINS` (owner/admin numeric Telegram IDs)
* `LOG_CHANNEL` (channel ID where the bot is an admin)
* MongoDB connection variable used by `database/db.py`

## Files Replaced
* `bot.py`
* `logger.py`
* `cantarella/start.py`
* `cantarella/ops.py`
* `README.md`
