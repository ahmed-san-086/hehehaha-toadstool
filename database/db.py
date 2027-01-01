from __future__ import annotations

import datetime
import logging
from typing import Any

from motor.motor_asyncio import AsyncIOMotorClient

from config import DB_NAME, DB_URI, FREE_DAILY_LIMIT, USERS_COLLECTION

logger = logging.getLogger("cantarella.db")


def _utcnow_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _utc_day_key() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")


class Database:
    def __init__(self, uri: str, database_name: str, collection_name: str = USERS_COLLECTION) -> None:
        self._client = AsyncIOMotorClient(uri)
        self.db_name = database_name
        self.db = self._client[database_name]
        self.col = self.db[collection_name]

    def _id_filter(self, user_id: int) -> dict[str, Any]:
        uid = int(user_id)
        return {"$or": [{"id": uid}, {"user_id": uid}]}

    async def ensure_indexes(self) -> None:
        try:
            await self.col.create_index("id", background=True)
            await self.col.create_index("user_id", background=True)
            await self.col.create_index("is_premium", background=True)
            await self.col.create_index("session_quarantined", background=True)
        except Exception as exc:
            logger.debug("Index creation skipped: %s", exc)

    async def get_user(self, user_id: int) -> dict[str, Any] | None:
        uid = int(user_id)
        doc = await self.col.find_one({"id": uid})
        if doc is not None:
            return doc
        return await self.col.find_one({"user_id": uid})

    async def is_user_exist(self, user_id: int) -> bool:
        return (await self.get_user(int(user_id))) is not None

    async def total_users_count(self) -> int:
        return int(await self.col.count_documents({}))

    async def get_all_users(self):
        return self.col.find({})

    async def delete_user(self, user_id: int) -> None:
        await self.col.delete_many(self._id_filter(int(user_id)))

    async def add_user(self, user_id: int, name: str = "User", username: str = "") -> dict[str, Any]:
        uid = int(user_id)
        clean_name = (name or "User").strip()[:80] or "User"
        clean_username = (username or "").strip()
        now = _utcnow_iso()
        today = _utc_day_key()

        existing = await self.get_user(uid)
        if existing is None:
            doc: dict[str, Any] = {
                "id": uid,
                "user_id": uid,
                "name": clean_name,
                "username": clean_username,
                "is_premium": False,
                "premium_expiry": None,
                "daily_usage": 0,
                "usage_day": today,
                "total_saves": 0,
                "is_banned": False,
                "ban_reason": None,
                "bot_blocked": False,
                "is_deleted": False,
                "blocked_reason": None,
                "encrypt_session": False,
                "session": None,
                "session_quarantined": False,
                "session_quarantine_reason": None,
                "strip_links": True,
                "strip_handles": True,
                "thumb_mode": "Default",
                "custom_thumb_path": None,
                "custom_caption": None,
                "dump_chat": None,
                "delete_words": [],
                "replace_words": {},
                "pacing_range": "10-15",
                "created_at": now,
                "last_seen_at": now,
                "profile_synced_at": now,
            }
            await self.col.insert_one(doc)
            return doc

        update_fields: dict[str, Any] = {
            "id": uid,
            "user_id": uid,
            "name": clean_name,
            "username": clean_username,
            "bot_blocked": False,
            "is_deleted": False,
            "blocked_reason": None,
            "last_seen_at": now,
            "profile_synced_at": now,
        }
        await self.col.update_one(self._id_filter(uid), {"$set": update_fields})
        updated = await self.get_user(uid)
        return updated or existing

    async def refresh_user_profile(
        self,
        user_id: int,
        *,
        name: str | None = None,
        username: str | None = None,
        clear_blocked: bool = True,
    ) -> None:
        uid = int(user_id)
        now = _utcnow_iso()
        fields: dict[str, Any] = {
            "id": uid,
            "user_id": uid,
            "last_seen_at": now,
            "profile_synced_at": now,
        }
        if name is not None:
            fields["name"] = (name.strip() or "User")[:80]
        if username is not None:
            fields["username"] = username.strip()
        if clear_blocked:
            fields["bot_blocked"] = False
            fields["is_deleted"] = False
            fields["blocked_reason"] = None

        res = await self.col.update_one({"id": uid}, {"$set": fields})
        if getattr(res, "matched_count", 0) == 0:
            res2 = await self.col.update_one({"user_id": uid}, {"$set": fields})
            if getattr(res2, "matched_count", 0) == 0:
                await self.add_user(
                    uid,
                    name=fields.get("name", "User"),
                    username=fields.get("username", ""),
                )

    async def update_user_fields(self, user_id: int, fields: dict[str, Any]) -> None:
        uid = int(user_id)
        res = await self.col.update_one({"id": uid}, {"$set": fields})
        if getattr(res, "matched_count", 0) == 0:
            res2 = await self.col.update_one({"user_id": uid}, {"$set": fields})
            if getattr(res2, "matched_count", 0) == 0:
                doc = {"id": uid, "user_id": uid, **fields}
                await self.col.update_one({"id": uid}, {"$setOnInsert": doc}, upsert=True)

    async def get_quota_state(self, user_id: int, free_limit: int = FREE_DAILY_LIMIT) -> dict[str, Any]:
        uid = int(user_id)
        today = _utc_day_key()
        doc = await self.get_user(uid) or {}

        is_premium = bool(doc.get("is_premium", False))
        expiry = doc.get("premium_expiry")
        if is_premium and expiry:
            try:
                exp_dt = datetime.datetime.fromisoformat(str(expiry).replace("Z", "+00:00"))
                if exp_dt.tzinfo is None:
                    exp_dt = exp_dt.replace(tzinfo=datetime.timezone.utc)
                if exp_dt <= datetime.datetime.now(datetime.timezone.utc):
                    is_premium = False
                    await self.update_user_fields(uid, {"is_premium": False, "premium_expiry": None})
            except Exception:
                pass

        stored_day = str(doc.get("usage_day") or "")
        used = int(doc.get("daily_usage", 0) or 0)
        if stored_day != today:
            used = 0
            await self.update_user_fields(uid, {"usage_day": today, "daily_usage": 0})

        limit_val = max(1, int(free_limit))
        remaining = 10**9 if is_premium else max(0, limit_val - used)
        return {
            "is_premium": is_premium,
            "usage_day": today,
            "used": used,
            "limit": limit_val,
            "remaining": remaining,
        }

    async def increment_daily_usage(self, user_id: int, amount: int) -> None:
        uid = int(user_id)
        inc = max(0, int(amount))
        if inc <= 0:
            return
        today = _utc_day_key()
        doc = await self.get_user(uid) or {}
        if str(doc.get("usage_day") or "") != today:
            await self.update_user_fields(uid, {"usage_day": today, "daily_usage": 0})
        await self.col.update_one(
            self._id_filter(uid),
            {"$inc": {"daily_usage": inc, "total_saves": inc}, "$set": {"usage_day": today}},
        )

    async def set_caption(self, user_id: int, caption: str) -> None:
        await self.update_user_fields(user_id, {"custom_caption": str(caption)[:1024]})

    async def get_caption(self, user_id: int) -> str | None:
        doc = await self.get_user(user_id) or {}
        val = doc.get("custom_caption")
        return str(val) if val else None

    async def del_caption(self, user_id: int) -> None:
        await self.update_user_fields(user_id, {"custom_caption": None})

    async def set_thumbnail(self, user_id: int, thumb_ref: str) -> None:
        await self.update_user_fields(user_id, {"thumb_mode": "Custom", "custom_thumb_path": str(thumb_ref)})

    async def get_thumbnail(self, user_id: int) -> str | None:
        doc = await self.get_user(user_id) or {}
        val = doc.get("custom_thumb_path")
        return str(val) if val else None

    async def del_thumbnail(self, user_id: int) -> None:
        await self.update_user_fields(user_id, {"thumb_mode": "Default", "custom_thumb_path": None})

    async def set_delete_words(self, user_id: int, words: list[str]) -> None:
        doc = await self.get_user(user_id) or {}
        existing = list(doc.get("delete_words") or [])
        for w in words:
            clean = str(w).strip()[:64]
            if clean and clean not in existing and len(existing) < 50:
                existing.append(clean)
        await self.update_user_fields(user_id, {"delete_words": existing})

    async def remove_delete_words(self, user_id: int, words: list[str]) -> None:
        doc = await self.get_user(user_id) or {}
        remove_set = {str(w).strip() for w in words}
        remaining = [w for w in (doc.get("delete_words") or []) if w not in remove_set]
        await self.update_user_fields(user_id, {"delete_words": remaining})

    async def set_replace_words(self, user_id: int, mapping: dict[str, str]) -> None:
        doc = await self.get_user(user_id) or {}
        current = dict(doc.get("replace_words") or {})
        for k, v in mapping.items():
            key = str(k).strip()[:64]
            if key and (key in current or len(current) < 50):
                current[key] = str(v).strip()[:128]
        await self.update_user_fields(user_id, {"replace_words": current})

    async def remove_replace_words(self, user_id: int, keys: list[str]) -> None:
        doc = await self.get_user(user_id) or {}
        current = dict(doc.get("replace_words") or {})
        for k in keys:
            current.pop(str(k).strip(), None)
        await self.update_user_fields(user_id, {"replace_words": current})

    async def set_dump_chat(self, user_id: int, chat_id: int | str) -> None:
        await self.update_user_fields(user_id, {"dump_chat": chat_id})

    async def clear_dump_chat(self, user_id: int) -> None:
        await self.update_user_fields(user_id, {"dump_chat": None})

    async def get_dump_chat(self, user_id: int) -> int | str | None:
        doc = await self.get_user(user_id) or {}
        return doc.get("dump_chat")

    async def add_premium(self, user_id: int, expiry_date: str | None) -> None:
        await self.update_user_fields(user_id, {"is_premium": True, "premium_expiry": expiry_date})

    async def remove_premium(self, user_id: int) -> None:
        await self.update_user_fields(user_id, {"is_premium": False, "premium_expiry": None})


db = Database(DB_URI, DB_NAME, USERS_COLLECTION)
