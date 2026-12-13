"""Persistência do lote e relatório legível, sem executar análise ou mídia."""

from __future__ import annotations

from copy import deepcopy
import csv
from dataclasses import asdict, is_dataclass
from datetime import datetime, timezone
import io
import json
import math
from pathlib import Path

from utils.app_paths import write_text_atomic
from utils.resource_limits import PROJECT_MAX_BYTES, ResourceLimitError, check_size, read_bounded
from utils.batch_project_texts import project_text as pt
from utils.subtitles import SubtitleManager, tempo_to_float


PROJECT_FORMAT = "DublaSync.batch-project"
PROJECT_VERSION = 1
PAIR_KEYS = (
    "reference", "dubbing", "subtitles", "subtitle_tracks", "analysis", "analysis_ok",
    "reference_duration", "reference_fps", "reference_index", "reference_has_video",
    "dubbed_duration", "dubbed_index", "dubbed_stream", "needs_speed", "factor_text",
    "time_scale", "source_signatures", "auxiliary_index",
)


class BatchProjectError(ValueError):
    """Projeto inválido ou incompatível, sem modificar o lote atual."""


def file_signature(path: str) -> dict | None:
    try:
        source = Path(path)
        if not source.is_file():
            return None
        stat = source.stat()
        return {"size": stat.st_size, "mtime_ns": stat.st_mtime_ns}
    except OSError:
        return None


def analysis_sources_current(pair: dict) -> bool:
    """Confere as duas fontes contra as assinaturas capturadas durante a análise."""
    expected = pair.get("source_signatures") or {}
    paths = (pair.get("reference"), pair.get("dubbing"))
    return all(path and expected.get(path) and file_signature(path) == expected[path]
               for path in paths)


def project_paths(state: dict) -> list[str]:
    paths = state["references"] + state["dubbings"] + state["subtitles"]
    for subtitle in state["subtitles"]:
        paths += SubtitleManager.related_paths(subtitle)
    return list(dict.fromkeys(paths))


def _json_value(value):
    if is_dataclass(value):
        return asdict(value)
    if hasattr(value, "item"):
        return value.item()
    raise TypeError(type(value).__name__)


def make_project(state: dict) -> dict:
    state = deepcopy(state)
    state["analyses"] = [
        {key: pair[key] for key in PAIR_KEYS if key in pair}
        for pair in state["analyses"]
    ]
    for pair in state["analyses"]:
        pair.setdefault("source_signatures", {
            path: file_signature(path) for path in (pair["reference"], pair["dubbing"])
        })
    document = {
        "format": PROJECT_FORMAT, "version": PROJECT_VERSION,
        "saved_at": datetime.now(timezone.utc).isoformat(),
        "files": {path: file_signature(path) for path in project_paths(state)},
        "state": state,
    }
    # A mesma representação usada no disco normaliza dataclasses e escalares NumPy.
    document = json.loads(json.dumps(document, default=_json_value, allow_nan=False))
    validate_project(document)
    return document


def save_project(path: str | Path, state: dict) -> None:
    _validate_destination(path, state)
    document = make_project(state)
    payload = json.dumps(document, ensure_ascii=False, indent=2, allow_nan=False)
    try:
        check_size(len(payload.encode("utf-8")), PROJECT_MAX_BYTES)
    except ResourceLimitError as exc:
        raise BatchProjectError(pt("too_large")) from exc
    write_text_atomic(path, payload)


def _finite(value, *, positive=False) -> bool:
    return (
        type(value) in (float, int) and math.isfinite(value)
        and (not positive or value > 0)
    )


def _paths(value) -> bool:
    return (
        isinstance(value, list)
        and all(isinstance(path, str) and bool(path) and Path(path).is_absolute() for path in value)
        and len(set(value)) == len(value)
    )


