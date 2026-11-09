"""Ajuste temporal de VobSub sem decodificar ou recodificar suas imagens.

O IDX fornece o tempo e a posição de cada legenda no MPEG-PS do SUB.
As datas dos comandos SPU usam unidades de 1024 ticks de 90 kHz.
"""
from __future__ import annotations

import os
import re
import shutil
from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import BinaryIO, Callable
from uuid import uuid4

from utils.translations import tr


_TIME = r"\d+:\d{2}:\d{2}:\d{3}"
_CUE = re.compile(
    rf"^(?P<prefix>\s*timestamp\s*:\s*)(?P<time>{_TIME})"
    r"(?P<position>\s*,\s*filepos\s*:\s*(?P<offset>[\da-f]+)\s*)$", re.I,
)
_ID = re.compile(r"^\s*id\s*:\s*[^,]+,\s*index\s*:\s*(\d+)\s*$", re.I)
_DELAY = re.compile(rf"^(\s*delay\s*:\s*)([+-]?{_TIME})(\s*)$", re.I)


def _invalid() -> ValueError:
    return ValueError(tr("subtitle_vobsub_invalid"))


def resolve_pair(path: str | Path) -> tuple[Path, Path]:
    """Aceita qualquer membro e localiza o par, inclusive extensões maiúsculas."""
    source = Path(path).absolute()
    if not source.is_file():
        raise FileNotFoundError(tr("subtitle_vobsub_missing").format(path=source.name))
    extension = ".sub" if source.suffix.lower() == ".idx" else ".idx"
    companion = source.with_suffix(extension)
    if not companion.is_file():
        companion = next((
            item for item in source.parent.iterdir()
            if item.is_file() and item.name.casefold() == companion.name.casefold()
        ), companion)
    if not companion.is_file():
        raise FileNotFoundError(tr("subtitle_vobsub_missing").format(path=companion.name))
    return (source, companion) if source.suffix.lower() == ".idx" else (companion, source)


def _parse_time(value: str) -> int:
    sign = -1 if value.startswith("-") else 1
    h, m, s, ms = map(int, value.lstrip("+-").split(":"))
    if m >= 60 or s >= 60:
        raise _invalid()
    return sign * (h * 3600000 + m * 60000 + s * 1000 + ms)


def _format_time(value: int) -> str:
    h, rest = divmod(value, 3600000)
    m, rest = divmod(rest, 60000)
    s, ms = divmod(rest, 1000)
    return f"{h:02d}:{m:02d}:{s:02d}:{ms:03d}"


@dataclass(frozen=True)
class _Cue:
    line: int
    stream: int
    offset: int
    time_ms: int


def _index(text: str) -> tuple[list[str], list[_Cue]]:
    lines = text.splitlines(keepends=True)
    if not lines or not lines[0].lstrip().startswith("# VobSub index file,"):
        raise _invalid()
    cues = []
    stream = None
    delay = 0
    for index, line in enumerate(lines):
        body = line.rstrip("\r\n")
        language = _ID.fullmatch(body)
        delay_match = _DELAY.fullmatch(body)
        cue = _CUE.fullmatch(body)
        if language:
            stream = int(language[1])
            if not 0 <= stream <= 31:
                raise _invalid()
        elif delay_match:
            delay = _parse_time(delay_match[2])
        elif cue:
            if stream is None:
                raise _invalid()
            cues.append(_Cue(index, stream, int(cue["offset"], 16), _parse_time(cue["time"]) + delay))
        elif re.match(r"^\s*(timestamp|delay|id)\s*:", body, re.I):
            raise _invalid()
    if not cues:
        raise _invalid()
    return lines, cues


