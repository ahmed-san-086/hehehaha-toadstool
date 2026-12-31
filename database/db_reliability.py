import datetime as dt
import time

MAX_FAILED_IDS = 200


async def ping_db_ms(db) -> float | None:
    start = time.perf_counter()
    try:
        await db.command("ping")
        return round((time.perf_counter() - start) * 1000, 1)
    except Exception:
        return None


async def ensure_indexes(db) -> list[str]:
    warnings: list[str] = []
    users = db["users"]
    for keys, unique, label in (
        ("id", True, "users.id_unique"),
        ("is_premium", False, "users.is_premium"),
    ):
        try:
            await users.create_index(keys, unique=unique, background=True)
        except Exception as exc:
            warnings.append(f"{label}:{type(exc).__name__}")

    try:
        await db["admin_audit"].create_index("ts", expireAfterSeconds=30 * 86400, background=True)
    except Exception as exc:
        warnings.append(f"admin_audit.ttl:{type(exc).__name__}")
    return warnings


async def record_audit(
    db,
    *,
    actor_id: int,
    action: str,
    target_id: int | str | None = None,
    detail: str = "",
) -> None:
    await db["admin_audit"].insert_one({
        "actor_id": int(actor_id),
        "action": action,
        "target_id": target_id,
        "detail": str(detail)[:200],
        "ts": dt.datetime.now(dt.timezone.utc),
    })


async def save_checkpoint(
    users_col,
    user_id: int,
    *,
    chat_target: str | int,
    last_ok_msgid: int,
    failed_msgid: int | None = None,
) -> None:
    update: dict = {
        "$set": {
            "checkpoint": {
                "chat_target": str(chat_target),
                "last_ok_msgid": int(last_ok_msgid),
                "updated_at": dt.datetime.now(dt.timezone.utc),
            }
        }
    }
    if failed_msgid is not None:
        update["$push"] = {
            "failed_msg_ids": {"$each": [int(failed_msgid)], "$slice": -MAX_FAILED_IDS}
        }
    await users_col.update_one({"id": int(user_id)}, update, upsert=True)
