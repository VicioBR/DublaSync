"""Identidade do áudio renderizado e prefixo válido entre edições da prévia."""

from hashlib import sha256
import json
from pathlib import Path


def preview_sources(plan):
    return tuple(dict.fromkeys(
        str(path) for path in (plan["path"], plan.get("reference_path")) if path))


def _source_identity(name):
    path = Path(name)
    try:
        path = path.resolve()
        stat = path.stat()
    except OSError:
        return str(path), None, None
    return str(path), stat.st_size, stat.st_mtime_ns


def _renderer_inputs(plan):
    # Estes campos dão contexto à interface ou duplicam dados do renderizador.
    ignored = {"center", "checkpoint_numbers", "initial_splices", "cache_context", "neutral_checkpoints"}
    return {key: value for key, value in plan.items() if key not in ignored}


def _transition_inputs(point):
    ignored = {"time", "manual", "detected"}
    return {key: value for key, value in point.items() if key not in ignored}


def preview_audio_identity(plan, renderer):
    inputs = _renderer_inputs(plan)
    inputs["sample_rate"] = plan["sample_rate"]
    inputs["transitions"] = [_transition_inputs(point) for point in plan["transitions"]]
    media = tuple(_source_identity(path) for path in preview_sources(plan))
    # O JSON também normaliza listas e tuplas dos planos recuperados do histórico.
    encoded = json.dumps(inputs, sort_keys=True, default=str, allow_nan=False).encode("utf-8")
    return renderer.__name__, media, sha256(encoded).hexdigest()


def unchanged_preview_prefix(previous, current, rendered_times):
    """Tempo até o primeiro trecho cujo áudio pode ter mudado."""
    old = _renderer_inputs(previous)
    new = _renderer_inputs(current)
    before, after = old.pop("transitions"), new.pop("transitions")
    if old != new or old.get("audio_moves") or old.get("initial_move_ms"):
        return 0.
    offset = old["first_offset"]
    segmented = "dubbed_start" in old
    if offset > 0 and not segmented:
        offset = round(offset * 1000) / 1000
    for left, right in zip(before, after):
        if _transition_inputs(left) != _transition_inputs(right):
            break
        if segmented:
            # A duração nominal e a duração em amostras podem divergir
            # em fronteiras sucessivas. Reserve um frame por transição.
            offset -= 1 / old["sample_rate"]
        jump = left["jump"]
        if jump <= 0:
            offset += jump
        elif not segmented:
            offset += jump if left["fill_mode"] == "loop" else round(jump * 1000) / 1000
        elif left.get("row") in rendered_times:
            start, end = rendered_times[left["row"]]
            offset += end - start
        elif left["fill_mode"] in ("silencio", "silence"):
            offset += jump
        # Enquanto não há duração efetiva de um preenchimento, o prefixo
        # conservador pode terminar antes da emenda que realmente mudou.
    else:
        index = min(len(before), len(after))
        changed = before[index:index + 1] + after[index:index + 1]
        return _first_changed_sample(changed, offset, segmented)
    return _first_changed_sample((left, right), offset, segmented)


def _first_changed_sample(points, offset, segmented):
    if not points:
        return float("inf")
    # O corte temporal negativo é medido pelo fim da remoção. O segmentado
    # usa o início. Reserve um bin para a fronteira que pode conter a emenda.
    first = min(point["cut"] + (0. if segmented else min(0., point["jump"])) for point in points)
    return max(0., first + offset - .001)
