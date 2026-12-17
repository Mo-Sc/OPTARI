"""Loading a scan into the viewer, choosing the frame it opens on, and exporting it."""

from __future__ import annotations

import copy
import logging
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np
import patato as pat
from napari.layers import Image
from napari.utils.notifications import show_info, show_warning
from patato.io.ithera.read_ithera import iTheraMSOT
from patato.io.ithera_frontier import frontier_captures, frontier_patients
from qtpy.QtCore import QSettings
from qtpy.QtWidgets import QFileDialog, QInputDialog

from optari.config import settings
from optari.controllers.base import TaskControllerBase
from optari.io.discovery import ScanInfo, discover_scans, is_frontier_database
from optari.io.export_pipeline import (
    ScanExport,
    can_save_into_scan,
    export_scan_to_hdf5,
    export_scan_to_ipasc,
    import_frontier_patient,
    ipasc_export_report,
    save_scan_into_source,
)
from optari.patato_bridge import (
    build_napari_layers,
    fov_centre_from_objects,
    fov_from_objects,
    roi_records_from_scan_rois,
)
from optari.segmentation.segmenter import MASK_DTYPE
from optari.utils.logging import grouped_notifications
from optari.utils.misc import roi_color_for_index
from optari.utils.motion import (
    frame_motion_scores,
    spectral_motion_scores,
    transducer_mask_rows,
)
from optari.utils.setup import load_startup_logo
from optari.utils.tasks import BackgroundStep, start_task

if TYPE_CHECKING:
    from optari.controllers.optari_controller import OptariController

logger = logging.getLogger(__name__)


def _limit_us_dynamic_range(layer: Image) -> None:
    """Show *layer* with the configured range, also after napari's contrast reset.

    Display only, the data stay as they are. Linear ultrasound, which has no negative
    values, keeps its full range.
    """
    range_db = settings.general.US_DYNAMIC_RANGE_DB
    data = np.asarray(layer.data)
    if range_db == 0 or data.min() >= 0:
        return
    peak = float(data.max())

    def reset(mode=None) -> None:
        layer.contrast_limits = (peak - range_db, peak)

    # napari's "once" button calls this and would otherwise go to the full range
    layer.reset_contrast_limits = reset
    reset()


