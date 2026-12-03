# Frame Quality Control

The **Frame QC** dock shows how much the tissue moves in each frame of a scan. It can be used to check a scan for motion before analysing it.

![Frame QC](../assets/screenshots/ss_frameqc.png)

## Motion scores

Both scores come from the ultrasound and combine structural similarity (SSIM) with zero-mean normalized cross-correlation (ZNCC).

**Spectral** compares the US images of the wavelengths within each frame, following Kukačka et al., *Sci Rep* 16, 1325 (2026). Tissue that moves during the wavelength set misaligns the spectra and corrupts unmixing, so a low score marks a frame that is good for spectral analysis.

**Frame-to-frame** compares each frame with the previous and the next one, e.g. to find a frame between breaths.

The top 11.4 mm of the US image (60 pixel rows on the iThera 40 mm ultrasound) is left out, so the transducer and coupling area don't count as motion. A probe with a thicker coupling may need more. This can be set in `TRANSDUCER_MASK_MM` (`utils/motion.py`).

## Reading the plot

Each score is scaled to 0–1 within the scan. The plot shows where in the scan motion happens, but is relative to the scan, so don't compare the two curves with each other or across scans.

The green dot on each curve marks its frame with the least motion. Frames whose motion stands out from the rest of the scan (above the median plus 4× MAD) are shaded in the colour of their curve.

## Automatic frame selection

When a scan loads, OPTARI opens it on the frame with the least motion. Choose **Motion (Spectral)** (default) or **Motion (Frame-to-Frame)** in **Settings ▸ Viewer** or in [`config.json`](../configuration/configuration-schema.md) (`general.DEFAULT_FRAME_INDEX`). A fixed index, the acquisition start or the first ROI frame are also available. A single-wavelength scan falls back to frame-to-frame motion, a scan without ultrasound to frame 0.

[Batch mode](batch-processing.md) picks its anchor frame with the same options, see [`frame`](../configuration/presets.md#frame).
