# User Guide Overview

!!! note "Screenshots"
    The screenshots in this documentation are taken on OPTARI v0.7.3. The UI might differ for newer versions

OPTARI's window is built from napari's dock system around a central image viewer. **Docks can be added or removed** by clicking `OPTARI` in the menu bar and selecting `Docks`.

| Position | Docks |
|---|---|
| Left | **Layer List** and **Layer Controls** — napari's built-in docks for the loaded US, OA, and annotation layers |
| Right (tabbed) | **Scan Browser**, **Annotation**, **Segmentation**, **Unmixing**, **Reconstruction** |
| Bottom (tabbed) | **ROI Tables**, **Time Analysis**, **Frame QC**, **Histogram**, **Spectrum** |
| Center | The napari viewer — displays US, OA, and annotation layers |

In addition, there is an **Info** dock (showing metadata for the current scan/slice) that floats as its own window rather than docking to a fixed position.

You can drag dock tabs to rearrange them, and napari remembers your layout between sessions.

![UI Overview](../assets/screenshots/ss_overview.png)


Most buttons, checkboxes, and other controls have a **tooltip**. Hover over one for a quick explanation of what it does before clicking.

## Pages in this guide

1. [Viewer & Navigation](viewer-and-navigation.md) — the Scan Browser, Layer List, and moving through frames and
   wavelengths.
2. [Metadata](metadata.md) — the metadata viewer's tabs, and editing clinical metadata.
3. [ROI Annotation](roi-annotation.md) — drawing ROIs, the Live/Saved tables, and the ROI Library.
4. [Temporal & Spectral Analysis](temporal-and-spectral-analysis.md) — plotting ROI intensity over time and
   wavelength, and viewing intensity histograms.
5. [Frame Quality Control](frame-quality-control.md) — spectral and frame-to-frame motion per frame, and how the
   default frame is picked.
6. [Segmentation](segmentation.md) — automatic tissue detection and automated ROI placement.
7. [Reconstruction](reconstruction.md) — running PATATO reconstruction presets from the GUI.
8. [Unmixing](unmixing.md) — spectral unmixing and derived SO₂/THb parameters.
9. [Batch Processing](batch-processing.md) — running saved presets on a whole study at once.
10. [Exporting Data](exporting-data.md) — HDF5, spreadsheet, and image/video export.
11. [Keyboard Shortcuts](keyboard-shortcuts.md) — the full shortcut reference.
12. [FAQ](faq.md) — common questions about everyday usage.

For examples of how we used OPTARI in clinical OA studies, see [Sample Workflows](../clinical-workflows/manual-roi-workflow.md).
