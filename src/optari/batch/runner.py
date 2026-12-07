"""Drive a :class:`BatchPlan` over a dataset, one scan at a time.

The whole run is a single generator. Work that has to touch the viewer (loading a
scan, placing an ROI, measuring, screenshots) happens inline on the main thread;
each heavy stage is yielded as a :class:`BackgroundStep` that the runner hands to a
worker thread and resumes from when it finishes. Writing it as a generator is what
makes "log this scan's failure and carry on" an ordinary ``try``/``except`` around
the per-scan body rather than a state machine.

Resuming happens on the worker's ``finished`` signal, not ``returned``. superqt emits
``returned`` first and ``finished`` second, and the task helper clears the UI gate in
its ``on_done``; resuming any earlier would let the finishing worker tear down the
progress bar and gate that the next step has already set up.
"""

from __future__ import annotations

import datetime as dt
import logging
from collections.abc import Callable
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

import pandas as pd
from qtpy.QtCore import QTimer

from optari.batch.plan import BatchJob, BatchPlan
from optari.batch.report import BatchReport
from optari.controllers.reconstruction_controller import ReconParams
from optari.controllers.segmentation_controller import SegmentParams
from optari.controllers.unmixing_controller import UnmixParams
from optari.io.export_pipeline import (
    can_save_into_scan,
    export_scan_to_hdf5,
    export_scan_to_ipasc,
    save_scan_into_source,
)
from optari.io.utils import save_viewer_screenshot
from optari.patato_bridge import pa_layers
from optari.roi.roi_table import SavedRoiTable
from optari.roi.roi_table_io import write_roi_table_xlsx
from optari.utils.logging import grouped_notifications, run_log_file
from optari.utils.tasks import BackgroundStep, Outcome, run_background_task

if TYPE_CHECKING:
    from napari.layers import Image

    from optari.controllers.optari_controller import OptariController

logger = logging.getLogger(__name__)


class BatchStepError(Exception):
    """This scan cannot be processed. Record it and move on to the next one."""

    def __init__(self, message: str, step: str = "") -> None:
        super().__init__(message)
        self.step = step


class BatchCancelled(Exception):
    """The user stopped the run. Nothing further should start."""


@dataclass(frozen=True)
class Tick:
    """Hand control back to the event loop, so Cancel stays responsive between scans."""


@contextmanager
def _only_visible(viewer, keep):
    """Show only the layers in *keep* for the duration of the block.

    A screenshot has to be of a known display state. Without this an overlay would
    show whatever the previous scan happened to leave switched on.
    """
    previous = [(layer, layer.visible) for layer in viewer.layers]
    keep = [layer for layer in keep if layer is not None]
    for layer, _ in previous:
        layer.visible = layer in keep
    try:
        yield
    finally:
        for layer, was_visible in previous:
            layer.visible = was_visible


