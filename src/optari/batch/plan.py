"""Resolve a batch preset plus a dataset folder into a concrete, checked analysis plan.

A batch preset names the per-step presets rather than copying their contents, so the
presets the user tuned in the docks stay the single source of truth and the plan itself
stays small enough to read, share and cite.

Everything here is headless: no Qt, no napari, no viewer. Building a plan and telling
the user what is wrong with it must work before anything is loaded.
"""

from __future__ import annotations

import logging
import math
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from patato.io.attribute_tags import ReconAttributeTags, UnmixingAttributeTags
from patato.unmixing.spectra import SPECTRA_NAMES
from patato.unmixing.unmixer import SpectralUnmixer

from optari.config.config import FRAME_SELECTORS
from optari.io.discovery import ScanInfo, discover_studies
from optari.roi.roi_presets import RoiPreset, RoiPresetStore
from optari.roi.roi_utils import NO_CLAMP, IntensityClamp, MeasureScope
from optari.segmentation.segmenter import load_model_registry
from optari.utils.presets import PresetStore
from optari.utils.setup import (
    get_user_models_dir,
    get_user_presets_dir,
    resolve_model_path,
)

logger = logging.getLogger(__name__)

BATCH_TABLE_NAME = "batch_roi_table.xlsx"
BATCH_REPORT_NAME = "batch_report.xlsx"
MEASURE_LAYER_MODES = ("analysis", "all_pa")
INTENSITY_FILTERS = ("none", "clip", "exclude")
ROI_FROM_SCAN = "from_scan"


@dataclass(frozen=True)
class BatchJob:
    """One scan to process, and where its outputs belong."""

    study_path: Path
    scan_path: Path
    scan_info: ScanInfo
    dataset_root: Path

    @property
    def study_rel(self) -> Path:
        """The study folder relative to the dataset root, or its name when it is the
        root.

        Two sites may both hold a ``Study_1``, so the folder name alone does not
        identify a study within the dataset.
        """
        if self.study_path == self.dataset_root:
            return Path(self.study_path.name)
        return self.study_path.relative_to(self.dataset_root)

    @property
    def scan_stem(self) -> str:
        """The file stem (``Scan_3``, ``Scan_3_copy``) or the iThera folder name.

        An unreadable file keeps its suffix, its iThera folder may be listed as well.
        """
        if self.scan_info.kind in ("ithera", "error"):
            return self.scan_path.name
        return self.scan_path.stem

    @property
    def key(self) -> str:
        """Identifier for this scan's outputs, e.g. ``siteA_Study_1_Scan_3``.

        Flattened for use in file names, so ``validate_plan`` checks it is unique.
        """
        return "_".join((*self.study_rel.parts, self.scan_stem))

    @property
    def scan_name(self) -> str:
        """The scan's internal name from its acquisition metadata, or empty if it has
        none.
        """
        return self.scan_info.internal_name or ""


@dataclass(frozen=True)
class OutputSpec:
    """Which outputs a batch run writes per scan: ROI table, HDF5/IPASC export, and
    overlay PNG.
    """

    xlsx: bool = True
    hdf5: bool = False
    # "hdf5": "in_place" writes into the scan files themselves instead of copies.
    hdf5_in_place: bool = False
    ipasc: bool = False
    overlay_png: bool = True
    # Layer-name prefix for the overlay. None means the last layer the run produced.
    overlay_layer: str | None = None


