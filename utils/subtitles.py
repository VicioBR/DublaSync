"""Leitura, sincronização e preparação de legendas externas.

Legendas textuais preservam o conteúdo fora das marcações de tempo. Arquivos
PGS/SUP preservam os segmentos gráficos e têm somente PTS/DTS ajustados.
VobSub preserva as imagens do SUB e ajusta o IDX e os comandos temporais SPU.
"""
from __future__ import annotations

import ast
import os
import re
from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Iterable
from uuid import uuid4

from utils.translations import tr
from utils.vobsub import adjust_pair, resolve_pair


SUBTITLE_EXTENSIONS = frozenset({".srt", ".vtt", ".ass", ".ssa", ".sup", ".idx", ".sub"})
_SRT_TIMING = re.compile(
    r"^(?P<lead>\s*)(?P<start>\d{1,}:\d{2}:\d{2},\d{3})(?P<between>\s*-->\s*)"
    r"(?P<end>\d{1,}:\d{2}:\d{2},\d{3})(?P<trail>\s*)$"
)
_VTT_TIME = r"(?:(?:\d{1,}:)?\d{2}:\d{2}\.\d{3})"
_VTT_TIMING = re.compile(
    rf"^(?P<lead>\s*)(?P<start>{_VTT_TIME})(?P<between>\s*-->\s*)"
    rf"(?P<end>{_VTT_TIME})(?P<settings>.*)$"
)
_ASS_SECTION = re.compile(r"^\s*\[events\]\s*$", re.IGNORECASE)
_ASS_SECTION_END = re.compile(r"^\s*\[[^]]+\]\s*$")
_ASS_FORMAT = re.compile(r"^\s*format\s*:\s*(?P<fields>.+)$", re.IGNORECASE)
_ASS_EVENT = re.compile(r"^(?P<prefix>\s*(?:dialogue|comment)\s*:\s*)(?P<body>.*)$", re.IGNORECASE)
_ASS_TIME = re.compile(r"^(?P<h>\d+):(?P<m>\d{2}):(?P<s>\d{2})\.(?P<cs>\d{2})$")


@dataclass(frozen=True)
class SubtitleTrack:
    path: str
    category: str
    language: str = "por"
    title: str = ""


@dataclass(frozen=True)
class PreparedSubtitle:
    path: str
    category: str
    header_delay_ms: int
    language: str = "por"
    title: str = ""
    generated: bool = False


def is_subtitle_path(path: str) -> bool:
    return Path(path).suffix.lower() in SUBTITLE_EXTENSIONS


def tempo_to_float(value: str | float | int) -> float:
    """Avalia apenas expressões aritméticas simples aceitas pelo diálogo.

    Os presets podem chegar como ``24/(24000/1001)``.  ``eval`` não é usado;
    a AST é limitada a números, parênteses e divisões.
    """
    if isinstance(value, (int, float)):
        tempo = float(value)
    else:
        expression = str(value).strip().replace(",", ".")
        tree = ast.parse(expression, mode="eval")

        def calculate(node: ast.AST) -> float:
            if isinstance(node, ast.Expression):
                return calculate(node.body)
            if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
                return float(node.value)
            if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Div, ast.Mult)):
                left, right = calculate(node.left), calculate(node.right)
                if isinstance(node.op, ast.Div):
                    if right == 0:
                        raise ValueError(tr("subtitle_factor_divide_zero"))
                    return left / right
                return left * right
            if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.UAdd):
                return calculate(node.operand)
            raise ValueError(tr("subtitle_factor_invalid"))

        tempo = calculate(tree)
    if tempo <= 0:
        raise ValueError("O fator de tempo deve ser maior que zero.")
    return tempo


