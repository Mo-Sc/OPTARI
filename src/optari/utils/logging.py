"""Logging to the console, a log file per session and napari notifications."""

from __future__ import annotations

import logging
import os
import threading
from collections import Counter
from contextlib import contextmanager
from pathlib import Path

from napari.utils.notifications import (
    ErrorNotification,
    notification_manager,
    show_error,
    show_info,
    show_warning,
)

from optari.config import settings
from optari.utils.setup import get_user_logs_dir, new_session_file

FILE_FORMAT = "%(asctime)s %(levelname)s %(threadName)s %(name)s: %(message)s"


class _NapariNotificationHandler(logging.Handler):
    """Show optari log records as napari notifications, with the traceback left to the
    log file.

    Inside ``grouped_notifications`` the records are collected and shown as one.
    """

    def __init__(self, level: int | str, log_file: Path) -> None:
        super().__init__(level)
        self.log_file = log_file
        self._groups: list[list[tuple[int, str]]] = []

    def emit(self, record: logging.LogRecord) -> None:
        # notifications create Qt widgets, which only the main thread may do
        if threading.current_thread() is not threading.main_thread():
            return
        try:
            message = record.getMessage()
            if record.exc_info:
                message += f"\nDetails in {self.log_file}"
            if self._groups:
                self._groups[-1].append((record.levelno, message))
            else:
                _show(record.levelno, message)
        except Exception:
            self.handleError(record)

    def begin_group(self) -> None:
        self._groups.append([])

    def end_group(self, subject: str) -> None:
        """Show what the innermost group collected as one notification. A group inside
        another hands its records to it instead.
        """
        records = self._groups.pop()
        if self._groups:
            self._groups[-1].extend(records)
        elif records:
            _show(*_summary(subject, records))


def _show(level: int, message: str) -> None:
    if level >= logging.ERROR:
        show_error(message)
    elif level >= logging.WARNING:
        show_warning(message)
    else:
        show_info(message)


def _summary(subject: str, records: list[tuple[int, str]]) -> tuple[int, str]:
    """One notification for *records*: its level, and a first line that says what
    happened, then every distinct message with its count. napari shows only the first
    line until the notification is double-clicked.
    """
    level = max(level for level, _ in records)
    counts = Counter(message for _, message in records)
    if len(records) == 1:
        return level, records[0][1]
    lines = [f"{m} (x{n})" if n > 1 else m for m, n in counts.items()]
    if level >= logging.ERROR:
        worst = next(m for lvl, m in records if lvl == level)
        head = f"{subject}: {worst.splitlines()[0]}"
    elif len(counts) == 1:
        return level, f"{subject}: {lines[0]}"
    else:
        head = f"{subject}: {len(records)} notes (double-click to read them)"
    return level, "\n".join([head, *lines])


_notification_handler: _NapariNotificationHandler | None = None


@contextmanager
def grouped_notifications(subject: str):
    """Show the notifications raised in the block as one, named after *subject*.

    Loading a scan can log a dozen warnings. As separate popups they pile up faster
    than napari dismisses them. Here they become one popup, with repeats counted.
    Everything is still logged in full. Without the GUI logging (tests, scripts) the
    block runs unchanged.
    """
    handler = _notification_handler
    if handler is None:
        yield
        return
    handler.begin_group()
    try:
        yield
    finally:
        handler.end_group(subject)


def _log_napari_error(notification) -> None:
    """Log exceptions from napari callbacks, which otherwise only reach its popup."""
    if isinstance(notification, ErrorNotification):
        exception = notification.exception
        logging.getLogger("napari").error(
            "uncaught exception",
            exc_info=(type(exception), exception, exception.__traceback__),
        )


def configure_logging() -> Path:
    """Configure the console, the session log file and napari notifications.

    Returns the log file.

    The ``optari`` logger runs at ``OPTARI_LOG_LEVEL`` (default: config ``LOG_LEVEL``)
    and propagates to the root handlers, while other packages (napari, PATATO, ...) only
    log warnings and above. ``optari`` records at ``OPTARI_GUI_LOG_LEVEL`` (default:
    config ``GUI_LOG_LEVEL``) and above also show up as napari notifications.
    """
    log_file = new_session_file(get_user_logs_dir(), "optari", ".log")

    console = logging.StreamHandler()
    console.setFormatter(logging.Formatter("%(levelname)s:%(name)s:%(message)s"))
    session_file = logging.FileHandler(log_file, encoding="utf-8")
    session_file.setFormatter(logging.Formatter(FILE_FORMAT))

    root = logging.getLogger()
    root.setLevel(logging.WARNING)
    root.addHandler(console)
    root.addHandler(session_file)

    # hide a harmless vispy warning about QThreadStorage during shutdown on windows
    # binaries
    logging.getLogger("vispy").addFilter(
        lambda r: "QThreadStorage" not in r.getMessage()
    )

    # setLevel raises on an unknown level name, which catches typos in config.json
    optari_logger = logging.getLogger("optari")
    optari_logger.setLevel(
        os.getenv("OPTARI_LOG_LEVEL", settings.general.LOG_LEVEL).upper()
    )
    gui_level = os.getenv(
        "OPTARI_GUI_LOG_LEVEL", settings.general.GUI_LOG_LEVEL
    ).upper()
    global _notification_handler
    _notification_handler = _NapariNotificationHandler(gui_level, log_file)
    optari_logger.addHandler(_notification_handler)

    notification_manager.notification_ready.connect(_log_napari_error)
    return log_file


@contextmanager
def run_log_file(destination: Path, level: int = logging.INFO):
    """Also write the ``optari`` log to *destination* for the duration of the block.

    Used by long unattended runs, where the console log is not where the user will
    look afterwards. The handler is always removed again, so a failed run cannot
    leave the file handle attached for the rest of the session.
    """
    handler = logging.FileHandler(destination, encoding="utf-8")
    handler.setLevel(level)
    handler.setFormatter(logging.Formatter(FILE_FORMAT))
    optari_logger = logging.getLogger("optari")
    optari_logger.addHandler(handler)
    try:
        yield destination
    finally:
        optari_logger.removeHandler(handler)
        handler.close()
