from __future__ import annotations

import datetime
import logging
from typing import Any

from motor.motor_asyncio import AsyncIOMotorClient

from config import DB_NAME, DB_URI, USERS_COLLECTION

logger = logging.getLogger("cantarella.db")


def _utcnow_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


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

    async def add_user(
        self,
        user_id: int,
        name: str = "User",
        username: str = "",
    ) -> dict[str, Any]:
        uid = int(user_id)
        clean_name = (name or "User").strip()[:80] or "User"
        clean_username = (username or "").strip()
        now = _utcnow_iso()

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
                "total_saves": 0,
                "is_banned": False,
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
            await self.col.update_one({"user_id": uid}, {"$set": fields})


db = Database(DB_URI, DB_NAME, USERS_COLLECTION)