def validate_project(document: dict) -> None:
    try:
        if not isinstance(document, dict) or document.get("format") != PROJECT_FORMAT:
            raise ValueError
        if type(document.get("version")) is not int or document["version"] != PROJECT_VERSION:
            raise BatchProjectError(pt("version"))
        state = document["state"]
        for name in ("references", "dubbings", "subtitles", "disabled_references", "excluded_references"):
            if not _paths(state[name]):
                raise ValueError
        references, dubbings, subtitles = map(set, (state["references"], state["dubbings"], state["subtitles"]))
        if not set(state["disabled_references"]).issubset(references) or not set(state["excluded_references"]).issubset(references):
            raise ValueError
        for key, keys, values in (("assignments", references, dubbings), ("subtitle_assignments", subtitles, dubbings)):
            mapping = state[key]
            if not isinstance(mapping, dict) or any(k not in keys or v not in values for k, v in mapping.items()):
                raise ValueError
        if len(set(state["assignments"].values())) != len(state["assignments"]):
            raise ValueError
        files = document["files"]
        if not isinstance(files, dict) or set(files) != set(project_paths(state)):
            raise ValueError
        for signature in files.values():
            _validate_signature(signature)
        for name in ("fps_labels", "statuses"):
            if not isinstance(state[name], dict) or any(k not in references or not isinstance(v, str) for k, v in state[name].items()):
                raise ValueError
        if not isinstance(state["delay_labels"], dict) or any(k not in references or type(v) is not int for k, v in state["delay_labels"].items()):
            raise ValueError
        if not _paths(state["fps_required"]) or not set(state["fps_required"]).issubset(references):
            raise ValueError
        if not isinstance(state["analyses"], list):
            raise ValueError
        seen = set()
        for pair in state["analyses"]:
            reference, dubbing = pair["reference"], pair["dubbing"]
            if reference in seen or reference not in references or state["assignments"].get(reference) != dubbing:
                raise ValueError
            seen.add(reference)
            if pair["analysis_ok"] is not True or type(pair["needs_speed"]) is not bool or type(pair["reference_has_video"]) is not bool:
                raise ValueError
            if any(type(pair[key]) is not int or pair[key] < 0 for key in ("reference_index", "dubbed_index")):
                raise ValueError
            if "auxiliary_index" in pair:
                auxiliary = pair["auxiliary_index"]
                if type(auxiliary) is not int or auxiliary < 0 or auxiliary == pair["dubbed_index"]:
                    raise ValueError
            if any(not _finite(pair[key], positive=True) for key in ("reference_duration", "dubbed_duration", "time_scale")):
                raise ValueError
            if pair.get("reference_fps") is not None and not _finite(pair["reference_fps"], positive=True):
                raise ValueError
            analysis = pair["analysis"]
            if not isinstance(analysis, dict) or not _finite(analysis["offset"]) or not _finite(analysis["diff_percent"]) or not _finite(analysis["speed_factor"], positive=True):
                raise ValueError
            if not isinstance(pair["dubbed_stream"], dict) or not isinstance(pair["factor_text"], str) or len(pair["factor_text"]) > 128:
                raise ValueError
            factor = tempo_to_float(pair["factor_text"])
            if not math.isfinite(factor) or factor <= 0 or not math.isclose(pair["time_scale"], 1 / factor, rel_tol=1e-9):
                raise ValueError
            if not pair["needs_speed"] and (factor != 1 or pair["time_scale"] != 1):
                raise ValueError
            if not _paths(pair.get("subtitles", [])) or not set(pair.get("subtitles", [])).issubset(subtitles):
                raise ValueError
            for track in pair.get("subtitle_tracks", []):
                if not isinstance(track, dict) or track.get("path") not in pair.get("subtitles", []) or not isinstance(track.get("category"), str) or any(not isinstance(track.get(k, ""), str) for k in ("language", "title")):
                    raise ValueError
            if set(pair["source_signatures"]) != {reference, dubbing}:
                raise ValueError
            for signature in pair["source_signatures"].values():
                _validate_signature(signature)
    except BatchProjectError:
        raise
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError, SyntaxError, ZeroDivisionError) as exc:
        raise BatchProjectError(pt("invalid")) from exc


def _validate_signature(signature) -> None:
    if signature is not None and (
        not isinstance(signature, dict) or set(signature) != {"size", "mtime_ns"}
        or any(type(value) is not int or value < 0 for value in signature.values())
    ):
        raise ValueError


def _validate_destination(path: str | Path, state: dict) -> None:
    destination = Path(path).resolve()
    if any(destination == Path(source).resolve() for source in project_paths(state)):
        raise BatchProjectError(pt("source_destination"))


def _invalid_constant(_):
    raise ValueError


