"""Batch processing window: pick a dataset and a plan, review it, then run it.

The window is a view. Resolving and checking a plan lives in ``optari.batch.plan``
and running it in ``optari.batch.runner``, so both stay testable without Qt.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

from qtpy.QtCore import Qt
from qtpy.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from optari.batch.plan import (
    ROI_FROM_SCAN,
    build_plan,
    describe_plan,
    plan_warnings,
    validate_plan,
)
from optari.batch.runner import BatchRunner
from optari.config.config import FRAME_SELECTORS
from optari.utils.misc import parse_float_input
from optari.utils.presets import PresetStore
from optari.utils.setup import get_user_presets_dir
from optari.widgets.dock_helpers import (
    add_preset_to_combo,
    create_number_edit,
    create_preset_controls,
    create_right_dock_shell,
    populate_preset_combo,
    remove_selected_preset,
    show_status_error,
)

logger = logging.getLogger(__name__)

SCAN_COLUMNS = ["", "Study", "Scan", "Name", "Format", "Status"]
INCLUDE_COLUMN = 0
STATUS_COLUMN = 5

STEP_LABELS = {
    "reconstruction": "Reconstruction",
    "segmentation": "Segmentation",
    "unmixing": "Unmixing",
    "roi": "ROI",
}
# measure.intensity_filter values by the label the form shows
INTENSITY_FILTERS = {"None": "none", "Clip": "clip", "Exclude": "exclude"}
# outputs.hdf5 values by the label the form shows
HDF5_MODES = {"No": False, "Copy": True, "Into scan files": "in_place"}


class BatchDialog(QDialog):
    """Plan a batch run over a dataset, then watch it happen.

    Two phases in one window: build and check a plan, then run it with a status per
    scan. The plan stays on screen during the run so failures can be read in place.
    """

    def __init__(self, parent, controller):
        super().__init__(parent)
        self.controller = controller
        self.setWindowTitle("OPTARI Batch Processing")
        self.setMinimumSize(1100, 560)

        self._preset_store = PresetStore(get_user_presets_dir("batch"))
        self._loaded_preset: dict = {}
        # Set while the form is filled in code, so each change does not re-render
        self._updating = False
        self._plan = None
        self._runner = None
        self._row_for_key: dict[str, int] = {}
        self._running = False

        # Settings on the left
        preview = self._build_preview()
        settings_shell, settings = create_right_dock_shell()
        settings.setContentsMargins(0, 0, 0, 0)
        settings.addWidget(self._build_inputs())
        settings.addWidget(self._build_form())
        settings.addStretch(1)
        columns = QHBoxLayout()
        columns.addWidget(settings_shell, stretch=2)
        columns.addWidget(preview, stretch=3)

        layout = QVBoxLayout(self)
        layout.addLayout(columns, stretch=1)
        layout.addLayout(self._build_actions())

        self._fill_step_combos()
        populate_preset_combo(self.preset_combo, self._preset_store)
        self.on_preset_changed()
        # Never narrower than the form, since the scroll area only scrolls vertically.
        scroll_area = settings_shell.findChild(QScrollArea)
        settings_shell.setMinimumWidth(
            settings.parentWidget().minimumSizeHint().width()
            + scroll_area.verticalScrollBar().sizeHint().width()
            + 2 * scroll_area.frameWidth()
        )

    # ============ construction ============
    def _build_inputs(self) -> QWidget:
        box = QGroupBox("Dataset and preset")
        form = QFormLayout(box)
        # macOS keeps form fields at their size hint, which cuts the paths short
        form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)

        self.root_edit = QLineEdit()
        self.root_edit.setPlaceholderText(
            "Folder with scans, or with study folders that hold them"
        )
        self.root_edit.textChanged.connect(self.discard_plan)
        form.addRow("Dataset folder", _with_browse(self.root_edit, self.on_browse_root))

        self.output_edit = QLineEdit()
        self.output_edit.setPlaceholderText("Empty folder for the results")
        self.output_edit.textChanged.connect(self.discard_plan)
        form.addRow(
            "Output folder",
            _with_browse(self.output_edit, self.on_browse_output),
        )

        (
            self.preset_combo,
            self.save_preset_button,
            self.remove_preset_button,
            self._preset_actions,
        ) = create_preset_controls()
        _fixed_width(self.preset_combo)
        self.preset_combo.setToolTip("Selecting a preset loads it into the form below")
        self.preset_combo.currentIndexChanged.connect(self.on_preset_changed)
        self.save_preset_button.clicked.connect(self.on_save_preset_clicked)
        self.remove_preset_button.clicked.connect(self.on_remove_preset_clicked)
        import_preset_button = QPushButton("Import Preset")
        import_preset_button.setToolTip(
            "Copy a batch preset file into your preset folder"
        )
        import_preset_button.clicked.connect(self.on_import_preset_clicked)
        self._preset_actions.layout().addWidget(import_preset_button)
        form.addRow("Batch preset", self.preset_combo)
        preset_actions = QHBoxLayout()
        preset_actions.addWidget(self._preset_actions)
        preset_actions.addStretch(1)
        form.addRow("", preset_actions)

        self.description_label = QLabel()
        self.description_label.setWordWrap(True)
        self.description_label.setStyleSheet("color: gray;")
        form.addRow("", self.description_label)
        return box

    def _build_form(self) -> QWidget:
        self.form_box = QWidget()
        layout = QVBoxLayout(self.form_box)
        layout.setContentsMargins(0, 0, 0, 0)

        steps_box = QGroupBox("Steps")
        steps = QGridLayout(steps_box)
        self.step_boxes: dict[str, QCheckBox] = {}
        self.step_combos: dict[str, QComboBox] = {}
        for row, (step, label) in enumerate(STEP_LABELS.items()):
            box, combo = QCheckBox(label), QComboBox()
            _fixed_width(combo)
            box.toggled.connect(self.on_form_changed)
            combo.currentIndexChanged.connect(self.on_form_changed)
            steps.addWidget(box, row, 0)
            steps.addWidget(combo, row, 1)
            self.step_boxes[step], self.step_combos[step] = box, combo
        steps.setColumnStretch(1, 1)
        layout.addWidget(steps_box)

        analysis_box = QGroupBox("Analysis")
        analysis = QFormLayout(analysis_box)
        analysis.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
        self.source_combo = QComboBox()
        self.source_combo.setEditable(True)
        _fixed_width(self.source_combo)
        self.source_combo.addItems(["", "Recon: iThera"])
        self.source_combo.lineEdit().setPlaceholderText("The new one, else the default")
        self.source_combo.setToolTip(
            "Layer-name prefix of the reconstruction to analyse, e.g. 'Recon: iThera' "
            "for the one stored in the scan. Empty: the reconstruction this plan "
            "makes, or the scan's default OA layer without a reconstruction step."
        )
        self.source_combo.currentTextChanged.connect(self.on_form_changed)
        analysis.addRow("Reconstruction", self.source_combo)

        self.frame_combo = QComboBox()
        for selector, label in FRAME_SELECTORS.items():
            self.frame_combo.addItem(label, userData=selector)
        self.frame_combo.addItem("Fixed index", userData="index")
        self.frame_combo.setToolTip(
            "Where a static ROI is drawn and which frame the overlay and report use. "
            "See Frame Quality Control for the motion options."
        )
        self.frame_spin = QSpinBox()
        self.frame_spin.setRange(0, 100000)
        self.all_frames_box = QCheckBox("Every frame")
        self.all_frames_box.setToolTip(
            "Run every step and measure on every frame instead of the anchor frame "
            "only. Always on for ROIs stored in the scan."
        )
        for signal in (
            self.frame_combo.currentIndexChanged,
            self.frame_spin.valueChanged,
            self.all_frames_box.toggled,
        ):
            signal.connect(self.on_form_changed)
        analysis.addRow(
            "Anchor frame", _row(self.frame_combo, self.frame_spin, self.all_frames_box)
        )

        self.all_layers_box = QCheckBox("All OA layers")
        self.all_layers_box.setToolTip(
            "Measure every OA layer in the scan, not only the analysed reconstruction "
            "and what this run unmixes from it"
        )
        self.all_channels_box = QCheckBox("All wavelengths")
        self.ultrasound_box = QCheckBox("Ultrasound")
        for box in (self.all_layers_box, self.all_channels_box, self.ultrasound_box):
            box.toggled.connect(self.on_form_changed)
        analysis.addRow(
            "Measure",
            _row(
                self.all_layers_box,
                self.all_channels_box,
                self.ultrasound_box,
                fill=False,
            ),
        )

        self.filter_combo = QComboBox()
        self.filter_combo.addItems(INTENSITY_FILTERS)
        self.filter_combo.setToolTip(
            "Like ROI Clipping and ROI Exclusion in the Annotation dock. Exclude also changes the pixel count and ROI size. The range applies to every "
            "measured layer, including unmixed layers, sO2 and the ultrasound."
        )
        self.filter_min_edit = create_number_edit(placeholder="no minimum")
        self.filter_max_edit = create_number_edit(placeholder="no maximum")
        self.filter_combo.currentIndexChanged.connect(self.on_form_changed)
        for edit in (self.filter_min_edit, self.filter_max_edit):
            edit.textChanged.connect(self.on_form_changed)
        analysis.addRow(
            "Intensity filter",
            _row(self.filter_combo, self.filter_min_edit, self.filter_max_edit),
        )
        layout.addWidget(analysis_box)

        outputs_box = QGroupBox("Outputs")
        self.xlsx_box = QCheckBox("Measurement table")
        self.overlay_box = QCheckBox("Overlay PNG of")
        self.overlay_edit = QLineEdit()
        self.overlay_edit.setPlaceholderText("the last layer made")
        self.overlay_edit.setToolTip("Layer-name prefix of the layer the overlay shows")
        self.hdf5_combo = QComboBox()
        self.hdf5_combo.addItems(HDF5_MODES)
        self.hdf5_combo.setToolTip(
            "Copy: write each scan to hdf5/ in the output folder. Into scan files: "
            "save the run's layers and ROIs into the OPTARI HDF5 scans themselves."
        )
        self.ipasc_box = QCheckBox("IPASC")
        for box in (self.xlsx_box, self.overlay_box, self.ipasc_box):
            box.toggled.connect(self.on_form_changed)
        self.overlay_edit.textChanged.connect(self.on_form_changed)
        self.hdf5_combo.currentIndexChanged.connect(self.on_form_changed)
        outputs = QGridLayout(outputs_box)
        outputs.addWidget(self.xlsx_box, 0, 0)
        outputs.addWidget(self.ipasc_box, 0, 1)
        outputs.addWidget(self.overlay_box, 1, 0)
        outputs.addWidget(self.overlay_edit, 1, 1)
        outputs.addWidget(QLabel("HDF5"), 2, 0)
        outputs.addWidget(self.hdf5_combo, 2, 1)
        outputs.setColumnStretch(1, 1)
        layout.addWidget(outputs_box)
        return self.form_box

    def _build_preview(self) -> QWidget:
        box = QGroupBox("Validation")
        layout = QVBoxLayout(box)

        self.settings_view = QPlainTextEdit()
        self.settings_view.setReadOnly(True)
        # What Save Preset writes. Read-only, the form is the one way to change it.
        self.json_view = QPlainTextEdit()
        self.json_view.setReadOnly(True)
        self.json_view.setLineWrapMode(QPlainTextEdit.NoWrap)
        tabs = QTabWidget()
        tabs.addTab(self.settings_view, "Resolved plan")
        tabs.addTab(self.json_view, "JSON")
        tabs.setMaximumHeight(200)
        layout.addWidget(tabs)

        self.problems_label = QLabel()
        self.problems_label.setWordWrap(True)
        self.problems_label.setStyleSheet("color: palette(link-visited);")
        layout.addWidget(self.problems_label)

        self.scans_table = QTableWidget(0, len(SCAN_COLUMNS))
        self.scans_table.setHorizontalHeaderLabels(SCAN_COLUMNS)
        self.scans_table.verticalHeader().setVisible(False)
        self.scans_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.scans_table.setSelectionMode(QAbstractItemView.NoSelection)
        header = self.scans_table.horizontalHeader()
        header.setSectionResizeMode(INCLUDE_COLUMN, QHeaderView.ResizeToContents)
        for column in range(1, len(SCAN_COLUMNS)):
            header.setSectionResizeMode(column, QHeaderView.Stretch)
        layout.addWidget(self.scans_table, stretch=1)

        self.select_all_box = QCheckBox("Include all scans")
        self.select_all_box.setChecked(True)
        self.select_all_box.toggled.connect(self.on_select_all_toggled)
        layout.addWidget(self.select_all_box)
        return box

    def _build_actions(self) -> QHBoxLayout:
        row = QHBoxLayout()
        self.progress_bar = QProgressBar()
        self.progress_bar.setVisible(False)
        row.addWidget(self.progress_bar, stretch=1)

        self.status_label = QLabel("")
        self.status_label.setWordWrap(True)
        row.addWidget(self.status_label, stretch=2)

        self.validate_button = QPushButton("Validate")
        self.validate_button.setToolTip(
            "Find the scans and check the plan against them"
        )
        self.validate_button.clicked.connect(self.refresh_plan)
        row.addWidget(self.validate_button)

        self.run_button = QPushButton("Run")
        self.run_button.clicked.connect(self.on_run_clicked)
        row.addWidget(self.run_button)

        self.cancel_button = QPushButton("Cancel")
        self.cancel_button.setEnabled(False)
        self.cancel_button.clicked.connect(self.on_cancel_clicked)
        row.addWidget(self.cancel_button)

        self.close_button = QPushButton("Close")
        self.close_button.clicked.connect(self.close)
        row.addWidget(self.close_button)
        return row

    # ============ preset editing ============
    def on_preset_changed(self) -> None:
        """Load the selected preset into the form."""
        preset_path = self.preset_combo.currentData()
        try:
            preset = {} if preset_path is None else self._preset_store.load(preset_path)
        except (ValueError, OSError) as exc:
            show_status_error(self.status_label, f"Could not read preset: {exc}")
            return
        self._loaded_preset = preset
        # Drops the "(missing)" entries the previous preset may have added
        self._fill_step_combos()
        self._show_description()
        unshown = self._set_form(preset)
        if unshown:
            self._set_problems([], warnings=unshown)

    def on_save_preset_clicked(self) -> None:
        plan_dict = self._form_preset()
        answer = _prompt_batch_preset(
            self,
            self.preset_combo.currentText() or "batch_plan",
            plan_dict.get("description", ""),
        )
        if answer is None:
            return
        name, description = answer
        plan_dict.pop("description", None)
        if description := description.strip():
            plan_dict = {"description": description, **plan_dict}
        try:
            preset_path = self._preset_store.save(name, plan_dict, overwrite=True)
        except (ValueError, OSError) as exc:
            show_status_error(self.status_label, f"Could not save preset: {exc}")
            return
        # The form already shows the saved values, only the description is new
        self._loaded_preset = plan_dict
        self._show_description()
        self.json_view.setPlainText(json.dumps(plan_dict, indent=2))
        if self.preset_combo.findText(preset_path.stem) < 0:
            add_preset_to_combo(self.preset_combo, preset_path)
        self.status_label.setText(f"Saved preset: {preset_path.name}")

    def _show_description(self) -> None:
        description = self._loaded_preset.get("description")
        self.description_label.setText(str(description or ""))
        self.description_label.setVisible(description is not None)

    def on_import_preset_clicked(self) -> None:
        source, _ = QFileDialog.getOpenFileName(
            self, "Import batch preset", "", "Batch preset (*.json)"
        )
        if not source:
            return
        source = Path(source)
        try:
            preset = self._preset_store.load(source)
        except (ValueError, OSError) as exc:
            show_status_error(self.status_label, f"Could not import preset: {exc}")
            return
        # Catches a step preset picked by mistake, which would load as an empty plan
        if not isinstance(preset.get("steps"), dict):
            show_status_error(
                self.status_label,
                f"Could not import preset: {source.name} has no steps, "
                "so it is not a batch preset.",
            )
            return
        index = self.preset_combo.findText(source.stem)
        if index >= 0:
            replace = QMessageBox.question(
                self,
                "Import Preset",
                f"A batch preset named '{source.stem}' already exists. Replace it?",
            )
            if replace != QMessageBox.Yes:
                return
        try:
            preset_path = self._preset_store.save(source.stem, preset, overwrite=True)
        except (ValueError, OSError) as exc:
            show_status_error(self.status_label, f"Could not import preset: {exc}")
            return
        if index < 0:
            add_preset_to_combo(self.preset_combo, preset_path)
        else:
            self.preset_combo.setCurrentIndex(index)
            # re-read, in case the replaced preset was the one already selected
            self.on_preset_changed()
        self.status_label.setText(f"Imported preset: {preset_path.name}")

    def on_remove_preset_clicked(self) -> None:
        try:
            removed_path, removed = remove_selected_preset(
                self.preset_combo, self._preset_store
            )
        except OSError as exc:
            show_status_error(self.status_label, f"Could not remove preset: {exc}")
            return
        if removed:
            self.status_label.setText(f"Removed preset: {removed_path.name}")
            self.on_preset_changed()

    def _fill_step_combos(self) -> None:
        """List each step's saved presets. A step without any can't be checked."""
        self._updating = True
        try:
            for step, combo in self.step_combos.items():
                combo.clear()
                if step == "roi":
                    combo.addItem("ROIs stored in the scan", userData=ROI_FROM_SCAN)
                for path in PresetStore(get_user_presets_dir(step)).list_paths():
                    combo.addItem(path.stem, userData=path.stem)
                self.step_boxes[step].setEnabled(combo.count() > 0)
        finally:
            self._updating = False

    def _set_form(self, preset: dict) -> list[str]:
        """Show *preset* in the form and return what it could not show."""
        unshown = []
        steps = preset.get("steps") or {}
        frame = preset.get("frame")
        frame = "spectral_motion" if frame is None else frame
        is_index = isinstance(frame, int) and not isinstance(frame, bool)
        measure = preset.get("measure") or {}
        outputs = preset.get("outputs") or {}
        hdf5 = outputs.get("hdf5", False)

        self._updating = True
        try:
            for step, box in self.step_boxes.items():
                name = steps.get(step)
                box.setChecked(name is not None)
                if name is None:
                    continue
                combo = self.step_combos[step]
                # Kept visible, so Validate names the preset that is missing
                if combo.findData(name) < 0:
                    combo.addItem(f"{name} (missing)", userData=name)
                    box.setEnabled(True)
                combo.setCurrentIndex(combo.findData(name))
            unshown += [
                f"Unknown step '{step}'." for step in steps.keys() - STEP_LABELS.keys()
            ]

            self.source_combo.setEditText(preset.get("source") or "")
            if not is_index and frame not in FRAME_SELECTORS:
                unshown.append(f"Unknown frame {frame!r}, Motion (Spectral) is shown.")
                frame = "spectral_motion"
            self.frame_combo.setCurrentIndex(
                self.frame_combo.findData("index" if is_index else frame)
            )
            self.frame_spin.setValue(frame if is_index else 0)
            self.all_frames_box.setChecked(bool(preset.get("all_frames", False)))

            layers = measure.get("layers", "analysis")
            if layers not in ("analysis", "all_pa"):
                unshown.append(f"Unknown measure layers {layers!r}.")
            self.all_layers_box.setChecked(layers == "all_pa")
            self.all_channels_box.setChecked(bool(measure.get("all_channels", True)))
            self.ultrasound_box.setChecked(bool(measure.get("ultrasound", False)))
            mode = measure.get("intensity_filter", "none")
            filter_label = next(
                (label for label, value in INTENSITY_FILTERS.items() if value == mode),
                None,
            )
            if filter_label is None:
                unshown.append(f"Unknown intensity filter {mode!r}, None is shown.")
            self.filter_combo.setCurrentText(filter_label or "None")
            for edit, key in (
                (self.filter_min_edit, "filter_min"),
                (self.filter_max_edit, "filter_max"),
            ):
                bound = measure.get(key)
                edit.setText("" if bound is None else str(bound))

            self.xlsx_box.setChecked(bool(outputs.get("xlsx", True)))
            self.overlay_box.setChecked(bool(outputs.get("overlay_png", True)))
            self.overlay_edit.setText(outputs.get("overlay_layer") or "")
            hdf5_label = {False: "No", True: "Copy", "in_place": "Into scan files"}.get(
                hdf5
            )
            if hdf5_label is None:
                unshown.append(f"Unknown HDF5 output {hdf5!r}, No is shown.")
            self.hdf5_combo.setCurrentText(hdf5_label or "No")
            self.ipasc_box.setChecked(bool(outputs.get("ipasc", False)))
        finally:
            self._updating = False
        self.on_form_changed()
        return [f"Preset: {problem}" for problem in unshown]

    def _form_preset(self) -> dict:
        """The loaded preset with the form's values."""
        frame = self.frame_combo.currentData()
        return {
            **self._loaded_preset,
            "steps": {
                step: self.step_combos[step].currentData()
                for step, box in self.step_boxes.items()
                if box.isChecked()
            },
            "source": self.source_combo.currentText().strip() or None,
            "frame": self.frame_spin.value() if frame == "index" else frame,
            "all_frames": self.all_frames_box.isChecked(),
            "measure": {
                **(self._loaded_preset.get("measure") or {}),
                "layers": "all_pa" if self.all_layers_box.isChecked() else "analysis",
                "all_channels": self.all_channels_box.isChecked(),
                "ultrasound": self.ultrasound_box.isChecked(),
                "intensity_filter": INTENSITY_FILTERS[self.filter_combo.currentText()],
                "filter_min": parse_float_input(self.filter_min_edit.text()),
                "filter_max": parse_float_input(self.filter_max_edit.text()),
            },
            "outputs": {
                **(self._loaded_preset.get("outputs") or {}),
                "xlsx": self.xlsx_box.isChecked(),
                "hdf5": HDF5_MODES[self.hdf5_combo.currentText()],
                "ipasc": self.ipasc_box.isChecked(),
                "overlay_png": self.overlay_box.isChecked(),
                "overlay_layer": self.overlay_edit.text().strip() or None,
            },
        }

    def on_form_changed(self) -> None:
        """Keep the form consistent, show its JSON and drop the checked plan."""
        if self._updating:
            return
        for step, box in self.step_boxes.items():
            self.step_combos[step].setEnabled(box.isChecked())
        # build_plan measures stored ROIs on every frame regardless, so say so
        roi_from_scan = (
            self.step_boxes["roi"].isChecked()
            and self.step_combos["roi"].currentData() == ROI_FROM_SCAN
        )
        if roi_from_scan:
            self.all_frames_box.setChecked(True)
        self.all_frames_box.setEnabled(not roi_from_scan)
        measures = self.step_boxes["roi"].isChecked()
        for widget in (
            self.all_layers_box,
            self.all_channels_box,
            self.ultrasound_box,
            self.filter_combo,
        ):
            widget.setEnabled(measures)
        filters = measures and self.filter_combo.currentText() != "None"
        for edit in (self.filter_min_edit, self.filter_max_edit):
            edit.setEnabled(filters)
        self.frame_spin.setEnabled(self.frame_combo.currentData() == "index")
        self.overlay_edit.setEnabled(self.overlay_box.isChecked())
        self.json_view.setPlainText(json.dumps(self._form_preset(), indent=2))
        self.discard_plan()

    # ============ plan preview ============
    def on_browse_root(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "Select dataset folder")
        if folder:
            self.root_edit.setText(folder)

    def on_browse_output(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "Select output folder")
        if folder:
            self.output_edit.setText(folder)

    def on_select_all_toggled(self, checked: bool) -> None:
        for row in range(self.scans_table.rowCount()):
            item = self.scans_table.item(row, INCLUDE_COLUMN)
            if item is not None:
                item.setCheckState(Qt.Checked if checked else Qt.Unchecked)

    def discard_plan(self) -> None:
        """An input changed, so the checked plan no longer matches it."""
        self._plan = None
        self._row_for_key = {}
        self.scans_table.setRowCount(0)
        self.settings_view.setPlainText("")
        self.problems_label.setText(
            "Press Validate to find the scans and check the plan."
        )
        self.run_button.setEnabled(False)

    def refresh_plan(self) -> None:
        """Rebuild the plan from the current inputs and report what is wrong with it."""
        self.discard_plan()
        root = self.root_edit.text().strip()
        output = self.output_edit.text().strip()
        if not (root and output):
            self._set_problems(["Pick a dataset folder and an output folder."])
            return
        batch_preset = self._form_preset()

        # Discovering a large dataset can take a while, so show a status message and
        # change the cursor.
        previous_status = self.status_label.text()
        self.status_label.setText("Scanning dataset folder…")
        self.status_label.repaint()
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            plan = build_plan(
                root=Path(root),
                batch_preset=batch_preset,
                output_dir=Path(output),
            )
        except ValueError as exc:
            self._set_problems([str(exc)])
            return
        finally:
            QApplication.restoreOverrideCursor()
            self.status_label.setText(previous_status)

        self._plan = plan
        self.settings_view.setPlainText(describe_plan(plan))
        self._fill_scans_table(plan)
        self._set_problems(validate_plan(plan), warnings=plan_warnings(plan))

    def _fill_scans_table(self, plan) -> None:
        self._row_for_key = {}
        self.scans_table.setRowCount(len(plan.jobs))
        for row, job in enumerate(plan.jobs):
            include = QTableWidgetItem()
            include.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled)
            include.setCheckState(Qt.Checked)
            self.scans_table.setItem(row, INCLUDE_COLUMN, include)
            for column, text in enumerate(
                (
                    job.study_rel.as_posix(),
                    job.scan_path.name,
                    job.scan_name,
                    job.scan_info.kind,
                ),
                start=1,
            ):
                self.scans_table.setItem(row, column, QTableWidgetItem(text))
            self.scans_table.setItem(row, STATUS_COLUMN, QTableWidgetItem("pending"))
            self._row_for_key[job.key] = row

    def _set_problems(self, problems: list[str], warnings: list[str] = ()) -> None:
        """Problems hold the run back; warnings are said out loud and let it through."""
        lines = [f"✗ {p}" for p in problems] + [f"! {w}" for w in warnings]
        self.problems_label.setText("\n".join(lines))
        self.run_button.setEnabled(not problems and self._plan is not None)

    def _included_jobs(self) -> list:
        return [
            job
            for row, job in enumerate(self._plan.jobs)
            if self.scans_table.item(row, INCLUDE_COLUMN).checkState() == Qt.Checked
        ]

    # ============ running ============
    def on_run_clicked(self) -> None:
        if self._plan is None:
            return
        if self.controller.task_running:
            show_status_error(
                self.status_label, "Another task is running. Wait for it to finish."
            )
            return

        jobs = self._included_jobs()
        if not jobs:
            show_status_error(self.status_label, "No scans selected.")
            return

        confirm = QMessageBox.question(
            self,
            "Run batch",
            f"Process {len(jobs)} scan(s) into\n{self._plan.output_dir}?\n\n"
            "The viewer will work through the dataset and should be left alone.",
        )
        if confirm != QMessageBox.Yes:
            return
        # Only now: answering No must leave the unchecked scans in the plan.
        self._plan.jobs = jobs
        self._fill_scans_table(self._plan)

        self._set_running(True)
        self.progress_bar.setRange(0, len(jobs))
        self.progress_bar.setValue(0)

        self._runner = BatchRunner(
            self.controller,
            self._plan,
            on_progress=self.on_job_progress,
            on_finished=self.on_run_finished,
        )
        self._runner.start()

    def on_cancel_clicked(self) -> None:
        if self._runner is not None:
            self.status_label.setText("Cancelling after the current step…")
            self._runner.cancel()

    def on_job_progress(self, job, status: str) -> None:
        row = self._row_for_key.get(job.key)
        if row is not None:
            self.scans_table.item(row, STATUS_COLUMN).setText(status)
            self.scans_table.scrollToItem(self.scans_table.item(row, STATUS_COLUMN))
        if status == "running":
            self.status_label.setText(
                f"Processing {job.study_rel.as_posix()} / {job.scan_path.name}"
            )
            return
        # The report already counts finished scans, the bar just mirrors it.
        finished = sum(
            n for s, n in self._runner.report.counts().items() if s != "running"
        )
        self.progress_bar.setValue(finished)

    def on_run_finished(self) -> None:
        """Leave the finished run on screen. Re-planning is an explicit next action.

        Rebuilding the plan here would reset every row to "pending" and replace the
        results with a complaint that the output folder is now occupied, which reads
        as if the run had not happened.
        """
        self._set_running(False)
        report = self._runner.report
        failures = report.failures
        for entry in failures:
            logger.warning(
                "batch failure: %s/%s at %s: %s",
                entry.study,
                entry.scan,
                entry.failed_step,
                entry.message,
            )

        aborted = self._runner.aborted
        self.status_label.setText(
            f"{'Aborted' if aborted else 'Finished'}. {report.summary()}. "
            f"Results in {self._plan.output_dir}"
        )

        detail = f"{report.summary()}\n\nResults written to:\n{self._plan.output_dir}"
        if aborted:
            QMessageBox.critical(
                self,
                "Batch aborted",
                f"{detail}\n\nThe run stopped early: {aborted}\n\nScans that were "
                "not processed are marked 'not run' in batch_report.xlsx. Details are "
                "in the run log.",
            )
        elif failures:
            names = "\n".join(
                f"  {e.study}/{e.scan} ({e.failed_step}): {e.message}"
                for e in failures[:8]
            )
            more = f"\n  … and {len(failures) - 8} more" if len(failures) > 8 else ""
            QMessageBox.warning(
                self,
                "Batch finished with failures",
                f"{detail}\n\nFailed scans:\n{names}{more}\n\n"
                "Full detail is in batch_report.xlsx and the run log.",
            )
        else:
            QMessageBox.information(self, "Batch finished", detail)

    def _set_running(self, running: bool) -> None:
        self._running = running
        self.progress_bar.setVisible(running)
        # after the run, running again needs a fresh Validate
        self.run_button.setEnabled(False)
        self.cancel_button.setEnabled(running)
        self.close_button.setEnabled(not running)
        for widget in (
            self.root_edit,
            self.output_edit,
            self.preset_combo,
            self._preset_actions,
            self.form_box,
            self.validate_button,
            self.select_all_box,
        ):
            widget.setEnabled(not running)

    def showEvent(self, event) -> None:
        """Re-list the step presets, which may have been saved in the docks while
        this window was closed.
        """
        super().showEvent(event)
        if self._running or event.spontaneous():
            return
        preset = self._form_preset()
        self._fill_step_combos()
        self._set_form(preset)

    def reject(self) -> None:
        """Refuse to close mid-run: the runner drives the viewer this window owns."""
        if self._running:
            show_status_error(self.status_label, "Cancel the run before closing.")
            return
        super().reject()