class SubtitleSyncEngine:
    """Ajusta tempos de legendas textuais, PGS/SUP e VobSub IDX/SUB."""

    @classmethod
    def sincronizar_legenda(
        cls,
        arquivo_entrada: str,
        arquivo_saida: str,
        fator_tempo: float,
        offset_segundos: float,
        segment_transitions: Iterable[dict] = (),
    ) -> None:
        """Reescreve tempos com ``tempo_saida = tempo * fator + offset``."""
        ext = Path(arquivo_entrada).suffix.lower()
        if ext not in SUBTITLE_EXTENSIONS:
            raise ValueError(tr("subtitle_format_unsupported").format(value0=ext or 'sem extensão'))
        factor = Decimal(str(fator_tempo))
        if factor <= 0:
            raise ValueError(tr("subtitle_factor_positive_required"))
        offset_ms = Decimal(str(offset_segundos)) * Decimal("1000")
        transitions = cls._normalize_segment_transitions(segment_transitions)
        if ext in {".idx", ".sub"}:
            idx, _ = resolve_pair(arquivo_entrada)
            text, encoding = cls._read_text(str(idx))
            adjust_pair(
                str(idx), arquivo_saida, text, encoding,
                lambda value: cls._transform_ms(value, factor, offset_ms, transitions),
            )
            return
        if ext == ".sup":
            cls._adjust_sup(arquivo_entrada, arquivo_saida, factor, offset_ms, transitions)
            return
        text, encoding = cls._read_text(arquivo_entrada)
        if ext == ".srt":
            adjusted = cls._adjust_srt(text, factor, offset_ms, transitions)
        elif ext == ".vtt":
            adjusted = cls._adjust_vtt(text, factor, offset_ms, transitions)
        else:
            adjusted = cls._adjust_ass(text, factor, offset_ms, transitions)
        destination = Path(arquivo_saida)
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.with_name(
            f".{destination.stem}.subtitle-{uuid4().hex}{destination.suffix}"
        )
        try:
            with open(temporary, "w", encoding=encoding, newline="") as output:
                output.write(adjusted)
            os.replace(temporary, destination)
        finally:
            if temporary.exists():
                temporary.unlink(missing_ok=True)

    @classmethod
    def _adjust_sup(cls, source_path: str, output_path: str, factor: Decimal,
                    offset_ms: Decimal, transitions: tuple[tuple[int, int], ...]) -> None:
        """Regrava somente PTS/DTS dos segmentos SUP; preserva os dados PGS."""
        destination = Path(output_path)
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.with_name(
            f".{destination.stem}.subtitle-{uuid4().hex}{destination.suffix}"
        )
        offset_ticks = offset_ms * Decimal("90")
        max_timestamp = (1 << 32) - 1
        segment_count = 0
        try:
            with open(source_path, "rb") as source, open(temporary, "wb") as output:
                while True:
                    header = source.read(13)
                    if not header:
                        break
                    if len(header) != 13 or header[:2] != b"PG":
                        raise ValueError(tr("subtitle_pgs_invalid"))
                    payload_size = int.from_bytes(header[11:13], "big")
                    payload = source.read(payload_size)
                    if len(payload) != payload_size:
                        raise ValueError(tr("subtitle_pgs_invalid"))
                    pts = int.from_bytes(header[2:6], "big")
                    dts = int.from_bytes(header[6:10], "big")
                    new_pts = cls._transform_pgs_ticks(pts, factor, offset_ticks, transitions)
                    new_dts = (
                        cls._transform_pgs_ticks(dts, factor, offset_ticks, transitions)
                        if dts else 0
                    )
                    if new_pts > max_timestamp or new_dts > max_timestamp:
                        raise ValueError(tr("subtitle_pgs_time_limit"))
                    output.write(
                        b"PG" + new_pts.to_bytes(4, "big")
                        + new_dts.to_bytes(4, "big") + header[10:13] + payload
                    )
                    segment_count += 1
                if not segment_count:
                    raise ValueError(tr("subtitle_pgs_invalid"))
            os.replace(temporary, destination)
        finally:
            if temporary.exists():
                temporary.unlink(missing_ok=True)

    @staticmethod
    def _transform_pgs_ticks(value: int, factor: Decimal, offset_ticks: Decimal,
                             transitions: tuple[tuple[int, int], ...]) -> int:
        """Aplica à escala de 90 kHz a mesma regra temporal das legendas de texto."""
        mapped = value
        for cut_ms, jump_ms in transitions:
            cut_ticks = cut_ms * 90
            jump_ticks = jump_ms * 90
            if jump_ticks >= 0:
                if value >= cut_ticks:
                    mapped += jump_ticks
                continue
            removed_start = cut_ticks + jump_ticks
            if value >= cut_ticks:
                mapped += jump_ticks
            elif value > removed_start:
                mapped += removed_start - value
        adjusted = Decimal(mapped) * factor + offset_ticks
        return max(0, int(adjusted.to_integral_value(rounding=ROUND_HALF_UP)))

    @staticmethod
    def _read_text(path: str) -> tuple[str, str]:
        raw = Path(path).read_bytes()
        if raw.startswith(b"\xef\xbb\xbf"):
            return raw.decode("utf-8-sig"), "utf-8-sig"
        if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
            return raw.decode("utf-16"), "utf-16"
        candidates = ("utf-8", "cp1252")
        for encoding in candidates:
            try:
                return raw.decode(encoding), encoding
            except UnicodeDecodeError:
                continue
        raise UnicodeDecodeError("subtitle", raw, 0, len(raw), "Codificação não suportada")

    @classmethod
    def timing_intervals(cls, path: str, check_cancelled):
        """Lê tempos textuais com os mesmos analisadores usados na exportação."""
        suffix = Path(path).suffix.lower()
        text, _ = cls._read_text(path)
        if suffix in (".srt", ".vtt"):
            pattern, parser = (_SRT_TIMING, cls._parse_srt) if suffix == ".srt" else (_VTT_TIMING, cls._parse_vtt)
            for line in text.splitlines():
                check_cancelled()
                match = pattern.match(line)
                if match:
                    try:
                        yield parser(match["start"]) / 1000, parser(match["end"]) / 1000
                    except ValueError:
                        continue
            return
        in_events = False
        fields = ("layer", "start", "end", "style", "name", "marginl", "marginr", "marginv", "effect", "text")
        for line in text.splitlines():
            check_cancelled()
            if _ASS_SECTION_END.match(line):
                in_events = bool(_ASS_SECTION.match(line))
            if not in_events:
                continue
            format_match = _ASS_FORMAT.match(line)
            if format_match:
                fields = tuple(field.strip().lower() for field in format_match["fields"].split(","))
            event = _ASS_EVENT.match(line)
            if event and event["prefix"].lstrip().lower().startswith("dialogue"):
                values = event["body"].split(",", len(fields) - 1)
                try:
                    yield (cls._parse_ass(values[fields.index("start")].strip()) / 1000,
                           cls._parse_ass(values[fields.index("end")].strip()) / 1000)
                except (IndexError, ValueError):
                    continue

    @staticmethod
    def _split_ending(line: str) -> tuple[str, str]:
        if line.endswith("\r\n"):
            return line[:-2], "\r\n"
        if line.endswith("\n") or line.endswith("\r"):
            return line[:-1], line[-1]
        return line, ""

    @classmethod
    def _adjust_srt(cls, text: str, factor: Decimal, offset_ms: Decimal,
                    transitions: tuple[tuple[int, int], ...] = ()) -> str:
        return cls._adjust_timing_lines(
            text, _SRT_TIMING, cls._parse_srt, cls._format_srt,
            factor, offset_ms, transitions,
        )

    @classmethod
    def _adjust_vtt(cls, text: str, factor: Decimal, offset_ms: Decimal,
                    transitions: tuple[tuple[int, int], ...] = ()) -> str:
        return cls._adjust_timing_lines(
            text,
            _VTT_TIMING,
            cls._parse_vtt,
            cls._format_vtt,
            factor,
            offset_ms,
            transitions,
            preserve_vtt_hours=True,
        )

    @classmethod
    def _adjust_timing_lines(
        cls,
        text,
        pattern,
        parser,
        formatter,
        factor,
        offset_ms,
        transitions=(),
        preserve_vtt_hours: bool = False,
    ) -> str:
        output: list[str] = []
        for raw_line in text.splitlines(keepends=True):
            line, ending = cls._split_ending(raw_line)
            match = pattern.match(line)
            if not match:
                output.append(raw_line)
                continue
            start = cls._transform_ms(
                parser(match.group("start")), factor, offset_ms, transitions
            )
            end = max(start, cls._transform_ms(
                parser(match.group("end")), factor, offset_ms, transitions
            ))
            settings = match.groupdict().get("settings", "")
            force_hours = preserve_vtt_hours and match.group("start").count(":") == 2
            start_text = formatter(start, force_hours) if preserve_vtt_hours else formatter(start)
            end_text = formatter(end, force_hours) if preserve_vtt_hours else formatter(end)
            output.append(
                f"{match.group('lead')}{start_text}{match.group('between')}"
                f"{end_text}{settings}{match.groupdict().get('trail', '')}{ending}"
            )
        return "".join(output)

    @classmethod
    def _adjust_ass(cls, text: str, factor: Decimal, offset_ms: Decimal,
                    transitions: tuple[tuple[int, int], ...] = ()) -> str:
        in_events = False
        format_fields: list[str] | None = None
        output: list[str] = []
        for raw_line in text.splitlines(keepends=True):
            line, ending = cls._split_ending(raw_line)
            if _ASS_SECTION.match(line):
                in_events = True
                output.append(raw_line)
                continue
            if in_events and _ASS_SECTION_END.match(line):
                in_events = False
                format_fields = None
                output.append(raw_line)
                continue
            format_match = _ASS_FORMAT.match(line) if in_events else None
            if format_match:
                format_fields = [field.strip().lower() for field in format_match.group("fields").split(",")]
                output.append(raw_line)
                continue
            event_match = _ASS_EVENT.match(line) if in_events else None
            if not event_match:
                output.append(raw_line)
                continue
            fields = (format_fields or ["layer", "start", "end", "style", "name", "marginl", "marginr", "marginv", "effect", "text"])
            try:
                start_index, end_index = fields.index("start"), fields.index("end")
            except ValueError:
                output.append(raw_line)
                continue
            values = event_match.group("body").split(",", len(fields) - 1)
            if len(values) < len(fields):
                output.append(raw_line)
                continue
            try:
                start = cls._transform_ms(
                    cls._parse_ass(values[start_index].strip()), factor,
                    offset_ms, transitions,
                )
                end = max(start, cls._transform_ms(
                    cls._parse_ass(values[end_index].strip()), factor,
                    offset_ms, transitions,
                ))
            except ValueError:
                output.append(raw_line)
                continue
            values[start_index] = cls._format_ass(start)
            values[end_index] = cls._format_ass(end)
            output.append(f"{event_match.group('prefix')}{','.join(values)}{ending}")
        return "".join(output)

    @staticmethod
    def _normalize_segment_transitions(
        transitions: Iterable[dict],
    ) -> tuple[tuple[int, int], ...]:
        normalized = []
        for transition in transitions or ():
            cut = Decimal(str(transition.get("cut", transition.get("time", 0))))
            jump = Decimal(str(transition.get("jump", 0)))
            normalized.append((
                int((cut * Decimal("1000")).to_integral_value(rounding=ROUND_HALF_UP)),
                int((jump * Decimal("1000")).to_integral_value(rounding=ROUND_HALF_UP)),
            ))
        return tuple(sorted(normalized, key=lambda item: item[0]))

    @staticmethod
    def _transform_ms(value: int, factor: Decimal, offset_ms: Decimal,
                      transitions: tuple[tuple[int, int], ...] = ()) -> int:
        mapped = value
        for cut_ms, jump_ms in transitions:
            if jump_ms >= 0:
                if value >= cut_ms:
                    mapped += jump_ms
                continue
            removed_start = cut_ms + jump_ms
            if value >= cut_ms:
                mapped += jump_ms
            elif value > removed_start:
                mapped += removed_start - value
        adjusted = Decimal(mapped) * factor + offset_ms
        return max(0, int(adjusted.to_integral_value(rounding=ROUND_HALF_UP)))

    @staticmethod
    def _parse_srt(value: str) -> int:
        hours, minutes, seconds_ms = value.split(":", 2)
        seconds, milliseconds = seconds_ms.split(",", 1)
        return (int(hours) * 3_600_000) + (int(minutes) * 60_000) + (int(seconds) * 1_000) + int(milliseconds)

    @staticmethod
    def _format_srt(value: int) -> str:
        hours, rem = divmod(value, 3_600_000)
        minutes, rem = divmod(rem, 60_000)
        seconds, milliseconds = divmod(rem, 1_000)
        return f"{hours:02d}:{minutes:02d}:{seconds:02d},{milliseconds:03d}"

    @staticmethod
    def _parse_vtt(value: str) -> int:
        chunks = value.split(":")
        if len(chunks) == 2:
            hours, minutes, seconds_ms = 0, chunks[0], chunks[1]
        else:
            hours, minutes, seconds_ms = chunks
        seconds, milliseconds = seconds_ms.split(".", 1)
        return (int(hours) * 3_600_000) + (int(minutes) * 60_000) + (int(seconds) * 1_000) + int(milliseconds)

    @staticmethod
    def _format_vtt(value: int, force_hours: bool = False) -> str:
        hours, rem = divmod(value, 3_600_000)
        minutes, rem = divmod(rem, 60_000)
        seconds, milliseconds = divmod(rem, 1_000)
        prefix = f"{hours:02d}:" if hours or force_hours else ""
        return f"{prefix}{minutes:02d}:{seconds:02d}.{milliseconds:03d}"

    @staticmethod
    def _parse_ass(value: str) -> int:
        match = _ASS_TIME.fullmatch(value)
        if not match:
            raise ValueError(tr("subtitle_ass_time_invalid"))
        return (
            int(match.group("h")) * 3_600_000
            + int(match.group("m")) * 60_000
            + int(match.group("s")) * 1_000
            + int(match.group("cs")) * 10
        )

    @staticmethod
    def _format_ass(value: int) -> str:
        hours, rem = divmod(value, 3_600_000)
        minutes, rem = divmod(rem, 60_000)
        seconds, rem = divmod(rem, 1_000)
        centiseconds = rem // 10
        return f"{hours}:{minutes:02d}:{seconds:02d}.{centiseconds:02d}"


