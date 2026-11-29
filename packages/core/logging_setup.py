# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

# packages/core/logging_setup.py
"""Structured JSON logging with context injection.

Provides automatic correlation of run_id, step_id, step_run_id, device_id
in all log messages.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from enum import Enum
from typing import Any

from .logging_ctx import current_log_context

#: Applied to every record's arguments before they are formatted, and to its
#: payload before it is written. The worker installs one that masks the
#: executing step's secret values (apps/worker/secret_registry.py).
_payload_redactor: Callable[[Any], Any] | None = None


def set_log_redactor(redactor: Callable[[Any], Any] | None) -> None:
    """Install the hook that redacts each log record, or clear it with ``None``.

    The hook takes a value and returns it with its text redacted, keeping its
    shape: it gets each of the record's arguments before they are formatted
    into the message, then the whole payload (message, extra fields,
    exception text) before it is written.
    """
    global _payload_redactor
    _payload_redactor = redactor


_STANDARD_LOG_RECORD_FIELDS = frozenset(logging.makeLogRecord({}).__dict__) | {
    "message",
    "asctime",
}


def _normalize_log_value(value: Any) -> Any:
    """Convert custom log extras into JSON-serializable values."""

    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, dict):
        return {
            str(key): _normalize_log_value(item) for key, item in value.items() if item is not None
        }
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_normalize_log_value(item) for item in value]
    return str(value)


def _extra_payload(record: logging.LogRecord) -> dict[str, Any]:
    """Extract custom ``logger(..., extra={...})`` fields from a log record."""

    payload: dict[str, Any] = {}
    for key, value in record.__dict__.items():
        if key in _STANDARD_LOG_RECORD_FIELDS or key.startswith("_") or value is None:
            continue
        payload[key] = _normalize_log_value(value)
    return payload


class ContextInjectingJsonFormatter(logging.Formatter):
    """JSON log formatter that injects correlation context."""

    def format(self, record: logging.LogRecord) -> str:
        """Render the record as one JSON line with correlation context.

        The payload carries timestamp, level, logger name, message, and the
        run/step/device ids from :func:`current_log_context`; ``None`` values
        are dropped. Custom ``extra={...}`` fields are appended unless they
        would shadow a base key, and exception info is formatted into
        ``exc_info``.
        """
        ctx = current_log_context()
        redactor = _payload_redactor
        args = record.args
        if redactor is not None and args:
            # Before formatting, so a value is masked whatever the format
            # makes of it (%r escapes it, a precision cuts it short).
            try:
                if isinstance(args, Mapping):
                    args = {key: redactor(value) for key, value in args.items()}
                else:
                    args = tuple(redactor(value) for value in args)
            except Exception:  # noqa: BLE001 - the line is written anyway, without its text
                return _withheld(record)

        payload = {
            "ts": datetime.now(UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "msg": str(record.msg) % args if args else str(record.msg),
            "run_id": ctx.run_id,
            "step_id": ctx.step_id,
            "step_run_id": ctx.step_run_id,
            "device_id": ctx.device_id,
        }

        # Remove None values to keep logs clean
        payload = {k: v for k, v in payload.items() if v is not None}

        for key, value in _extra_payload(record).items():
            if key not in payload:
                payload[key] = value

        if record.exc_info:
            payload["exc_info"] = self.formatException(record.exc_info)

        if redactor is not None:
            try:
                payload = redactor(payload)
            except Exception:  # noqa: BLE001 - the line is written anyway, without its text
                return _withheld(record)

        return json.dumps(payload, ensure_ascii=False)


def _withheld(record: logging.LogRecord) -> str:
    """The line written for a record whose redaction failed: no text of its own."""
    return json.dumps(
        {
            "ts": datetime.now(UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "msg": "log record withheld: redacting it failed",
        }
    )


#: Loggers of the SSH libraries that log session payloads at DEBUG.
SSH_PAYLOAD_LOGGERS = ("scrapli", "netmiko", "paramiko", "asyncssh")


def setup_logging(level: str = "INFO") -> None:
    """
    Configure structured JSON logging with context injection.

    Call this once at API/worker startup.
    """
    root = logging.getLogger()
    root.setLevel(level)

    handler = logging.StreamHandler()
    handler.setFormatter(ContextInjectingJsonFormatter())
    root.handlers.clear()
    root.addHandler(handler)

    # Reduce noise from third-party libraries
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("temporalio").setLevel(logging.WARNING)
    logging.getLogger("urllib3").setLevel(logging.WARNING)

    # The SSH libraries behind the device transports log every byte a session
    # sends and receives at DEBUG: commands with their secrets, enable
    # passwords, and the token of a download link a step hands a device. A
    # platform running at DEBUG must not write those, so these loggers log at
    # INFO at the most, and no more than the configured level allows: a
    # level set on a logger is not checked again against the root's.
    ssh_level = max(logging.INFO, root.getEffectiveLevel())
    for name in SSH_PAYLOAD_LOGGERS:
        logging.getLogger(name).setLevel(ssh_level)