@dataclass
class BatchPlan:
    """A dataset, a set of resolved step settings, and where the results go."""

    jobs: list[BatchJob]
    output_dir: Path
    # The batch preset this plan came from, recorded verbatim in the run's report.
    preset: dict = field(default_factory=dict)
    reconstruction: dict | None = None
    unmixing: dict | None = None
    segmentation: dict | None = None
    roi: RoiPreset | None = None
    # Measure the scan's own ROIs instead of placing one, each on its own frames.
    roi_from_scan: bool = False
    # Layer-name prefix picking the reconstruction everything downstream runs on.
    # None means the reconstruction step's own output, or the scan's default OA layer.
    source: str | None = None
    frame: int | str = "spectral_motion"
    measure: MeasureScope = field(default_factory=MeasureScope)
    # The Annotation dock's ROI Clipping / ROI Exclusion, for every measured layer
    clamp: IntensityClamp = NO_CLAMP
    outputs: OutputSpec = field(default_factory=OutputSpec)

    @property
    def table_path(self) -> Path:
        """Where the run's ROI measurements are written (batch_roi_table.xlsx)."""
        return self.output_dir / BATCH_TABLE_NAME

    @property
    def table_csv_path(self) -> Path:
        """Where measurements are appended during the run (batch_roi_table.csv)."""
        return self.table_path.with_suffix(".csv")

    @property
    def report_path(self) -> Path:
        """Where the run's per-scan status report is written (batch_report.xlsx)."""
        return self.output_dir / BATCH_REPORT_NAME

    @property
    def measures(self) -> bool:
        """Whether this plan measures ROIs at all."""
        return self.roi is not None or self.roi_from_scan

    @property
    def needs_source(self) -> bool:
        """Whether the run analyses a reconstruction: unmixes it, measures on it or
        shows it in the overlay. A pure export does not need one.
        """
        return self.unmixing is not None or self.measures or self.outputs.overlay_png

    @property
    def roi_placement(self) -> str:
        """How the ROI preset asks to be placed. Owned by the preset, not the plan."""
        return self.roi.placement if self.roi is not None else "static"

    @property
    def step_names(self) -> list[str]:
        """The analysis steps this plan will run, in execution order."""
        names = []
        if self.reconstruction is not None:
            names.append("reconstruction")
        if self.segmentation is not None:
            names.append("segmentation")
        if self.unmixing is not None:
            names.append("unmixing")
        if self.roi is not None:
            names.append(f"roi ({self.roi_placement})")
        if self.roi_from_scan:
            names.append("roi (from scan)")
        return names


def _step_preset_name(steps: dict, label: str) -> str | None:
    """The preset a step names, or None if the step is not in the plan.

    A step is just a preset name: everything that step does is the preset's business,
    so there is exactly one place to tune it and one thing to cite.
    """
    if label not in steps:
        return None
    name = steps[label]
    if not isinstance(name, str) or not name.strip():
        raise ValueError(
            f"The {label} step must be a preset name, got {name!r}. "
            "Step settings belong in the step's own preset."
        )
    return name.strip()


def _load_step_preset(steps: dict, step: str) -> dict | None:
    """The preset the plan names for *step* ("reconstruction", "unmixing",
    "segmentation"), or None.
    """
    name = _step_preset_name(steps, step)
    if name is None:
        return None
    try:
        return PresetStore(get_user_presets_dir(step)).load(name)
    except (ValueError, OSError) as exc:
        raise ValueError(f"Could not load {step} preset '{name}': {exc}") from exc


def _measure_scope(spec: dict, all_frames: bool) -> MeasureScope:
    """The batch preset's ``measure`` section as a ``MeasureScope``."""
    if "all_frames" in spec:
        raise ValueError(
            "'all_frames' moved out of 'measure' to the top level of the batch preset."
        )
    mode = str(spec.get("layers", "analysis"))
    if mode not in MEASURE_LAYER_MODES:
        raise ValueError(
            f"Invalid measure.layers '{mode}'. Use one of {MEASURE_LAYER_MODES}."
        )
    return MeasureScope(
        # "analysis" narrows to this run's own chain, which the runner passes
        # explicitly.
        all_layers=mode == "all_pa",
        all_frames=all_frames,
        all_channels=bool(spec.get("all_channels", True)),
        ultrasound=bool(spec.get("ultrasound", False)),
        # A batch ROI is placed on every frame it measures, so each frame's own
        # outline is the only sensible one to use there.
        follow_track=all_frames,
    )


def _intensity_clamp(spec: dict) -> IntensityClamp:
    """The ``measure`` section's intensity filter, named like the table columns that
    record it.
    """
    mode = spec.get("intensity_filter", "none")
    if mode not in INTENSITY_FILTERS:
        raise ValueError(
            f"Invalid measure.intensity_filter {mode!r}. Use one of {INTENSITY_FILTERS}."
        )
    if mode == "none":
        return NO_CLAMP
    low, high = spec.get("filter_min"), spec.get("filter_max")
    for key, bound in (("filter_min", low), ("filter_max", high)):
        number = isinstance(bound, (int, float)) and not isinstance(bound, bool)
        if bound is not None and not (number and math.isfinite(bound)):
            raise ValueError(f"measure.{key} must be a number, got {bound!r}.")
    if low is None and high is None:
        raise ValueError(
            f"The '{mode}' intensity filter needs a minimum, a maximum or both."
        )
    if low is not None and high is not None and low > high:
        raise ValueError(
            f"The intensity filter minimum {low} is above its maximum {high}."
        )
    return IntensityClamp(minimum=low, maximum=high, mode=mode)


