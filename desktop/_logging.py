"""Desktop-local daily logs and native crash dumps, independent of the server."""

from __future__ import annotations

import logging
import os
import time
from pathlib import Path
from typing import override

from core.utils.crash_logging import enable_crash_log
from core.utils.logging import DailyFileHandler
from desktop.settings import config_dir

logger = logging.getLogger("vbot.desktop")
DESKTOP_LOG_DIRECTORY_NAME = "logs"
_DESKTOP_LOG_HANDLER_FLAG = "_vbot_desktop_log_handler"
_DESKTOP_LOG_FORMAT = "%(asctime)s [%(vbot_level)s] %(name)s - %(message)s"
_DESKTOP_LOG_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"
# Fatal errors (a native crash, a fatal interpreter error) bypass logging; the
# fault handler writes them to this file beside the daily logs instead.
DESKTOP_CRASH_LOG_NAME = "desktop-crash.log"


class _DesktopLogFormatter(logging.Formatter):
    """Render the Desktop process with the same structured labels as vBot logs."""

    @override
    def format(self, record: logging.LogRecord) -> str:
        original_label = getattr(record, "vbot_level", None)
        record.vbot_level = "WARN" if record.levelname == "WARNING" else record.levelname
        try:
            return super().format(record)
        finally:
            if original_label is None:
                delattr(record, "vbot_level")
            else:
                record.vbot_level = original_label


class _DesktopDailyFileHandler(DailyFileHandler):
    """Retain the logger settings to restore when Desktop detaches its daily output."""

    original_logger_level = logging.NOTSET
    original_logger_propagate = True

    def open_now(self) -> None:
        """Open at Desktop startup so an unwritable log restores the original logger."""
        self.acquire()
        try:
            if self.stream is None:
                self.stream = self._open()
        finally:
            self.release()


def configure_desktop_logging(
    desktop_config_directory: Path | None = None,
) -> logging.Handler | None:
    """Attach structured per-user file logging for the standalone Desktop process."""

    vbot_logger = logging.getLogger("vbot")
    for handler in vbot_logger.handlers:
        if getattr(handler, _DESKTOP_LOG_HANDLER_FLAG, False):
            return handler
    try:
        handler = _DesktopDailyFileHandler(
            (desktop_config_directory or config_dir()) / DESKTOP_LOG_DIRECTORY_NAME
        )
    except OSError:
        return None
    setattr(handler, _DESKTOP_LOG_HANDLER_FLAG, True)
    handler.original_logger_level = vbot_logger.level
    handler.original_logger_propagate = vbot_logger.propagate
    handler.setLevel(logging.INFO)
    handler.setFormatter(
        _DesktopLogFormatter(_DESKTOP_LOG_FORMAT, datefmt=_DESKTOP_LOG_DATE_FORMAT)
    )
    vbot_logger.setLevel(logging.INFO)
    vbot_logger.propagate = False
    vbot_logger.addHandler(handler)
    try:
        handler.open_now()
    except OSError:
        close_desktop_logging(handler)
        return None
    return handler


def close_desktop_logging(handler: logging.Handler | None) -> None:
    """Detach the file handler created for this Desktop process."""

    if handler is None:
        return
    vbot_logger = logging.getLogger("vbot")
    if isinstance(handler, DailyFileHandler):
        handler.wait_for_retention()
    vbot_logger.removeHandler(handler)
    handler.close()
    original_level = getattr(handler, "original_logger_level", logging.NOTSET)
    original_propagate = getattr(handler, "original_logger_propagate", True)
    vbot_logger.setLevel(original_level)
    vbot_logger.propagate = original_propagate


def enable_desktop_crash_log(desktop_config_directory: Path | None = None) -> None:
    """Record this Desktop's fatal errors beside its daily logs."""

    path = (
        (desktop_config_directory or config_dir())
        / DESKTOP_LOG_DIRECTORY_NAME
        / DESKTOP_CRASH_LOG_NAME
    )
    started = time.strftime(_DESKTOP_LOG_DATE_FORMAT)
    header = f"{started} [INFO] vbot.desktop - Desktop process started (pid={os.getpid()})\n"
    enable_crash_log(path, header, logger=logger)
