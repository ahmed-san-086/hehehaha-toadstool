from __future__ import annotations

import datetime
import logging
import time
from typing import Any

logger = logging.getLogger(__name__)

AUDIT_RETENTION_DAYS = 30
AUDIT_RETENTION_SEC = AUDIT_RETENTION_DAYS * 24 * 60 * 60


def _utcnow() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def _resolve_db(db_or_client: Any) -> Any:
    if db_or_client is None:
        return None
    if hasattr(db_or_client, "command"):
        return db_or_client
    inner = getattr(db_or_client, "db", None)
    if inner is not None and hasattr(inner, "command"):
        return inner
    client = getattr(db_or_client, "client", None)
    db_name = getattr(db_or_client, "db_name", None) or getattr(db_or_client, "name", None)
    if client is not None and db_name and hasattr(client, "__getitem__"):
        try:
            return client[db_name]
        except Exception:
            pass
    return db_or_client


async def ping_db_ms(db_or_client: Any) -> float | None:
    target = _resolve_db(db_or_client)
    if target is None or not hasattr(target, "command"):
        return None
    try:
        t0 = time.perf_counter()
        await target.command("ping")
        return round((time.perf_counter() - t0) * 1000.0, 1)
    except Exception as exc:
        logger.debug("ping_db_ms failed: %s", exc)
        return None


async def ensure_audit_indexes(db_or_client: Any, collection_name: str = "audit_logs") -> bool:
    target = _resolve_db(db_or_client)
    if target is None or not hasattr(target, "__getitem__"):
        return False
    try:
        col = target[collection_name]
        await col.create_index("created_at", expireAfterSeconds=AUDIT_RETENTION_SEC)
        await col.create_index([("actor_id", 1), ("created_at", -1)])
        return True
    except Exception as exc:
        logger.debug("ensure_audit_indexes fallback: %s", exc)
        return False


async def record_audit(
    db_or_client: Any,
    *,
    actor_id: int | str,
    action: str,
    target_id: int | str | None = None,
    detail: str = "",
    collection_name: str = "audit_logs",
) -> bool:
    target = _resolve_db(db_or_client)
    if target is None or not hasattr(target, "__getitem__"):
        return False
    try:
        col = target[collection_name]
        now = _utcnow()
        cutoff = now - datetime.timedelta(days=AUDIT_RETENTION_DAYS)
        doc = {
            "actor_id": int(actor_id) if str(actor_id).lstrip("-").isdigit() else str(actor_id),
            "action": str(action or "event")[:64],
            "target_id": (
                int(target_id)
                if target_id is not None and str(target_id).lstrip("-").isdigit()
                else (str(target_id) if target_id is not None else None)
            ),
            "detail": str(detail or "")[:400],
            "created_at": now,
            "created_at_utc": now.isoformat(),
        }
        await col.insert_one(doc)
        try:
            await col.delete_many({"created_at": {"$lt": cutoff}})
        except Exception:
            pass
        return True
    except Exception as exc:
        logger.debug("record_audit fallback: %s", exc)
        return False


async def get_recent_audits(
    db_or_client: Any,
    *,
    limit: int = 10,
    collection_name: str = "audit_logs",
) -> list[dict[str, Any]]:
    target = _resolve_db(db_or_client)
    if target is None or not hasattr(target, "__getitem__"):
        return []
    try:
        col = target[collection_name]
        rows = [doc async for doc in col.find().sort("created_at", -1).limit(max(1, int(limit)))]
        return rows
    except Exception as exc:
        logger.debug("get_recent_audits fallback: %s", exc)
        return []