def _frame_selector(value) -> int | str:
    """A batch preset's ``frame``: a frame number or a ``FRAME_SELECTORS`` key, spectral
    motion if unset.
    """
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if value is None:
        return "spectral_motion"
    if value in FRAME_SELECTORS:
        return value
    raise ValueError(
        f"Invalid frame selector {value!r}. Use "
        f"{', '.join(repr(s) for s in FRAME_SELECTORS)} or a frame number."
    )


def build_plan(*, root: Path, batch_preset: dict, output_dir: Path) -> BatchPlan:
    """Resolve *batch_preset* against the dataset at *root*.

    Raises ValueError, message safe to show the user, when the preset cannot be
    resolved at all. Problems that need the assembled plan to spot are reported by
    :func:`validate_plan` instead, so the dialog can list them together.
    """
    root = Path(root)
    if not root.is_dir():
        raise ValueError(f"Dataset folder does not exist: {root}")
    steps = batch_preset.get("steps") or {}
    if not isinstance(steps, dict):
        raise ValueError("Batch preset 'steps' must be an object.")

    jobs = [
        BatchJob(study_path=study, scan_path=scan, scan_info=info, dataset_root=root)
        for study, scans in discover_studies(root).items()
        for scan, info in scans.items()
    ]

    reconstruction, unmixing, segmentation = (
        _load_step_preset(steps, step)
        for step in ("reconstruction", "unmixing", "segmentation")
    )

    roi = None
    name = _step_preset_name(steps, "roi")
    roi_from_scan = name == ROI_FROM_SCAN
    if name is not None and not roi_from_scan:
        try:
            roi = RoiPresetStore(get_user_presets_dir("roi")).get(name)
        except (TypeError, ValueError, OSError) as exc:
            raise ValueError(f"Could not load ROI preset '{name}': {exc}") from exc

    outputs_spec = batch_preset.get("outputs") or {}
    # Strict, since a mistyped "in_place" must not quietly turn into copies.
    hdf5 = outputs_spec.get("hdf5", False)
    measure_spec = batch_preset.get("measure") or {}
    if hdf5 not in (True, False, "in_place"):
        raise ValueError(
            f'Invalid outputs.hdf5 {hdf5!r}. Use true, false or "in_place".'
        )
    return BatchPlan(
        jobs=jobs,
        output_dir=Path(output_dir),
        preset=batch_preset,
        reconstruction=reconstruction,
        unmixing=unmixing,
        segmentation=segmentation,
        roi=roi,
        roi_from_scan=roi_from_scan,
        source=(batch_preset.get("source") or None),
        frame=_frame_selector(batch_preset.get("frame")),
        # the scan's ROIs sit on their own frames, so steps and measurement need them
        # all
        measure=_measure_scope(
            measure_spec,
            bool(batch_preset.get("all_frames", False)) or roi_from_scan,
        ),
        clamp=_intensity_clamp(measure_spec),
        outputs=OutputSpec(
            xlsx=bool(outputs_spec.get("xlsx", True)),
            hdf5=hdf5 is True,
            hdf5_in_place=hdf5 == "in_place",
            ipasc=bool(outputs_spec.get("ipasc", False)),
            overlay_png=bool(outputs_spec.get("overlay_png", True)),
            overlay_layer=outputs_spec.get("overlay_layer") or None,
        ),
    )


def validate_plan(plan: BatchPlan) -> list[str]:
    """Everything that would make this run fail or be pointless, reported together.

    Only cross-checks that can be made before loading a scan live here. Per-scan
    failures (wavelengths not acquired, ROI outside the FOV, class absent from a
    frame) are the run's own business and are recorded in its report.
    """
    problems: list[str] = []

    if not plan.jobs:
        problems.append("No scans found in this folder or the folders below it.")
    outputs = plan.outputs
    # The report is always written, but holds no results
    if not (
        (outputs.xlsx and plan.measures)
        or outputs.hdf5
        or outputs.hdf5_in_place
        or outputs.ipasc
        or outputs.overlay_png
    ):
        problems.append(
            "The plan has no output that would keep its results. Switch on an "
            "output, or add an ROI step for the measurement table."
        )
    keys = Counter(job.key for job in plan.jobs)
    clashes = sorted(key for key, count in keys.items() if count > 1)
    if clashes:
        # e.g. "a_b/Scan_1" and "a/b_Scan_1": one would overwrite the other's outputs
        problems.append(
            f"Scans would share output names: {', '.join(clashes)}. Rename a "
            "folder so each study path is unique."
        )

    problems += _validate_reconstruction(plan)
    problems += _validate_segmentation(plan)
    problems += _validate_unmixing(plan)
    problems += _validate_output_dir(plan)
    return problems


