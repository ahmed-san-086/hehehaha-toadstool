import asyncio
import datetime
import signal
import time
from collections import OrderedDict
from datetime import timedelta, timezone

try:
    asyncio.get_running_loop()
except RuntimeError:
    asyncio.set_event_loop(asyncio.new_event_loop())

from pyrogram import Client, filters
from pyrogram.errors import FloodWait
from pyrogram.types import BotCommand, Message

from cantarella.batch_runtime import purge_orphan_downloads
from cantarella.start import COORDINATOR, batch_temp
from cantarella.ui_router import register_ui_handlers
from config import ADMINS, API_HASH, API_ID, BOT_TOKEN, LOG_CHANNEL
from database.db import db
from logger import LOGGER, LOG_BUFFER

try:
    from keep_alive import keep_alive
except ImportError:
    keep_alive = None

logger = LOGGER(__name__)
IST = timezone(timedelta(hours=5, minutes=30))

USER_CACHE: OrderedDict[int, None] = OrderedDict()
USER_CACHE_MAX = 2000

LOGO = r"""
  ██████╗  ██╗  ██╗  █████╗  ███╗   ██╗ ██████╗   █████╗  ██╗
  ██╔══██╗ ██║  ██║ ██╔══██╗ ████╗  ██║ ██╔══██╗ ██╔══██╗ ██║
  ██║  ██║ ███████║ ███████║ ██╔██╗ ██║ ██████╔╝ ███████║ ██║
  ██║  ██║ ██╔══██║ ██╔══██║ ██║╚██╗██║ ██╔═══╝  ██╔══██║ ██║
  ██████╔╝ ██║  ██║ ██║  ██║ ██║ ╚████║ ██║      ██║  ██║ ███████
    𝙱𝙾𝚃 𝚆𝙾𝚁𝙺𝙸𝙽𝙶 𝙿𝚁𝙾𝙿𝙴𝚁𝙻𝚈....
"""


def _cache_user(user_id: int) -> None:
    if user_id in USER_CACHE:
        USER_CACHE.move_to_end(user_id)
        return
    USER_CACHE[user_id] = None
    while len(USER_CACHE) > USER_CACHE_MAX:
        USER_CACHE.popitem(last=False)


