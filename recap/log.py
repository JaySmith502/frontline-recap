"""Structured JSON logs that cannot carry transcript text, names or phone numbers.

The rule "log IDs only" is enforced by this API, not by reviewer attention:
  - `event` is a static dotted name ("webhook.duplicate"), never an f-string.
  - field values are UUID | int | float | bool | None | date | datetime | Enum, or a str
    that is ID-shaped. Any other string is replaced with "[redacted]".
  - exceptions log type and frames only, never str(exc): psycopg puts row values
    (names, phone numbers) in error detail.
tenant_id, call_id and job_id are bound with `bound(...)` and added to every line.
"""

import json
import logging
import re
import sys
import traceback
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date, datetime
from enum import Enum
from typing import Any
from uuid import UUID

Loggable = UUID | int | float | bool | None | Enum | date | datetime | str

_logger = logging.getLogger("recap")
_context: ContextVar[dict[str, str]] = ContextVar("log_context", default={})  # noqa: B039  # never mutated
# Word characters, dots, dashes, colons, slashes. No spaces (no prose), no '+' (no E.164),
# and no run of 7+ digits (no bare phone numbers).
_ID_SHAPED = re.compile(r"^[\w.:/-]{1,80}$")
_LONG_DIGITS = re.compile(r"\d{7,}")
REDACTED = "[redacted]"


class _JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        line: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created).astimezone().isoformat(),
            "level": record.levelname.lower(),
            "event": record.getMessage(),
        }
        line.update(getattr(record, "recap_fields", {}))
        return json.dumps(line, default=str)


def configure_logging(level: str = "INFO") -> None:
    """Install the JSON formatter on the root logger. Call once per process."""
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(_JsonFormatter())
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)


def safe(value: Loggable) -> object:
    if isinstance(value, str):
        return value if _ID_SHAPED.match(value) and not _LONG_DIGITS.search(value) else REDACTED
    if isinstance(value, Enum):
        return safe(value.value)
    if isinstance(value, UUID | date | datetime):
        return str(value)
    if value is None or isinstance(value, bool | int | float):
        return value
    return REDACTED


def _emit(level: int, event: str, fields: dict[str, Loggable]) -> None:
    merged = {**_context.get(), **{k: safe(v) for k, v in fields.items()}}
    _logger.log(level, event, extra={"recap_fields": merged})


def info(event: str, **fields: Loggable) -> None:
    _emit(logging.INFO, event, fields)


def warning(event: str, **fields: Loggable) -> None:
    _emit(logging.WARNING, event, fields)


def error(event: str, exc: BaseException | None = None, **fields: Loggable) -> None:
    """Logs the exception type and frame locations. Never the message or locals."""
    extra: dict[str, Loggable] = {}
    if exc is not None:
        extra["exc_type"] = type(exc).__name__
        frames = traceback.extract_tb(exc.__traceback__)
        # The innermost frames, "/"-joined so the value stays ID-shaped and is not redacted.
        extra["exc_frames"] = "/".join(
            f"{f.filename.rsplit('/', 1)[-1]}:{f.lineno}" for f in frames[-3:]
        )
    _emit(logging.ERROR, event, {**fields, **extra})


@contextmanager
def bound(**ids: UUID | str | None) -> Iterator[None]:
    """Bind tenant_id / call_id / job_id to every log line inside the block."""
    added = {k: str(safe(v)) for k, v in ids.items() if v is not None}
    token = _context.set({**_context.get(), **added})
    try:
        yield
    finally:
        _context.reset(token)