def plan_warnings(plan: BatchPlan) -> list[str]:
    """warnings, but dont refuse run."""
    warnings = []
    # An overlay-only preview may show the default layer without being told to
    analyses = plan.unmixing is not None or plan.measures
    if analyses and not plan.source and plan.reconstruction is None:
        warnings.append(
            "No reconstruction step and no reconstruction picked under Analysis, so "
            "each scan's default OA layer will be analysed."
        )
    if plan.source and plan.reconstruction is not None and plan.needs_source:
        warnings.append(
            f"The plan reconstructs, but analyses the layer starting with "
            f"'{plan.source}'. Clear the reconstruction under Analysis to analyse the "
            "new one."
        )
    if plan.measures and not plan.outputs.xlsx:
        warnings.append("The ROI is measured, but the measurement table is off.")
    if plan.outputs.xlsx and not plan.measures:
        warnings.append(
            "The measurement table is on, but without an ROI step it stays empty."
        )

    if plan.outputs.hdf5_in_place:
        others = [job for job in plan.jobs if job.scan_info.kind != "hdf5"]
        if others:
            warnings.append(
                f"{len(others)} scan(s), e.g. {others[0].scan_path.name}, are not "
                "OPTARI HDF5 scans and will fail saving into the scan files."
            )

    # Raw IPASC time series hold neither ultrasound nor images until reconstructed
    ipasc = [job for job in plan.jobs if job.scan_info.kind == "ipasc"]
    if not ipasc:
        return warnings
    example = f"{len(ipasc)} raw IPASC scan(s), e.g. {ipasc[0].scan_path.name},"
    if plan.segmentation is not None:
        warnings.append(f"{example} have no ultrasound and will fail segmentation.")
    if plan.needs_source and plan.reconstruction is None:
        warnings.append(
            f"{example} hold no reconstruction and will fail without a "
            "reconstruction step."
        )
    if plan.frame in ("spectral_motion", "frame_motion"):
        warnings.append(
            f"{example} have no ultrasound to score motion on and use frame 0."
        )
    return warnings


def _validate_reconstruction(plan: BatchPlan) -> list[str]:
    if plan.reconstruction is None:
        return []
    # Learned reconstructions (DeepMB) name their weights, a batch run never downloads.
    model_path = plan.reconstruction.get(
        ReconAttributeTags.ADDITIONAL_PARAMETERS, {}
    ).get("model_path")
    if model_path is None or resolve_model_path(model_path).is_file():
        return []
    return [
        f"Reconstruction weights '{model_path}' are not downloaded. Run the "
        "reconstruction once from the Reconstruction dock to fetch them, then retry."
    ]


def _validate_segmentation(plan: BatchPlan) -> list[str]:
    needs_classes = plan.roi is not None and plan.roi_placement == "auto"
    if plan.segmentation is None:
        if needs_classes:
            return [
                "Auto ROI placement needs a segmentation step, but the plan has none."
            ]
        return []

    try:
        registry = load_model_registry()
    except (OSError, ValueError, KeyError) as exc:
        return [f"Could not read the segmentation model registry: {exc}"]

    model_id = str(plan.segmentation.get("model_id", ""))
    if model_id not in registry:
        return [f"Unknown segmentation model '{model_id}'."]

    config = registry[model_id]
    problems: list[str] = []
    if not (get_user_models_dir() / config.filename).is_file():
        problems.append(
            f"Segmentation weights '{config.filename}' are not downloaded. Run "
            "segmentation once from the Segmentation dock to fetch them, then retry."
        )

    known_ids = set(config.class_names)
    unknown = sorted(
        int(c)
        for c in plan.segmentation.get("selected_class_ids", [])
        if int(c) not in known_ids
    )
    if unknown:
        problems.append(f"Model '{model_id}' has no class id(s) {unknown}.")

    if needs_classes:
        tissue_class = plan.roi.geometry.tissue_class.strip()
        if tissue_class not in set(config.class_names.values()):
            problems.append(
                f"ROI preset '{plan.roi.name}' targets tissue class '{tissue_class}', "
                f"which model '{model_id}' does not produce."
            )
    return problems