class ScanController(TaskControllerBase):
    """Scan/session lifecycle and data-loading helpers for OPTARI."""

    def __init__(self, parent_controller: OptariController):
        super().__init__(parent_controller)
        # The Scan Browser's study. A batch run loads scans from elsewhere.
        self.scans: dict[Path, ScanInfo] = {}

    def _signal_bindings(self) -> list[tuple[object, Callable]]:
        """Scan browser signals."""
        dock = self.optari_controller.scan_browser_dock
        return [
            (dock.browse_button.clicked, self.on_browse_study_clicked),
            (dock.scans_list.currentRowChanged, self.on_scan_selected),
            (dock.scans_list.itemChanged, dock.save_checked_scans),
            (dock.hdf5_button.clicked, self.on_hdf5_export_clicked),
            (dock.ipasc_button.clicked, self.on_ipasc_export_clicked),
            (
                dock.export_layer_button.clicked,
                self.optari_controller.viewer_export_ctrl.on_export_clicked,
            ),
        ]

    def refresh_ui(self) -> None:
        """Lock the scan browser while a task runs, and enable the exports only with a
        scan loaded.
        """
        self.optari_controller.scan_browser_dock.widget.setEnabled(
            not self.optari_controller.task_running
        )
        self.optari_controller.scan_browser_dock.hdf5_button.setEnabled(
            self.optari_controller.pa_data is not None
        )
        self.optari_controller.scan_browser_dock.ipasc_button.setEnabled(
            self.optari_controller.pa_data is not None
        )

    def scan_name(self) -> str | None:
        """The scan's internal (vendor) name, stamped onto layers OPTARI creates."""
        return self.optari_controller.scan_info.internal_name

    def close_current_scan(self) -> None:
        """Close the scan file and forget everything read from it or edited in the
        session.
        """
        if self.optari_controller.pa_data is not None:
            self.optari_controller.pa_data.close()
        self.optari_controller.pa_data = None
        self.optari_controller.path = None
        self.optari_controller.scan_info = None
        self.optari_controller.patato_objects = {}
        self.optari_controller.derived_patato_objects = {}
        self.optari_controller.scan_fov = None
        self.optari_controller.clinical_metadata_edits = None

    def reset_scan_state(self, restore_startup_logo: bool = True) -> None:
        """Clear current scan state and remove all viewer layers."""
        self.close_current_scan()
        self.optari_controller.segmentation_ctrl.clear_scan_state()
        self.optari_controller.unmixing_ctrl.clear_scan_state()
        self.optari_controller.active_image_layer = None
        self.optari_controller.active_us_layer = None
        self.optari_controller.shapes_layer = None
        self.optari_controller.roi_ctrl.clear_roi_records()
        self.optari_controller._last_frame_idx = None

        for layer in list(self.viewer.layers):
            self.viewer.layers.remove(layer)
        self.optari_controller.refresh_controller_uis()
        self.optari_controller.analysis_ctrl.show_motion_scores(compute=False)
        self.optari_controller.analysis_ctrl.clear_plots()
        if restore_startup_logo:
            load_startup_logo(self.viewer)

    def on_browse_study_clicked(self) -> None:
        """Prompt for a study folder, the folder that contains the scans."""
        store = QSettings("OPTARI", "OPTARI")
        folder = QFileDialog.getExistingDirectory(
            None,
            "Select study folder",
            store.value("last_study_parent", str(Path.cwd())),
        )
        if folder:
            # The parent folder, for quickly accessing next study folders
            store.setValue("last_study_parent", str(Path(folder).parent))
            if is_frontier_database(Path(folder)):
                self.open_frontier_database(Path(folder))
            else:
                self.set_scan_folder(Path(folder))

    def open_frontier_database(self, db_path: Path) -> None:
        """Prompt for a patient, convert its captures and open them as a study."""
        patient, accepted = QInputDialog.getItem(
            None,
            "Open Frontier database",
            "Patient",
            [str(p) for p in frontier_patients(db_path)],
            editable=False,
        )
        if not accepted:
            return
        captures = frontier_captures(db_path, int(patient))
        if not captures:
            show_warning(f"Patient {patient} has no captures.")
            return
        store = QSettings("OPTARI", "OPTARI")
        # Starts at the last location, where captures converted earlier are found again
        parent = QFileDialog.getExistingDirectory(
            None,
            "Select where to keep converted Frontier scans",
            store.value("frontier_study_parent", str(Path.cwd())),
        )
        if not parent:
            return
        store.setValue("frontier_study_parent", parent)

        destination = Path(parent) / db_path.name / f"Patient_{patient}"

        def opened(skipped: list[str]) -> None:
            self.set_scan_folder(destination)
            show_warning(
                "Frontier support is experimental: image orientation, acquisition "
                "delay and laser energy correction are not verified."
            )
            if skipped:
                show_warning("\n".join(["Some captures were skipped:", *skipped]))

        start_task(
            self.optari_controller,
            BackgroundStep(
                partial(import_frontier_patient, captures, destination),
                total=0,
                desc=f"Opening Frontier patient {patient}",
            ),
            on_result=opened,
            on_error=show_warning,
        )

    def on_scan_selected(self, row: int) -> None:
        """Load the scan at *row* of the list, ignoring an out-of-range row."""
        scans = list(self.scans.items())
        if row < 0 or row >= len(scans):
            return
        self.load_scan(*scans[row])

    def set_scan_folder(self, folder: Path) -> None:
        """Discover scans in *folder* and select the first one."""
        with grouped_notifications(folder.name):
            self.scans = discover_scans(folder)

            self.optari_controller.scan_browser_dock.set_folder(folder)
            self.optari_controller.scan_browser_dock.set_scans(list(self.scans.items()))

            if self.scans:
                self.optari_controller.scan_browser_dock.scans_list.setCurrentRow(0)
            else:
                self.reset_scan_state()

    def load_scan(self, scan_path: Path, scan_info: ScanInfo) -> bool:
        """Open *scan_path* and build its layers. False if the scan could not be loaded.

        Failures fall back to the startup logo rather than raising, which is what the
        GUI wants. The return value is what lets an unattended caller (batch mode) tell
        a loaded scan from an empty viewer. *scan_info* comes from discovery, so the
        Scan Browser's list and a batch plan can each load their own scans.
        """
        logger.info("loading scan: %s", scan_path)

        with grouped_notifications(scan_path.name):
            self.reset_scan_state(restore_startup_logo=False)
            try:
                layers = self._open_scan(scan_path, scan_info)
            except Exception as exc:
                logger.exception("could not open '%s': %s", scan_path.name, exc)
                # Leaves no path behind for exports and dialogs to act on
                self.close_current_scan()
                load_startup_logo(self.viewer)
                self.optari_controller.refresh_all()
                return False

            self._add_layers(layers)
            self._position_viewer()
            return True

    def _open_scan(self, scan_path: Path, scan_info: ScanInfo) -> list[tuple]:
        """Open the scan, build its image layers' data and resolve its FOV."""
        if not scan_path.exists():
            raise FileNotFoundError(f"scan not found: {scan_path}")
        controller = self.optari_controller
        controller.path = scan_path
        controller.scan_info = scan_info
        if scan_info.kind == "ithera":
            controller.pa_data = pat.PAData(iTheraMSOT(str(scan_path)))
        else:
            # PATATO's reader factory tells the PATATO and IPASC layouts apart itself.
            controller.pa_data = pat.PAData.from_hdf5(str(scan_path), mode="r")
        layers, controller.patato_objects = build_napari_layers(
            controller.pa_data, str(scan_path), scan_info.internal_name
        )
        controller.scan_fov = fov_from_objects(controller.patato_objects)
        controller.scan_fov_centre = fov_centre_from_objects(controller.patato_objects)
        if controller.scan_fov is None and layers:
            # Objects without FOV metadata are drawn at the fallback scale, so the first
            # image's extent (the ultrasound's, when there is one) is the frame ROIs
            # live in.
            data, kwargs = layers[0]
            scale = kwargs["scale"]
            controller.scan_fov = (
                data.shape[-1] * scale[-1] / 1000,
                data.shape[-2] * scale[-2] / 1000,
            )
        return layers

    def _add_layers(self, layers: list[tuple]) -> None:
        """Add the image, segmentation and ROI layers and pick the default PA layer."""
        for data, kw in layers:
            self.viewer.add_image(
                data, units=self.image_units, **kw
            ).colorbar.visible = True
        self.optari_controller.active_us_layer = (
            self.viewer.layers["US"] if "US" in self.viewer.layers else None
        )
        if self.optari_controller.active_us_layer is not None:
            _limit_us_dynamic_range(self.optari_controller.active_us_layer)
        # Before the ROIs layer, so the ROI outlines are drawn above the mask.
        self.optari_controller.segmentation_ctrl.restore_from_scan(
            self.optari_controller.pa_data
        )

        # Create the ROIs layer after image layers so it stays on top.
        self.optari_controller.shapes_layer = self.viewer.add_shapes(
            name="ROIs",
            edge_color=roi_color_for_index(0),
            face_color="transparent",
            edge_width=0.1,
            ndim=2,
            metadata={"type": "roi"},
            units=("mm", "mm"),
        )
        self.optari_controller.shapes_layer.locked = True
        self.optari_controller.connect_shapes_layer_events()

        # Last, so the selection ends on a PA layer and not on a layer added after it.
        try:
            self.optari_controller.select_default_pa_layer()
        except RuntimeError as e:
            logger.info("Default PA layer not found", exc_info=True)
            show_warning(str(e))
        self.optari_controller.resolve_active_image_layer()
        self.optari_controller.refresh_controller_uis()

    def _position_viewer(self) -> None:
        """Go to the configured frame and channel, restore the scan's ROIs, fit the
        view.
        """
        frame_selector = settings.general.DEFAULT_FRAME_INDEX
        try:
            # "roi" needs the scan's ROIs, which are restored below
            self.go_to_frame(0 if frame_selector == "roi" else frame_selector)
        except ValueError as exc:  # a configured frame this scan does not have
            logger.warning("%s, starting at frame 0 instead", exc)
            self.viewer.dims.set_point(0, 0)
        self.viewer.dims.set_point(1, settings.general.DEFAULT_CHANNEL_INDEX)

        # Populate ROIs after dims are initialized to avoid computing stats before the
        # viewer is ready.
        self.init_shapes_from_scan()
        if frame_selector == "roi":
            self.go_to_frame("roi")
        # Free when a motion-based default frame selection already scored the scan.
        self.optari_controller.analysis_ctrl.show_motion_scores(compute=False)

        # Fit view to the newly loaded data (prevents "zoomed out" state).
        self.viewer.reset_view()

    def go_to_frame(self, selector: int | str) -> int:
        """Show the frame *selector* means for the loaded scan, and return it.

        ``"spectral_motion"`` and ``"frame_motion"`` are the frame with the lowest score
        of that kind in ``motion_scores()``. A scan without spectral motion (one image
        per wav set) uses frame-to-frame motion instead. A scan with no ultrasound (a
        raw time series) has nothing to score and falls back to frame 0.
        ``"acquisition_start"`` is the ithera recording start frame ``"roi"`` is the
        first frame holding one of the scan's ROIs, frame 0 without any. It needs the
        scan's ROIs restored first. Both the viewer and a batch run go through this, so
        a selector means the same frame in either.

        Raises ValueError for a frame number the scan does not have.
        """
        if selector in ("spectral_motion", "frame_motion"):
            frame_id = self._lowest_motion_frame(selector)
        elif selector == "acquisition_start":
            frame_id = self._acquisition_start_frame()
        elif selector == "roi":
            frame_id = self._first_roi_frame()
        else:
            frame_id = int(selector)
            n_frames = int(self.viewer.dims.nsteps[0]) if self.viewer.dims.ndim else 0
            if not 0 <= frame_id < n_frames:
                raise ValueError(
                    f"frame {frame_id} is outside this scan ({n_frames} frames)"
                )
        self.viewer.dims.set_point(0, frame_id)
        return frame_id

    def _first_roi_frame(self) -> int:
        frames = [r.frame_id for r in self.optari_controller.roi_ctrl.roi_records]
        if not frames:
            logger.info("scan has no ROIs, using frame 0")
            return 0
        return min(frames)

    def _acquisition_start_frame(self) -> int:
        frame_id = self.optari_controller.pa_data.get_acquisition_start_frame()
        if frame_id is None:
            logger.info("scan records no acquisition start frame, using frame 0")
            return 0
        logger.info("acquisition start frame selection: frame %d", frame_id)
        return frame_id

    def motion_scores(
        self, *, compute: bool = True
    ) -> dict[str, np.ndarray | None] | None:
        """Motion scores per frame of the loaded scan (0 = stillest, 1 = most motion),
        keyed ``"spectral_motion"`` and ``"frame_motion"``, or None without ultrasound.

        Spectral motion is None for a scan with one image per wav set. Both kinds are
        computed together on first use and cached on the US layer.
        With ``compute=False`` only cached scores are returned, which lets a
        caller show them without paying for scoring.
        """
        us_layer = self.optari_controller.active_us_layer
        if us_layer is None:
            return None
        if "motion_scores" not in us_layer.metadata:
            if not compute:
                return None
            us_data = np.asarray(us_layer.data)
            rows = transducer_mask_rows(float(us_layer.scale[-2]), us_data.shape[-2])
            us_layer.metadata["motion_scores"] = {
                "spectral_motion": spectral_motion_scores(us_data, rows),
                "frame_motion": frame_motion_scores(us_data, rows),
            }
        return us_layer.metadata["motion_scores"]

    def _lowest_motion_frame(self, kind: str) -> int:
        scores = self.motion_scores()
        if scores is None:
            logger.info("no ultrasound to score motion on, using frame 0")
            return 0
        if scores[kind] is None:
            logger.warning(
                "scan has one ultrasound image per wavelength set, so no spectral "
                "motion: selecting by frame-to-frame motion instead"
            )
            kind = "frame_motion"
        # Spectral motion leaves frames it could not score NaN.
        frame_id = int(np.nanargmin(scores[kind]))
        logger.info(
            "%s frame selection: frame %d, score %.4f",
            kind,
            frame_id,
            scores[kind][frame_id],
        )
        return frame_id

    def init_shapes_from_scan(self) -> None:
        """Fill the freshly created ROIs layer with the ROIs stored in the scan."""
        roi_ctrl = self.optari_controller.roi_ctrl
        fov = self.optari_controller.scan_fov
        if fov is not None:
            try:
                # Projects the current frame into the layer, with ids and properties.
                roi_ctrl.restore_roi_records(
                    roi_records_from_scan_rois(self.optari_controller.pa_data, *fov)
                )
                logger.info(
                    "restored %s stored ROI record(s)",
                    len(roi_ctrl.roi_records),
                )
            except ValueError as exc:
                logger.warning(
                    "could not restore stored ROIs from %s: %s",
                    self.optari_controller.path,
                    exc,
                    exc_info=True,
                )
                show_warning(f"Scan loaded without saved ROI annotations: {exc}")

        # Select the restored ROIs, which also enables the Save button.
        shapes_layer = self.optari_controller.shapes_layer
        shapes_layer.selected_data = set(range(len(shapes_layer.data)))
        roi_ctrl.refresh_ui()

    def export_snapshot(self) -> ScanExport:
        """Copy what the loaded scan's HDF5 export writes, so it can run in a worker.

        Main thread only.
        """
        controller = self.optari_controller
        roi_ctrl = controller.roi_ctrl
        roi_ctrl.sync_records_from_shapes()
        seg_layer = controller.segmentation_ctrl.seg_layer
        # The worker stamps its origin onto every image it writes. It gets copies with
        # their own attributes, sharing the pixel data, so the session's stay as they
        # are.
        derived = {}
        for name, image in controller.derived_patato_objects.items():
            derived[name] = copy.copy(image)
            derived[name].da = image.da.copy(deep=False)
        return ScanExport(
            pa_data=controller.pa_data,
            path=controller.path,
            rois=copy.deepcopy(
                [r for r in roi_ctrl.roi_records if r.source.startswith("OPTARI")]
            ),
            replace_stored_rois=roi_ctrl.stored_rois_restored,
            fov=controller.scan_fov,
            derived=derived,
            segmentation=(
                None
                if seg_layer is None
                else (
                    np.asarray(seg_layer.data)[:, 0].astype(MASK_DTYPE),
                    dict(seg_layer.metadata),
                )
            ),
            clinical_metadata=controller.clinical_metadata_edits,
        )

    def on_hdf5_export_clicked(self, event=None) -> None:
        """Prompt for a destination: a new file gets a copy, the loaded scan file is
        updated.

        The dialog's own overwrite prompt is the confirmation for updating the scan.
        """
        controller = self.optari_controller
        destination = self._choose_export_path()
        if destination is None:
            return

        export = self.export_snapshot()
        if not (destination.exists() and destination.samefile(export.path)):
            # An existing file other than the loaded scan is refused by the export.
            start_task(
                controller,
                BackgroundStep(
                    partial(export_scan_to_hdf5, export, destination),
                    total=0,
                    desc=f"Exporting {destination.name}",
                ),
                on_result=lambda _: show_info(f"Exported scan to {destination.name}"),
                on_error=show_warning,
            )
            return

        if not can_save_into_scan(controller.scan_info, controller.pa_data):
            show_warning(
                "OPTARI only writes into HDF5 files it created. Choose a new file "
                "to save a copy."
            )
            return

        path, scan_info = export.path, controller.scan_info
        step = self.viewer.dims.current_step
        # Releases the read handle, which HDF5 would not let a writer share.
        self.reset_scan_state(restore_startup_logo=False)

        def reopen(notify: Callable[[str], None], message: str) -> None:
            # Whatever happened to the save, the reload shows what the file now holds.
            if not self.load_scan(path, scan_info):
                show_warning(f"{path.name} could not be reopened, see the log")
                return
            self.viewer.dims.current_step = step
            notify(message)

        start_task(
            controller,
            BackgroundStep(
                partial(save_scan_into_source, export),
                total=0,
                desc=f"Saving into {path.name}",
            ),
            on_result=lambda _: reopen(show_info, f"Saved into {path.name}"),
            on_error=lambda message: reopen(show_warning, message),
        )

    def on_ipasc_export_clicked(self, event=None) -> None:
        """Prompt for a destination and export the current scan's raw time series as
        IPASC.
        """
        destination = self._choose_export_path(
            title="Export raw time series as IPASC", suffix="_ipasc"
        )
        if destination is None:
            return

        pa_data = self.optari_controller.pa_data

        def export_and_report():
            yield from export_scan_to_ipasc(pa_data, destination)
            # reads the whole file back, so it belongs in the worker too
            return ipasc_export_report(destination)

        start_task(
            self.optari_controller,
            BackgroundStep(
                export_and_report,
                total=0,
                desc=f"Exporting {destination.name}",
            ),
            on_result=lambda report: show_info(
                f"Exported raw time series to {destination.name}. {report}"
            ),
            on_error=show_warning,
        )

    def _choose_export_path(
        self, title: str = "Save scan as HDF5", suffix: str = ""
    ) -> Path | None:
        scan_path = self.optari_controller.path
        default_name = f"{scan_path.stem if scan_path else 'export'}{suffix}.hdf5"
        filename, _ = QFileDialog.getSaveFileName(
            None,
            title,
            str((scan_path.parent if scan_path else Path.cwd()) / default_name),
            "HDF5 files (*.hdf5 *.h5)",
        )
        if not filename:
            return None
        return Path(filename)
