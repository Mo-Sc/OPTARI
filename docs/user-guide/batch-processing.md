# Batch Processing

Batch mode applies one saved analysis to a whole dataset without supervision. The intended workflow is to tune the analysis on a single representative scan in the GUI, save each step as a preset, and then point batch mode at the study folder. Because batch mode drives the same controllers the docks do, the numbers it writes are the numbers you would have produced by hand.

Open it from the menu bar: **OPTARI → Batch Processing…**


![Batch Mode](../assets/screenshots/ss_batchmode.png)


## Before you start

Batch mode runs presets, it does not create them. Set up and save the presets you want first:

| Step | Where you tune it | Preset folder |
| --- | --- | --- |
| Reconstruction | Reconstruction dock | `~/.optari/config/presets/reconstruction` |
| Segmentation | Segmentation dock | `~/.optari/config/presets/segmentation` |
| Unmixing | Unmixing dock | `~/.optari/config/presets/unmixing` |
| ROI | Annotation dock, **Save ROI preset** | `~/.optari/config/presets/roi` |

## The batch preset

The batch window has two columns. On the left you set up the run: the dataset and output folders and a **Batch preset** at the top, then a form below them. Under **Steps**, tick what should run and pick a preset for each step. A step without any saved presets can't be ticked. **Analysis** sets which reconstruction is analysed, the anchor frame and, with an ROI step, what to measure and with which intensity filter. **Outputs** sets what is written: the measurement table, IPASC files, an overlay PNG, and HDF5 either as copies or into the scan files. Picking a batch preset fills the form, and **Save Preset** stores the preset under a name. **Import Preset** copies a batch preset file into your preset folder and selects it. On the right, **Validation** shows the checked plan and the scans it found.

Under the hood, a batch preset is a small JSON file in `~/.optari/config/presets/batch` that **names** the presets above rather than copying them. A step is a preset name and nothing else, so every setting has exactly one home and one thing to cite. 5 are included: `clinical_muscle_roi`, `existing_recon_roi`, `from_scan_roi_intensities`, `convert_to_hdf5` and `export_png`.

```json
{
  "steps": {
    "reconstruction": "backproject_ithera",
    "segmentation": "muscle",
    "unmixing": "haemoglobin",
    "roi": "clinical_ellipse_10x2mm_Muscle1"
  },
  "source": null,
  "frame": "spectral_motion",
  "all_frames": false,
  "measure": {"layers": "analysis", "all_channels": true},
  "outputs": {"xlsx": true, "hdf5": false, "overlay_png": true, "overlay_layer": "US"}
}
```

