"""Arquivos intermediários e entrega da saída após sucesso do processamento.

A escolha do destino e a autorização para sobrescrever pertencem ao chamador.
"""

import os
from pathlib import Path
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


def commit_output_file(temporary, destination, message):
    """Valida e substitui o destino já autorizado, no mesmo volume."""
    output = validate_output_file(temporary, message)
    os.replace(output, destination)


def remove_output_file(path):
    if path is None:
        return
    try:
        Path(path).unlink(missing_ok=True)
    except OSError:
        pass