def _prompt_batch_preset(
    parent: QWidget, name: str, description: str
) -> tuple[str, str] | None:
    """Ask for a batch preset's name and description, ``None`` when cancelled."""
    dialog = QDialog(parent)
    dialog.setWindowTitle("Save Preset")
    form = QFormLayout(dialog)
    name_edit = QLineEdit(name)
    description_edit = QLineEdit(description)
    description_edit.setMinimumWidth(400)
    description_edit.setToolTip("Shown under the preset selector")
    form.addRow("Preset name:", name_edit)
    form.addRow("Description (optional):", description_edit)
    buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
    buttons.accepted.connect(dialog.accept)
    buttons.rejected.connect(dialog.reject)
    form.addRow(buttons)
    if dialog.exec() != QDialog.Accepted:
        return None
    return name_edit.text(), description_edit.text()


def _with_browse(edit: QLineEdit, on_browse) -> QWidget:
    button = QPushButton("Browse…")
    button.clicked.connect(on_browse)
    return _row(edit, button)


def _row(*widgets: QWidget, fill: bool = True) -> QWidget:
    """Widgets side by side. With *fill* the first one takes the spare width,
    otherwise they pack to the left.
    """
    container = QWidget()
    row = QHBoxLayout(container)
    row.setContentsMargins(0, 0, 0, 0)
    for i, widget in enumerate(widgets):
        row.addWidget(widget, stretch=int(fill and i == 0))
    if not fill:
        row.addStretch(1)
    return container


def _fixed_width(combo: QComboBox) -> None:
    """Size *combo* by a fixed text length, so it doesn't expand with long content."""
    combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
    combo.setMinimumContentsLength(18)