Every key is documented in [Presets](../configuration/presets.md#batch-presets-presetsbatch) and maps to one control in the form: `steps` to **Steps**, `source` to **Reconstruction**, `frame` and `all_frames` to **Anchor frame** and **Every frame**, `measure` to **Measure**, and `outputs` to **Outputs**. The **JSON** tab under **Validation** shows the preset in json format.
Note that how an ROI is placed (`static` or `auto`) belongs to the **ROI preset**, not the batch plan, so an ROI behaves the same whether you place it from the dock or from a batch run.

!!! tip "Measuring ROIs that come with the scans"
    `"roi": "from_scan"` places nothing and measures the ROIs each scan already holds instead: ROIs drawn in iLabs (`.iannotation`, `.iROI`) and ROIs saved in an OPTARI HDF5 export. Each is measured on the frames it was drawn on, and the `roi_source` column tells vendor and OPTARI ROIs apart. Scans without ROIs simply add no rows. The shipped `from_scan_roi_intensities` preset does this on the iThera reconstruction.

## Choosing which reconstruction to analyse

One batch run works on exactly one reconstruction. That reconstruction feeds unmixing, the ROI measurement and the overlay, so a scan that already contains several reconstructions still yields one unambiguous analysis.

The `source` key picks it, as a layer-name prefix:

- Leave it `null` alongside a `reconstruction` step to analyse the reconstruction the plan just produced.
- Set it to something like `"Recon: iThera"` and drop the `reconstruction` step to analyse a reconstruction already stored in each file. That is what the shipped `existing_recon_roi` preset does.
- Leaving it `null` with no `reconstruction` step falls back to the scan's default OA layer.

With `measure.layers` at its default `"analysis"`, the table holds that reconstruction and what this run unmixed from it. Set it to `"all_pa"` to measure every OA layer in the scan instead, including reconstructions the plan did not make.

To filter intensities, set **Intensity filter** in the form (`measure.intensity_filter`). One range applies to every measured layer, so a range picked for the reconstruction also cuts its unmixed layers, sO₂ etc.

## Running

1. Pick the **dataset folder**. Any folder containing `Scan_*` entries counts as a study, so both `dataset/Study_1/Scan_1.hdf5` trees and a single flat folder of scans work.
2. Pick an **empty output folder**. Batch mode refuses to start if it already holds results from an earlier run, or if it lies inside the dataset folder while the plan exports scans.
3. Pick a **batch preset** or set up the form, then press **Validate**.

The **Resolved plan** tab then compiles the plan, and the table below lists every scan found. Uncheck individual scans to leave them out, or use **Include all scans** below the table to toggle them all. During the run each row gets a live status, and the viewer works through the dataset visibly. Leave it alone while it runs. **Cancel** stops after the current step.

When the run ends a summary dialog appears, listing any failures, and the per-scan statuses stay on screen so you can read them in place. Change the output folder to plan another run.

## Outputs

```
<output folder>/
  batch_roi_table.xlsx      # every measurement, all scans, same format as the GUI export
  batch_report.xlsx         # one row per scan: status, failed step, reason, timings
  batch_<timestamp>.log     # the full run log, including tracebacks
  overlays/<Study>_<Scan>_F<frame>_C<channel>.png
  hdf5/<Study>/<Scan>.hdf5
  ipasc/<Study>/<Scan>_ipasc.hdf5
```

HDF5 and IPASC exports mirror the input layout, so a converted dataset opens exactly like the original. Overlays stay in one flat folder, since flipping through them in order is the point.

`batch_roi_table.xlsx` is the main deliverable and is identical in shape to the [Saved Analysis export](exporting-data.md#saved-analysis-table-importexport-xlsx), so it imports back into the ROI dock and combines with tables from other sessions. While the run is going, measurements are appended to `batch_roi_table.csv` after **every** scan, and the report is rewritten. The XLSX is written once at the end and the CSV removed.

## When a scan fails

A failing scan never stops the run. The failure is logged, that scan is marked `failed` in `batch_report.xlsx` with the step and reason, and the next scan starts. Typical per-scan failures are a corrupt or unreadable file, wavelengths the preset needs but the scan was not acquired at, an ROI that does not fit the scan's field of view, and a segmentation class absent from the analysis frame.

To retry only the failures, sort `batch_report.xlsx` by `status`, then run the same plan again into a new output folder with only those scans checked.

!!! tip "Converting vendor data in bulk"
    A plan with no steps and `hdf5` or `ipasc` enabled is a pure format converter: it reads each vendor scan and writes it out again, with no analysis at all. That is what the shipped `convert_to_hdf5` preset does; switch on `ipasc` instead (or as well) for the interoperable format.

!!! tip "Quick visual overview of a dataset"
    The included `export_png` preset shows the default OA layer over the ultrasound on each scan's frame with the least frame-to-frame motion, which is a fast way to look through a whole study before analysing it. Set `source` to pick another stored reconstruction, or `frame` to another selector.

!!! warning "Saving into the scan files"
    With `"hdf5": "in_place"` (**HDF5 ▸ Into scan files** in the form) a run adds its reconstructions, unmixed layers and ROIs to the existing OPTARI HDF5 files instead of writing copies.

!!! note "Raw time series (IPASC) datasets"
    An IPASC file holds the raw acoustic signal and no ultrasound, so on such a dataset a plan needs a `reconstruction` step before anything can be measured, and cannot run `segmentation` (that needs ultrasound). Motion-based `frame` selection (see [Frame Quality Control](frame-quality-control.md)) also needs ultrasound and falls back to frame 0; give a frame number instead.

!!! warning "One run at a time"
    Batch mode uses the same single background-task slot as the docks. It refuses to start while another task is running, and the docks are disabled for the duration of a run.