def _pes_payload(body: bytes) -> tuple[int, list[int]]:
    """Devolve o início dos dados privados e os campos PTS/DTS do PES."""
    if len(body) < 3:
        raise _invalid()
    if body[0] & 0xC0 == 0x80:  # MPEG-2
        start = 3 + body[2]
        flags = body[1] & 0xC0
        stamps = [3] if flags in (0x80, 0xC0) else []
        if flags == 0xC0:
            stamps.append(8)
    else:  # MPEG-1
        start = 0
        while start < len(body) and body[start] == 0xFF:
            start += 1
        if start >= len(body):
            raise _invalid()
        if body[start] & 0xC0 == 0x40:
            start += 2
        if start >= len(body):
            raise _invalid()
        flag = body[start] >> 4
        stamps = [start] if flag in (2, 3) else []
        if flag == 3:
            stamps.append(start + 5)
        if flag not in (2, 3) and body[start] != 0x0F:
            raise _invalid()
        start += 10 if flag == 3 else 5 if flag == 2 else 1
    if start >= len(body) or any(pos + 5 > start for pos in stamps):
        raise _invalid()
    return start, stamps


def _read_spu(handle: BinaryIO, cue: _Cue, limit: int):
    handle.seek(cue.offset)
    data = bytearray()
    spans = []
    stamps = []
    size = None
    while handle.tell() < limit:
        prefix = handle.read(4)
        if len(prefix) != 4 or prefix[:3] != b"\x00\x00\x01":
            raise _invalid()
        code = prefix[3]
        if code == 0xBA:  # Cabeçalho de pack, sem dados de legenda.
            first = handle.read(1)
            if not first:
                raise _invalid()
            if first[0] & 0xC0 == 0x40:
                rest = handle.read(9)
                if len(rest) != 9:
                    raise _invalid()
                handle.seek(rest[-1] & 7, os.SEEK_CUR)
            elif first[0] >> 4 == 2:
                handle.seek(7, os.SEEK_CUR)
            else:
                raise _invalid()
            continue
        if code == 0xB9:
            break
        length = handle.read(2)
        if len(length) != 2:
            raise _invalid()
        body_offset = handle.tell()
        body_size = int.from_bytes(length, "big")
        if body_offset + body_size > limit:
            raise _invalid()
        if code != 0xBD:
            handle.seek(body_size, os.SEEK_CUR)
            continue
        body = handle.read(body_size)
        if len(body) != body_size:
            raise _invalid()
        start, positions = _pes_payload(body)
        if body[start] != 0x20 + cue.stream:
            continue
        payload = body[start + 1:]
        spans.append((body_offset + start + 1, len(payload)))
        stamps.extend((body_offset + pos, body[pos:pos + 5]) for pos in positions)
        data.extend(payload)
        if size is None and len(data) >= 2:
            size = int.from_bytes(data[:2], "big") or None
            if size is None and len(data) >= 6:  # Subpicture com offsets de 32 bits.
                size = int.from_bytes(data[2:6], "big")
            if size is not None and not 10 <= size <= 16 * 1024 * 1024:
                raise _invalid()
        if size is not None and len(data) >= size:
            return data[:size], spans, stamps
    raise _invalid()


def _control_dates(data: bytearray) -> list[int]:
    wide = data[:2] == b"\x00\x00"
    width = 4 if wide else 2
    start = 6 if wide else 2
    position = int.from_bytes(data[start:start + width], "big")
    dates = []
    seen = set()
    minimum = 10 if wide else 4
    while True:
        if position < minimum or position + 2 + width >= len(data) or position in seen:
            raise _invalid()
        seen.add(position)
        dates.append(position)
        following = int.from_bytes(data[position + 2:position + 2 + width], "big")
        if following == position:
            return dates
        if following <= position:
            raise _invalid()
        position = following


def _pts(raw: bytes) -> int:
    if len(raw) != 5 or any(not raw[pos] & 1 for pos in (0, 2, 4)):
        raise _invalid()
    return ((raw[0] & 14) << 29) | (raw[1] << 22) | ((raw[2] & 254) << 14) | (raw[3] << 7) | (raw[4] >> 1)


def _encode_pts(raw: bytes, ticks: int) -> bytes:
    if not 0 <= ticks < 1 << 33:
        raise ValueError(tr("subtitle_vobsub_time_limit"))
    return bytes((
        (raw[0] & 240) | ((ticks >> 29) & 14) | 1,
        (ticks >> 22) & 255, ((ticks >> 14) & 254) | 1,
        (ticks >> 7) & 255, ((ticks << 1) & 254) | 1,
    ))


