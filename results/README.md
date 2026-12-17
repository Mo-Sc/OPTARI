# Results

Notebooks to create the result figures of the OPTARI paper.

| Figure | Notebook | Requirements |
|---|---|---|
| 4 | `workflow/fig_workflow.ipynb` | 3 MSOT scans, segmentation models |
| 5 | `evaluation/fig_evaluation.ipynb` | The CSV files in this folder |
| S1 | `recon_comparison/fig_supp_recon_comparison.ipynb` | 20 MSOT scans (Buehler et al., 2026), DeepMB weights |
| S2 | `mi_lsd/convert_to_ipasc.ipynb`, then `mi_lsd/fig_supp_milsd.ipynb` | MI-LSD dataset (Kirchner et al., 2022) |

Figure 5 uses the results of S1 and S2 (`results.csv`, `statistics.csv` and `cuff_curves.csv`) and the processing times in `timings.csv`. The notebooks for S1 and S2 reuse `results.csv` and `cuff_curves.csv` if they are there. Delete them to compute everything from the raw data. `mi_lsd/roi_tracks.csv` has the ROI positions of the original MI-LSD analysis.
