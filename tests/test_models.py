"""Model downloads and the shipped model registry."""

import hashlib
from types import SimpleNamespace

import pytest

from optari.segmentation.segmenter import load_model_registry
from optari.utils.misc import download_chunks
from tests.conftest import run_to_end

PAYLOAD = bytes(range(256)) * 400


def response(body: bytes):
    """What download_chunks reads from a requests response: chunks, close() and a url."""
    half = len(body) // 2
    return SimpleNamespace(
        iter_content=lambda chunk_size: iter([body[:half], body[half:]]),
        close=lambda: None,
        url="http://example.invalid/model.onnx",
    )


def test_download_keeps_a_file_with_the_pinned_hash_and_deletes_a_corrupted_one(
    tmp_path,
):
    pinned = hashlib.sha256(PAYLOAD).hexdigest()
    run_to_end(download_chunks(response(PAYLOAD), tmp_path / "ok.onnx", pinned))
    assert (tmp_path / "ok.onnx").read_bytes() == PAYLOAD

    corrupted = PAYLOAD[:-1] + b"x"
    with pytest.raises(ValueError, match="corrupted"):
        run_to_end(download_chunks(response(corrupted), tmp_path / "bad.onnx", pinned))
    assert [path.name for path in tmp_path.iterdir()] == ["ok.onnx"]  # no .part left


def test_every_shipped_model_has_a_download_url_and_a_pinned_hash():
    for model in load_model_registry().values():
        assert model.url and len(model.sha256) == 64, model.model_id