class Bot(Client):
    def __init__(self):
        super().__init__(
            name="cantarella_Login_Bot",
            api_id=API_ID,
            api_hash=API_HASH,
            bot_token=BOT_TOKEN,
            plugins=dict(root="cantarella"),
            workers=2,
            sleep_threshold=60,
            max_concurrent_transmissions=1,
            ipv6=False,
            in_memory=False,
        )
        self._keep_alive_started = False
        self._shutting_down = False
        self._ui_registered = False

    def _install_signal_handlers(self):
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(
                    sig, lambda s=sig: asyncio.create_task(self._drain_and_stop(s))
                )
            except (NotImplementedError, RuntimeError):
                pass

    async def _drain_and_stop(self, sig):
        if self._shutting_down:
            return
        self._shutting_down = True
        logger.warning(f"Received {sig.name}; draining active tasks...")
        tasks = [t for t in batch_temp.ACTIVE_TASKS.values() if t and not t.done()]
        for uid in list(batch_temp.IS_BATCH.keys()):
            batch_temp.IS_BATCH[uid] = True
        if tasks:
            try:
                await asyncio.wait_for(
                    asyncio.gather(*tasks, return_exceptions=True), timeout=15.0
                )
            except asyncio.TimeoutError:
                for t in tasks:
                    t.cancel()
        try:
            COORDINATOR.sweep_stale(now=time.monotonic() + 1e9)
        except Exception:
            try:
                COORDINATOR.slots.clear()
            except Exception:
                pass
        await self.stop()

    def _register_ui_once(self) -> None:
        if self._ui_registered:
            return
        motor_db = getattr(db, "db", None)
        if motor_db is None:
            motor_db = getattr(db, "client", None)
        if motor_db is None:
            motor_db = getattr(db, "_client", None)

        users_col = getattr(db, "col", None)
        if users_col is None:
            users_col = getattr(db, "users", None)

        audit_col = getattr(db, "audit_col", None)
        if audit_col is None:
            audit_col = getattr(db, "audit", None)
        if audit_col is None and motor_db is not None:
            try:
                audit_col = motor_db["admin_audit"]
            except Exception:
                audit_col = None

        admin_ids = {int(x) for x in (ADMINS or set())}
        owner_id = next(iter(admin_ids), 0)

        register_ui_handlers(
            self,
            db_client=motor_db,
            users_col=users_col,
            audit_col=audit_col,
            coordinator=COORDINATOR,
            admins=admin_ids,
            owner_id=owner_id,
            free_limit=10,
            max_batch=50,
            max_concurrent=getattr(COORDINATOR, "max_concurrent", 1),
        )
        self._ui_registered = True

    async def start(self, *args, **kwargs):
        print(LOGO)
        purged = purge_orphan_downloads("downloads")
        if purged:
            logger.info(f"Startup orphan cleanup removed {purged} item(s).")

        if keep_alive and not self._keep_alive_started:
            try:
                loop = asyncio.get_running_loop()
                try:
                    keep_alive(loop)
                except TypeError:
                    keep_alive()
                self._keep_alive_started = True
                logger.info("Keep-alive server started.")
            except Exception as e:
                logger.warning(f"Keep-alive failed: {e}")

        self._register_ui_once()

        while True:
            try:
                await super().start(*args, **kwargs)
                break
            except FloodWait as e:
                wait_time = int(e.value) + 10
                logger.warning(
                    f"FLOOD_WAIT detected during login. Sleeping for {wait_time}s..."
                )
                await asyncio.sleep(wait_time)
            except Exception as e:
                logger.error(f"Critical Startup Error: {e}")
                await asyncio.sleep(15)

        self._install_signal_handlers()
        me = await self.get_me()

        warnings = await db.bootstrap_reliability()
        if warnings:
            logger.warning(f"Index bootstrap warnings: {warnings}")

        try:
            user_count = await db.total_users_count()
            logger.info(f"MongoDB Connected: {user_count} users found.")
        except Exception as e:
            logger.error(f"DB stats failed: {e}")
            user_count = "Unknown"

        now = datetime.datetime.now(IST)
        startup_text = (
            f"<b><i>🤖 Bot Successfully Started ♻️</i></b>\n\n"
            f"<b>Bot:</b> @{me.username}\n"
            f"<b>Users:</b> <code>{user_count}</code>\n"
            f"<b>Time:</b> <code>{now.strftime('%I:%M %p')} IST</code>\n\n"
            f"<b>Owner: @urr_sanji</b>"
        )

        try:
            await self.send_message(LOG_CHANNEL, startup_text)
            logger.info("Startup log sent.")
        except Exception as e:
            logger.error(f"Failed to send startup log: {e}")

        await self.set_bot_commands_list()

    async def stop(self, *args):
        try:
            tail = "\n".join(list(LOG_BUFFER)[-8:])
            msg = "<b><i>❌ Bot is going Offline</i></b>"
            if tail:
                msg += f"\n<pre>{tail[-1500:]}</pre>"
            await self.send_message(LOG_CHANNEL, msg)
        except Exception:
            pass
        await asyncio.shield(super().stop())
        logger.info("Bot stopped cleanly")

    async def set_bot_commands_list(self):
        commands = [
            BotCommand("start", "Start the bot"),
            BotCommand("help", "Show help"),
            BotCommand("login", "Login"),
            BotCommand("logout", "Logout"),
            BotCommand("session", "Vault/Standard mode & status"),
            BotCommand("cancel", "Cancel current action"),
            BotCommand("ops", "Owner control panel"),
            BotCommand("myplan", "Check your plan"),
            BotCommand("premium", "Premium info"),
            BotCommand("setchat", "Set target chat"),
            BotCommand("set_thumb", "Set thumbnail"),
            BotCommand("view_thumb", "View thumbnail"),
            BotCommand("del_thumb", "Delete thumbnail"),
            BotCommand("set_caption", "Set caption"),
            BotCommand("see_caption", "View caption"),
            BotCommand("del_caption", "Delete caption"),
            BotCommand("set_del_word", "Add delete word"),
            BotCommand("rem_del_word", "Remove delete word"),
            BotCommand("set_repl_word", "Add replace word"),
            BotCommand("rem_repl_word", "Remove replace word"),
        ]
        await self.set_bot_commands(commands)


BotInstance = Bot()


@BotInstance.on_message(filters.private & filters.incoming, group=-1)
async def new_user_log(bot: Client, message: Message):
    user = message.from_user
    if not user or user.id in USER_CACHE:
        return

    if not await db.is_user_exist(user.id):
        await db.add_user(user.id, user.first_name)
        now = datetime.datetime.now(IST)
        log_text = (
            f"<b>#NewUser 👤</b>\n"
            f"<b>User:</b> {user.mention}\n"
            f"<b>ID:</b> <code>{user.id}</code>\n"
            f"<b>Time:</b> {now.strftime('%I:%M %p')} IST"
        )
        try:
            await bot.send_message(LOG_CHANNEL, log_text)
        except Exception:
            pass

    _cache_user(user.id)


@BotInstance.on_message(filters.command("cmd") & filters.user(ADMINS))
async def update_commands(bot: Client, message: Message):
    try:
        await bot.set_bot_commands_list()
        await message.reply_text("✅ Commands menu updated!")
    except Exception as e:
        await message.reply_text(f"❌ Error: {e}")


if __name__ == "__main__":
    BotInstance.run()
