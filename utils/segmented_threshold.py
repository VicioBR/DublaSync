"""Limites configuráveis da análise segmentada, em segundos."""

from utils.temporal_threshold import _format_variation_seconds

DEFAULT_VARIATION_MS = 70
DEFAULT_NEGATIVE_VARIATION_MS = 50
MIN_VARIATION_MS = 30
MIN_NEGATIVE_VARIATION_MS = 30
MAX_VARIATION_MS = 15_000


def _clamp(value, default_ms: int, *, magnitude: bool = False) -> float:
    try:
        seconds = float(value)
        milliseconds = round((abs(seconds) if magnitude else seconds) * 1000.0)
    except (TypeError, ValueError, OverflowError):
        milliseconds = default_ms
    return max(MIN_VARIATION_MS, min(MAX_VARIATION_MS, milliseconds)) / 1000.0


def clamp_variation_seconds(value: float) -> float:
    return _clamp(value, DEFAULT_VARIATION_MS)


def clamp_negative_variation_seconds(value: float) -> float:
    return _clamp(value, DEFAULT_NEGATIVE_VARIATION_MS, magnitude=True)


def format_variation_limits(positive_seconds: float, negative_seconds: float,
                            decimal_separator: str = ".") -> str:
    positive = _format_variation_seconds(clamp_variation_seconds(positive_seconds), decimal_separator)
    negative = _format_variation_seconds(clamp_negative_variation_seconds(negative_seconds), decimal_separator)
    return f"+{positive} / −{negative}"
