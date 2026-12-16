# Data & Integrations

OPTARI does not implement its own file I/O. Everything goes through a custom [PATATO fork](https://github.com/Mo-Sc/patato), and `src/optari/patato_bridge.py` converts PATATO objects into napari layers and back.

## Supported input formats

| Source | Detected by | Reader |
| --- | --- | --- |
| iThera MSOT Acuity | a `*.msot` file inside the scan folder | `patato.iTheraMSOT` |
| iThera Frontier | `patients/*/captures` folders inside the database folder | `patato.io.ithera_frontier.iTheraFrontier` |
| PATATO HDF5 | a `raw_data` dataset | `patato.io.hdf.hdf5_interface.HDF5Reader` |
| IPASC HDF5 | a `binary_time_series_data` dataset and a `meta_data` group | `patato.io.ipasc.read_ipasc.IPASCInterface` |


Frontier captures sit several folders deep in the database of the device, which OPTARI should not write to. `import_frontier_patient` (`src/optari/io/export_pipeline.py`)
therefore converts a patient's captures to OPTARI HDF5 files, named after the capture's GUID, and the rest of OPTARI only sees
those.

An IPASC file contains raw time series only, so it opens with no layers in the viewer until you run a
reconstruction.

## Provenance

The file-level `file_origin` attribute records when the file was created. Every image OPTARI adds also carries its
own `file_origin`, since saving into the loaded scan can add layers from later sessions to the same file.

## Notes on the IPASC format

The [IPASC data format](https://www.ipasc.science) is two things:

**The container** is intended for raw time series data. The paper states that it "does not yet
support the inclusion of data from bimodal systems, such as combined optoacoustic and ultrasound systems". Reconstructions, Annotations, etc are out of scope.
So the primary OPTARI export uses a custom schema, inspired by PATATO's HDF5 files.

**The metadata dictionary** is independent, and OPTARI adopts it. Every OPTARI HDF5 file carries
an `/ipasc` group holding `meta_data` and `meta_data_device` in the layout IPASC defines, written under IPASC tag
names in IPASC units.

We implemented [pacfish](https://pacfish.readthedocs.io), for the tag
definitions, the device metadata structure, the file I/O and the quality-control checkers.

Unit conversions are done in `patato.io.ipasc.conversions`:

| Quantity | PATATO | IPASC |
| --- | --- | --- |
| Wavelengths | nm | m |
| Acquisition times | seconds on the .NET epoch, on the scanner's local clock (like in iThera files) | seconds since the Unix epoch, UTC |
| Temperature | degrees Celsius | kelvin |
| Detector positions | m | m |

A field with no counterpart in the vendor data is left
absent.

Present, because the source records them: `encoding`, `compression`, `data_type`, `dimensionality`,
`sizes`, `ad_sampling_rate`, `acquisition_wavelengths`, `measurement_timestamps`, `speed_of_sound`,
`temperature_control`, and per-element `detector_position`. Values are checked with
the pacfish `ConsistencyChecker`.

Absent, because no supported format records them:

- `pulse_energy`, `time_gain_compensation`, `element_dependent_gain`, `frequency_domain_filter`, and all
  illumination element geometry.
- `scanning_method`, `measurements_per_image` and `acoustic_coupling_agent`. 
- `measurement_spatial_poses`. Maybe PATATO scanner z position?
- The device `field_of_view`. IPASC defines it as the volume the device can detect,. But ithera scanners only contain  `<FIELD-OF-VIEW>` per reconstruction, and
  `<ULTRA-SOUND-FIELD-OF-VIEW>` for the ultrasound image. 

### UUIDs
No iThera device parameter follows IPASC's required UUID structure, so the device `unique_identifier` is left absent.

The data `uuid` is a generated value, since it should identify the file being written rather than anything about the
source.

## Extending OPTARI

### Reconstruction and preprocessing algorithms

Reconstruction lives in the [PATATO fork](https://github.com/Mo-Sc/patato). Subclass `ReconstructionAlgorithm` and add
it to `RECONSTRUCTION_METHODS` in `patato/recon/__init__.py` (preprocessing: `PREPROCESSING_METHODS` in
`patato/processing/preprocessing_types.py`). A reconstruction preset then selects it by its `get_algorithm_name()`
under `RECONSTRUCTION_ALGORITHM`, and `RECONSTRUCTION_PARAMS` is passed to its constructor. OPTARI needs no changes,
but the PATATO wheels referenced in `pyproject.toml` have to be rebuilt.

### Unmixing algorithms and spectra

New chromophores are added in PATATO as a `Spectrum` subclass in `patato/unmixing/spectra/__init__.py`. They appear in
the Unmixing dock automatically. PATATO only provides linear unmixing (`SpectralUnmixer`). A new unmixing algorithm would be added to PATATO too, but
OPTARI calls `pat.SpectralUnmixer` directly in `unmix_frames` (`src/optari/controllers/unmixing_controller.py`), so
that call has to be switched as well.

### Segmentation models

A model with the same input format as an existing one only needs an entry in the model registry (see
[Segmentation Models](../configuration/segmentation-models.md)). Anything else gets its own `ModelAdapterBase`
subclass in `src/optari/segmentation/segmenter.py` implementing `preprocess()`, `infer()` and `postprocess()`, which
the registry references by class name in `adapter_class`.

### ROI features

ROI features are entries in `FEATURE_REGISTRY` (`src/optari/roi/roi_features.py`). See
[Measurement](roi-system.md#measurement-roicontext-and-the-feature-registry) in the ROI system guide.
