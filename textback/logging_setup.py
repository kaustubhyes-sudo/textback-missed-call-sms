"""Structured (JSON-lines) logging to stderr and a size-rotated file."""

from __future__ import annotations

import json
import logging
import sys
from datetime import UTC, datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

logger = logging.getLogger("textback")
logger.addHandler(logging.NullHandler())  # silent when used as a library / in tests


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        entry: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="seconds"),
            "level": record.levelname.lower(),
            "event": record.getMessage(),
        }
        fields = getattr(record, "fields", None)
        if isinstance(fields, dict):
            entry.update(fields)
        if record.exc_info:
            entry["exception"] = self.formatException(record.exc_info)
        return json.dumps(entry, default=str)


def close_logging() -> None:
    """Close and detach non-NullHandler handlers (used cleanly on shutdown/tests)."""
    kept = []
    for handler in list(logger.handlers):
        if isinstance(handler, logging.NullHandler):
            kept.append(handler)
            continue
        try:
            handler.flush()
            handler.close()
        except Exception:
            pass
    logger.handlers = kept


def setup_logging(data_dir: Path, level: str = "INFO") -> None:
    formatter = JsonFormatter()
    logger.setLevel(level.upper())
    close_logging()
    stream = logging.StreamHandler(sys.stderr)
    stream.setFormatter(formatter)
    logger.addHandler(stream)
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        rotating = RotatingFileHandler(
            data_dir / "textback.log", maxBytes=5_000_000, backupCount=5, encoding="utf-8"
        )
        rotating.setFormatter(formatter)
        logger.addHandler(rotating)
    except OSError as exc:  # read-only filesystem etc.: keep logging to stderr
        logger.warning("file_logging_disabled", extra={"fields": {"reason": str(exc)}})


def event(level: int, name: str, **fields: Any) -> None:
    logger.log(level, name, extra={"fields": fields})
