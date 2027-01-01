from __future__ import annotations

import datetime
import logging
import os
from typing import Any

import motor.motor_asyncio

from cantarella.session_vault import (
    decode_stored_session,
    encode_session_for_storage,
)
from database.db_reliability import (
    ensure_audit_indexes,
    ping_db_ms,
    record_audit,
)

logger = logging.getLogger(__name__)

FREE_DAILY_LIMIT = int(os.environ.get("FREE_DAILY_LIMIT", "10"))


def _utcnow() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def _today_utc_str() -> str:
    return _utcnow().strftime("%Y-%m-%d")


class Database:
    def __init__(self, uri: str, db_name: str = "cantarella_bot") -> None:
        self.uri = uri
        self.db_name = db_name
        self.client = motor.motor_asyncio.AsyncIOMotorClient(uri)
        self.db = self.client[db_name]
        self.col = self.db["users"]
        self.audit_col = self.db["audit_logs"]

    async def ensure_indexes(self) -> None:
        try:
            await self.col.create_index("id", unique=True)
            await ensure_audit_indexes(self.db)
        except Exception as exc:
            logger.debug("ensure_indexes fallback: %s", exc)

    async def ping_ms(self) -> float | None:
        return await ping_db_ms(self.db)

    async def audit(
        self,
        actor_id: int | str,
        action: str,
        target_id: int | str | None = None,
        detail: str = "",
    ) -> bool:
        return await record_audit(
            self.db,
            actor_id=actor_id,
            action=action,
            target_id=target_id,
            detail=detail,
        )

    async def is_user_exist(self, user_id: int) -> bool:
        try:
            doc = await self.col.find_one({"id": int(user_id)}, {"_id": 1})
            return doc is not None
        except Exception as exc:
            logger.debug("is_user_exist fallback: %s", exc)
            return False

    async def add_user(self, user_id: int, name: str = "User") -> None:
        try:
            uid = int(user_id)
            now = _utcnow()
            defaults = {
                "id": uid,
                "name": str(name or "User")[:80],
                "joined_at": now,
                "is_premium": False,
                "premium_expiry": None,
                "daily_usage": 0,
                "daily_usage_date": _today_utc_str(),
                "total_saves": 0,
                "is_banned": False,
                "dump_chat": None,
                "caption": None,
                "thumbnail": None,
                "thumb_mode": "Default",
                "strip_links": True,
                "strip_handles": True,
                "delete_words": [],
                "replace_words": {},
                "session": None,
                "encrypt_session": False,
                "session_quarantined": False,
                "session_quarantine_reason": None,
                "batch_checkpoint": None,
                "batch_failed_ids": [],
            }
            await self.col.update_one({"id": uid}, {"$setOnInsert": defaults}, upsert=True)
        except Exception as exc:
            logger.debug("add_user fallback: %s", exc)

    async def total_users_count(self) -> int:
        try:
            return int(await self.col.count_documents({}))
        except Exception:
            return 0

    async def get_all_users(self):
        try:
            return self.col.find({})
        except Exception:
            return []

    async def is_banned(self, user_id: int) -> bool:
        try:
            doc = await self.col.find_one({"id": int(user_id)}, {"is_banned": 1})
            return bool(doc and doc.get("is_banned", False))
        except Exception:
            return False

    async def set_ban(self, user_id: int, banned: bool) -> None:
        try:
            await self.col.update_one(
                {"id": int(user_id)},
                {"$set": {"is_banned": bool(banned)}},
                upsert=True,
            )
        except Exception as exc:
            logger.debug("set_ban fallback: %s", exc)

    async def check_premium(self, user_id: int) -> bool:
        try:
            doc = await self.col.find_one(
                {"id": int(user_id)},
                {"is_premium": 1, "premium_expiry": 1},
            )
            if not doc or not doc.get("is_premium"):
                return False
            expiry = doc.get("premium_expiry")
            if not expiry:
                return True
            if isinstance(expiry, datetime.datetime):
                exp_dt = expiry if expiry.tzinfo else expiry.replace(tzinfo=datetime.timezone.utc)
                if _utcnow() > exp_dt:
                    await self.remove_premium(user_id)
                    return False
                return True
            if isinstance(expiry, datetime.date):
                if _utcnow().date() > expiry:
                    await self.remove_premium(user_id)
                    return False
                return True
            parsed = datetime.datetime.fromisoformat(str(expiry).replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=datetime.timezone.utc)
            if _utcnow() > parsed:
                await self.remove_premium(user_id)
                return False
            return True
        except Exception:
            return False

    async def add_premium(self, user_id: int, expiry: Any) -> None:
        try:
            if isinstance(expiry, datetime.datetime) and expiry.tzinfo is None:
                expiry = expiry.replace(tzinfo=datetime.timezone.utc)
            await self.col.update_one(
                {"id": int(user_id)},
                {"$set": {"is_premium": True, "premium_expiry": expiry}},
                upsert=True,
            )
        except Exception as exc:
            logger.debug("add_premium fallback: %s", exc)

    async def remove_premium(self, user_id: int) -> None:
        try:
            await self.col.update_one(
                {"id": int(user_id)},
                {"$set": {"is_premium": False, "premium_expiry": None}},
                upsert=True,
            )
        except Exception as exc:
            logger.debug("remove_premium fallback: %s", exc)

    async def _sync_utc_day(self, user_id: int) -> dict[str, Any]:
        uid = int(user_id)
        today = _today_utc_str()
        doc = await self.col.find_one(
            {"id": uid},
            {"daily_usage": 1, "daily_usage_date": 1, "is_premium": 1},
        ) or {}
        if doc.get("daily_usage_date") != today:
            await self.col.update_one(
                {"id": uid},
                {"$set": {"daily_usage": 0, "daily_usage_date": today}},
                upsert=True,
            )
            doc["daily_usage"] = 0
            doc["daily_usage_date"] = today
        return doc

    async def check_limit(self, user_id: int) -> bool:
        try:
            if await self.check_premium(user_id):
                return False
            doc = await self._sync_utc_day(user_id)
            used = int(doc.get("daily_usage", 0) or 0)
            return used >= FREE_DAILY_LIMIT
        except Exception:
            return False

    async def add_traffic(self, user_id: int, count: int = 1) -> None:
        try:
            uid = int(user_id)
            inc = max(1, int(count))
            await self._sync_utc_day(uid)
            await self.col.update_one(
                {"id": uid},
                {
                    "$inc": {"daily_usage": inc, "total_saves": inc},
                    "$set": {"daily_usage_date": _today_utc_str(), "last_active_utc": _utcnow()},
                },
                upsert=True,
            )
        except Exception as exc:
            logger.debug("add_traffic fallback: %s", exc)

    async def reset_traffic(self, user_id: int) -> None:
        try:
            await self.col.update_one(
                {"id": int(user_id)},
                {"$set": {"daily_usage": 0, "daily_usage_date": _today_utc_str()}},
                upsert=True,
            )
        except Exception as exc:
            logger.debug("reset_traffic fallback: %s", exc)

    async def get_dump_chat(self, user_id: int) -> Any:
        try:
            doc = await self.col.find_one({"id": int(user_id)}, {"dump_chat": 1})
            return doc.get("dump_chat") if doc else None
        except Exception:
            return None

    async def set_dump_chat(self, user_id: int, chat_id: int) -> None:
        try:
            await self.col.update_one(
                {"id": int(user_id)},
                {"$set": {"dump_chat": int(chat_id)}},
                upsert=True,
            )
        except Exception as exc:
            logger.debug("set_dump_chat fallback: %s", exc)

    async def clear_dump_chat(self, user_id: int) -> None:
        try:
            await self.col.update_one(
                {"id": int(user_id)},
                {"$set": {"dump_chat": None}},
                upsert=True,
            )
        except Exception as exc:
            logger.debug("clear_dump_chat fallback: %s", exc)

    async def get_caption(self, user_id: int) -> str | None:
        try:
            doc = await self.col.find_one({"id": int(user_id)}, {"caption": 1})
            return doc.get("caption") if doc else None
        except Exception:
            return None

    async def set_caption(self, user_id: int, caption: str) -> None:
        try:
            await self.col.update_one(
                {"id": int(user_id)},
                {"$set": {"caption": str(caption)}},
                upsert=True,
            )
        except Exception as exc:
            logger.debug("set_caption fallback: %s", exc)

    async def del_caption(self, user_id: int) -> None:
        try:
            await self.col.update_one(
                {"id": int(user_id)},
                {"$set": {"caption": None}},
                upsert=True,
            )
        except Exception as exc:
            logger.debug("del_caption fallback: %s", exc)

    async def get_thumbnail(self, user_id: int) -> str | None:
        try:
            doc = await self.col.find_one({"id": int(user_id)}, {"thumbnail": 1})
            return doc.get("thumbnail") if doc else None
        except Exception:
            return None

    async def set_thumbnail(self, user_id: int, file_id: str) -> None:
        try:
            await self.col.update_one(
                {"id": int(user_id)},
                {"$set": {"thumbnail": str(file_id)}},
                upsert=True,
            )
        except Exception as exc:
            logger.debug("set_thumbnail fallback: %s", exc)

    async def del_thumbnail(self, user_id: int) -> None:
        try:
            await self.col.update_one(
                {"id": int(user_id)},
                {"$set": {"thumbnail": None}},
                upsert=True,
            )
        except Exception as exc:
            logger.debug("del_thumbnail fallback: %s", exc)

    async def get_delete_words(self, user_id: int) -> list[str]:
        try:
            doc = await self.col.find_one({"id": int(user_id)}, {"delete_words": 1})
            words = doc.get("delete_words") if doc else []
            return [str(w) for w in (words or []) if w]
        except Exception:
            return []

    async def set_delete_words(self, user_id: int, words: list[str]) -> None:
        try:
            clean = [str(w) for w in (words or []) if w]
            await self.col.update_one(
                {"id": int(user_id)},
                {"$addToSet": {"delete_words": {"$each": clean}}},
                upsert=True,
            )
        except Exception as exc:
            logger.debug("set_delete_words fallback: %s", exc)

    async def remove_delete_words(self, user_id: int, words: list[str]) -> None:
        try:
            clean = [str(w) for w in (words or []) if w]
            await self.col.update_one(
                {"id": int(user_id)},
                {"$pull": {"delete_words": {"$in": clean}}},
                upsert=True,
            )
        except Exception as exc:
            logger.debug("remove_delete_words fallback: %s", exc)

    async def get_replace_words(self, user_id: int) -> dict[str, str]:
        try:
            doc = await self.col.find_one({"id": int(user_id)}, {"replace_words": 1})
            mapping = doc.get("replace_words") if doc else {}
            return dict(mapping) if isinstance(mapping, dict) else {}
        except Exception:
            return {}

    async def set_replace_words(self, user_id: int, mapping: dict[str, str]) -> None:
        try:
            updates = {f"replace_words.{str(k)}": str(v) for k, v in (mapping or {}).items() if k}
            if updates:
                await self.col.update_one({"id": int(user_id)}, {"$set": updates}, upsert=True)
        except Exception as exc:
            logger.debug("set_replace_words fallback: %s", exc)

    async def remove_replace_words(self, user_id: int, keys: list[str]) -> None:
        try:
            unsets = {f"replace_words.{str(k)}": "" for k in (keys or []) if k}
            if unsets:
                await self.col.update_one({"id": int(user_id)}, {"$unset": unsets}, upsert=True)
        except Exception as exc:
            logger.debug("remove_replace_words fallback: %s", exc)

    async def get_session_meta(self, user_id: int) -> dict[str, Any]:
        try:
            doc = await self.col.find_one(
                {"id": int(user_id)},
                {
                    "session": 1,
                    "encrypt_session": 1,
                    "session_quarantined": 1,
                    "session_quarantine_reason": 1,
                },
            ) or {}
            raw = doc.get("session")
            return {
                "has_session": bool(raw),
                "encrypt_session": bool(doc.get("encrypt_session", False)),
                "quarantined": bool(doc.get("session_quarantined", False)),
                "quarantine_reason": doc.get("session_quarantine_reason") or "",
            }
        except Exception:
            return {
                "has_session": False,
                "encrypt_session": False,
                "quarantined": False,
                "quarantine_reason": "",
            }

    async def get_session(self, user_id: int) -> str | None:
        try:
            doc = await self.col.find_one({"id": int(user_id)}, {"session": 1})
            raw = doc.get("session") if doc else None
            decoded, status = decode_stored_session(raw)
            if status in ("ok", "plain"):
                return decoded
            return None
        except Exception:
            return None

    async def set_session(
        self,
        user_id: int,
        session_str: str | None,
        *,
        encrypt: bool | None = None,
        explicit_clear: bool = False,
    ) -> None:
        try:
            uid = int(user_id)
            if session_str is None and not explicit_clear:
                return
            if session_str is None:
                await self.col.update_one(
                    {"id": uid},
                    {"$set": {"session": None, "session_quarantined": False, "session_quarantine_reason": None}},
                    upsert=True,
                )
                return
            doc = await self.col.find_one({"id": uid}, {"encrypt_session": 1}) or {}
            use_enc = bool(doc.get("encrypt_session", False)) if encrypt is None else bool(encrypt)
            stored = encode_session_for_storage(session_str, encrypt=use_enc)
            await self.col.update_one(
                {"id": uid},
                {
                    "$set": {
                        "session": stored,
                        "encrypt_session": use_enc,
                        "session_quarantined": False,
                        "session_quarantine_reason": None,
                    }
                },
                upsert=True,
            )
        except Exception as exc:
            logger.debug("set_session fallback: %s", exc)

    async def quarantine_session(self, user_id: int, reason: Any) -> None:
        try:
            await self.col.update_one(
                {"id": int(user_id)},
                {
                    "$set": {
                        "session_quarantined": True,
                        "session_quarantine_reason": str(reason or "auth_error")[:200],
                    }
                },
                upsert=True,
            )
        except Exception as exc:
            logger.debug("quarantine_session fallback: %s", exc)

    async def unquarantine_session(self, user_id: int) -> None:
        try:
            await self.col.update_one(
                {"id": int(user_id)},
                {"$set": {"session_quarantined": False, "session_quarantine_reason": None}},
                upsert=True,
            )
        except Exception as exc:
            logger.debug("unquarantine_session fallback: %s", exc)

    async def save_batch_checkpoint(
        self,
        user_id: int,
        chat_target: Any,
        last_ok_msgid: int,
        *,
        failed_msgid: int | None = None,
    ) -> None:
        try:
            uid = int(user_id)
            update: dict[str, Any] = {
                "$set": {
                    "batch_checkpoint": {
                        "chat": str(chat_target),
                        "last_ok_msgid": int(last_ok_msgid),
                        "updated_at_utc": _utcnow().isoformat(),
                    }
                }
            }
            if failed_msgid is not None:
                update["$addToSet"] = {"batch_failed_ids": int(failed_msgid)}
            await self.col.update_one({"id": uid}, update, upsert=True)
        except Exception as exc:
            logger.debug("save_batch_checkpoint fallback: %s", exc)

    async def get_batch_checkpoint(self, user_id: int) -> tuple[Any, list[int]]:
        try:
            doc = await self.col.find_one(
                {"id": int(user_id)},
                {"batch_checkpoint": 1, "batch_failed_ids": 1},
            ) or {}
            failed = [int(x) for x in (doc.get("batch_failed_ids") or [])]
            return doc.get("batch_checkpoint"), failed
        except Exception:
            return None, []

    async def get_users_export_rows(self, limit: int = 5000) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        try:
            cursor = self.col.find(
                {},
                {
                    "_id": 0,
                    "id": 1,
                    "name": 1,
                    "is_premium": 1,
                    "premium_expiry": 1,
                    "daily_usage": 1,
                    "is_banned": 1,
                    "dump_chat": 1,
                    "session": 1,
                    "encrypt_session": 1,
                    "session_quarantined": 1,
                },
            ).limit(max(1, int(limit)))
            async for doc in cursor:
                rows.append({
                    "id": doc.get("id"),
                    "name": doc.get("name", ""),
                    "is_premium": bool(doc.get("is_premium", False)),
                    "premium_expiry": str(doc.get("premium_expiry") or ""),
                    "daily_usage": int(doc.get("daily_usage", 0) or 0),
                    "is_banned": bool(doc.get("is_banned", False)),
                    "dump_chat": doc.get("dump_chat") or "",
                    "has_session": bool(doc.get("session")),
                    "encrypt_session": bool(doc.get("encrypt_session", False)),
                    "session_quarantined": bool(doc.get("session_quarantined", False)),
                })
        except Exception as exc:
            logger.debug("get_users_export_rows fallback: %s", exc)
        return rows


DB_URI = os.environ.get("DB_URI") or os.environ.get("MONGO_URI") or "mongodb://localhost:27017"
DB_NAME = os.environ.get("DB_NAME", "cantarella_bot")
db = Database(DB_URI, DB_NAME)
