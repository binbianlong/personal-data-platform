"""Format application logs as JSON independently of their output stream."""

from __future__ import annotations

import json
import logging
import os
import sys
import traceback

PACKAGE_LOGGER = "personal_data_platform"
_MAX_CHAINED_EXCEPTIONS = 5


def _exception_type(error: BaseException) -> str:
    kind = type(error)
    if kind.__module__ == "builtins":
        return kind.__qualname__
    return f"{kind.__module__}.{kind.__qualname__}"


def _display_path(filename: str) -> str:
    """Hide installation and home directories while keeping the module location."""
    marker = f"/{PACKAGE_LOGGER}/"
    index = filename.rfind(marker)
    if index >= 0:
        return filename[index + 1 :]
    return os.path.basename(filename)


def format_exception_without_message(error: BaseException) -> str:
    """Render a Python-style traceback with only exception types and code locations.

    Exception text can carry provider responses or personal values, while logs may only
    contain codes and pseudonymous keys (docs/platform/security.md). File, line and
    function are enough to find the failing code in the deployed revision.
    """
    chain: list[BaseException] = []
    current: BaseException | None = error
    while current is not None and len(chain) < _MAX_CHAINED_EXCEPTIONS:
        if any(current is seen for seen in chain):
            break
        chain.append(current)
        current = current.__cause__ or (
            None if current.__suppress_context__ else current.__context__
        )
    lines: list[str] = []
    for index, item in enumerate(reversed(chain)):
        if index:
            inner = chain[len(chain) - index]
            lines.append(
                "\nThe above exception was the direct cause of the following exception:\n\n"
                if item.__cause__ is inner
                else "\nDuring handling of the above exception, another exception occurred:\n\n"
            )
        frames = traceback.extract_tb(item.__traceback__)
        if frames:
            lines.append("Traceback (most recent call last):\n")
            lines.extend(
                f'  File "{_display_path(frame.filename)}", line {frame.lineno}, in {frame.name}\n'
                for frame in frames
            )
        lines.append(_exception_type(item) + "\n")
    return "".join(lines).rstrip("\n")


class JSONFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "severity": record.levelname,
            "message": record.getMessage(),
            "logger": record.name,
        }
        for key in ("event", "status", "summary", "job_name"):
            if hasattr(record, key):
                payload[key] = getattr(record, key)
        if record.exc_info and record.exc_info[1] is not None:
            payload["exception"] = format_exception_without_message(record.exc_info[1])
        return json.dumps(payload, ensure_ascii=False)


def configure_logging(namespace: str = PACKAGE_LOGGER) -> None:
    """Configure one application namespace once, leaving the root logger unchanged.

    The CLI entrypoint configures the whole package; modules only create loggers.
    """
    name = os.environ.get("LOG_LEVEL", "INFO").upper()
    level = logging.getLevelNamesMapping().get(name)
    logger = logging.getLogger(namespace)
    handler = next(
        (
            item
            for item in logger.handlers
            if isinstance(item, logging.StreamHandler) and isinstance(item.formatter, JSONFormatter)
        ),
        None,
    )
    if handler is None:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(JSONFormatter())
        logger.addHandler(handler)
    else:
        handler.setStream(sys.stderr)
    logger.setLevel(logging.INFO if level is None else level)
    logger.propagate = False
    if level is None:
        raise ValueError("LOG_LEVEL must be a standard logging level")
