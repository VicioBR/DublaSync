"""Fonte única das conversões de velocidade/FPS reconhecidas pelo DublaSync."""

from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction


@dataclass(frozen=True)
class FPSConversion:
    key: str
    ratio: Fraction
    expression: str
    source_fps: Fraction
    target_fps: Fraction

    @property
    def value(self) -> float:
        return float(self.ratio)


NTSC_FILM = Fraction(24000, 1001)
CINEMA = Fraction(24, 1)
PAL = Fraction(25, 1)
NTSC_VIDEO = Fraction(30000, 1001)
VIDEO_30 = Fraction(30, 1)


FPS_CONVERSIONS = (
    FPSConversion("ntsc_24", CINEMA / NTSC_FILM, "24/(24000/1001)", NTSC_FILM, CINEMA),
    FPSConversion("ntsc_25", PAL / NTSC_FILM, "25/(24000/1001)", NTSC_FILM, PAL),
    FPSConversion("24_ntsc", NTSC_FILM / CINEMA, "(24000/1001)/24", CINEMA, NTSC_FILM),
    FPSConversion("24_25", PAL / CINEMA, "25/24", CINEMA, PAL),
    FPSConversion("25_ntsc", NTSC_FILM / PAL, "(24000/1001)/25", PAL, NTSC_FILM),
    FPSConversion("25_24", CINEMA / PAL, "24/25", PAL, CINEMA),
    FPSConversion("23976_2997", NTSC_VIDEO / NTSC_FILM, "(30000/1001)/(24000/1001)", NTSC_FILM, NTSC_VIDEO),
    FPSConversion("2997_23976", NTSC_FILM / NTSC_VIDEO, "(24000/1001)/(30000/1001)", NTSC_VIDEO, NTSC_FILM),
    FPSConversion("23976_30", VIDEO_30 / NTSC_FILM, "30/(24000/1001)", NTSC_FILM, VIDEO_30),
    FPSConversion("30_23976", NTSC_FILM / VIDEO_30, "(24000/1001)/30", VIDEO_30, NTSC_FILM),
    FPSConversion("24_2997", NTSC_VIDEO / CINEMA, "(30000/1001)/24", CINEMA, NTSC_VIDEO),
    FPSConversion("2997_24", CINEMA / NTSC_VIDEO, "24/(30000/1001)", NTSC_VIDEO, CINEMA),
    FPSConversion("24_30", VIDEO_30 / CINEMA, "30/24", CINEMA, VIDEO_30),
    FPSConversion("30_24", CINEMA / VIDEO_30, "24/30", VIDEO_30, CINEMA),
    FPSConversion("25_2997", NTSC_VIDEO / PAL, "(30000/1001)/25", PAL, NTSC_VIDEO),
    FPSConversion("2997_25", PAL / NTSC_VIDEO, "25/(30000/1001)", NTSC_VIDEO, PAL),
    FPSConversion("25_30", VIDEO_30 / PAL, "30/25", PAL, VIDEO_30),
    FPSConversion("30_25", PAL / VIDEO_30, "25/30", VIDEO_30, PAL),
    FPSConversion("2997_30", VIDEO_30 / NTSC_VIDEO, "30/(30000/1001)", NTSC_VIDEO, VIDEO_30),
    FPSConversion("30_2997", NTSC_VIDEO / VIDEO_30, "(30000/1001)/30", VIDEO_30, NTSC_VIDEO),
)


def nearest_fps_conversion(speed_factor: float) -> FPSConversion:
    return min(FPS_CONVERSIONS, key=lambda item: abs(float(speed_factor) - item.value))


def format_fps(value: Fraction | float) -> str:
    numeric = float(value)
    if abs(numeric - float(NTSC_FILM)) < 0.02:
        return "23.976"
    if abs(numeric - float(NTSC_VIDEO)) < 0.02:
        return "29.97"
    if abs(numeric - round(numeric)) < 0.02:
        return str(int(round(numeric)))
    return f"{numeric:.3f}".rstrip("0").rstrip(".")


def readable_expression(expression: str) -> str:
    if expression in {"25/24", "24/25"}:
        return expression
    return expression.replace("/", " / ")