def _validate_unmixing(plan: BatchPlan) -> list[str]:
    if plan.unmixing is None:
        return []
    chromophores = list(plan.unmixing.get(UnmixingAttributeTags.SPECTRA, []))
    if not chromophores:
        return ["The unmixing preset selects no chromophores."]
    unknown = [c for c in chromophores if c not in SPECTRA_NAMES]
    if unknown:
        return [f"Unknown chromophore(s): {', '.join(unknown)}."]
    method = plan.unmixing.get(UnmixingAttributeTags.UNMIXING_METHOD, "ls")
    if method not in SpectralUnmixer.METHODS:
        return [
            f"Unknown unmixing method '{method}', "
            f"use one of {', '.join(SpectralUnmixer.METHODS)}."
        ]
    return []


def _validate_output_dir(plan: BatchPlan) -> list[str]:
    output_dir = plan.output_dir
    if not output_dir.is_dir():
        return [f"Output folder does not exist: {output_dir}"]
    # Exported scans inside the dataset would be found as scans by the next run
    roots = {job.dataset_root.resolve() for job in plan.jobs}
    if (plan.outputs.hdf5 or plan.outputs.ipasc) and any(
        output_dir.resolve().is_relative_to(root) for root in roots
    ):
        return [
            "The output folder is inside the dataset folder, so the exported scans "
            "would be picked up as scans next time. Pick a folder outside it."
        ]
    # Refusing beats overwriting: a previous run's table is somebody's analysis.
    existing = [
        path.name
        for path in (plan.table_path, plan.table_csv_path, plan.report_path)
        if path.exists()
    ]
    if existing:
        return [
            f"Output folder already contains {', '.join(existing)}. "
            "Pick an empty folder so an earlier run is not overwritten."
        ]
    probe = output_dir / ".optari-batch-write-test"
    try:
        probe.touch()
        probe.unlink()
    except OSError:
        return [f"Output folder is not writable: {output_dir}"]
    return []


def describe_plan(plan: BatchPlan) -> str:
    """The resolved settings, as shown in the batch window before the run."""
    lines = [
        f"Scans:      {len(plan.jobs)} in {len({job.study_path for job in plan.jobs})} study folder(s)",
        f"Steps:      {' -> '.join(plan.step_names) or 'none'}",
        f"Frame:      {FRAME_SELECTORS.get(plan.frame, plan.frame)}",
    ]
    if plan.reconstruction is not None:
        lines.append(
            "Recon:      "
            f"{plan.reconstruction.get('RECONSTRUCTION_ALGORITHM', 'unknown')} @ "
            f"{plan.reconstruction.get('RECONSTRUCTION_SPEED_OF_SOUND', '?')} m/s"
        )
    if plan.unmixing is not None:
        lines.append(f"Unmixing:   {', '.join(plan.unmixing.get('SPECTRA', []))}")
    if plan.segmentation is not None:
        lines.append(f"Model:      {plan.segmentation.get('model_id', '?')}")
    if plan.roi is not None:
        lines.append(
            f"ROI:        {plan.roi.name} ({plan.roi_placement}, "
            f"tissue class '{plan.roi.geometry.tissue_class}')"
        )
    if plan.roi_from_scan:
        lines.append("ROI:        the scan's own, each on the frames it is drawn on")

    # A pure export analyses nothing, so no naming a layer is needed
    if plan.needs_source:
        if plan.source:
            source = f"layer starting with '{plan.source}'"
        elif plan.reconstruction is not None:
            source = "the reconstruction produced by this plan"
        else:
            source = "the scan's default OA layer"
        lines.append(f"Analyse:    {source}")
    if plan.measures:
        scope = plan.measure
        layers = (
            "every OA layer in the scan"
            if scope.all_layers
            else "that layer and what is unmixed from it"
        )
        channels = (
            "all channels"
            if scope.all_layers or scope.all_channels
            else "current wavelength (derived layers: all channels)"
        )
        lines.append(
            "Measure:    "
            f"{layers}, "
            f"{'all frames' if scope.all_frames else 'analysis frame'}, "
            f"{channels}"
        )
        clamp = plan.clamp
        if clamp.label != "none":
            low = "no minimum" if clamp.minimum is None else clamp.minimum
            high = "no maximum" if clamp.maximum is None else clamp.maximum
            lines.append(f"Filter:     {clamp.mode} to {low} … {high}")
    wanted = [
        name
        for name, on in (
            ("measurement table", plan.outputs.xlsx),
            ("HDF5 copy", plan.outputs.hdf5),
            ("HDF5 into the scan files", plan.outputs.hdf5_in_place),
            ("IPASC", plan.outputs.ipasc),
            ("overlay PNG", plan.outputs.overlay_png),
        )
        if on
    ]
    lines.append(f"Outputs:    {', '.join(wanted) or 'none'}")
    lines.append(f"Folder:     {plan.output_dir}")
    return "\n".join(lines)
