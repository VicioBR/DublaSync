"""Preferência visual compartilhada pelas revisões temporal e segmentada."""

from dataclasses import asdict, dataclass
import json


LAYOUT_KEY = "analysis_review/custom_layout"
LAYOUT_VERSION = 1
_MAX_DIMENSION = 32768


@dataclass(frozen=True)
class AnalysisLayout:
    window_width: int
    window_height: int
    maximized: bool
    video_height: int | None
    original_height: int
    adjusted_height: int
    waveforms_visible: bool
    checkpoints_expanded: bool
    chart_expanded: bool

    @classmethod
    def from_values(cls, values):
        if not isinstance(values, dict) or set(values) != cls.__dataclass_fields__.keys():
            return None
        for key in ("window_width", "window_height", "original_height", "adjusted_height"):
            if type(values[key]) is not int or not 0 < values[key] <= _MAX_DIMENSION:
                return None
        video = values["video_height"]
        if video is not None and (type(video) is not int or not 0 <= video <= _MAX_DIMENSION):
            return None
        for key in ("maximized", "waveforms_visible", "checkpoints_expanded", "chart_expanded"):
            if type(values[key]) is not bool:
                return None
        return cls(**values)


def load_analysis_layout(settings):
    raw = settings.value(LAYOUT_KEY)
    if not isinstance(raw, str):
        return None
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    if (not isinstance(data, dict) or type(data.get("version")) is not int
            or data["version"] != LAYOUT_VERSION):
        return None
    return AnalysisLayout.from_values(data.get("layout"))


def save_analysis_layout(settings, layout):
    values = asdict(layout)
    if AnalysisLayout.from_values(values) is None:
        return False
    settings.setValue(LAYOUT_KEY, json.dumps({"version": LAYOUT_VERSION, "layout": values}))
    settings.sync()
    return settings.status() == settings.Status.NoError


def clear_analysis_layout(settings):
    settings.remove(LAYOUT_KEY)
    settings.sync()
    return settings.status() == settings.Status.NoError