class SubtitleManager:
    """Classifica e prepara faixas para mux ou para saída externa."""

    @staticmethod
    def ffmpeg_input_offset_seconds(subtitle: PreparedSubtitle) -> float:
        """Compensa a normalização do primeiro PTS que o FFmpeg faz em SUP."""
        offset = subtitle.header_delay_ms / 1000.0
        if Path(subtitle.path).suffix.lower() != ".sup":
            return offset
        with open(subtitle.path, "rb") as source:
            header = source.read(6)
        if len(header) != 6 or header[:2] != b"PG":
            raise ValueError(tr("subtitle_pgs_invalid"))
        return offset + int.from_bytes(header[2:6], "big") / 90000.0

    @staticmethod
    def categorizar_legenda(path: str) -> str:
        tokens = re.findall(r"[\wÀ-ÿ]+", Path(path).stem.lower())
        if any(token in {"forced", "forcado", "forçado", "forcada", "forçada"} for token in tokens):
            return "forced"
        if any(token in {"sdh", "cc", "hi", "hearingimpaired", "deficientes", "visuais"} for token in tokens):
            return "sdh"
        return "normal"

    @staticmethod
    def normalize_paths(paths: Iterable[str]) -> list[str]:
        """Representa cada par VobSub pelo IDX e evita entradas duplicadas."""
        normalized = []
        seen = set()
        for path in paths:
            if not is_subtitle_path(path):
                continue
            if Path(path).suffix.lower() in {".idx", ".sub"}:
                path = str(resolve_pair(path)[0])
            absolute = os.path.abspath(path)
            key = os.path.normcase(absolute)
            if key not in seen:
                normalized.append(absolute)
                seen.add(key)
        return normalized

    @staticmethod
    def related_paths(path: str) -> tuple[str, ...]:
        """Arquivos pertencentes à saída; não exige que ainda existam."""
        if Path(path).suffix.lower() == ".idx":
            return path, str(Path(path).with_suffix(".sub"))
        return (path,)

    @staticmethod
    def create_tracks(paths: Iterable[str]) -> list[SubtitleTrack]:
        tracks: list[SubtitleTrack] = []
        for path in SubtitleManager.normalize_paths(paths):
            if is_subtitle_path(path) and os.path.isfile(path):
                tracks.append(SubtitleTrack(path=os.path.abspath(path), category=SubtitleManager.categorizar_legenda(path)))
        return tracks

    @staticmethod
    def subtitle_time_scale(tempo: str | float | int) -> float:
        """Converte o tempo do filtro de áudio no fator de timestamp da legenda."""
        return 1.0 / tempo_to_float(tempo)

    @staticmethod
    def _output_path(directory: str, base_name: str, category: str, extension: str, ordinal: int) -> str:
        suffix = {"forced": ".forced", "sdh": ".sdh"}.get(category, "")
        duplicate = f".{ordinal}" if ordinal else ""
        return str(Path(directory) / f"{base_name}{suffix}{duplicate}{extension.lower()}")

    @classmethod
    def prepare_tracks(
        cls,
        tracks: Iterable[SubtitleTrack],
        *,
        time_scale: float,
        offset_seconds: float,
        output_directory: str,
        base_name: str,
        rewrite: bool,
        segment_transitions: Iterable[dict] = (),
        segment_initial_offset: float = 0.0,
    ) -> list[PreparedSubtitle]:
        tracks = list(tracks)
        prepared: list[PreparedSubtitle] = []
        generated_paths: list[str] = []
        category_counts: dict[str, int] = {}
        source_paths = {
            os.path.normcase(os.path.abspath(path))
            for track in tracks for path in cls.related_paths(track.path)
        }
        transitions = tuple(segment_transitions or ())
        rewrite = bool(rewrite or transitions or abs(segment_initial_offset) > 1e-9)
        try:
            for track in tracks:
                if not os.path.isfile(track.path):
                    raise FileNotFoundError(tr("subtitle_file_missing").format(value0=track.path))
                if Path(track.path).suffix.lower() in {".idx", ".sub"}:
                    idx, sub = resolve_pair(track.path)
                    source_paths.update(os.path.normcase(str(path)) for path in (idx, sub))
                    track = SubtitleTrack(str(idx), track.category, track.language, track.title)
                if not rewrite:
                    prepared.append(PreparedSubtitle(
                        track.path, track.category,
                        int(round(offset_seconds * 1000)),
                        track.language, track.title,
                    ))
                    continue
                category_counts[track.category] = category_counts.get(track.category, 0) + 1
                ordinal = category_counts[track.category] - 1
                output_path = cls._output_path(
                    output_directory,
                    base_name,
                    track.category,
                    Path(track.path).suffix,
                    ordinal,
                )
                while (
                    any(
                        os.path.normcase(os.path.abspath(path)) in source_paths
                        or os.path.exists(path)
                        for path in cls.related_paths(output_path)
                    )
                ):
                    ordinal += 1
                    output_path = cls._output_path(
                        output_directory,
                        base_name,
                        track.category,
                        Path(track.path).suffix,
                        ordinal,
                    )
                SubtitleSyncEngine.sincronizar_legenda(
                    track.path,
                    output_path,
                    time_scale,
                    offset_seconds + segment_initial_offset,
                    segment_transitions=transitions,
                )
                generated_paths.extend(cls.related_paths(output_path))
                prepared.append(PreparedSubtitle(
                    output_path, track.category, 0,
                    track.language, track.title, True,
                ))
        except Exception:
            for path in generated_paths:
                try:
                    os.remove(path)
                except (FileNotFoundError, OSError):
                    pass
            raise
        return prepared