def load_project(path: str | Path) -> dict:
    try:
        document = json.loads(read_bounded(path, PROJECT_MAX_BYTES).decode("utf-8-sig"), parse_constant=_invalid_constant)
    except ResourceLimitError as exc:
        raise BatchProjectError(pt("too_large")) from exc
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise BatchProjectError(pt("invalid")) from exc
    validate_project(document)
    return document


def missing_project_files(document: dict) -> list[str]:
    return [path for path in document["files"] if not Path(path).is_file()]


def relocate_project(document: dict, folder: str | Path) -> dict:
    """Refaz apenas caminhos ausentes quando o nome tem uma correspondência única."""
    document = deepcopy(document)
    missing = missing_project_files(document)
    names = {Path(path).name.casefold() for path in missing}
    candidates = {}
    for path in Path(folder).rglob("*"):
        if path.is_file() and path.name.casefold() in names:
            candidates.setdefault(path.name.casefold(), []).append(str(path.resolve()))
    mapping = {}
    used = {path.casefold() for path in document["files"] if path not in missing}
    for old in missing:
        matches = candidates.get(Path(old).name.casefold(), [])
        if len(matches) > 1:
            expected = document["files"][old]
            matches = [path for path in matches if expected and file_signature(path) == expected]
        if len(matches) == 1 and matches[0].casefold() not in used:
            mapping[old] = matches[0]
            used.add(matches[0].casefold())

    def remap(value):
        if isinstance(value, str):
            return mapping.get(value, value)
        if isinstance(value, list):
            return [remap(item) for item in value]
        if isinstance(value, dict):
            return {mapping.get(key, key): remap(item) for key, item in value.items()}
        return value

    document = remap(document)
    validate_project(document)
    return document


def restore_project(document: dict) -> tuple[dict, dict[str, str]]:
    """Reaproveita somente análises cujas fontes continuam disponíveis e iguais."""
    validate_project(document)
    state = deepcopy(document["state"])
    valid, issues = [], {}
    for pair in state["analyses"]:
        sources = dict(pair["source_signatures"])
        for subtitle in pair.get("subtitles", []):
            for path in SubtitleManager.related_paths(subtitle):
                sources[path] = document["files"].get(path)
        actual = {path: file_signature(path) for path in sources}
        reason = (
            "missing" if any(signature is None for signature in actual.values())
            else "changed" if any(not expected or actual[path] != expected for path, expected in sources.items())
            else ""
        )
        if reason:
            issues[pair["reference"]] = reason
        else:
            valid.append(pair)
    state["analyses"] = valid
    for reference in state["references"]:
        dubbing = state["assignments"].get(reference)
        if not Path(reference).is_file() or (dubbing and not Path(dubbing).is_file()):
            issues[reference] = "missing"
    for reference in issues:
        state["fps_labels"].pop(reference, None)
        state["delay_labels"].pop(reference, None)
        state["fps_required"] = [path for path in state["fps_required"] if path != reference]
        state["statuses"][reference] = pt(issues[reference])
    return state, issues


def export_report(path: str | Path, state: dict, *, episode_label, headers: list[str]) -> None:
    _validate_destination(path, state)
    output = io.StringIO(newline="")
    writer = csv.writer(output, delimiter=";", lineterminator="\r\n")
    writer.writerow(headers)
    analyses = {pair["reference"]: pair for pair in state["analyses"]}
    for reference in state["references"]:
        dubbing = state["assignments"].get(reference, "")
        pair = analyses.get(reference, {})
        offset = pair.get("analysis", {}).get("offset")
        delay = state["delay_labels"].get(reference)
        writer.writerow([
            pt("no") if reference in state["disabled_references"] else pt("yes"),
            episode_label(reference), Path(reference).name, Path(dubbing).name if dubbing else "",
            pair["reference_index"] + 1 if pair else "", pair["dubbed_index"] + 1 if pair else "",
            f"{delay:+d}" if delay is not None else "", repr(float(offset)) if offset is not None else "",
            state["fps_labels"].get(reference, "").replace("→", "->"),
            pair.get("factor_text", ""), state["statuses"].get(reference, pt("pending")), reference, dubbing,
        ])
    write_text_atomic(path, output.getvalue(), encoding="utf-8-sig")
