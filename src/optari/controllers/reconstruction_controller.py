"""Reconstruction controller: presets and running PATATO's backprojection/DeepMB
pipelines.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Generator
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from math import ceil
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np
import patato as pat
from patato import PAT_MAXIMUM_BATCH_SIZE
from patato.io.attribute_tags import (
    HDF5Tags,
    PreprocessingAttributeTags,
    ReconAttributeTags,
)
from qtpy.QtCore import Qt

from optari.config import settings
from optari.controllers.base import TaskControllerBase
from optari.patato_bridge import (
    acquisition_start,
    display_data_from_patato_obj,
    expand_to_acquisition_frames,
    fov_centre_m,
    fov_from_objects,
    layer_colormap,
    layer_contrast,
    layer_translate,
    pa_layer_metadata,
    scale_from_patato_obj,
)
from optari.utils.misc import ModelDownload
from optari.utils.presets import PresetStore
from optari.utils.setup import (
    get_user_presets_dir,
    resolve_model_path,
)
from optari.utils.tasks import BackgroundStep
from optari.widgets.dock_helpers import populate_preset_combo, show_status_error
from optari.widgets.reconstruction_dock import (
    SPEED_OF_SOUND_DEFAULT,
    SPEED_OF_SOUND_MAX,
    SPEED_OF_SOUND_MIN,
)

if TYPE_CHECKING:
    from optari.controllers.optari_controller import OptariController

logger = logging.getLogger(__name__)

DEEPMB_ALGORITHM = "DeepMB ONNX Reconstruction"


@dataclass
class ReconParams:
    """Everything one reconstruction run needs, resolved against a loaded scan.

    The dock fills this from its widgets and batch mode from a preset, so neither
    `prepare` nor `publish` has to reach back into ambient viewer or widget state.
    """

    settings: dict
    pa_data_for_run: object
    algorithm_name: str
    speed_of_sound: float
    suffix: str
    output_frames: list[int]
    source_frame_count: int
    scan_path: Path
    scan_name: str | None = None
    current_frame_id: int | None = None
    offset_x_mm: float = 0.0
    offset_z_mm: float = 0.0
    timestamps: object = None
    acquisition_start: datetime | None = None
    n_wavelengths: int = 1

    @property
    def chunk_frames(self) -> int:
        """Frames per reconstruction chunk, capped so frames x wavelengths stays within
        PATATO's batch size limit."""
        return max(1, PAT_MAXIMUM_BATCH_SIZE // max(1, self.n_wavelengths))

    @property
    def layer_name(self) -> str:
        """Output layer name, encoding the algorithm, suffix and frame."""
        suffix_part = f"_{self.suffix}" if self.suffix else ""
        frame_part = (
            f"_F{self.current_frame_id}" if self.current_frame_id is not None else ""
        )
        return f"Recon: {self.algorithm_name}{suffix_part}{frame_part}"

    @classmethod
    def from_settings(
        cls,
        settings_dict: dict,
        controller,
        *,
        speed_of_sound: float | None = None,
        suffix: str = "",
        frame_id: int | None = None,
    ) -> ReconParams:
        """Resolve a reconstruction preset against the currently loaded scan.

        *speed_of_sound* defaults to the preset's own value. The dock passes its
        slider instead, which is what lets the slider override the preset.

        Raises ValueError, message safe to show the user, when the preset cannot be
        run on this scan.
        """
        pa_data = controller.pa_data
        if pa_data is None:
            raise ValueError("Load a scan first.")

        settings_dict = dict(settings_dict)
        if speed_of_sound is None:
            if ReconAttributeTags.SPEED_OF_SOUND not in settings_dict:
                raise ValueError("Reconstruction preset has no speed of sound.")
            speed_of_sound = settings_dict[ReconAttributeTags.SPEED_OF_SOUND]
        offset_x_mm = float(settings_dict.pop("OFFSET_X", 0.0))
        offset_z_mm = float(settings_dict.pop("OFFSET_Z", 0.0))

        # Files written by older PATATO versions do not record the delay
        delay_key = PreprocessingAttributeTags.ACQUISITION_DELAY_CORRECTION
        if settings_dict.get(delay_key) and pa_data.get_acquisition_delay() is None:
            logger.warning(
                "Scan records no acquisition delay, reconstructing without the delay "
                "correction. On iThera scanners this moves the image up by about 0.3 mm."
            )
            settings_dict[delay_key] = False

        source_frame_count = int(pa_data.shape[0])
        pa_data_for_run = pa_data
        output_frames = list(range(source_frame_count))
        if frame_id is not None:
            if not (0 <= frame_id < source_frame_count):
                raise ValueError("Selected frame is not available.")
            pa_data_for_run = pa_data[frame_id : frame_id + 1]
            output_frames = [frame_id]

        return cls(
            settings=settings_dict,
            pa_data_for_run=pa_data_for_run,
            algorithm_name=settings_dict.get(
                ReconAttributeTags.RECONSTRUCTION_ALGORITHM, "Reconstruction"
            ),
            speed_of_sound=float(speed_of_sound),
            suffix=suffix.strip(),
            output_frames=output_frames,
            source_frame_count=source_frame_count,
            scan_path=Path(controller.path),
            scan_name=controller.scan_ctrl.scan_name(),
            current_frame_id=frame_id,
            offset_x_mm=offset_x_mm,
            offset_z_mm=offset_z_mm,
            timestamps=np.asarray(pa_data.get_timestamps()),
            acquisition_start=acquisition_start(pa_data),
            n_wavelengths=max(1, int(pa_data.shape[1])),
        )


def _resolve_deepmb_model(settings_dict: dict, model_path: Path) -> None:
    """Rewrite the DeepMB params in place so PATATO sees a local path.

    `model_url` is optari-only and must be removed before the dict reaches PATATO.
    """
    params = dict(settings_dict[ReconAttributeTags.ADDITIONAL_PARAMETERS])
    params["model_path"] = str(model_path)
    params.pop("model_url", None)
    settings_dict[ReconAttributeTags.ADDITIONAL_PARAMETERS] = params


def reconstruct_frames(
    settings: dict, pa_data, speed_of_sound: float, chunk_frames: int
) -> Generator[None, None, tuple[pat.ImageSequence, dict]]:
    """Preprocess and reconstruct *pa_data* in frame chunks, yielding once per finished
    chunk.

    Runs in a worker thread, so it must not touch Qt or napari. The preprocessing ->
    reconstruction chain is run explicitly (not via patato's run_pipeline) so the
    UI-controlled speed of sound overrides the preset/scan value on the final step.
    """
    preprocessor = pat.read_reconstruction_preset(settings)
    reconstruction_algorithm = preprocessor.children[0]
    yield  # setup tick: building the algorithm loads the ONNX model for DeepMB

    chunks = []
    new_settings: dict = {}
    for start in range(0, int(pa_data.shape[0]), chunk_frames):
        frames = pa_data[start : start + chunk_frames]
        filtered_time_series, new_settings, _ = preprocessor.run(
            frames.get_time_series(), frames
        )
        reconstruction, _, _ = reconstruction_algorithm.run(
            filtered_time_series,
            frames,
            speed_of_sound=speed_of_sound,
            **new_settings,
        )
        chunks.append(reconstruction)
        yield

    return pat.ImageSequence.concat(chunks), new_settings


class ReconstructionController(TaskControllerBase):
    """Run PATATO reconstruction presets on the loaded scan and add as layers."""

    preset_fallback_name = "reconstruction_preset"

    def __init__(self, parent_controller: OptariController):
        """Initialize preset state and the reconstruction preset store."""
        super().__init__(parent_controller)
        self._updating_settings = False
        self._settings_dirty = False
        self._applied_settings: dict = {}
        self.preset_store = PresetStore(get_user_presets_dir("reconstruction"))
        # Whether refresh_ui last saw a scan, so its hint changes only when one appears
        self._scan_loaded = False

    def _signal_bindings(self) -> list[tuple[object, Callable]]:
        """Reconstruction dock signals."""
        dock = self.optari_controller.reconstruction_dock
        return [
            (dock.preset_combo.currentIndexChanged, self.on_preset_changed),
            (dock.all_settings_button.toggled, self.on_all_settings_toggled),
            (dock.settings_edit.textChanged, self.on_settings_text_changed),
            (dock.apply_preset_button.clicked, self.on_apply_preset_clicked),
            (dock.save_preset_button.clicked, self.on_save_preset_clicked),
            (dock.remove_preset_button.clicked, self.on_remove_preset_clicked),
            (
                dock.speed_of_sound_slider.valueChanged,
                self.on_speed_of_sound_changed,
            ),
            (dock.run_button.clicked, self.on_run_reconstruction_clicked),
        ]

    def initialize_ui(self) -> None:
        """Populate the preset combo once."""
        dock = self.optari_controller.reconstruction_dock

        populate_preset_combo(dock.preset_combo, self.preset_store)

        self.on_preset_changed()
        self.refresh_ui()

    def refresh_ui(self) -> None:
        """Refresh scan-dependent controls. Reconstruction runs off the loaded scan, not
        a layer. There is no "Source" to pick, so the only thing to reflect here is
        whether a
        scan is loaded at all."""
        dock = self.optari_controller.reconstruction_dock
        pa_data = self.optari_controller.pa_data

        if pa_data is None:
            dock.status_label.setText("No scan loaded.")
            dock.run_button.setEnabled(False)
            self._scan_loaded = False
            return

        if not self._scan_loaded:
            dock.status_label.setText("Select a preset and run.")
            self._scan_loaded = True
        dock.run_button.setEnabled(not self.optari_controller.task_running)

    @property
    def preset_dock(self):
        return self.optari_controller.reconstruction_dock

    def _apply_preset(self, settings: dict) -> None:
        """Show a loaded preset in the settings editor and use it for the next run."""
        self._set_settings_editor(settings)
        self._use_settings(settings)

    def _use_settings(self, settings_dict: dict) -> None:
        """Use *settings_dict* for runs, with its speed of sound on the slider."""
        self._applied_settings = settings_dict
        self._settings_dirty = False
        warning = self._set_speed_of_sound_slider(
            settings_dict.get(ReconAttributeTags.SPEED_OF_SOUND, SPEED_OF_SOUND_DEFAULT)
        )
        self.optari_controller.reconstruction_dock.status_label.setText(
            f"Preset applied. {warning}".strip()
        )

    def _preset_settings_from_ui(self) -> dict:
        """The JSON editor's settings. Raises ValueError with the reason."""
        text = self.optari_controller.reconstruction_dock.settings_edit.toPlainText()
        try:
            settings_dict = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid JSON settings: {exc.msg}") from exc
        if not isinstance(settings_dict, dict):
            raise ValueError("JSON settings must be an object.")
        return settings_dict

    def on_all_settings_toggled(self, checked: bool) -> None:
        """Show or hide the in-memory JSON settings editor."""
        dock = self.optari_controller.reconstruction_dock
        dock.settings_edit.setVisible(checked)
        dock.apply_preset_button.setVisible(checked)
        dock.all_settings_button.setArrowType(
            Qt.DownArrow if checked else Qt.RightArrow
        )

    def on_settings_text_changed(self) -> None:
        """Mark the editor contents as pending without rewriting the document."""
        if self._updating_settings:
            return
        self._settings_dirty = True

    def on_apply_preset_clicked(self) -> None:
        """Validate and apply the edited JSON settings in memory."""
        try:
            settings_dict = self._preset_settings_from_ui()
        except ValueError as exc:
            show_status_error(
                self.optari_controller.reconstruction_dock.status_label, str(exc)
            )
            return
        self._use_settings(settings_dict)

    def _set_settings_editor(self, settings_dict: dict) -> None:
        dock = self.optari_controller.reconstruction_dock
        self._updating_settings = True
        try:
            dock.settings_edit.setPlainText(json.dumps(settings_dict, indent=2))
        finally:
            self._updating_settings = False

    def _set_speed_of_sound_slider(self, speed_of_sound: float) -> str:
        """Put a preset's speed of sound on the slider.

        The slider holds whole m/s within its range, and a run from the dock uses the
        slider's value while a batch run uses the preset's own. Returns a warning when
        the two differ, otherwise an empty string.
        """
        dock = self.optari_controller.reconstruction_dock
        value = max(
            SPEED_OF_SOUND_MIN,
            min(SPEED_OF_SOUND_MAX, round(float(speed_of_sound))),
        )
        dock.speed_of_sound_slider.setValue(value)
        self.on_speed_of_sound_changed(value)
        if value == float(speed_of_sound):
            return ""
        warning = (
            f"The preset's speed of sound of {float(speed_of_sound):g} m/s does not fit the "
            f"slider (whole m/s, {SPEED_OF_SOUND_MIN}-{SPEED_OF_SOUND_MAX}), so runs from "
            f"this dock use {value} m/s. Batch runs use the preset's value."
        )
        logger.warning(warning)
        return warning

    def on_speed_of_sound_changed(self, value: int) -> None:
        """Keep the speed of sound label in sync with the slider."""
        dock = self.optari_controller.reconstruction_dock
        dock.speed_of_sound_value_label.setText(f"{value} m/s")

    # ============ run: params -> prepare -> publish ============
    def _params_from_ui(self) -> ReconParams:
        """Build run parameters from the dock.

        Raises ValueError with a user-facing message.
        """
        dock = self.optari_controller.reconstruction_dock
        if dock.preset_combo.currentData() is None:
            raise ValueError("Select a reconstruction preset.")
        if self._settings_dirty:
            raise ValueError("Apply preset before running.")

        frame_id = (
            int(self.viewer.dims.current_step[0])
            if dock.current_frames_radio.isChecked()
            else None
        )
        return ReconParams.from_settings(
            self._applied_settings,
            self.optari_controller,
            speed_of_sound=float(dock.speed_of_sound_slider.value()),
            suffix=dock.suffix_edit.text(),
            frame_id=frame_id,
        )

    def weights_to_fetch(self, params: ReconParams) -> ModelDownload | None:
        """DeepMB needs its ONNX weights on disk before the preset can be built."""
        if params.algorithm_name != DEEPMB_ALGORITHM:
            return None
        extra = params.settings[ReconAttributeTags.ADDITIONAL_PARAMETERS]
        return ModelDownload(
            resolve_model_path(extra["model_path"]), extra.get("model_url")
        )

    def prepare(self, params: ReconParams) -> BackgroundStep:
        """Validate *params* and return the work to run. Raises ValueError if it can't
        run.

        Model weights are required to already be on disk: fetching them is the caller's
        job, so an unattended run can download once up front instead of per scan.
        """
        weights = self.weights_to_fetch(params)
        if weights is not None:
            if not weights.path.is_file():
                raise ValueError(f"DeepMB model weights not found: {weights.path}")
            _resolve_deepmb_model(params.settings, weights.path)

        n_chunks = ceil(len(params.output_frames) / params.chunk_frames)
        logger.info(
            "running reconstruction preset '%s' on %s frame(s) in %s chunk(s) of %s, "
            "speed of sound=%s m/s",
            params.algorithm_name,
            len(params.output_frames),
            n_chunks,
            params.chunk_frames,
            params.speed_of_sound,
        )
        return BackgroundStep(
            func=partial(
                reconstruct_frames,
                params.settings,
                params.pa_data_for_run,
                params.speed_of_sound,
                params.chunk_frames,
            ),
            total=n_chunks + 1,
            desc="Reconstructing",
        )

    def publish(self, result, params: ReconParams) -> str:
        """Add the finished reconstruction as a layer. Runs on the main thread."""
        reconstruction, new_settings = result

        wavelengths = [int(w) for w in reconstruction.ax_1_labels]
        run_settings = dict(params.settings)
        run_settings.update(new_settings)
        run_settings.update(
            {
                ReconAttributeTags.RECONSTRUCTION_ALGORITHM: params.algorithm_name,
                ReconAttributeTags.SPEED_OF_SOUND: params.speed_of_sound,
                "OFFSET_X": params.offset_x_mm,
                "OFFSET_Z": params.offset_z_mm,
                "frame_mode": (
                    "current" if params.current_frame_id is not None else "all"
                ),
                "frames": params.output_frames,
                "suffix": params.suffix,
            }
        )
        layer_metadata = pa_layer_metadata(
            pa_kind="recon",
            channel_labels=wavelengths,
            frames=params.output_frames,
            scan_timestamps=params.timestamps,
            acquisition_start=params.acquisition_start,
            settings=run_settings,
            filepath=str(params.scan_path),
            scan_name=params.scan_name,
        )

        # reopened single-frame recon lands on its frame
        reconstruction.attributes["frames"] = params.output_frames
        data = expand_to_acquisition_frames(
            display_data_from_patato_obj(reconstruction),
            params.output_frames,
            params.source_frame_count,
        )

        layer_name = params.layer_name
        controller = self.optari_controller
        # Absolute placement: a recon comes from the raw time series, so it must not
        # inherit (and re-apply) the offset of whichever layer is currently active.
        # A recon sits in the scan's frame by the distance between their centres, zero
        # unless one of them has an off-centre (start, end) FOV. The preset offset
        # shifts it from there. The first recon of a scan without a frame becomes it.
        scale = scale_from_patato_obj(
            reconstruction, settings.general.PA_FALLBACK_SCALE
        )
        recon_mm = (data.shape[-2] * scale[-2], data.shape[-1] * scale[-1])
        scan_fov = controller.scan_fov
        scan_mm = (
            recon_mm if scan_fov is None else (scan_fov[1] * 1000, scan_fov[0] * 1000)
        )
        centre = fov_centre_m(reconstruction)
        frame_centre = centre if scan_fov is None else controller.scan_fov_centre
        # z points up in PATATO and down in the viewer
        edge_mm = (
            (scan_mm[0] - recon_mm[0]) / 2
            + (frame_centre[1] - centre[1]) * 1000
            + params.offset_z_mm,
            (scan_mm[1] - recon_mm[1]) / 2
            + (centre[0] - frame_centre[0]) * 1000
            + params.offset_x_mm,
        )
        self._add_or_update_image_layer(
            layer_name,
            data,
            layer_metadata,
            reconstruction,
            colormap=layer_colormap(HDF5Tags.RECONSTRUCTION),
            translate_yx=layer_translate(scale, 2, edge_mm),
            contrast=layer_contrast(HDF5Tags.RECONSTRUCTION),
        )
        controller.patato_objects[layer_name] = reconstruction
        controller.derived_patato_objects[layer_name] = reconstruction
        # A raw time series scan (IPASC) has no FOV until its first reconstruction
        if controller.scan_fov is None:
            controller.scan_fov = fov_from_objects(controller.patato_objects)
            controller.scan_fov_centre = frame_centre
        self.optari_controller.ensure_shapes_layer_on_top()

        logger.info("reconstruction complete: %s", layer_name)
        return layer_name

    def on_run_reconstruction_clicked(self) -> None:
        """Run reconstruction from the dock's Run button."""
        self.run_from_ui(self.optari_controller.reconstruction_dock)
