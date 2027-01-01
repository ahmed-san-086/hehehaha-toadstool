from __future__ import annotations

import collections
import datetime
import json
import logging
import threading
import traceback
from typing import Any

DEFAULT_CAPACITY = 400


def _utcnow_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


class RingLogBuffer:
    def __init__(self, capacity: int = DEFAULT_CAPACITY) -> None:
        self.capacity = max(50, int(capacity))
        self._lock = threading.Lock()
        self._entries: collections.deque[dict[str, Any]] = collections.deque(maxlen=self.capacity)

    def append(self, entry: dict[str, Any]) -> None:
        with self._lock:
            self._entries.append(entry)

    def recent(self, *, limit: int = 50, errors_only: bool = False) -> list[dict[str, Any]]:
        capped = max(1, min(self.capacity, int(limit)))
        with self._lock:
            items = list(self._entries)
        if errors_only:
            items = [item for item in items if int(item.get("level_no", 0)) >= logging.ERROR]
        return items[-capped:]

    def export_json(self, *, limit: int = 200, errors_only: bool = False) -> bytes:
        payload = {
            "exported_at_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "capacity": self.capacity,
            "count": len(self.recent(limit=limit, errors_only=errors_only)),
            "entries": self.recent(limit=limit, errors_only=errors_only),
        }
        return json.dumps(payload, indent=2, ensure_ascii=False).encode("utf-8")


_BUFFER = RingLogBuffer(DEFAULT_CAPACITY)
_INSTALLED = False
_INSTALL_LOCK = threading.Lock()


class _MemoryLogHandler(logging.Handler):
    def __init__(self, buffer: RingLogBuffer) -> None:
        super().__init__()
        self._buffer = buffer

    def emit(self, record: logging.LogRecord) -> None:
        try:
            tb_text: str | None = None
            if record.exc_info:
                tb_text = "".join(traceback.format_exception(*record.exc_info))[-1500:]
            entry: dict[str, Any] = {
                "ts": datetime.datetime.fromtimestamp(record.created, tz=datetime.timezone.utc).strftime(
                    "%Y-%m-%d %H:%M:%S"
                ),
                "level": record.levelname,
                "level_no": int(record.levelno),
                "logger": record.name,
                "msg": self.format(record),
            }
            if tb_text:
                entry["tb"] = tb_text
            self._buffer.append(entry)
        except Exception:
            self.handleError(record)


def install_log_capture(level: int = logging.INFO, capacity: int = DEFAULT_CAPACITY) -> RingLogBuffer:
    global _INSTALLED, _BUFFER
    with _INSTALL_LOCK:
        if _BUFFER.capacity != capacity:
            _BUFFER = RingLogBuffer(capacity)
        root = logging.getLogger()
        root.setLevel(min(root.level if root.level != logging.NOTSET else level, level))
        if not _INSTALLED:
            handler = _MemoryLogHandler(_BUFFER)
            handler.setLevel(logging.DEBUG)
            handler.setFormatter(logging.Formatter("%(message)s"))
            root.addHandler(handler)
            _INSTALLED = True
    return _BUFFER


def record_lifecycle(event: str, detail: str = "", *, level: int = logging.INFO) -> None:
    msg = f"[LIFECYCLE] {event}: {detail}".strip()
    entry: dict[str, Any] = {
        "ts": _utcnow_iso(),
        "level": logging.getLevelName(level),
        "level_no": int(level),
        "logger": "cantarella.lifecycle",
        "msg": msg,
    }
    _BUFFER.append(entry)
    logging.getLogger("cantarella.lifecycle").log(level, msg)


def get_recent_logs(*, limit: int = 50, errors_only: bool = False) -> list[dict[str, Any]]:
    return _BUFFER.recent(limit=limit, errors_only=errors_only)


def export_logs_json(*, limit: int = 200, errors_only: bool = False) -> bytes:
    return _BUFFER.export_json(limit=limit, errors_only=errors_only)
