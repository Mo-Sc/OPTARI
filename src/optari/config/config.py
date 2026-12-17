"""OptariConfig: dataclass schema for the user's ~/.optari/config/config.json."""

import json
from dataclasses import dataclass, field, replace
from pathlib import Path

from optari.utils.files import atomic_destination
from optari.utils.setup import (
    archive_config_dir,
    get_default_config_file,
    get_user_config_file,
)

CONFIG_SCHEMA_VERSION = json.loads(
    get_default_config_file().read_text(encoding="utf-8")
)["schema_version"]

# Seconds a model download waits for the server, per step (answer, next chunk)
DEFAULT_DOWNLOAD_TIMEOUT_S = 20

# napari's interface font size
DEFAULT_FONT_SIZE = 13

# Display range of log-compressed ultrasound below its maximum, 0 shows the full range
DEFAULT_US_DYNAMIC_RANGE_DB = 0

# Named frames a scan can open on (DEFAULT_FRAME_INDEX, a batch preset's "frame"), next
# to a plain frame number, with the label the Settings dialog shows.
# ScanController.go_to_frame resolves them.
FRAME_SELECTORS = {
    "spectral_motion": "Motion (Spectral)",
    "frame_motion": "Motion (Frame-to-Frame)",
    "acquisition_start": "Acquisition start",
    "roi": "First ROI frame",
}


@dataclass(frozen=True)
class GeneralConfig:
    """App-wide defaults: logging, default layers/scales/frame/channel, operator
    identity, layer colors, dock visibility.
    """

    LOG_LEVEL: str
    GUI_LOG_LEVEL: str
    DEFAULT_PA_LAYER: str
    PA_FALLBACK_SCALE: tuple[float, float, float]
    US_FALLBACK_SCALE: tuple[float, float, float]
    DEFAULT_FRAME_INDEX: int | str  # a frame number or a FRAME_SELECTORS key
    DEFAULT_CHANNEL_INDEX: int
    DEFAULT_PLAYBACK_FPS: int
    OPERATOR: str
    ANALYSIS_ID: str
    LAYER_COLOR_MAPS: dict = field(default_factory=dict)
    DEFAULT_VISIBLE_DOCKS: dict = field(
        default_factory=dict
    )  # dock label -> 0/1, missing = visible
    DOWNLOAD_TIMEOUT_S: int = DEFAULT_DOWNLOAD_TIMEOUT_S
    FONT_SIZE: int = DEFAULT_FONT_SIZE
    US_DYNAMIC_RANGE_DB: int = DEFAULT_US_DYNAMIC_RANGE_DB


@dataclass(frozen=True)
class AnnotationConfig:
    """ROI annotation display settings: colors, measured features, and shape labels."""

    roi_colors: list = field(default_factory=list)
    roi_features: dict[str, int] = field(default_factory=dict)
    show_track_id: bool = (
        True  # label shapes "roi_id/track_id" instead of just "roi_id"
    )
    roi_label_size: int = 8


@dataclass(frozen=True)
class AnalysisConfig:
    """Settings for the analysis dock."""

    histogram_bins: int


@dataclass(frozen=True)
class SegmentationConfig:
    """Default segmentation model to preselect in the Segmentation dock."""

    default_model: str


@dataclass
class OptariConfig:
    """Top-level config, loaded at startup into the module-level ``settings``.

    Modules import that object by name, so it is updated in place, see ``apply_live``.
    Mirrors ``~/.optari/config/config.json``: one section per settings category.
    """

    schema_version: int
    general: GeneralConfig
    annotation: AnnotationConfig
    analysis: AnalysisConfig
    segmentation: SegmentationConfig

    @classmethod
    def load_from_user_dir(cls) -> "OptariConfig":
        """Load the user's config.json, archiving and re-seeding it after a schema
        change.

        Raises on any missing or unknown key, so a hand-edited config fails at launch
        instead of running with a setting silently ignored.
        """
        config_path = get_user_config_file()
        data = json.loads(config_path.read_text(encoding="utf-8"))

        schema_version = data.get("schema_version")

        if schema_version != CONFIG_SCHEMA_VERSION:
            archive_config_dir(config_path.parent)
            config_path = get_user_config_file()
            data = json.loads(config_path.read_text(encoding="utf-8"))

        return _config_from_dict(data)

    def apply_live(self, data: dict) -> None:
        """Take over the settings that change no measurement, the rest is read at
        launch.
        """
        new = _config_from_dict(data)
        self.annotation, self.analysis = new.annotation, new.analysis
        self.general = replace(
            self.general,
            OPERATOR=new.general.OPERATOR,
            ANALYSIS_ID=new.general.ANALYSIS_ID,
            DOWNLOAD_TIMEOUT_S=new.general.DOWNLOAD_TIMEOUT_S,
            FONT_SIZE=new.general.FONT_SIZE,
            US_DYNAMIC_RANGE_DB=new.general.US_DYNAMIC_RANGE_DB,
        )


def _config_from_dict(data: dict) -> OptariConfig:
    return OptariConfig(
        schema_version=data["schema_version"],
        general=GeneralConfig(**data["general"]),
        annotation=AnnotationConfig(**data["annotation"]),
        analysis=AnalysisConfig(**data["analysis"]),
        segmentation=SegmentationConfig(**data["segmentation"]),
    )


def read_user_config_dict() -> dict:
    """Return the raw contents of the user's config.json."""
    return json.loads(get_user_config_file().read_text(encoding="utf-8"))


def write_user_config_dict(data: dict) -> Path:
    """Validate *data* against the config dataclasses and write it atomically."""
    if data.get("schema_version") != CONFIG_SCHEMA_VERSION:
        # A mismatch makes the loader archive the whole user directory on next launch.
        raise ValueError(
            f"Refusing to write config with schema_version {data.get('schema_version')!r}; "
            f"expected {CONFIG_SCHEMA_VERSION}."
        )

    # Constructing the sections also works as validation: the loader is intolerant of
    # missing or unknown keys, so anything it would reject never reaches disk.
    _config_from_dict(data)

    path = get_user_config_file()
    with atomic_destination(path) as temporary:
        temporary.write_text(
            json.dumps(data, indent=4, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
    return path
