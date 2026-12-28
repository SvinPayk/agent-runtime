"""Structured JSON logging contract: fields, run_id and content/secret suppression."""

import io
import json
import logging
from collections.abc import Iterator
from typing import cast

import pytest
import structlog

from agent_runtime.infrastructure.logging import (
    JsonFormatter,
    configure_json_logging,
)


@pytest.fixture
def _restore_root_logging() -> Iterator[None]:
    root = logging.getLogger()
    original_handlers = list(root.handlers)
    original_level = root.level
    try:
        yield
    finally:
        root.handlers = original_handlers
        root.setLevel(original_level)


def _json_lines(stream: io.StringIO) -> list[dict[str, object]]:
    lines = [line for line in stream.getvalue().splitlines() if line.strip()]
    return [cast(dict[str, object], json.loads(line)) for line in lines]


def test_json_formatter_emits_structured_fields_with_run_id() -> None:
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter())
    logger = logging.getLogger("agent_runtime.test.json_formatter")
    logger.handlers = [handler]
    logger.propagate = False
    logger.setLevel(logging.INFO)

    logger.info(
        "run_completed",
        extra={"run_id": "00000000-0000-4000-8000-000000000001", "steps": 2},
    )

    [entry] = _json_lines(stream)
    assert entry["event"] == "run_completed"
    assert entry["level"] == "info"
    assert entry["logger"] == "agent_runtime.test.json_formatter"
    assert entry["run_id"] == "00000000-0000-4000-8000-000000000001"
    assert entry["steps"] == 2
    assert isinstance(entry["timestamp"], str)
    assert entry["timestamp"].endswith("Z")


def test_json_formatter_excludes_exception_message_secrets_and_content() -> None:
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter())
    logger = logging.getLogger("agent_runtime.test.json_errors")
    logger.handlers = [handler]
    logger.propagate = False
    logger.setLevel(logging.ERROR)

    try:
        raise RuntimeError("secret-token=MESSAGE_CONTENT_SECRET")
    except RuntimeError:
        logger.exception(
            "run_failed_unexpected",
            extra={"run_id": "run-1", "error_type": "RuntimeError"},
        )

    [entry] = _json_lines(stream)
    assert entry["event"] == "run_failed_unexpected"
    assert entry["run_id"] == "run-1"
    assert entry["error_type"] == "RuntimeError"
    assert entry["exception_type"] == "RuntimeError"
    serialized = stream.getvalue()
    assert "MESSAGE_CONTENT_SECRET" not in serialized
    assert "secret-token" not in serialized
    assert "Traceback" not in serialized


@pytest.mark.usefixtures("_restore_root_logging")
def test_configure_json_logging_formats_root_logger_as_json() -> None:
    stream = io.StringIO()

    configure_json_logging(stream=stream, level=logging.INFO)
    logging.getLogger("agent_runtime.test.configured").info(
        "run_submitted", extra={"run_id": "run-42", "agent_id": "default"}
    )

    [entry] = _json_lines(stream)
    assert entry["event"] == "run_submitted"
    assert entry["run_id"] == "run-42"
    assert entry["agent_id"] == "default"


@pytest.mark.usefixtures("_restore_root_logging")
def test_structlog_logger_and_stdlib_libraries_emit_single_line_json() -> None:
    stream = io.StringIO()
    configure_json_logging(stream=stream, level=logging.INFO)

    structlog.get_logger("agent_runtime.test.structlog").info(
        "run_claimed", run_id="run-7", agent_id="default", resumed=True
    )
    logging.getLogger("uvicorn.error").info("uvicorn_event", extra={"run_id": "run-8"})
    logging.getLogger("alembic").info("alembic_event")

    entries = _json_lines(stream)
    assert [entry["event"] for entry in entries] == [
        "run_claimed",
        "uvicorn_event",
        "alembic_event",
    ]
    assert entries[0]["run_id"] == "run-7"
    assert entries[0]["agent_id"] == "default"
    assert entries[0]["resumed"] is True
    assert entries[1]["run_id"] == "run-8"
    assert entries[2]["run_id"] is None
    for entry in entries:
        timestamp = entry["timestamp"]
        assert isinstance(timestamp, str)
        assert timestamp.endswith("Z")


@pytest.mark.usefixtures("_restore_root_logging")
def test_structlog_exception_logs_only_exception_type() -> None:
    stream = io.StringIO()
    configure_json_logging(stream=stream, level=logging.INFO)
    logger = structlog.get_logger("agent_runtime.test.structlog_errors")

    try:
        raise RuntimeError("secret-token=STRUCTLOG_MESSAGE_CONTENT_SECRET")
    except RuntimeError:
        logger.exception("run_failed_unexpected", run_id="run-1", error_type="RuntimeError")

    [entry] = _json_lines(stream)
    assert entry["event"] == "run_failed_unexpected"
    assert entry["exception_type"] == "RuntimeError"
    assert entry["error_type"] == "RuntimeError"
    serialized = stream.getvalue()
    assert "STRUCTLOG_MESSAGE_CONTENT_SECRET" not in serialized
    assert "secret-token" not in serialized
    assert "Traceback" not in serialized
    assert "exc_info" not in entry
