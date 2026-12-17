"""Finding scans on disk, turning them into napari layers and picking the analysis frame."""

import logging
from types import SimpleNamespace
from unittest.mock import MagicMock

import h5py
import numpy as np
import pytest
from napari.components import ViewerModel
from patato.io.attribute_tags import HDF5Tags, IPASCTags

from optari.controllers.base import TaskControllerBase
from optari.io.discovery import (
    discover_scans,
    discover_studies,
    scan_key,
    scan_sort_key,
    scan_type,
)
from optari.patato_bridge import (
    build_napari_layers,
    display_data_from_patato_obj,
    fov_from_objects,
    layer_contrast,
    scale_from_patato_obj,
)
from optari.utils.motion import spectral_motion_scores
from tests.conftest import HDF5_SCAN, ITHERA_SCAN, STUDY_DIR, needs_study


@needs_study
def test_discover_studies_finds_both_scans(tmp_path):
    # The test data folder holds other studies too, Study_19 is the one checked here.
    studies = discover_studies(STUDY_DIR.parent)
    assert STUDY_DIR in studies
    scans = studies[STUDY_DIR]
    assert list(scans) == [ITHERA_SCAN, HDF5_SCAN]
    assert [(info.kind, info.internal_name) for info in scans.values()] == [
        ("ithera", "DEMO_SCAN_2"),
        ("hdf5", "DEMO_SCAN_3"),
    ]

    # Numeric ordering, not lexical: Scan_10 comes after Scan_2.
    keys = sorted(
        [tmp_path / "Scan_10.hdf5", tmp_path / "Scan_2", tmp_path / "other"],
        key=scan_sort_key,
    )
    assert [scan_key(k) for k in keys] == [
        "Scan_2",
        "Scan_10",
        "other",
    ]

    # Format detection looks inside the file, not at the name.
    (tmp_path / "Scan_1").mkdir()
    (tmp_path / "Scan_1" / "Scan_1.msot").touch()
    for name, group in [
        ("patato.hdf5", HDF5Tags.RAW_DATA),
        ("ipasc.hdf5", IPASCTags.BINARY_DATA),
        ("empty.hdf5", None),
    ]:
        with h5py.File(tmp_path / name, "w") as file:
            if group:
                file.create_group(group)
    assert scan_type(tmp_path / "Scan_1") == "ithera"
    assert scan_type(tmp_path / "patato.hdf5") == "hdf5"
    assert scan_type(tmp_path / "ipasc.hdf5") == "ipasc"
    assert scan_type(tmp_path / "empty.hdf5") is None


@needs_study
def test_build_layers_from_hdf5_scan(hdf5_scan, vendor_recon):
    layers, objects = build_napari_layers(hdf5_scan, str(HDF5_SCAN), None)
    (us, us_kw), (recon, recon_kw) = layers

    assert us_kw["name"] == "US" and us.shape == (26, 13, 210, 210)
    assert us_kw["scale"] == pytest.approx((1, 40 / 210, 40 / 210), rel=1e-6)
    assert us_kw["metadata"]["type"] == "us"

    assert recon_kw["name"] == "Recon: iThera BP-40mm(res:100μm)_0" and recon.shape == (
        26,
        13,
        400,
        400,
    )
    assert recon_kw["scale"] == pytest.approx((1, 0.1, 0.1))
    meta = recon_kw["metadata"]
    assert meta["type"] == "pa" and meta["pa_kind"] == "recon"
    assert meta["wavelengths"] == [
        700,
        730,
        760,
        800,
        850,
        910,
        930,
        950,
        980,
        1030,
        1080,
        1100,
        1210,
    ]
    assert meta["frames"] == list(range(26)) and meta["timestamps"].shape == (
        26,
        13,
    )

    # Display data is the PATATO array flipped so depth increases downwards.
    np.testing.assert_array_equal(
        recon[3, 2], np.flipud(np.asarray(vendor_recon.da[3, 2, :, 0, :]))
    )
    assert fov_from_objects(objects) == pytest.approx((0.04, 0.04), rel=1e-6)


