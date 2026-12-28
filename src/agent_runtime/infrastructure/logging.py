"""Structured JSON logging via structlog for the runtime process, uvicorn and Alembic.

Application modules log through structlog; standard-library records (uvicorn, Alembic,
third-party libraries and tests) pass through the same structlog processor chain using
``ProcessorFormatter``. Lines are single-line JSON objects with a top-level ``run_id``
(``null`` for events outside a Run). Exception messages/tracebacks and arbitrary content are
deliberately never serialized: only the exception type is included, so secrets and message
content cannot leak into logs.
"""

import logging
import sys
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import TextIO, cast

import structlog
from structlog.stdlib import ProcessorFormatter
from structlog.typing import EventDict, Processor, WrappedLogger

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
_STRUCTLOG_RECORD_ATTRS = frozenset({"_logger", "_name"})
_ORDERED_FIELDS = ("timestamp", "level", "logger", "event", "run_id")


def _json_safe(value: object) -> object:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in cast(list[object] | tuple[object, ...], value)]
    if isinstance(value, Mapping):
        mapping = cast(Mapping[object, object], value)
        return {str(key): _json_safe(item) for key, item in mapping.items()}
    return str(value)


def _merge_foreign_extras(
    _logger: WrappedLogger, _method_name: str, event_dict: EventDict
) -> EventDict:
    """Copy safe stdlib ``extra`` fields into the event dict for non-structlog records."""
    record = event_dict.get("_record")
    if isinstance(record, logging.LogRecord) and event_dict.get("_from_structlog") is not True:
        extras = cast(Mapping[str, object], record.__dict__)
        for key, value in extras.items():
            if (
                key in _STANDARD_RECORD_ATTRS
                or key in _STRUCTLOG_RECORD_ATTRS
                or key.startswith("_")
                or key in event_dict
            ):
                continue
            event_dict[key] = _json_safe(value)
    return event_dict


def _add_timestamp(_logger: WrappedLogger, _method_name: str, event_dict: EventDict) -> EventDict:
    timestamp = datetime.now(tz=UTC).isoformat().replace("+00:00", "Z")
    event_dict["timestamp"] = timestamp
    return event_dict


def _normalize_run_id(
    _logger: WrappedLogger, _method_name: str, event_dict: EventDict
) -> EventDict:
    raw_run_id = event_dict.get("run_id")
    event_dict["run_id"] = None if raw_run_id is None else str(raw_run_id)
    return event_dict


def _exception_type_from(exc_info: object) -> str | None:
    if isinstance(exc_info, BaseException):
        return type(exc_info).__name__
    if isinstance(exc_info, tuple):
        items = cast(tuple[object, ...], exc_info)
        if items and isinstance(items[0], type):
            return items[0].__name__
        if len(items) > 1 and isinstance(items[1], BaseException):
            return type(items[1]).__name__
        return None
    if exc_info is True:
        current = sys.exc_info()[1]
        return type(current).__name__ if current is not None else None
    return None


def _exception_type_only(
    _logger: WrappedLogger, _method_name: str, event_dict: EventDict
) -> EventDict:
    """Replace exception details/tracebacks with only the exception type name."""
    exc_info = event_dict.pop("exc_info", None)
    event_dict.pop("stack_info", None)
    if exc_info:
        exception_type = _exception_type_from(exc_info)
        if exception_type is not None:
            event_dict["exception_type"] = exception_type
    return event_dict


def _order_fields(_logger: WrappedLogger, _method_name: str, event_dict: EventDict) -> EventDict:
    ordered: EventDict = {}
    for key in _ORDERED_FIELDS:
        if key in event_dict:
            ordered[key] = event_dict.pop(key)
    ordered.update(event_dict)
    return ordered


def _wrap_for_formatter(
    logger: WrappedLogger, method_name: str, event_dict: EventDict
) -> tuple[tuple[EventDict], dict[str, dict[str, object]]]:
    """Expose event fields both to ``ProcessorFormatter`` and as stdlib LogRecord extras."""
    extras: dict[str, object] = {
        key: value
        for key, value in cast(Mapping[str, object], event_dict).items()
        if key not in _STANDARD_RECORD_ATTRS
        and key not in _STRUCTLOG_RECORD_ATTRS
        and not key.startswith("_")
    }
    return (event_dict,), {
        "extra": {"_logger": logger, "_name": method_name, **extras},
    }


def _shared_processors() -> list[Processor]:
    return [
        structlog.stdlib.add_log_level,
        structlog.stdlib.add_logger_name,
        _add_timestamp,
        _normalize_run_id,
        _exception_type_only,
    ]


def _render_processors() -> Sequence[Processor]:
    return (
        ProcessorFormatter.remove_processors_meta,
        _order_fields,
        structlog.processors.JSONRenderer(ensure_ascii=False, separators=(",", ":")),
    )


class JsonFormatter(ProcessorFormatter):
    """Format structlog and stdlib LogRecords as one compact structlog JSON line."""

    def __init__(self) -> None:
        super().__init__(
            foreign_pre_chain=[_merge_foreign_extras, *_shared_processors()],
            processors=list(_render_processors()),
        )


def configure_structlog() -> None:
    """Configure structlog to route events through stdlib logging and ``JsonFormatter``."""
    structlog.configure(
        processors=[*_shared_processors(), _wrap_for_formatter],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=True,
    )


def configure_json_logging(
    *,
    level: int = logging.INFO,
    stream: TextIO | None = None,
) -> None:
    """Configure structlog and the root/uvicorn/Alembic loggers to emit JSON lines."""
    configure_structlog()
    handler = logging.StreamHandler(stream if stream is not None else sys.stderr)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(level)
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access", "alembic", "sqlalchemy.engine"):
        library_logger = logging.getLogger(name)
        library_logger.handlers = []
        library_logger.propagate = True
    # Access logs are useful for the stand but stay at INFO like application events.
    logging.getLogger("uvicorn.access").setLevel(logging.INFO)
