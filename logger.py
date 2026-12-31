"""
Logging Configuration
Owner: @urr_sanji
"""

from collections import deque
import logging
from logging.handlers import RotatingFileHandler

SHORT_LOG_FORMAT = "[%(asctime)s - %(levelname)s] - %(name)s - %(message)s"
FULL_LOG_FORMAT = "%(asctime)s - [%(levelname)s] - %(name)s - %(message)s (%(filename)s:%(lineno)d)"

LOG_BUFFER = deque(maxlen=100)
LAST_ERROR = {"text": "None", "time": "never"}


class MemoryLogHandler(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = self.format(record)
            LOG_BUFFER.append(msg)
            if record.levelno >= logging.ERROR:
                LAST_ERROR["text"] = msg[-800:]
                LAST_ERROR["time"] = getattr(record, "asctime", "recent")
        except Exception:
            pass


_formatter = logging.Formatter(SHORT_LOG_FORMAT)
_mem_handler = MemoryLogHandler()
_mem_handler.setFormatter(_formatter)

logging.basicConfig(
    level=logging.INFO,
    format=SHORT_LOG_FORMAT,
    handlers=[
        RotatingFileHandler("logs.txt", maxBytes=5 * 1024 * 1024, backupCount=3),
        logging.StreamHandler(),
        _mem_handler,
    ],
)

logging.getLogger("pyrogram").setLevel(logging.WARNING)
logging.getLogger("urllib3").setLevel(logging.WARNING)


def LOGGER(name: str) -> logging.Logger:
    return logging.getLogger(name)
