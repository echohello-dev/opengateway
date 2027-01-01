"""Apply ``LOG_LEVEL`` to the Python loggers both servers share.

structlog (FastAPI and provider adapters) and the ``opengateway`` stdlib
logger (the Mojo bridge) filter at this level. The Mojo flare
``StructuredLogger`` access line is not leveled, so it is left alone.
"""

from __future__ import annotations

import logging
import sys
from typing import TextIO

import structlog

from opengateway.config import get_settings

_LEVELS: dict[str, int] = {
    "DEBUG": logging.DEBUG,
    "INFO": logging.INFO,
    "WARNING": logging.WARNING,
    "ERROR": logging.ERROR,
}

_applied: tuple[str, int] | None = None
_handler: logging.Handler | None = None

logger = logging.getLogger("opengateway.log_setup")


class _StderrHandler(logging.StreamHandler[TextIO]):
    """Write to the current ``sys.stderr``.

    Binding the stream once misses pytest's capture swap, and it would
    also miss a process that replaces ``sys.stderr`` after startup.
    """

    def __init__(self) -> None:
        super().__init__(sys.stderr)

    def emit(self, record: logging.LogRecord) -> None:
        self.stream = sys.stderr
        super().emit(record)


def resolve_log_level(level_name: str | None) -> tuple[str, int, bool]:
    """Return ``(canonical name, logging level, recognised)``.

    Blank means the default ``INFO``. Any other unrecognised value is
    reported as unrecognised and also resolves to ``INFO``.
    """
    if level_name is None or not level_name.strip():
        return "INFO", logging.INFO, True
    token = level_name.strip().upper()
    level = _LEVELS.get(token)
    if level is None:
        return "INFO", logging.INFO, False
    return token, level, True


def uvicorn_log_level(level_name: str | None = None) -> str:
    """Lowercase level name uvicorn accepts. Unknown values become ``info``."""
    canonical, _level, _recognised = resolve_log_level(level_name)
    return canonical.lower()


def configure_logging(level_name: str | None = None) -> int:
    """Filter Python logs at ``level_name``, or at ``Settings.log_level``.

    An unrecognised value falls back to ``INFO`` and is warned about once.
    Calling again with the same resolved level is a no-op.
    """
    global _applied, _handler

    if level_name is None:
        level_name = get_settings().log_level
    canonical, level, recognised = resolve_log_level(level_name)
    raw = (level_name or "").strip().lower()
    marker = canonical if recognised else f"invalid:{raw}"
    if _applied == (marker, level):
        return level

    stdlib_logger = logging.getLogger("opengateway")
    stdlib_logger.setLevel(level)
    # Own handler so bridge logs show under Mojo, where nobody configures
    # the root logger. propagate is off so uvicorn does not print them twice.
    handler = _handler
    if handler is None:
        handler = _StderrHandler()
        handler.setFormatter(logging.Formatter("%(levelname)s %(name)s %(message)s"))
        stdlib_logger.addHandler(handler)
        _handler = handler
    handler.setLevel(level)
    stdlib_logger.propagate = False

    structlog.configure(
        wrapper_class=structlog.make_filtering_bound_logger(level),
        cache_logger_on_first_use=False,
    )
    _applied = (marker, level)
    if not recognised:
        logger.warning("unrecognised LOG_LEVEL %r, using INFO", level_name)
    return level
