from __future__ import annotations

import json
import logging
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

logger = logging.getLogger("cantarella.keep_alive")

_SERVER_LOCK = threading.Lock()
_SERVER: ThreadingHTTPServer | None = None
_THREAD: threading.Thread | None = None
_STARTED_AT_MONO: float | None = None


def _bind_port() -> int:
    raw = (os.environ.get("PORT") or "10000").strip()
    try:
        port = int(raw)
        return port if 1 <= port <= 65535 else 10000
    except ValueError:
        return 10000


def _uptime_sec() -> int:
    if _STARTED_AT_MONO is None:
        return 0
    return max(0, int(time.monotonic() - _STARTED_AT_MONO))


class _HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        path = (self.path or "/").split("?", 1)[0]
        if path in ("/", "/health", "/healthz"):
            payload: dict[str, Any] = {
                "status": "ok",
                "service": "cantarella",
                "uptime_sec": _uptime_sec(),
            }
            body = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            try:
                self.wfile.write(body)
            except OSError:
                pass
            return

        body = b'{"error":"not_found"}'
        self.send_response(404)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except OSError:
            pass

    def do_HEAD(self) -> None:
        path = (self.path or "/").split("?", 1)[0]
        code = 200 if path in ("/", "/health", "/healthz") else 404
        self.send_response(code)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def log_message(self, format: str, *args: object) -> None:
        return


def start_keep_alive() -> ThreadingHTTPServer | None:
    global _SERVER, _THREAD, _STARTED_AT_MONO
    with _SERVER_LOCK:
        if _SERVER is not None and _THREAD is not None and _THREAD.is_alive():
            return _SERVER
        port = _bind_port()
        try:
            server = ThreadingHTTPServer(("0.0.0.0", port), _HealthHandler)
            server.daemon_threads = True
        except OSError as exc:
            logger.warning("Keep-alive bind failed on 0.0.0.0:%s: %s", port, exc)
            return None

        _STARTED_AT_MONO = time.monotonic()
        thread = threading.Thread(
            target=server.serve_forever,
            name="render-keep-alive",
            daemon=True,
        )
        thread.start()
        _SERVER = server
        _THREAD = thread
        logger.info("Keep-alive listening on 0.0.0.0:%s", port)
        return server


def stop_keep_alive() -> None:
    global _SERVER, _THREAD, _STARTED_AT_MONO
    with _SERVER_LOCK:
        server = _SERVER
        _SERVER = None
        _THREAD = None
        _STARTED_AT_MONO = None
    if server is not None:
        try:
            server.shutdown()
            server.server_close()
        except OSError:
            pass
