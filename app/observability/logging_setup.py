#!/usr/bin/env python3
#
# app/observability/logging_setup.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""Logging setup: one-line text through gillbates-logging, or JSON objects with a correlation id."""

import json
import logging
import sys
from contextvars import ContextVar
from datetime import UTC, datetime

from gillbates_logging import LineLog

correlation_id: ContextVar[str | None] = ContextVar("correlation_id", default=None)

_RESERVED = set(logging.LogRecord("", 0, "", 0, "", None, None).__dict__) | {"message", "asctime"}


class JsonFormatter(logging.Formatter):
    """One JSON object per line."""

    def format(self, record: logging.LogRecord) -> str:
        entry: dict[str, object] = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        if (cid := correlation_id.get()) is not None:
            entry["correlation_id"] = cid
        entry.update({k: v for k, v in record.__dict__.items() if k not in _RESERVED})
        if record.exc_info:
            entry["exc"] = self.formatException(record.exc_info)
        return json.dumps(entry, default=str, ensure_ascii=False)


LINE_LOG = LineLog("rct-manager")


def setup_logging(level: str = "INFO", fmt: str = "text") -> None:
    """Route logging to stdout/stderr as lines (text) or JSON objects; safe to call twice."""
    root = logging.getLogger()
    if fmt == "json":
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(JsonFormatter())
        root.handlers[:] = [handler]
    else:
        LINE_LOG.setup(level)  # a no-op after the first call, so the level is applied below
    resolved = logging.getLevelNamesMapping().get(str(level).upper(), logging.INFO)
    root.setLevel(resolved)
