# Negative Values and Low Signal

OPTARI keeps negative and low-signal values in the data by default. It only blanks values that have no physical meaning, and it never thresholds by signal strength. Negative values have several sources: noise in low-signal regions is zero-mean, and backprojection puts negative lobes around strong absorbers. Unmixing can add negative values where the linear model does not fit (wavelength-dependent fluence, spectral mismatch, or too few wavelengths for the number of chromophores). 

## Handling per stage

| Stage | Negative values and NaN | Setting |
|---|---|---|
| Reconstruction | Backprojection keeps negative values, model-based and DeepMB output is non-negative. Never NaN. | `ENVELOPE_DETECTION` / `ENVELOPE_AFTER_RECONSTRUCTION` make backprojection non-negative (off by default) |
| Viewer | Negative values shown at the low end of the colormap. Contrast follows the min and max of the current slice, sO₂ is fixed at 0 to 1. | Contrast limits in the layer controls, e.g. a lower limit of 0 shows negative values as 0. Display only, the data is unchanged (see [Viewer & Navigation](../user-guide/viewer-and-navigation.md)). |
| Unmixed, THb | Negative values kept with least squares (default), zero with NNLS. Never NaN. | **Non-negative unmixing (NNLS)**, `UNMIXING_METHOD` |
| sO₂ | NaN where THb ≤ 0, or HbO2 / THb is outside 0 to 1 | Always |
| ROI statistics | Negative values used as they are, NaN pixels ignored by every statistic. `n_valid` counts the pixels used, `n_pixels` all pixels in the ROI. | [ROI Clipping / Exclusion](../user-guide/roi-annotation.md#intensity-handling), off by default. |

## Why these defaults

**Keep negative values.** Noise averages out in an ROI mean only if its negative half is kept. Clamping it to zero (by envelope detection, NNLS or clipping at 0) turns it into a positive bias.

**Blank invalid sO₂.** sO₂ is only defined for positive THb and a ratio between 0 and 1. Where THb ≤ 0, Hb and HbO2 are both noise and their ratio is meaningless, even when it falls between 0 and 1.

**No signal threshold.** OPTARI does not mask pixels below a signal or THb level. Any such threshold is arbitrary and changes ROI results. If a threshold is needed, ROI Exclusion applies one to the measured layer's values and records it with every measurement.

**Least squares or NNLS.** Where the least-squares result is already non-negative, NNLS gives identical values. NNLS can bias ROI means upwards in low-signal regions and gives an sO₂ of exactly 0 or 1 where only one component is clamped. Least squares is therefore the default for quantitative ROI statistics.