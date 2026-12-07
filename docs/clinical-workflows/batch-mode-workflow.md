# Batch Processing a Clinical Study

Fully automated workflow: the reconstruction, segmentation, unmixing and ROI presets tuned on a single test scan are combined into a batch run that processes a whole dataset in one go and writes a measurement table, a run report, HDF5 copies and overlay images.

**Target user:** A medical scientist with a large clinical OA study whose analysis parameters are already settled. Instead of annotating scan by scan as in the [automatic ROI placement workflow](segmentation-unmixing-workflow.md), the presets are bundled into a batch preset, checked against the dataset with Validate and then applied to every scan without manual interaction. The report lists the status of each scan, so failed scans can be reviewed afterwards, and all ROI measurements end up in a single spreadsheet.

<div style="width: 100%; max-width: 100%; aspect-ratio: 16 / 9;">
  <iframe 
    src="https://www.youtube-nocookie.com/embed/9SQRTSxacI0"
    title="OPTARI demo: batch mode workflow"
    style="width: 100%; height: 100%; border: 0;"
    allow="accelerometer; autoplay; clipboard-write; encrypted-media; gyroscope; picture-in-picture; web-share" 
    referrerpolicy="strict-origin-when-cross-origin" 
    allowfullscreen>
  </iframe>
</div>

**Related pages:** [Batch Processing](../user-guide/batch-processing.md) ·
[Presets](../configuration/presets.md) ·
[Segmentation](../user-guide/segmentation.md) ·
[Unmixing](../user-guide/unmixing.md)
