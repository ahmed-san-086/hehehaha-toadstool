from __future__ import annotations

import asyncio
import dataclasses
import logging
import random
import time
from typing import Any

logger = logging.getLogger("cantarella.batch_runtime")

DEFAULT_PACING_KEY = "10-15"

PACING_PRESETS: dict[str, tuple[float, float]] = {
    "5-8": (5.0, 8.0),
    "10-15": (10.0, 15.0),
    "15-25": (15.0, 25.0),
    "25-40": (25.0, 40.0),
}

PACING_LABELS: dict[str, str] = {
    "5-8": "Fast (5-8s)",
    "10-15": "Balanced (10-15s)",
    "15-25": "Safe (15-25s)",
    "25-40": "Stealth (25-40s)",
}


def normalize_pacing_key(raw: Any) -> str:
    key = str(raw or DEFAULT_PACING_KEY).strip()
    if key in PACING_PRESETS:
        return key
    return DEFAULT_PACING_KEY


def pacing_label(key: str | None) -> str:
    norm = normalize_pacing_key(key)
    return PACING_LABELS[norm]


async def wait_random_pacing(pacing_key: str | None) -> float:
    low, high = PACING_PRESETS[normalize_pacing_key(pacing_key)]
    delay = round(random.uniform(low, high), 2)
    await asyncio.sleep(delay)
    return delay


@dataclasses.dataclass
class BatchSlot:
    user_id: int
    label: str
    acquired_at: float
    last_heartbeat: float
    expires_at: float
    done_items: int = 0
    total_items: int = 0
    last_ok_id: int | None = None
    last_pacing_delay: float = 0.0
    task: asyncio.Task[Any] | None = None


class BatchCoordinator:
    """Bounded slot and lease coordinator tailored for Render 512MB workers."""

    def __init__(
        self,
        *,
        max_concurrent: int = 1,
        lease_ttl_sec: float = 3600.0,
        io_concurrency: int = 1,
        min_progress_interval_sec: float = 3.5,
    ) -> None:
        self.max_concurrent = max(1, int(max_concurrent))
        self.lease_ttl_sec = max(60.0, float(lease_ttl_sec))
        self.min_progress_interval_sec = max(0.5, float(min_progress_interval_sec))
        self.io_semaphore = asyncio.Semaphore(max(1, int(io_concurrency)))
        self.slots: dict[int, BatchSlot] = {}
        self._last_progress_mono: dict[tuple[int, int], float] = {}

    def sweep_stale(self) -> tuple[list[int], list[int]]:
        now = time.monotonic()
        expired: list[int] = []
        finished: list[int] = []

        for uid, slot in list(self.slots.items()):
            task_done = slot.task is not None and slot.task.done()
            if task_done:
                finished.append(uid)
                self.slots.pop(uid, None)
                continue
            if now >= slot.expires_at:
                expired.append(uid)
                self.slots.pop(uid, None)

        if expired or finished:
            logger.info(
                "Swept batch slots: expired=%s finished=%s active=%s",
                expired,
                finished,
                len(self.slots),
            )
        return expired, finished

    def acquire(
        self,
        user_id: int,
        *,
        label: str = "batch",
        task: asyncio.Task[Any] | None = None,
    ) -> bool:
        uid = int(user_id)
        self.sweep_stale()

        existing = self.slots.get(uid)
        if existing is not None:
            if existing.task is None or existing.task.done():
                self.slots.pop(uid, None)
            else:
                return False

        if len(self.slots) >= self.max_concurrent:
            return False

        now = time.monotonic()
        self.slots[uid] = BatchSlot(
            user_id=uid,
            label=str(label or "batch")[:32],
            acquired_at=now,
            last_heartbeat=now,
            expires_at=now + self.lease_ttl_sec,
            task=task,
        )
        return True

    def register_task(self, user_id: int, task: asyncio.Task[Any] | None) -> None:
        slot = self.slots.get(int(user_id))
        if slot is not None and task is not None:
            slot.task = task

    def heartbeat(
        self,
        user_id: int,
        *,
        done_items: int | None = None,
        total_items: int | None = None,
        last_ok_id: int | None = None,
        last_pacing_delay: float | None = None,
    ) -> None:
        slot = self.slots.get(int(user_id))
        if slot is None:
            return
        now = time.monotonic()
        slot.last_heartbeat = now
        slot.expires_at = now + self.lease_ttl_sec
        if done_items is not None:
            slot.done_items = max(0, int(done_items))
        if total_items is not None:
            slot.total_items = max(0, int(total_items))
        if last_ok_id is not None:
            slot.last_ok_id = int(last_ok_id)
        if last_pacing_delay is not None:
            slot.last_pacing_delay = float(last_pacing_delay)

    def release(self, user_id: int) -> None:
        uid = int(user_id)
        self.slots.pop(uid, None)
        stale_keys = [k for k in self._last_progress_mono if k[0] == uid]
        for k in stale_keys:
            self._last_progress_mono.pop(k, None)

    def should_emit_progress(self, user_id: int, msg_id: int, *, force: bool = False) -> bool:
        key = (int(user_id), int(msg_id))
        now = time.monotonic()
        prev = self._last_progress_mono.get(key, 0.0)
        if force or (now - prev) >= self.min_progress_interval_sec:
            self._last_progress_mono[key] = now
            return True
        return False

    def snapshot(self) -> dict[str, Any]:
        self.sweep_stale()
        now = time.monotonic()
        active = []
        for uid, slot in self.slots.items():
            active.append(
                {
                    "user_id": uid,
                    "label": slot.label,
                    "done_items": slot.done_items,
                    "total_items": slot.total_items,
                    "last_ok_id": slot.last_ok_id,
                    "lease_left_sec": max(0, int(slot.expires_at - now)),
                    "elapsed_sec": max(0, int(now - slot.acquired_at)),
                }
            )
        return {
            "active_count": len(self.slots),
            "max_concurrent": self.max_concurrent,
            "active_slots": active,
        }
