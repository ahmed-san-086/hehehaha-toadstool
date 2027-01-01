from __future__ import annotations

import datetime
import logging
import time
from typing import Any

from config import AUDIT_COLLECTION, AUDIT_TTL_DAYS, DB_NAME

logger = logging.getLogger("cantarella.db_reliability")


async def ensure_audit_ttl_index(
    db_client: Any,
    *,
    db_name: str = DB_NAME,
    collection_name: str = AUDIT_COLLECTION,
    ttl_days: int = AUDIT_TTL_DAYS,
) -> None:
    if db_client is None:
        return
    try:
        col = db_client[db_name][collection_name]
        expire_after = max(86400, int(ttl_days) * 86400)
        await col.create_index(
            "created_at",
            name="audit_created_at_ttl",
            expireAfterSeconds=expire_after,
            background=True,
        )
        await col.create_index([("actor_id", 1), ("created_at", -1)], background=True)
    except Exception as exc:
        logger.debug("Audit TTL index check skipped: %s", exc)


async def ping_db_ms(db_client: Any) -> float | None:
    """Measure MongoDB ping latency in milliseconds."""
    if db_client is None or not hasattr(db_client, "admin"):
        return None
    try:
        t0 = time.perf_counter()
        await db_client.admin.command("ping")
        return round((time.perf_counter() - t0) * 1000.0, 1)
    except Exception as exc:
        logger.debug("DB ping failed: %s", exc)
        return None


async def record_audit(
    db_client: Any,
    *,
    actor_id: int,
    action: str,
    target_id: int | str | None = None,
    detail: str = "",
    db_name: str = DB_NAME,
    collection_name: str = AUDIT_COLLECTION,
) -> None:
    """Insert an audit entry into the target database's audit collection."""
    if db_client is None:
        return
    try:
        col = db_client[db_name][collection_name]
        await col.insert_one(
            {
                "actor_id": int(actor_id),
                "action": str(action)[:64],
                "target_id": str(target_id) if target_id is not None else "",
                "detail": str(detail)[:240],
                "created_at": datetime.datetime.now(datetime.timezone.utc),
            }
        )
    except Exception as exc:
        logger.debug("Audit record skipped (%s): %s", action, exc)
