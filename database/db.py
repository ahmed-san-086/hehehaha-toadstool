import datetime
import motor.motor_asyncio
from cantarella.session_vault import (
    decode_stored_session,
    encode_for_mode,
    maybe_quarantine_session,
    toggle_server_vault,
    vault_configured,
)
from config import DB_NAME, DB_URI
from database.db_reliability import ensure_indexes, ping_db_ms, record_audit, save_checkpoint
from logger import LOGGER

logger = LOGGER(__name__)


class Database:

    def __init__(self, uri, database_name):
        self._client = motor.motor_asyncio.AsyncIOMotorClient(uri)
        self.db = self._client[database_name]
        self.col = self.db.users
        self.audit_col = self.db.admin_audit

    def new_user(self, id, name):
        return dict(
            id=id,
            name=name,
            session=None,
            encrypt_session=False,
            session_quarantined=False,
            daily_usage=0,
            limit_reset_time=None,
        )

    async def bootstrap_reliability(self):
        return await ensure_indexes(self.db)

    async def ping_ms(self):
        return await ping_db_ms(self.db)

    async def audit(self, actor_id: int, action: str, target_id=None, detail: str = ""):
        await record_audit(self.db, actor_id=actor_id, action=action, target_id=target_id, detail=detail)

    async def add_user(self, id, name):
        user = self.new_user(id, name)
        await self.col.insert_one(user)
        logger.info(f"New user added to DB: {id} - {name}")

    async def is_user_exist(self, id):
        user = await self.col.find_one({"id": int(id)})
        return bool(user)

    async def total_users_count(self):
        return await self.col.count_documents({})

    async def get_all_users(self):
        return self.col.find({})

    async def delete_user(self, user_id):
        await self.col.delete_many({"id": int(user_id)})
        logger.info(f"User deleted from DB: {user_id}")

    async def set_session(self, id, session, explicit_clear: bool = False):
        uid = int(id)
        if session is None:
            if not explicit_clear:
                return
            await self.col.update_one(
                {"id": uid},
                {"$set": {"session": None, "session_quarantined": False, "session_quarantine_reason": None}},
            )
            return
        if not str(session).strip():
            return
        doc = await self.col.find_one({"id": uid}, {"encrypt_session": 1}) or {}
        encrypt_enabled = bool(doc.get("encrypt_session", False))
        encoded, _ = encode_for_mode(str(session), encrypt_enabled)
        await self.col.update_one(
            {"id": uid},
            {
                "$set": {
                    "session": encoded,
                    "encrypt_session": encrypt_enabled,
                    "session_quarantined": False,
                    "session_quarantine_reason": None,
                    "session_updated_at": datetime.datetime.now(datetime.timezone.utc),
                }
            },
            upsert=True,
        )

    async def get_session(self, id):
        uid = int(id)
        doc = await self.col.find_one({"id": uid}, {"session": 1, "encrypt_session": 1})
        if not doc:
            return None
        session_str, mode = decode_stored_session(doc.get("session"))
        if session_str and bool(doc.get("encrypt_session")) and mode == "plain" and vault_configured():
            locked, _ = encode_for_mode(session_str, True)
            await self.col.update_one({"id": uid}, {"$set": {"session": locked}})
        return session_str

    async def get_session_meta(self, id):
        doc = await self.col.find_one(
            {"id": int(id)},
            {"session": 1, "encrypt_session": 1, "session_quarantined": 1, "session_quarantine_reason": 1},
        ) or {}
        stored = doc.get("session")
        return {
            "has_session": bool(stored),
            "encrypt_session": bool(doc.get("encrypt_session", False)),
            "quarantined": bool(doc.get("session_quarantined", False)),
            "quarantine_reason": doc.get("session_quarantine_reason"),
        }

    async def set_session_encryption_mode(self, id, enable_vault: bool):
        return await toggle_server_vault(self.col, int(id), bool(enable_vault))

    async def quarantine_session(self, id, err: Exception):
        return await maybe_quarantine_session(self.col, int(id), err)

    async def unquarantine_session(self, id):
        await self.col.update_one(
            {"id": int(id)},
            {"$set": {"session_quarantined": False, "session_quarantine_reason": None}},
        )

    async def save_batch_checkpoint(self, id, chat_target, last_ok_msgid, failed_msgid=None):
        await save_checkpoint(
            self.col,
            int(id),
            chat_target=chat_target,
            last_ok_msgid=last_ok_msgid,
            failed_msgid=failed_msgid,
        )

    async def get_batch_checkpoint(self, id):
        doc = await self.col.find_one({"id": int(id)}, {"checkpoint": 1, "failed_msg_ids": 1}) or {}
        return doc.get("checkpoint"), doc.get("failed_msg_ids") or []

    async def set_caption(self, id, caption):
        await self.col.update_one({"id": int(id)}, {"$set": {"caption": caption}})

    async def get_caption(self, id):
        user = await self.col.find_one({"id": int(id)})
        return user.get("caption", None) if user else None

    async def del_caption(self, id):
        await self.col.update_one({"id": int(id)}, {"$unset": {"caption": ""}})

    async def set_thumbnail(self, id, thumbnail):
        await self.col.update_one({"id": int(id)}, {"$set": {"thumbnail": thumbnail}})

    async def get_thumbnail(self, id):
        user = await self.col.find_one({"id": int(id)})
        return user.get("thumbnail", None) if user else None

    async def del_thumbnail(self, id):
        await self.col.update_one({"id": int(id)}, {"$unset": {"thumbnail": ""}})

    async def add_premium(self, id, expiry_date):
        await self.col.update_one({"id": int(id)}, {
            "$set": {
                "is_premium": True,
                "premium_expiry": expiry_date,
                "daily_usage": 0,
                "limit_reset_time": None,
            }
        })
        logger.info(f"User {id} granted premium until {expiry_date}")

    async def remove_premium(self, id):
        await self.col.update_one({"id": int(id)}, {"$set": {"is_premium": False, "premium_expiry": None}})
        logger.info(f"User {id} removed from premium")

    async def check_premium(self, id):
        user = await self.col.find_one({"id": int(id)})
        if user and user.get("is_premium"):
            return user.get("premium_expiry")
        return None

    async def get_premium_users(self):
        return self.col.find({"is_premium": True})

    async def ban_user(self, id):
        await self.col.update_one({"id": int(id)}, {"$set": {"is_banned": True}})
        logger.warning(f"User banned: {id}")

    async def unban_user(self, id):
        await self.col.update_one({"id": int(id)}, {"$set": {"is_banned": False}})
        logger.info(f"User unbanned: {id}")

    async def set_ban(self, id, banned: bool = True):
        if banned:
            await self.ban_user(id)
        else:
            await self.unban_user(id)

    async def is_banned(self, id):
        user = await self.col.find_one({"id": int(id)})
        return bool(user and user.get("is_banned", False))

    async def set_dump_chat(self, id, chat_id):
        await self.col.update_one({"id": int(id)}, {"$set": {"dump_chat": int(chat_id)}})

    async def get_dump_chat(self, id):
        user = await self.col.find_one({"id": int(id)})
        return user.get("dump_chat", None) if user else None

    async def clear_dump_chat(self, id):
        await self.col.update_one({"id": int(id)}, {"$unset": {"dump_chat": ""}})
        logger.info(f"Cleared dump_chat for user: {id}")

    async def set_delete_words(self, id, words):
        await self.col.update_one({"id": int(id)}, {"$addToSet": {"delete_words": {"$each": words}}})

    async def get_delete_words(self, id):
        user = await self.col.find_one({"id": int(id)})
        return user.get("delete_words", []) if user else []

    async def remove_delete_words(self, id, words):
        await self.col.update_one({"id": int(id)}, {"$pull": {"delete_words": {"$in": words}}})

    async def set_replace_words(self, id, repl_dict):
        user = await self.col.find_one({"id": int(id)})
        current_repl = dict(user.get("replace_words", {})) if user else {}
        current_repl.update(repl_dict)
        await self.col.update_one({"id": int(id)}, {"$set": {"replace_words": current_repl}})

    async def get_replace_words(self, id):
        user = await self.col.find_one({"id": int(id)})
        return user.get("replace_words", {}) if user else {}

    async def remove_replace_words(self, id, words):
        user = await self.col.find_one({"id": int(id)})
        current_repl = dict(user.get("replace_words", {})) if user else {}
        for w in words:
            current_repl.pop(w, None)
        await self.col.update_one({"id": int(id)}, {"$set": {"replace_words": current_repl}})

    async def check_limit(self, id):
        user = await self.col.find_one({"id": int(id)})
        if not user:
            return False
        if user.get("is_premium"):
            return False
        now = datetime.datetime.now()
        reset_time = user.get("limit_reset_time")
        if reset_time is None or now >= reset_time:
            await self.col.update_one(
                {"id": int(id)},
                {"$set": {"daily_usage": 0, "limit_reset_time": None}},
            )
            return False
        return user.get("daily_usage", 0) >= 10

    async def add_traffic(self, id):
        user = await self.col.find_one({"id": int(id)})
        if not user or user.get("is_premium"):
            return
        now = datetime.datetime.now()
        reset_time = user.get("limit_reset_time")
        if reset_time is None:
            await self.col.update_one(
                {"id": int(id)},
                {"$set": {"daily_usage": 1, "limit_reset_time": now + datetime.timedelta(hours=24)}},
            )
        else:
            await self.col.update_one({"id": int(id)}, {"$inc": {"daily_usage": 1}})

    async def reset_traffic(self, id):
        await self.col.update_one(
            {"id": int(id)},
            {"$set": {"daily_usage": 0, "limit_reset_time": None}},
        )
        logger.info(f"Daily usage reset for user: {id}")

    async def get_users_export_rows(self, limit: int = 500):
        cursor = self.col.find(
            {},
            {
                "_id": 0, "id": 1, "name": 1, "is_premium": 1, "premium_expiry": 1,
                "daily_usage": 1, "is_banned": 1, "dump_chat": 1, "session": 1,
                "encrypt_session": 1, "session_quarantined": 1,
            },
        ).limit(int(limit))
        rows = []
        async for doc in cursor:
            rows.append({
                "id": doc.get("id"),
                "name": doc.get("name", ""),
                "is_premium": bool(doc.get("is_premium")),
                "premium_expiry": str(doc.get("premium_expiry") or ""),
                "daily_usage": int(doc.get("daily_usage", 0)),
                "is_banned": bool(doc.get("is_banned")),
                "dump_chat": doc.get("dump_chat"),
                "has_session": bool(doc.get("session")),
                "encrypt_session": bool(doc.get("encrypt_session")),
                "session_quarantined": bool(doc.get("session_quarantined")),
            })
        return rows


db = Database(DB_URI, DB_NAME)