class BatchRunner:
    """Runs a plan against the live viewer, reporting progress as it goes."""

    aborted: str | None = None

    def __init__(
        self,
        controller: OptariController,
        plan: BatchPlan,
        *,
        on_progress: Callable[[BatchJob, str], None] | None = None,
        on_finished: Callable[[], None] | None = None,
    ) -> None:
        """Prepare *plan* to run in *controller*'s viewer.

        *on_progress(job, status)* is called as each scan starts and ends,
        *on_finished()* once after the run.
        """
        self.controller = controller
        self.viewer = controller.viewer
        self.plan = plan
        self.report = BatchReport(plan.report_path, plan_source=plan.preset)
        # Appended after every scan, so an interrupted run keeps what it measured
        self.saved_table = SavedRoiTable(
            plan.table_csv_path if plan.outputs.xlsx else None
        )
        self._on_progress = on_progress or (lambda job, status: None)
        self._on_finished = on_finished or (lambda: None)
        self._cancel_requested = False
        self._worker = None
        self._gen = None
        self._resources = ExitStack()

    # ============ driving ============
    def start(self) -> None:
        """Open the run's log file and begin the plan."""
        stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        log_path = self.plan.output_dir / f"batch_{stamp}.log"
        self._resources.enter_context(run_log_file(log_path))
        # One notification for the whole run, the report holds the details
        self._resources.enter_context(grouped_notifications("Batch run"))
        logger.info(
            "batch run starting: %s scan(s), steps: %s",
            len(self.plan.jobs),
            " -> ".join(self.plan.step_names) or "none",
        )
        self.controller.batch_running = True
        self.controller.refresh_controller_uis()
        self._gen = self._run()
        self._advance(("ok", None))

    def cancel(self) -> None:
        """Stop the run after the current step, and ask a running background worker to
        quit early.
        """
        self._cancel_requested = True
        if self._worker is not None:
            self._worker.quit()

    def _advance(self, outcome: Outcome) -> None:
        """Resume the plan generator with the last step's outcome. Main thread only."""
        if self.controller.is_shut_down:
            return
        kind, value = outcome
        try:
            if kind == "ok":
                step = self._gen.send(value)
            elif kind == "error":
                step = self._gen.throw(BatchStepError(value))
            else:
                step = self._gen.throw(BatchCancelled())
        except StopIteration:
            self._finish()
            return
        except Exception as exc:
            logger.exception("batch run aborted")
            self.aborted = f"{type(exc).__name__}: {exc}"
            self.report.abort(self.plan.jobs, self.aborted)
            self._finish()
            return

        if isinstance(step, Tick):
            QTimer.singleShot(0, lambda: self._advance(("ok", None)))
            return
        self._start_background(step)

    def _start_background(self, step: BackgroundStep) -> None:
        self._worker = run_background_task(
            self.viewer,
            step,
            register=self.controller.set_active_task,
            on_finished=self._advance,
        )

    def _finish(self) -> None:
        if self.plan.outputs.xlsx and not self.saved_table.is_empty:
            self._write_table_xlsx()
        self._worker = None
        self.controller.batch_running = False
        self.controller.set_active_task(None)
        logger.info("batch run finished: %s", self.report.summary())
        self._resources.close()
        self._on_finished()

    def _write_table_xlsx(self) -> None:
        """The run's table as XLSX, once, replacing the CSV it was collected in."""
        try:
            write_roi_table_xlsx(self.saved_table.rows, self.plan.table_path)
        except (ValueError, OSError):
            # e.g. more rows than an Excel sheet holds: the CSV is the result then
            logger.exception("measurements stay in %s", self.plan.table_csv_path.name)
            return
        # Missing when every append failed (logged by SavedRoiTable)
        self.plan.table_csv_path.unlink(missing_ok=True)

    # ============ the plan ============
    def _run(self):
        """The whole run as a generator of steps, one scan after another.

        A scan that fails is reported and skipped. Cancel ends the run after the step in
        progress.
        """
        for job in self.plan.jobs:
            yield Tick()  # let the event loop breathe between scans
            if self._cancel_requested:
                self.report.cancel(job)
                self._on_progress(job, "cancelled")
                return

            self.report.start(job)
            self._on_progress(job, "running")
            try:
                skipped = yield from self._run_job(job)
            except BatchStepError as exc:
                logger.warning("scan %s failed at %s: %s", job.scan_path, exc.step, exc)
                self.report.fail(job, str(exc), step=exc.step)
                self._on_progress(job, "failed")
                continue
            except BatchCancelled:
                self.report.cancel(job)
                self._on_progress(job, "cancelled")
                return
            except Exception as exc:
                # A bug in one step must not take the rest of the dataset with it.
                logger.exception("unexpected failure on %s", job.scan_path)
                self.report.fail(job, f"{type(exc).__name__}: {exc}", step="unexpected")
                self._on_progress(job, "failed")
                continue

            self.report.succeed(job)
            self._on_progress(
                job, f"ok, no ROI on {len(skipped)} frame(s)" if skipped else "ok"
            )

    def _run_job(self, job: BatchJob):
        """One scan, in a fixed order: load, go to the plan's frame, reconstruct,
        segment, unmix, place the ROI, measure, write the outputs.

        Each step works on the layers the previous one made. Heavy steps are yielded to
        run in a worker, and a refusal or failure raises ``BatchStepError`` naming the
        step. Returns the frames auto placement left without an ROI.
        """
        controller = self.controller
        if not controller.scan_ctrl.load_scan(job.scan_path, job.scan_info):
            raise BatchStepError("could not open scan", "load")
        # a scan that cannot be saved into adds no table rows
        if self.plan.outputs.hdf5_in_place and not can_save_into_scan(
            controller.scan_info, controller.pa_data
        ):
            raise BatchStepError("not an HDF5 file OPTARI created", "hdf5")

        frame_idx = _guard("frame", controller.scan_ctrl.go_to_frame, self.plan.frame)
        self.report.note(job, analysis_frame=frame_idx)
        # Measuring across frames needs every frame reconstructed and segmented, not
        # just the one the overlay is taken on.
        run_frame = None if self.plan.measure.all_frames else frame_idx

        produced_recon = None
        if self.plan.reconstruction is not None:
            params = _guard(
                "reconstruction",
                ReconParams.from_settings,
                self.plan.reconstruction,
                controller,
                frame_id=run_frame,
            )
            result = yield from _in_background(
                "reconstruction",
                controller.reconstruction_ctrl.prepare,
                params,
            )
            produced_recon = controller.reconstruction_ctrl.publish(result, params)

        # One run works on exactly one reconstruction: everything downstream (unmixing,
        # measurement, overlay) hangs off this layer, so a scan that already contains
        # several reconstructions still produces one unambiguous analysis.
        source_layer = None
        if self.plan.needs_source:
            source_layer = self._select_source_layer(produced_recon)
            self.report.note(job, source_layer=source_layer.name)

        if self.plan.segmentation is not None:
            params = _guard(
                "segmentation",
                SegmentParams.build,
                controller,
                str(self.plan.segmentation.get("model_id", "")),
                {int(c) for c in self.plan.segmentation.get("selected_class_ids", [])},
                frame_id=run_frame,
            )
            result = yield from _in_background(
                "segmentation", controller.segmentation_ctrl.prepare, params
            )
            controller.segmentation_ctrl.publish(result, params)

        if self.plan.unmixing is not None:
            params = _guard(
                "unmixing",
                UnmixParams.from_preset,
                self.plan.unmixing,
                controller,
                frame_id=run_frame,
            )
            result = yield from _in_background(
                "unmixing", controller.unmixing_ctrl.prepare, params
            )
            controller.unmixing_ctrl.publish(result, params)

        skipped = []
        if self.plan.roi is not None:
            skipped = _guard(
                "roi",
                controller.roi_ctrl.place_preset,
                self.plan.roi,
                placement=self.plan.roi.placement,
                all_frames=self.plan.measure.all_frames,
            )
        if skipped:
            # Frames where the segmentation lost the tissue class or the ROI didn't
            # fit.
            logger.warning(
                "%s: no ROI on %d frame(s): %s",
                job.scan_path.name,
                len(skipped),
                skipped,
            )
            self.report.note(job, frames_without_roi=", ".join(map(str, skipped)))
        if self.plan.measures:
            rows = self._measure(source_layer)
            if not rows.empty:
                self.saved_table.add_measurements(rows)
            self.report.note(job, n_rows=len(rows))

        yield from self._write_outputs(job, frame_idx, source_layer)
        return skipped

    # ============ per-scan work ============
    def _select_source_layer(self, produced_recon: str | None) -> Image:
        """The one reconstruction this run analyses, and make it the active layer.

        Selecting it through the viewer rather than assigning the attribute keeps the
        layer visibility and contrast rules the GUI maintains, so an overlay taken
        later looks like the one a user would have produced by hand.
        """
        candidates = pa_layers(self.viewer.layers)
        if self.plan.source:
            wanted = self.plan.source
            layer = next((l for l in candidates if l.name.startswith(wanted)), None)
            if layer is None:
                available = ", ".join(l.name for l in candidates) or "none"
                raise BatchStepError(
                    f"no reconstruction layer starting with '{wanted}' (scan has: {available})",
                    "source",
                )
        elif produced_recon:
            # By exact name
            layer = next(l for l in candidates if l.name == produced_recon)
        else:
            # Nothing named and nothing produced: fall back to whatever opening the
            # scan selected, which follows the DEFAULT_PA_LAYER setting.
            layer = self.controller.active_image_layer
            if layer is None:
                raise BatchStepError(
                    "scan contains no reconstruction to analyse", "source"
                )

        self.viewer.layers.selection.select_only(layer)
        self.controller.resolve_active_image_layer()
        return layer

    def _analysis_layers(self, source_layer) -> list:
        """The source reconstruction plus everything unmixed from it."""
        return [source_layer] + [
            layer
            for layer in pa_layers(self.viewer.layers)
            if layer.metadata.get("source_layer") == source_layer.name
        ]

    def _measure(self, source_layer):
        """This scan's rows for the table: the placed ROI, or every stored one.

        Uses the plan's scope and no intensity filter, so the numbers depend on the plan
        alone.
        """
        roi_ctrl = self.controller.roi_ctrl
        if self.plan.roi_from_scan:
            # every frame's copy of every stored ROI. With follow_track (implied by
            # from_scan) each one is measured on its own frames only.
            selected_ids = {record.roi_id for record in roi_ctrl.roi_records}
            if not selected_ids:
                return pd.DataFrame()  # a scan without ROIs just adds no rows
        else:
            selected_ids = roi_ctrl.selected_roi_ids()
            if not selected_ids:
                raise BatchStepError(
                    "ROI was placed but could not be selected for measuring",
                    "roi",
                )
        # "all_pa" lets the scope pick up every PA layer in the scan; otherwise
        # measure only this run's own chain.
        layers = (
            None
            if self.plan.measure.all_layers
            else self._analysis_layers(source_layer)
        )
        # The plan's own filter, so the dock's can't leak into its numbers.
        rows = roi_ctrl.measure_selected_rois(
            selected_ids,
            scope=self.plan.measure,
            layers=layers,
            clamp=self.plan.clamp,
        )
        if rows.empty:
            raise BatchStepError("ROI measured no rows on this scan", "roi")
        return rows

    def _write_outputs(self, job: BatchJob, frame_idx: int, source_layer):
        """Exports run as background steps, so Cancel stays responsive during them.

        An export that fails raises in its worker and fails this scan at that step.
        """
        export = (
            self.controller.scan_ctrl.export_snapshot()
            if self.plan.outputs.hdf5 or self.plan.outputs.hdf5_in_place
            else None
        )
        # Exports mirror the input layout, so a converted dataset can be reopened
        # exactly like the original: <out>/<format>/<study path>/Scan_Y.hdf5
        if self.plan.outputs.hdf5:
            destination = self._export_path(job, "hdf5", f"{job.scan_stem}.hdf5")
            yield from _in_background(
                "hdf5",
                BackgroundStep,
                func=partial(export_scan_to_hdf5, export, destination),
                total=0,
                desc=f"Exporting {destination.name}",
            )
            self.report.note(job, hdf5_path=str(destination))

        if self.plan.outputs.ipasc:
            # Same suffix the Scan Browser's IPASC export uses.
            destination = self._export_path(job, "ipasc", f"{job.scan_stem}_ipasc.hdf5")
            yield from _in_background(
                "ipasc",
                BackgroundStep,
                func=partial(
                    export_scan_to_ipasc, self.controller.pa_data, destination
                ),
                total=0,
                desc=f"Exporting {destination.name}",
            )
            self.report.note(job, ipasc_path=str(destination))

        if self.plan.outputs.overlay_png:
            self.report.note(
                job,
                overlay_path=str(self._write_overlay(job, frame_idx, source_layer)),
            )

        # Last, since it closes the scan the overlay and the exports read from.
        if self.plan.outputs.hdf5_in_place:
            # Releases the read handle, which HDF5 would not let a writer share.
            self.controller.scan_ctrl.reset_scan_state()
            yield from _in_background(
                "hdf5",
                BackgroundStep,
                func=partial(save_scan_into_source, export),
                total=0,
                desc=f"Saving into {job.scan_path.name}",
            )
            self.report.note(job, hdf5_path=str(job.scan_path))

    def _export_path(self, job: BatchJob, kind: str, filename: str) -> Path:
        destination = self.plan.output_dir / kind / job.study_rel / filename
        destination.parent.mkdir(parents=True, exist_ok=True)
        return destination

    def _write_overlay(self, job: BatchJob, frame_idx: int, source_layer) -> Path:
        overlay_layer = self._overlay_layer(source_layer)

        channel_idx = (
            int(self.viewer.dims.current_step[1]) if self.viewer.dims.ndim > 1 else 0
        )
        destination = (
            self.plan.output_dir
            / "overlays"
            / f"{job.key}_F{frame_idx}_C{channel_idx}.png"
        )
        destination.parent.mkdir(parents=True, exist_ok=True)

        keep = [
            self.controller.active_us_layer,
            overlay_layer,
            self.controller.shapes_layer,
        ]
        with _only_visible(self.viewer, keep):
            self.viewer.reset_view()
            save_viewer_screenshot(self.viewer, destination)
        return destination

    def _overlay_layer(self, source_layer):
        """The layer the overlay shows: the one named by the plan, else the last
        derived.

        Restricted to this run's own analysis chain, so the picture matches the numbers.
        Unmixing publishes Unmixed, THb, sO2 in that order, so "last" is the most
        derived layer the run made. The ultrasound can be named as well, which shows
        the ROI on the anatomy without any PA colour on top.
        """
        analysis = self._analysis_layers(source_layer)
        wanted = self.plan.outputs.overlay_layer
        if not wanted:
            return analysis[-1]
        us_layer = self.controller.active_us_layer
        candidates = analysis + ([us_layer] if us_layer is not None else [])
        match = next((l for l in candidates if l.name.startswith(wanted)), None)
        if match is None:
            names = ", ".join(l.name for l in candidates)
            raise BatchStepError(
                f"no layer starting with '{wanted}' for the overlay (have: {names})",
                "overlay",
            )
        return match


def _guard(step: str, func, /, *args, **kwargs):
    """Run *func*, turning a refusal into a scan failure the run can recover from."""
    try:
        return func(*args, **kwargs)
    except ValueError as exc:
        raise BatchStepError(str(exc), step) from exc


def _in_background(step: str, prepare, /, *args, **kwargs):
    """Hand the BackgroundStep *prepare* builds to a worker and return its result.

    Failures count against *step*. *prepare* is a controller's ``prepare`` or, for
    work that needs no validation (exports), ``BackgroundStep`` itself.
    """
    background = _guard(step, prepare, *args, **kwargs)
    try:
        return (yield background)
    except BatchStepError as exc:
        raise BatchStepError(str(exc), step) from exc
