"""Structured logging: human-readable to console, JSON lines to logs/football_predictor.jsonl."""

from __future__ import annotations

import logging
import re
import sys
from pathlib import Path

import structlog

# Telegram puts the bot token in the URL path (api.telegram.org/bot<id>:<secret>/...).
_BOT_TOKEN = re.compile(r"bot\d+:[\w-]+")


class RedactSecrets(logging.Filter):
    """Masks Telegram bot tokens in plain-text log records (e.g. URLs in httpx errors)."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            msg = record.getMessage()
            if _BOT_TOKEN.search(msg):
                record.msg, record.args = _BOT_TOKEN.sub("bot***", msg), None
        return True


def setup_logging(log_dir: Path, level: int = logging.INFO) -> None:
    log_dir.mkdir(parents=True, exist_ok=True)

    console = logging.StreamHandler(sys.stderr)
    console.setFormatter(
        structlog.stdlib.ProcessorFormatter(processor=structlog.dev.ConsoleRenderer())
    )
    jsonfile = logging.FileHandler(log_dir / "football_predictor.jsonl")
    jsonfile.setFormatter(
        structlog.stdlib.ProcessorFormatter(processor=structlog.processors.JSONRenderer())
    )

    for handler in (console, jsonfile):
        handler.addFilter(RedactSecrets())

    root = logging.getLogger()
    root.handlers = [console, jsonfile]
    root.setLevel(level)
    # httpx logs every request URL at INFO; for Telegram that URL contains the bot token.
    for noisy in ("httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.stdlib.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        logger_factory=structlog.stdlib.LoggerFactory(),
        cache_logger_on_first_use=True,
    )


def get_logger(name: str) -> structlog.stdlib.BoundLogger:
    return structlog.get_logger(name)
