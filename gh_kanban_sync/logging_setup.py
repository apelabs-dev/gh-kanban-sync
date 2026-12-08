"""Structured logging: human lines on stderr, JSONL in the state directory."""

from __future__ import annotations

import json
import logging
import os
import sys
from pathlib import Path
from typing import Any

from .state import utcnow_iso

LOGGER_NAME = "gh_kanban_sync"


class _JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "ts": utcnow_iso(),
            "level": record.levelname,
            "event": getattr(record, "event", None) or record.name,
            "msg": record.getMessage(),
        }
        extra = getattr(record, "fields", None)
        if isinstance(extra, dict):
            entry.update(extra)
        if record.exc_info:
            entry["exc"] = self.formatException(record.exc_info)
        return json.dumps(entry, ensure_ascii=False, sort_keys=True)


class _HumanFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        event = getattr(record, "event", None)
        prefix = "%s " % event if event else ""
        return "%s %s%s" % (
            self.formatTime(record, "%H:%M:%S"),
            prefix,
            record.getMessage(),
        )


def setup_logging(
    state_dir: Any, *, debug: bool = False, logger_name: str = LOGGER_NAME
) -> logging.Logger:
    state_dir = Path(state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)

    logger = logging.getLogger(logger_name)
    logger.setLevel(logging.DEBUG if debug else logging.INFO)
    logger.propagate = False

    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        try:
            handler.close()
        except Exception:
            pass

    human = logging.StreamHandler(sys.stderr)
    human.setFormatter(_HumanFormatter())
    human.setLevel(logging.DEBUG if debug else logging.INFO)

    jsonl = logging.FileHandler(state_dir / "sync.log", encoding="utf-8")
    jsonl.setFormatter(_JsonFormatter())
    jsonl.setLevel(logging.DEBUG)

    logger.addHandler(human)
    logger.addHandler(jsonl)
    return logger


def debug_enabled() -> bool:
    return os.environ.get("GH_SYNC_DEBUG", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
