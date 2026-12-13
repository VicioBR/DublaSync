"""Arquivos intermediários e entrega da saída após sucesso do processamento.

A escolha do destino e a autorização para sobrescrever pertencem ao chamador.
"""

import json
import math
import os
from collections import Counter
from pathlib import Path
from utils.process_control import process_creationflags, run_cancellable
from uuid import uuid4


def working_output_path(destination, *, label=None, suffix=None):
    final = Path(destination)
    extension = final.suffix if suffix is None else suffix
    prefix = f"{final.stem}.{label}-" if label else ""
    return final.with_name(f".{prefix}{uuid4().hex}{extension}")


def validate_output_file(path, message):
    output = Path(path)
    if not output.is_file() or output.stat().st_size == 0:
        raise RuntimeError(message)
    return output


def paths_alias(first, second):
    """Reconhece o mesmo caminho, links simbólicos e hardlinks existentes."""
    try:
        if os.path.samefile(first, second):
            return True
    except OSError:
        pass
    return os.path.normcase(os.path.realpath(first)) == os.path.normcase(os.path.realpath(second))


def source_collision(destination, protected_sources):
    return any(paths_alias(destination, source) for source in protected_sources if source)


def safe_output_destination(destination, protected_sources):
    """Só troca o nome quando uma fonte seria atingida; nunca escolhe saída existente nesse caso."""
    desired = Path(destination)
    sources = tuple(protected_sources)
    if not source_collision(desired, sources):
        return desired
    counter = 1
    while True:
        candidate = desired.with_name(f"{desired.stem} ({counter}){desired.suffix}")
        if not os.path.lexists(candidate) and not source_collision(candidate, sources):
            return candidate
        counter += 1


def validate_media_output(path, message, *, required_streams=None, cancel_check=None, minimum_duration=None):
    """Inspeciona o contêiner e as trilhas, sem decodificar integralmente a mídia.

    Duração desconhecida é válida para alguns streams elementares; o valor de
    progresso dos workers não é uma duração contratual da saída.
    """
    if cancel_check and cancel_check():
        raise InterruptedError()
    output = validate_output_file(path, message)
    try:
        result = run_cancellable(
            ["ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json", str(output)],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=60, cancel_check=cancel_check, creationflags=process_creationflags(),
        )
        if result.returncode:
            raise ValueError(result.stderr.strip())
        metadata = json.loads(result.stdout)
        streams = Counter(stream.get("codec_type") for stream in metadata["streams"])
        required = required_streams or {"audio": 1}
        if any(streams[kind] < count for kind, count in required.items()):
            raise ValueError("missing expected streams")
        duration = metadata.get("format", {}).get("duration")
        if duration not in (None, "N/A", ""):
            value = float(duration)
            if not math.isfinite(value) or value <= 0:
                raise ValueError("invalid duration")
            if minimum_duration is not None and value < minimum_duration:
                raise ValueError("duration shorter than expected")
        elif minimum_duration is not None:
            raise ValueError("missing container duration")
        if cancel_check and cancel_check():
            raise InterruptedError()
    except InterruptedError:
        raise
    except Exception as exc:
        raise RuntimeError(f"{message} ({exc})") from exc
    return output


def commit_output_file(temporary, destination, message, *, protected_sources=()):
    """Valida e substitui o destino autorizado sem permitir sobrescrita de fontes."""
    output = validate_output_file(temporary, message)
    if source_collision(destination, protected_sources):
        raise RuntimeError(f"{message} [source/destination: {destination}]")
    os.replace(output, destination)


def remove_output_file(path):
    if path is None:
        return
    try:
        Path(path).unlink(missing_ok=True)
    except OSError:
        pass
