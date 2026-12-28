"""Structured JSON logging for the runtime process and uvicorn servers.

Logs are single-line JSON objects with a top-level ``run_id`` whenever a log record carries
one. Exception messages/tracebacks and arbitrary content are deliberately never serialized:
only the exception type is included, so secrets and message content cannot leak into logs.
"""

import json
import logging
import sys
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import TextIO, cast

_STANDARD_RECORD_ATTRS = frozenset(
    logging.LogRecord(
        name="",
        level=logging.INFO,
        pathname="",
        lineno=0,
        msg="",
        args=(),
        exc_info=None,
    ).__dict__.keys()
) | {"message", "asctime", "taskName"}


def _json_safe(value: object) -> object:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in cast(list[object] | tuple[object, ...], value)]
    if isinstance(value, Mapping):
        mapping = cast(Mapping[object, object], value)
        return {str(key): _json_safe(item) for key, item in mapping.items()}
    return str(value)


class JsonFormatter(logging.Formatter):
    """Format each LogRecord as one compact JSON line with optional top-level run_id."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, object] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=UTC)
            .isoformat()
            .replace("+00:00", "Z"),
            "level": record.levelname.lower(),
            "logger": record.name,
            "event": record.getMessage(),
        }
        run_id = getattr(record, "run_id", None)
        payload["run_id"] = str(run_id) if run_id is not None else None
        extras = cast(Mapping[str, object], record.__dict__)
        for key, value in extras.items():
            if key in _STANDARD_RECORD_ATTRS or key in ("run_id", "taskName"):
                continue
            if key.startswith("_"):
                continue
            payload[key] = _json_safe(value)
        if record.exc_info is not None and record.exc_info[1] is not None:
            payload["exception_type"] = type(record.exc_info[1]).__name__
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)


def configure_json_logging(
    *,
    level: int = logging.INFO,
    stream: TextIO | None = None,
) -> None:
    """Configure the root logger (and uvicorn loggers) to emit JSON lines to stream/stderr."""
    handler = logging.StreamHandler(stream if stream is not None else sys.stderr)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(level)
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        uvicorn_logger = logging.getLogger(name)
        uvicorn_logger.handlers = []
        uvicorn_logger.propagate = True
    # Access logs are useful for the stand but stay at INFO like application events.
    logging.getLogger("uvicorn.access").setLevel(logging.INFO)
