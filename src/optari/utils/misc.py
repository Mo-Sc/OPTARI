"""Small helpers: number parsing, ROI colours and model downloads."""

import hashlib
import logging
import math
import os
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import NamedTuple

import requests
from urllib3.exceptions import ReadTimeoutError

from optari.config import settings

logger = logging.getLogger(__name__)

DOWNLOAD_CHUNK_BYTES = 512 * 1024


class ModelDownload(NamedTuple):
    """Model weights a step needs on disk, and where to fetch them if they are not."""

    path: Path
    url: str | None
    sha256: str | None = None  # of the file at url, None skips the check


def parse_float_input(text: str) -> float | None:
    """Parse a number typed with a decimal point or comma (see ``create_number_edit``).

    None for an empty, unfinished ("-", "1e") or non-finite entry.
    """
    try:
        value = float(text.strip().replace(",", "."))
    except ValueError:
        return None
    # "nan" or "inf" as a filter bound would silently drop or keep every pixel
    return value if math.isfinite(value) else None


def roi_color_for_index(index: int) -> str:
    """Return the configured display color for a given roi index."""
    roi_colors = settings.annotation.roi_colors
    return roi_colors[int(index) % len(roi_colors)]


def open_download(url: str | None, dest_name: str) -> tuple[requests.Response, int]:
    """Open a streaming GET and return ``(response, total_size)`` without reading the
    body.

    Run as its own worker step before ``download_chunks``, so the size is known when
    the download's progress bar is created.
    """
    if not url:
        raise FileNotFoundError(f"{dest_name} not found and no download URL provided.")

    try:
        response = requests.get(
            url, stream=True, timeout=settings.general.DOWNLOAD_TIMEOUT_S
        )
    except requests.Timeout as exc:
        raise _download_timeout(dest_name, url) from exc
    response.raise_for_status()
    # broken link would otherwise be saved as the model and fail on every later run.
    if response.headers.get("content-type", "").startswith("text/html"):
        response.close()
        raise ValueError(
            f"The download link for {dest_name} returned a web page instead of "
            "the file. The link may have expired."
        )
    return response, int(response.headers.get("content-length", 0))


def _download_timeout(file_name: str, url: str) -> TimeoutError:
    timeout = settings.general.DOWNLOAD_TIMEOUT_S
    return TimeoutError(
        f"The download of {file_name} timed out after {timeout} s. Raise the download "
        f"timeout in Settings and try again, or download it from {url} and place it "
        f"in the models folder."
    )


def download_chunks(
    response: requests.Response, dest_path: Path, sha256: str | None = None
) -> Iterator[int]:
    """Stream *response* to *dest_path*, yielding the bytes written per chunk.

    Runs in a worker thread after `open_download`. Writes to a
    scratch file and only moves it into place once complete and, if *sha256* is given,
    matching it, so a cancelled, failed or corrupted download can never leave a bad
    file at the real destination.
    """
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=dest_path.parent, prefix=f"{dest_path.name}.", suffix=".part"
    )
    tmp_path = Path(tmp_name)
    digest = hashlib.sha256()
    try:
        with os.fdopen(fd, "wb") as f:
            for chunk in response.iter_content(chunk_size=DOWNLOAD_CHUNK_BYTES):
                if chunk:
                    f.write(chunk)
                    digest.update(chunk)
                    yield len(chunk)
        if sha256 is not None and digest.hexdigest() != sha256.lower():
            logger.warning(
                "sha256 of %s is %s, expected %s",
                dest_path.name,
                digest.hexdigest(),
                sha256,
            )
            raise ValueError(
                f"The downloaded {dest_path.name} is corrupted or not the expected "
                "version. Please try the download again."
            )
        tmp_path.replace(dest_path)
    except requests.ConnectionError as exc:
        # requests wraps a read timeout while streaming as a ConnectionError
        if not isinstance(exc.args and exc.args[0], ReadTimeoutError):
            raise
        raise _download_timeout(dest_path.name, response.url) from exc
    finally:
        response.close()
        tmp_path.unlink(missing_ok=True)