def adjust_pair(source_idx: str, output_idx: str, text: str, encoding: str,
                transform: Callable[[Decimal], int]) -> None:
    """Ajusta início, duração e PTS/DTS, mantendo posições, pixels e paletas."""
    idx, sub = resolve_pair(source_idx)
    destination = Path(output_idx).with_suffix(".idx")
    companion = destination.with_suffix(".sub")
    if {os.path.normcase(str(path.absolute())) for path in (idx, sub)} & {
        os.path.normcase(str(path.absolute())) for path in (destination, companion)
    }:
        raise ValueError(tr("subtitle_vobsub_source_output"))
    lines, cues = _index(text)
    destination.parent.mkdir(parents=True, exist_ok=True)
    token = uuid4().hex
    temporary_idx = destination.with_name(f".{destination.name}.{token}.tmp")
    temporary_sub = companion.with_name(f".{companion.name}.{token}.tmp")
    previous_sub = companion.with_name(f".{companion.name}.{token}.bak")
    published = False
    try:
        shutil.copyfile(sub, temporary_sub)
        physical = sorted(cues, key=lambda cue: (cue.stream, cue.offset))
        limits = {}
        for current, following in zip(physical, physical[1:]):
            if current.stream == following.stream:
                if current.offset == following.offset:
                    raise _invalid()
                limits[(current.stream, current.offset)] = following.offset
        with open(temporary_sub, "r+b") as handle:
            file_size = os.fstat(handle.fileno()).st_size
            for cue in cues:
                data, spans, stamps = _read_spu(handle, cue, limits.get((cue.stream, cue.offset), file_size))
                mapped_start = transform(Decimal(cue.time_ms))
                for position in _control_dates(data):
                    date = int.from_bytes(data[position:position + 2], "big")
                    absolute = Decimal(cue.time_ms) + Decimal(date * 1024) / 90
                    duration = max(0, transform(absolute) - mapped_start)
                    new_date = int((Decimal(duration) * 90 / 1024).to_integral_value(rounding=ROUND_HALF_UP))
                    if new_date > 65535:
                        raise ValueError(tr("subtitle_vobsub_time_limit"))
                    data[position:position + 2] = new_date.to_bytes(2, "big")
                consumed = 0
                for offset, length in spans:
                    piece = data[consumed:consumed + length]
                    handle.seek(offset)
                    handle.write(piece)
                    consumed += len(piece)
                if stamps:
                    first_pts = _pts(stamps[0][1])
                    for position, raw in stamps:
                        relative = (_pts(raw) - first_pts + (1 << 32)) % (1 << 33) - (1 << 32)
                        mapped = transform(Decimal(cue.time_ms) + Decimal(relative) / 90)
                        handle.seek(position)
                        handle.write(_encode_pts(raw, mapped * 90))
                line = lines[cue.line]
                ending = line[len(line.rstrip("\r\n")):]
                match = _CUE.fullmatch(line.rstrip("\r\n"))
                lines[cue.line] = f"{match['prefix']}{_format_time(mapped_start)}{match['position']}{ending}"
        for index, line in enumerate(lines):
            match = _DELAY.fullmatch(line.rstrip("\r\n"))
            if match:
                ending = line[len(line.rstrip("\r\n")):]
                lines[index] = f"{match[1]}00:00:00:000{match[3]}{ending}"
        with open(temporary_idx, "w", encoding=encoding, newline="") as output:
            output.write("".join(lines))
        if companion.exists():
            shutil.copyfile(companion, previous_sub)
        os.replace(temporary_sub, companion)
        published = True
        try:
            os.replace(temporary_idx, destination)
        except BaseException:
            if previous_sub.exists():
                os.replace(previous_sub, companion)
            else:
                companion.unlink(missing_ok=True)
            published = False
            raise
    finally:
        temporary_idx.unlink(missing_ok=True)
        temporary_sub.unlink(missing_ok=True)
        if published or previous_sub.exists():
            previous_sub.unlink(missing_ok=True)