@needs_study
def test_ithera_scan_builds_the_same_layer_structure(ithera_scan, hdf5_scan):
    def structure(layers):
        return [
            (
                data.shape,
                kw["name"],
                tuple(kw["scale"]),
                sorted(kw["metadata"]),
            )
            for data, kw in layers
        ]

    assert structure(
        build_napari_layers(ithera_scan, str(ITHERA_SCAN), None)[0]
    ) == structure(build_napari_layers(hdf5_scan, str(HDF5_SCAN), None)[0])
    assert ithera_scan.get_scan_name() == "DEMO_SCAN_2"


@needs_study
def test_motion_frame_selection(hdf5_scan, ithera_scan):
    rng = np.random.default_rng(0)
    us = rng.normal(size=(5, 3, 64, 64))
    # all wavelengths of frame 2 see one image: nothing to compare
    us[2] = us[2, 0]
    scores = spectral_motion_scores(us, mask_transducer=0)
    assert np.isnan(scores).tolist() == [False, False, True, False, False]

    # Regression values for the shipped test scans.
    def lowest_motion_frame(scan):
        return int(
            np.argmin(
                spectral_motion_scores(
                    display_data_from_patato_obj(scan.get_ultrasound()),
                    60,  # TRANSDUCER_MASK_MM at these scans' 0.19 mm/px
                )
            )
        )

    assert lowest_motion_frame(hdf5_scan) == 15
    assert lowest_motion_frame(ithera_scan) == 24


def test_ultrasound_fov_stored_as_start_end_arrays():
    """PATATO HDF5 ultrasound stores its FOV as (start, end) arrays, which crashed
    loading."""
    us = SimpleNamespace(
        fov=(np.array([-0.02, 0.02]), np.array([-0.02, 0.02])), shape_2d=(210, 210)
    )
    assert fov_from_objects({"US": us}) == pytest.approx((0.04, 0.04))
    assert scale_from_patato_obj(us, (1, 9, 9)) == pytest.approx(
        (1, 0.04 / 0.21, 0.04 / 0.21)
    )


def test_damaged_scan_files_are_listed_as_errors_and_other_files_are_not(
    tmp_path, caplog
):
    with h5py.File(tmp_path / "Scan_1.hdf5", "w") as file:
        file.create_dataset(HDF5Tags.RAW_DATA, data=[0])  # all discovery asks of a scan
    valid = (tmp_path / "Scan_1.hdf5").read_bytes()
    (tmp_path / "Scan_2.hdf5").write_bytes(valid[: len(valid) // 2])  # cut download
    (tmp_path / "Scan_3.hdf5").write_text("not an HDF5 file")
    (tmp_path / "Scan_3").mkdir()  # the intact iThera original of the damaged file
    (tmp_path / "Scan_3" / "Scan_3.msot").write_text("<ScanNode/>")
    for name in ("._Scan_1.hdf5", "notes.txt"):
        (tmp_path / name).write_bytes(b"junk")
    with h5py.File(tmp_path / "other.h5", "w") as file:
        file.create_group("something")  # valid HDF5, but no scan
    with caplog.at_level(logging.WARNING):
        scans = discover_scans(tmp_path)
    assert {path.name: info.kind for path, info in scans.items()} == {
        "Scan_1.hdf5": "hdf5",
        "Scan_2.hdf5": "error",
        "Scan_3": "ithera",
        "Scan_3.hdf5": "error",
    }
    warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(warnings) == 2
    assert all(any(name in w for w in warnings) for name in ("Scan_2", "Scan_3"))


def test_so2_layer_keeps_its_fixed_scale_when_unmixing_is_rerun():
    """napari resets the contrast limits when a layer's data is replaced."""
    controller = MagicMock()
    controller.viewer = ViewerModel()
    controller.image_units = ("dimensionless", "dimensionless", "mm", "mm")
    image = SimpleNamespace(
        fov=(0.04, 0.03), shape_2d=(16, 32), attributes={}, ax_1_labels=["so2"]
    )
    contrast = layer_contrast(HDF5Tags.SO2)
    for scale in (1.0, 0.5):
        data = np.full((3, 1, 16, 32), 0.4 * scale, dtype=np.float32)
        TaskControllerBase._add_or_update_image_layer(
            controller,
            "sO2: x",
            data,
            {"settings": {}},
            image,
            "magma",
            (0.0, 0.0),
            contrast=contrast,
        )
        layer = controller.viewer.layers["sO2: x"]
        assert tuple(layer.contrast_limits) == (0.0, 1.0) and not layer.auto_contrast
