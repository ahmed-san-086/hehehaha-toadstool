from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)


@dataclass
class BatchSlot:
    user_id: int
    label: str
    acquired_at: float
    expires_at: float
    task_id: int | None = None
    last_heartbeat: float = field(default_factory=time.monotonic)
    done_items: int = 0
    total_items: int = 0
    last_ok_id: int | None = None


class BatchProgressThrottler:
    """Rate-limits Telegram edit calls so Render workers stay below FloodWait."""

    def __init__(self, min_interval_sec: float = 3.5) -> None:
        self.min_interval_sec = max(0.5, float(min_interval_sec))
        self._last_sent: dict[tuple[int, int], float] = {}
        self._last_digest: dict[tuple[int, int], str] = {}

    def should_send(self, chat_id: int, message_id: int, payload: str, *, force: bool = False) -> bool:
        try:
            key = (int(chat_id), int(message_id))
            now = time.monotonic()
            digest = hashlib.blake2b(payload.encode("utf-8", "ignore"), digest_size=8).hexdigest()

            if not force and self._last_digest.get(key) == digest:
                return False

            prev_ts = self._last_sent.get(key, 0.0)
            if not force and (now - prev_ts) < self.min_interval_sec:
                return False

            self._last_sent[key] = now
            self._last_digest[key] = digest

            if len(self._last_sent) > 2048:
                cutoff = now - 600.0
                stale_keys = [k for k, ts in self._last_sent.items() if ts < cutoff]
                for k in stale_keys[:512]:
                    self._last_sent.pop(k, None)
                    self._last_digest.pop(k, None)
            return True
        except Exception:
            return True


class BatchCoordinator:
    """Coordinates active batch slots, I/O semaphores, and stale-lease sweeps."""

    def __init__(
        self,
        max_concurrent: int = 1,
        lease_ttl_sec: float = 3600.0,
        io_concurrency: int = 1,
    ) -> None:
        self.max_concurrent = max(1, int(max_concurrent))
        self.lease_ttl_sec = max(60.0, float(lease_ttl_sec))
        self.slots: dict[int, BatchSlot] = {}
        self.io_sem = asyncio.Semaphore(max(1, int(io_concurrency)))
        self.throttler = BatchProgressThrottler(min_interval_sec=3.5)

    def acquire(
        self,
        user_id: int,
        label: str = "batch",
        *,
        ttl_sec: float | None = None,
        task: asyncio.Task[Any] | None = None,
    ) -> bool:
        try:
            uid = int(user_id)
            self.sweep_stale()
            existing = self.slots.get(uid)
            if existing is not None:
                if existing.task_id is None or time.monotonic() >= existing.expires_at:
                    self.slots.pop(uid, None)
                else:
                    return False

            if len(self.slots) >= self.max_concurrent:
                return False

            now = time.monotonic()
            ttl = self.lease_ttl_sec if ttl_sec is None else max(30.0, float(ttl_sec))
            self.slots[uid] = BatchSlot(
                user_id=uid,
                label=str(label or "batch")[:64],
                acquired_at=now,
                expires_at=now + ttl,
                task_id=id(task) if task is not None else None,
                last_heartbeat=now,
            )
            return True
        except Exception as exc:
            logger.debug("BatchCoordinator.acquire fallback: %s", exc)
            return False

    def register_task(self, user_id: int, task: asyncio.Task[Any] | None) -> bool:
        try:
            uid = int(user_id)
            label = f"task:{id(task)}" if task is not None else "task"
            slot = self.slots.get(uid)
            if slot is not None:
                slot.task_id = id(task) if task is not None else None
                slot.last_heartbeat = time.monotonic()
                return True
            return self.acquire(uid, label=label, task=task)
        except Exception:
            return False

    def heartbeat(
        self,
        user_id: int,
        *,
        done_items: int | None = None,
        total_items: int | None = None,
        last_ok_id: int | None = None,
        extend_ttl_sec: float | None = None,
    ) -> None:
        try:
            uid = int(user_id)
            slot = self.slots.get(uid)
            if slot is None:
                return
            now = time.monotonic()
            slot.last_heartbeat = now
            if done_items is not None:
                slot.done_items = max(0, int(done_items))
            if total_items is not None:
                slot.total_items = max(0, int(total_items))
            if last_ok_id is not None:
                slot.last_ok_id = int(last_ok_id)
            ttl = self.lease_ttl_sec if extend_ttl_sec is None else max(30.0, float(extend_ttl_sec))
            slot.expires_at = max(slot.expires_at, now + ttl)
        except Exception:
            pass

    def release(self, user_id: int) -> bool:
        try:
            return self.slots.pop(int(user_id), None) is not None
        except Exception:
            return False

    def release_task(self, user_id: int) -> bool:
        return self.release(user_id)

    def lease_remaining_sec(self, user_id: int) -> int:
        try:
            slot = self.slots.get(int(user_id))
            if slot is None:
                return 0
            return max(0, int(slot.expires_at - time.monotonic()))
        except Exception:
            return 0

    def sweep_stale(self) -> tuple[list[int], list[int]]:
        cleared: list[int] = []
        aged: list[int] = []
        try:
            now = time.monotonic()
            for uid, slot in list(self.slots.items()):
                if now >= slot.expires_at:
                    cleared.append(uid)
                    self.slots.pop(uid, None)
                elif (now - slot.last_heartbeat) > 900.0:
                    aged.append(uid)
        except Exception as exc:
            logger.debug("BatchCoordinator.sweep_stale fallback: %s", exc)
        return cleared, aged

    def snapshot(self) -> dict[str, Any]:
        try:
            cleared, aged = self.sweep_stale()
            now = time.monotonic()
            active = [
                {
                    "user_id": s.user_id,
                    "label": s.label,
                    "age_sec": max(0, int(now - s.acquired_at)),
                    "lease_left_sec": max(0, int(s.expires_at - now)),
                    "done_items": s.done_items,
                    "total_items": s.total_items,
                    "last_ok_id": s.last_ok_id,
                }
                for s in self.slots.values()
            ]
            return {
                "used": len(self.slots),
                "capacity": self.max_concurrent,
                "stale_cleared": cleared,
                "aged_user_ids": aged,
                "active": active,
            }
        except Exception:
            return {
                "used": 0,
                "capacity": self.max_concurrent,
                "stale_cleared": [],
                "aged_user_ids": [],
                "active": [],
            }
