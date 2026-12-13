"""Projetos portáteis das revisões temporal e segmentada."""

from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path, PureWindowsPath

from utils.app_paths import write_text_atomic
from utils.resource_limits import PROJECT_MAX_BYTES, ResourceLimitError, check_size, read_bounded
from utils.batch_project import _json_value
from utils.review_history import normalize_review_state, row_map, row_set
from utils.segmented_checkpoints import SegmentedCheckpointPlan
from utils.subtitles import is_subtitle_path
from utils.vobsub import resolve_pair


FORMAT = "DublaSync.analysis-project"
VERSION = 1
ROLES = ("reference", "dubbing")
SAMPLE_SIZE = 65_536


class AnalysisProjectError(ValueError):
    """O projeto não pode ser aberto ou salvo."""


def media_signature(path):
    """Identifica a mídia por tamanho e amostras do início, meio e fim."""
    with Path(path).open("rb") as source:
        size = source.seek(0, 2)
        digest = hashlib.sha256()
        for offset in (0, max(0, (size - SAMPLE_SIZE) // 2), max(0, size - SAMPLE_SIZE)):
            source.seek(offset)
            digest.update(source.read(SAMPLE_SIZE))
    return {"size": size, "sha256": digest.hexdigest()}


def media_matches(path, source):
    try:
        return media_signature(path) == source["signature"]
    except (OSError, ValueError):
        return False


def media_name(path):
    return PureWindowsPath(path).name if "\\" in path else Path(path).name


def _find_matching_path(project_path, source, matches):
    beside_project = Path(project_path).resolve().parent / media_name(source["path"])
    for candidate in (beside_project, Path(source["path"])):
        if candidate.is_absolute() and matches(candidate, source):
            return candidate
    return None


def find_media(project_path, source):
    path = _find_matching_path(project_path, source, media_matches)
    return str(path.resolve()) if path is not None else None


def _finite(value):
    return type(value) in (int, float) and math.isfinite(value)


def _validate_source(source, *, minimum_size=1):
    path, signature = source["path"], source["signature"]
    digest = signature["sha256"]
    if (not isinstance(path, str) or not (Path(path).is_absolute() or PureWindowsPath(path).is_absolute())
            or type(signature["size"]) is not int or signature["size"] < minimum_size
            or not isinstance(digest, str) or len(digest) != 64
            or any(ch not in "0123456789abcdef" for ch in digest)):
        raise AnalysisProjectError("invalid")


def _validate_subtitles(subtitles):
    if not isinstance(subtitles, dict) or set(subtitles) != set(ROLES):
        raise AnalysisProjectError("invalid")
    for tracks in subtitles.values():
        if not isinstance(tracks, list):
            raise AnalysisProjectError("invalid")
        for track in tracks:
            _validate_source(track, minimum_size=0)
            extension = PureWindowsPath(track["path"]).suffix.lower()
            if (not is_subtitle_path(track["path"]) or extension == ".sub"
                    or track["category"] not in ("normal", "forced", "sdh")
                    or not isinstance(track["language"], str) or not isinstance(track["title"], str)
                    or ("companion" in track) != (extension == ".idx")):
                raise AnalysisProjectError("invalid")
            if extension == ".idx":
                companion = track["companion"]
                _validate_source(companion, minimum_size=0)
                if PureWindowsPath(companion["path"]).suffix.lower() != ".sub":
                    raise AnalysisProjectError("invalid")


def subtitle_matches(path, entry):
    if (Path(path).suffix.lower() != PureWindowsPath(entry["path"]).suffix.lower()
            or not media_matches(path, entry)):
        return False
    if "companion" in entry:
        try:
            _, companion = resolve_pair(path)
        except OSError:
            return False
        return media_matches(companion, entry["companion"])
    return True


def find_subtitle(project_path, entry):
    path = _find_matching_path(project_path, entry, subtitle_matches)
    return str(path) if path is not None else None


def segmented_base(base):
    current, detected = base["current"], base["detected"]
    for analysis in (current, detected):
        if (not _finite(analysis["dur"]) or analysis["dur"] <= 0
                or not _finite(analysis["dur_dub"]) or analysis["dur_dub"] <= 0
                or not _finite(analysis.get("inicio_ref", 0.))
                or type(analysis.get("auxiliary_alignment", False)) is not bool
                or not isinstance(analysis["trechos"], list) or not isinstance(analysis["ops"], list)
                or len(analysis["trechos"]) != len(analysis["ops"]) + 1
                or any(not _finite(section["nivel"])
                       or not _finite(section.get("nivel_sugerido", section["nivel"]))
                       for section in analysis["trechos"])
                or any(not isinstance(pair, (list, tuple)) or len(pair) != 2
                       or not all(_finite(value) for value in pair)
                       for pair in analysis["ops"])):
            raise AnalysisProjectError("invalid")
    count = len(current["ops"])
    selected = row_set(base["selected"], count)
    overrides = row_map(base["overrides"], count)
    fills = base["fill_modes"]
    row_map({row: 0 for row in fills}, count)
    if any(mode not in ("auto", "silencio", "loop") for mode in fills.values()):
        raise AnalysisProjectError("invalid")
    return SegmentedCheckpointPlan(detected, current, selected, overrides), {
        int(row): mode for row, mode in fills.items()}


def validate_project(document):
    try:
        if document["format"] != FORMAT:
            raise AnalysisProjectError("invalid")
        if type(document["version"]) is not int or document["version"] != VERSION:
            raise AnalysisProjectError("version")
        sources = document["files"]
        if set(sources) != set(ROLES):
            raise AnalysisProjectError("invalid")
        for role in ROLES:
            source = sources[role]
            _validate_source(source)
            if type(source["track"]) is not int or source["track"] < 0:
                raise AnalysisProjectError("invalid")
        if "subtitles" in document:
            _validate_subtitles(document["subtitles"])
        state = document["state"]
        engine, base = state["engine"], state["analysis"]
        if engine == "temporal":
            transitions, cuts = base["transitions"], base["cuts"]
            if (type(base["ok"]) is not bool or not _finite(base["first_offset"])
                    or type(base.get("first_offset_uncertain", False)) is not bool
                    or type(base.get("auxiliary_alignment", False)) is not bool
                    or not isinstance(transitions, list) or not isinstance(cuts, list)
                    or len(transitions) != len(cuts) or not all(_finite(cut) for cut in cuts)
                    or any(not _finite(point["time"]) or not _finite(point["jump"])
                           for point in transitions)):
                raise AnalysisProjectError("invalid")
            count, kind = len(transitions), "temporal"
        elif engine == "segmented":
            plan, _ = segmented_base(base)
            count, kind = len(plan.times), "breaks"
        else:
            raise AnalysisProjectError("invalid")
        # Prévia transitória inclui caminhos e arquivos temporários da sessão.
        review = dict(state["review"])
        review.pop("audio_previews", None)
        state["review"] = normalize_review_state(review, count, kind)
    except AnalysisProjectError:
        raise
    except (KeyError, ValueError, TypeError, IndexError, AttributeError, OverflowError) as error:
        raise AnalysisProjectError("invalid") from error
    return document


def _source_entry(source, destination, *, keep_alias=False):
    source = Path(source).absolute()
    resolved = source.resolve(strict=True)
    if destination == resolved or (destination.exists() and destination.samefile(resolved)):
        raise AnalysisProjectError("source_destination")
    return {"path": str(source if keep_alias else resolved), "signature": media_signature(resolved)}


def _subtitle_entry(track, destination):
    path, companion = track.path, None
    if Path(path).suffix.lower() in (".idx", ".sub"):
        path, companion = resolve_pair(path)
    # O seletor e o leitor reconhecem o formato pelo nome associado à faixa.
    entry = {**_source_entry(path, destination, keep_alias=True), "category": track.category,
             "language": track.language, "title": track.title}
    if companion is not None:
        entry["companion"] = _source_entry(companion, destination, keep_alias=True)
    return entry


def save_project(path, engine, media, analysis, review, *, subtitles=None):
    destination = Path(path).resolve()
    sources = {role: {**_source_entry(source, destination), "track": track}
               for role, (source, track) in zip(ROLES, media, strict=True)}
    state = {"engine": engine, "analysis": analysis,
             "review": {key: value for key, value in review.items() if key != "audio_previews"}}
    document = {"format": FORMAT, "version": VERSION, "files": sources, "state": state,
                "saved_at": datetime.now(timezone.utc).isoformat()}
    if subtitles and any(subtitles.values()):
        document["subtitles"] = {role: [_subtitle_entry(track, destination) for track in subtitles.get(role, ())]
                                 for role in ROLES}
    try:
        payload = json.dumps(document, ensure_ascii=False, indent=2, allow_nan=False, default=_json_value)
    except (ValueError, TypeError) as error:
        raise AnalysisProjectError("invalid") from error
    try:
        check_size(len(payload.encode("utf-8")), PROJECT_MAX_BYTES)
    except ResourceLimitError as error:
        raise AnalysisProjectError("too_large") from error
    validate_project(json.loads(payload))
    write_text_atomic(destination, payload)


def load_project(path):
    def invalid_constant(_value):
        raise AnalysisProjectError("invalid")

    try:
        document = json.loads(read_bounded(path, PROJECT_MAX_BYTES).decode("utf-8-sig"),
                              parse_constant=invalid_constant)
    except ResourceLimitError as error:
        raise AnalysisProjectError("too_large") from error
    except AnalysisProjectError:
        raise
    except (ValueError, UnicodeError, RecursionError) as error:
        raise AnalysisProjectError("invalid") from error
    return validate_project(document)
