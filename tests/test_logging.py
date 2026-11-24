"""Log records shown as napari notifications, grouped per operation."""

import logging
from pathlib import Path

import pytest

from optari.utils import logging as optari_logging
from optari.utils.logging import _NapariNotificationHandler, grouped_notifications


@pytest.fixture
def shown(monkeypatch):
    """The notifications shown, as (level, message), with a handler on a test logger."""
    shown = []
    monkeypatch.setattr(optari_logging, "_show", lambda *args: shown.append(args))
    handler = _NapariNotificationHandler(logging.WARNING, Path("session.log"))
    monkeypatch.setattr(optari_logging, "_notification_handler", handler)
    logger = logging.getLogger("optari.test_logging")
    logger.addHandler(handler)
    yield shown
    logger.removeHandler(handler)


def test_notifications_of_one_operation_are_shown_as_one(shown):
    log = logging.getLogger("optari.test_logging")
    log.warning("outside any group")
    assert shown == [(logging.WARNING, "outside any group")]

    shown.clear()
    with grouped_notifications("Scan_5.hdf5"):
        for _ in range(4):
            log.warning("ROI shape type 'Unknown' is not supported")
        log.warning("scan has no time zone")
        with grouped_notifications("inner"):  # its notes join the outer group's
            log.warning("from the inner group")
        assert not shown
    ((level, message),) = shown
    first_line, *details = message.splitlines()
    assert level == logging.WARNING
    assert first_line.startswith("Scan_5.hdf5: 6 notes")
    assert details == [
        "ROI shape type 'Unknown' is not supported (x4)",
        "scan has no time zone",
        "from the inner group",
    ]

    shown.clear()
    with grouped_notifications("Scan_6.hdf5"):
        log.warning("a note")
        log.error("could not open 'Scan_6.hdf5': boom")
    ((level, message),) = shown
    assert level == logging.ERROR  # the error leads, not "2 notes"
    assert message.splitlines()[0] == "Scan_6.hdf5: could not open 'Scan_6.hdf5': boom"
