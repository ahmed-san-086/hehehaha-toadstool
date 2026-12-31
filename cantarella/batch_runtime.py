"""Runtime coordinator, slot leases, checkpoint persistence, and throttled UI updates.

Built for 512MB Render workers:
- Bounded in-memory concurrency slots with stale lease sweeping
- Safe checkpoint callbacks so resume state survives partial batches
- `BatchProgressThrottler` driving `render_transfer_progress()` at 3.5s cadence
- Zero-exception guards so UI or DB hiccups never abort a transfer loop
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import shutil
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from pyrogram.errors import MessageNotModified
from pyrogram.types import Message

logger = logging.getLogger(__name__)

CheckpointCallback = Callable[[int, int, str], Awaitable[None] | None]


def purge_orphan_downloads(root: str = "downloads") -> int:
    """Remove leftover files/directories from previous runs at startup."""
    if not root or not os.path.isdir(root):
        return 0
    removed = 0
    try:
        entries = os.listdir(root)
    except Exception:
        return 0

    for name in entries:
        path = os.path.join(root, name)
        try:
            if os.path.isdir(path) and not os.path.islink(path):
                shutil.rmtree(path, ignore_errors=True)
            else:
                os.unlink(path)
            removed += 1
        except Exception as exc:
            logger.debug("orphan purge skipped %s: %s", path, exc)
    return removed


@dataclass
class SlotLease:
    """Active worker slot metadata."""

    user_id: int
    job_id: str
    acquired_at: float
    expires_at: float

    def remaining_sec(self, now: float | None = None) -> int:
        ts = time.monotonic() if now is None else now
        return max(0, int(self.expires_at - ts))


class BatchCoordinator:
    """Tracks active user concurrency slots and sweeps expired/stale leases."""

    def __init__(
        self,
        *,
        max_concurrent: int = 1,
        lease_ttl_sec: float = 3600.0,
    ) -> None:
        self.max_concurrent = max(1, int(max_concurrent))
        self.lease_ttl_sec = max(60.0, float(lease_ttl_sec))
        self.slots: dict[int, SlotLease] = {}

    def active_count(self) -> int:
        return len(self.slots)

    def acquire(self, user_id: int, job_id: str) -> tuple[bool, SlotLease | None, str]:
        now = time.monotonic()
        self.sweep_stale(now=now)
        uid = int(user_id)

        existing = self.slots.get(uid)
        if existing is not None:
            return False, existing, "already_active"

        if len(self.slots) >= self.max_concurrent:
            return False, None, "pool_full"

        lease = SlotLease(
            user_id=uid,
            job_id=str(job_id)[:48],
            acquired_at=now,
            expires_at=now + self.lease_ttl_sec,
        )
        self.slots[uid] = lease
        return True, lease, "acquired"

    def touch(self, user_id: int) -> SlotLease | None:
        lease = self.slots.get(int(user_id))
        if lease is None:
            return None
        now = time.monotonic()
        lease.expires_at = now + self.lease_ttl_sec
        return lease

    def release(self, user_id: int) -> None:
        self.slots.pop(int(user_id), None)

    def sweep_stale(
        self,
        now: float | None = None,
        max_age_sec: float | None = None,
    ) -> tuple[list[int], list[SlotLease]]:
        ts = time.monotonic() if now is None else now
        cleared: list[int] = []
        aged: list[SlotLease] = []
        for uid, lease in list(self.slots.items()):
            expired_by_ttl = lease.expires_at <= ts
            expired_by_age = (
                max_age_sec is not None and (ts - lease.acquired_at) >= float(max_age_sec)
            )
            if expired_by_ttl or expired_by_age:
                cleared.append(uid)
                aged.append(lease)
                self.slots.pop(uid, None)
        return cleared, aged


class BatchProgressThrottler:
    """Zero-exception, flood-safe progress updater for active transfer messages."""

    def __init__(
        self,
        status_msg: Message | None,
        *,
        user_id: int = 0,
        coordinator: BatchCoordinator | None = None,
        pace_sec: float = 3.5,
        total_items: int = 1,
        source_ref: str = "t.me/c/...",
        dest_ref: str = "DM",
        filters_summary: str = "URL:ON · @ID:ON",
        thumb_mode: str = "Default",
        caption_cap: int = 1024,
        slot_cap: int = 1,
        fail_cap: int = 200,
        retry_max: int = 3,
        lease_total_sec: int = 3600,
        resume_enabled: bool = True,
        cleanup_note: str = "downloads/ temp unlink on finish",
        on_checkpoint: CheckpointCallback | None = None,
    ) -> None:
        self.status_msg = status_msg
        self.user_id = int(user_id)
        self.coordinator = coordinator
        self.pace_sec = max(1.0, float(pace_sec))
        self.total_items = max(1, int(total_items))
        self.source_ref = source_ref
        self.dest_ref = dest_ref
        self.filters_summary = filters_summary
        self.thumb_mode = thumb_mode
        self.caption_cap = int(caption_cap)
        self.slot_cap = max(1, int(slot_cap))
        self.fail_cap = max(1, int(fail_cap))
        self.retry_max = max(1, int(retry_max))
        self.lease_total_sec = max(1, int(lease_total_sec))
        self.resume_enabled = bool(resume_enabled)
        self.cleanup_note = cleanup_note
        self.on_checkpoint = on_checkpoint

        self.started_at = time.monotonic()
        self.last_edit_at = 0.0
        self.last_digest = ""
        self._lock = asyncio.Lock()

        self.ok_count = 0
        self.skip_count = 0
        self.fail_count = 0
        self.last_ok_id: int | None = None
        self.backoff_note = "none"
        self.quarantine_state = "CLEAR"
        self.state_label = "IN-FLIGHT"

    def set_backoff(self, note: str | None) -> None:
        self.backoff_note = (note or "none")[:16]

    def set_quarantine(self, state: str | None) -> None:
        self.quarantine_state = (state or "CLEAR")[:12]

    def set_state(self, state: str | None) -> None:
        self.state_label = (state or "IN-FLIGHT")[:16]

    async def record_outcome(
        self,
        *,
        ok: bool = False,
        skipped: bool = False,
        failed: bool = False,
        msg_id: int | None = None,
        status_tag: str = "ok",
    ) -> None:
        try:
            if ok:
                self.ok_count += 1
                if msg_id is not None:
                    self.last_ok_id = int(msg_id)
                    if self.coordinator is not None and self.user_id:
                        self.coordinator.touch(self.user_id)
                    if self.on_checkpoint is not None:
                        res = self.on_checkpoint(self.user_id, int(msg_id), status_tag)
                        if asyncio.iscoroutine(res):
                            await res
            if skipped:
                self.skip_count += 1
            if failed:
                self.fail_count += 1
        except Exception as exc:
            logger.debug("checkpoint/outcome hook skipped: %s", exc)

    def _slot_metrics(
        self,
        slot_used: int | None,
        lease_left_sec: int | None,
    ) -> tuple[int, int | None]:
        if self.coordinator is None:
            return max(0, int(slot_used or 0)), lease_left_sec
        used = self.coordinator.active_count() if slot_used is None else int(slot_used)
        if lease_left_sec is None and self.user_id:
            lease = self.coordinator.slots.get(self.user_id)
            if lease is not None:
                lease_left_sec = lease.remaining_sec()
        return max(0, used), lease_left_sec

    async def push(
        self,
        *,
        done: int,
        msg_id: int,
        pct: int,
        media_kind: str = "media",
        done_bytes: int | float | None = None,
        total_bytes: int | float | None = None,
        speed_bps: float | None = None,
        slot_used: int | None = None,
        lease_left_sec: int | None = None,
        retry_cur: int = 0,
        force: bool = False,
    ) -> None:
        if not self.status_msg:
            return

        now = time.monotonic()
        pct_n = max(0, min(100, int(pct)))
        is_terminal = pct_n >= 100 or force

        if not is_terminal and (now - self.last_edit_at) < self.pace_sec:
            return

        async with self._lock:
            now = time.monotonic()
            if not is_terminal and (now - self.last_edit_at) < self.pace_sec:
                return

            try:
                from cantarella.ui_router import render_transfer_progress

                elapsed = int(max(0.0, now - self.started_at))
                slots_n, lease_left = self._slot_metrics(slot_used, lease_left_sec)
                text = render_transfer_progress(
                    done=done,
                    total=self.total_items,
                    msg_id=msg_id,
                    pct=pct_n,
                    state_label=self.state_label,
                    source_ref=self.source_ref,
                    dest_ref=self.dest_ref,
                    media_kind=media_kind,
                    done_bytes=done_bytes,
                    total_bytes=total_bytes,
                    speed_bps=speed_bps,
                    elapsed_sec=elapsed,
                    slot_used=slots_n,
                    slot_cap=self.slot_cap,
                    lease_left_sec=lease_left,
                    lease_total_sec=self.lease_total_sec,
                    last_ok_id=self.last_ok_id,
                    resume_enabled=self.resume_enabled,
                    retry_cur=retry_cur,
                    retry_max=self.retry_max,
                    ok_count=self.ok_count,
                    skip_count=self.skip_count,
                    fail_count=self.fail_count,
                    fail_cap=self.fail_cap,
                    backoff_note=self.backoff_note,
                    quarantine_state=self.quarantine_state,
                    filters_summary=self.filters_summary,
                    caption_cap=self.caption_cap,
                    thumb_mode=self.thumb_mode,
                    cleanup_note=self.cleanup_note,
                    pace_sec=self.pace_sec,
                )[:4000]
            except Exception as exc:
                logger.debug("progress render fallback: %s", exc)
                return

            digest = hashlib.blake2b(text.encode("utf-8", "ignore"), digest_size=8).hexdigest()
            if digest == self.last_digest and not force:
                return

            try:
                await self.status_msg.edit_text(text, disable_web_page_preview=True)
                self.last_edit_at = time.monotonic()
                self.last_digest = digest
            except MessageNotModified:
                self.last_edit_at = time.monotonic()
                self.last_digest = digest
            except Exception as exc:
                logger.debug("progress edit skipped: %s", exc)


async def run_batch_with_throttler(
    *,
    user_id: int,
    coordinator: BatchCoordinator,
    status_msg: Message | None,
    msg_ids: list[int],
    worker_fn: Callable[[int, int, BatchProgressThrottler], Awaitable[str]],
    source_ref: str = "t.me/c/...",
    dest_ref: str = "DM",
    filters_summary: str = "URL:ON · @ID:ON",
    thumb_mode: str = "Default",
    caption_cap: int = 1024,
    fail_cap: int = 200,
    retry_max: int = 3,
    pace_sec: float = 3.5,
    on_checkpoint: CheckpointCallback | None = None,
) -> dict[str, Any]:
    """Executes a batch under a coordinator slot lease with guaranteed cleanup."""
    job_id = f"{user_id}:{int(time.time())}"
    acquired, lease, reason = coordinator.acquire(user_id, job_id)
    if not acquired or lease is None:
        return {"status": "rejected", "reason": reason, "last_ok_id": None}

    throttler = BatchProgressThrottler(
        status_msg,
        user_id=user_id,
        coordinator=coordinator,
        pace_sec=pace_sec,
        total_items=len(msg_ids),
        source_ref=source_ref,
        dest_ref=dest_ref,
        filters_summary=filters_summary,
        thumb_mode=thumb_mode,
        caption_cap=caption_cap,
        slot_cap=coordinator.max_concurrent,
        fail_cap=fail_cap,
        retry_max=retry_max,
        lease_total_sec=int(coordinator.lease_ttl_sec),
        on_checkpoint=on_checkpoint,
    )

    last_msg_id = msg_ids[-1] if msg_ids else 0
    cancelled = False

    try:
        for idx, msg_id in enumerate(msg_ids, start=1):
            last_msg_id = msg_id
            if throttler.fail_count >= fail_cap:
                throttler.set_state("CAP-STOP")
                break

            try:
                outcome = await worker_fn(idx, msg_id, throttler)
            except asyncio.CancelledError:
                cancelled = True
                throttler.set_state("CANCELLED")
                break
            except Exception as exc:
                logger.debug("batch item %s failed: %s", msg_id, exc)
                outcome = "fail"

            if outcome == "ok":
                await throttler.record_outcome(ok=True, msg_id=msg_id)
            elif outcome == "skip":
                await throttler.record_outcome(skipped=True, msg_id=msg_id)
            else:
                await throttler.record_outcome(failed=True, msg_id=msg_id)

            await throttler.push(
                done=idx,
                msg_id=msg_id,
                pct=100,
                retry_cur=0,
                force=(idx == len(msg_ids) or cancelled),
            )
    finally:
        coordinator.release(user_id)

    final_state = (
        "CANCELLED"
        if cancelled
        else ("COMPLETE" if throttler.fail_count < fail_cap else "CAP-STOP")
    )
    throttler.set_state(final_state)
    await throttler.push(
        done=throttler.ok_count + throttler.skip_count + throttler.fail_count,
        msg_id=last_msg_id,
        pct=100,
        slot_used=coordinator.active_count(),
        lease_left_sec=0,
        force=True,
    )

    return {
        "status": final_state.lower(),
        "ok": throttler.ok_count,
        "skipped": throttler.skip_count,
        "failed": throttler.fail_count,
        "last_ok_id": throttler.last_ok_id,
    }
