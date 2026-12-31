import asyncio
import shutil
import time
from dataclasses import dataclass
from pathlib import Path


@dataclass
class BatchSlot:
    task: asyncio.Task | None
    started_at: float


class BatchCoordinator:
    def __init__(self, max_concurrent_transfers: int = 1) -> None:
        self.io_sem = asyncio.Semaphore(max_concurrent_transfers)
        self.slots: dict[int, BatchSlot] = {}

    def sweep_stale(self, max_age_sec: float = 3600.0) -> tuple[list[int], list[int]]:
        cleared: list[int] = []
        aged: list[int] = []
        now = time.monotonic()
        for uid, slot in list(self.slots.items()):
            task = slot.task
            if task is None:
                self.slots.pop(uid, None)
                cleared.append(uid)
                continue
            if task.done():
                if not task.cancelled():
                    _ = task.exception()
                self.slots.pop(uid, None)
                cleared.append(uid)
                continue
            if (now - slot.started_at) > max_age_sec:
                aged.append(uid)
        return cleared, aged

    def register_task(self, user_id: int, task: asyncio.Task) -> None:
        self.slots[user_id] = BatchSlot(task=task, started_at=time.monotonic())

    def release_task(self, user_id: int) -> None:
        self.slots.pop(user_id, None)


def purge_orphan_downloads(downloads_dir: str = "downloads") -> int:
    root = Path(downloads_dir)
    if not root.exists():
        return 0
    removed = 0
    for child in root.iterdir():
        try:
            if child.is_dir():
                shutil.rmtree(child, ignore_errors=True)
            else:
                child.unlink(missing_ok=True)
            removed += 1
        except Exception:
            pass
    return removed
