"""Converte somente a apresentação do tempo, sem arredondar os PTS do vídeo."""

import math
import re
from fractions import Fraction


def parse_frame_rate(value):
    try:
        rate = Fraction(str(value))
    except (ValueError, TypeError, ZeroDivisionError):
        return None
    if not 0 < rate <= 1000:
        return None
    # O Qt pode informar 23.976/29.97 em decimal; o probe fornece a fração.
    if isinstance(value, float):
        for numerator in (24000, 30000, 60000, 120000):
            exact = Fraction(numerator, 1001)
            if abs(float(rate - exact)) < 0.0002:
                return exact
    return rate


def stream_frame_rate(stream):
    for key in ("r_frame_rate", "avg_frame_rate"):
        rate = parse_frame_rate(stream.get(key))
        if rate is not None:
            return rate
    return None


def nominal_frame_rate(rate):
    return max(1, math.floor(float(rate) + 0.5))


def frame_digits(rate):
    return max(2, len(str(nominal_frame_rate(rate) - 1)))


def format_frame_time(seconds, rate):
    """Timecode sem drop-frame: a fração original define o instante do quadro."""
    rate = parse_frame_rate(rate)
    if rate is None:
        return None
    frames = math.floor(max(0.0, float(seconds)) * float(rate) + 0.5)
    total_seconds, frame = divmod(frames, nominal_frame_rate(rate))
    hours, remainder = divmod(total_seconds, 3600)
    minutes, second = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{second:02d}:{frame:0{frame_digits(rate)}d}"


def parse_frame_time(text, rate):
    rate = parse_frame_rate(rate)
    match = re.fullmatch(r"(\d+):(\d{1,2}):(\d{1,2}):(\d+)", (text or "").strip())
    if rate is None or match is None:
        return None
    hours, minutes, seconds, frame = map(int, match.groups())
    nominal = nominal_frame_rate(rate)
    if minutes >= 60 or seconds >= 60 or frame >= nominal:
        return None
    frames = ((hours * 3600 + minutes * 60 + seconds) * nominal + frame)
    return float(frames / rate)


def format_frame_input(text, rate):
    digits = re.sub(r"\D", "", text or "")[:6 + frame_digits(rate)]
    parts = (digits[:2], digits[2:4], digits[4:6], digits[6:])
    return ":".join(part for part in parts if part)
