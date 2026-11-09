"""Preferência persistente e resolução central da pasta de saída."""

from __future__ import annotations

import os
from pathlib import Path

from PySide6.QtCore import QSettings

from utils.translations import tr


SETTINGS_ORGANIZATION = "Vicio"
SETTINGS_APPLICATION = "DublaSync"
OUTPUT_DIRECTORY_KEY = "pasta_saida"


class OutputDirectoryError(RuntimeError):
    """Indica que a pasta de saída configurada não pode ser utilizada."""


def configured_output_directory(settings: QSettings | None = None) -> str:
    settings = settings or QSettings(SETTINGS_ORGANIZATION, SETTINGS_APPLICATION)
    return str(settings.value(OUTPUT_DIRECTORY_KEY, "") or "").strip()


def save_output_directory(path: str, settings: QSettings | None = None) -> None:
    settings = settings or QSettings(SETTINGS_ORGANIZATION, SETTINGS_APPLICATION)
    settings.setValue(OUTPUT_DIRECTORY_KEY, str(path or "").strip())
    settings.sync()


def validate_output_directory(path: str | Path) -> Path:
    directory = Path(path).expanduser()
    display_path = str(directory)
    if not directory.exists():
        raise OutputDirectoryError(
            tr("output_folder_missing").format(path=display_path)
        )
    if not directory.is_dir():
        raise OutputDirectoryError(
            tr("output_folder_not_directory").format(path=display_path)
        )
    if not os.access(directory, os.W_OK):
        raise OutputDirectoryError(
            tr("output_folder_not_writable").format(path=display_path)
        )
    return directory.resolve()


def output_directory_for(
    source_path: str | Path,
    settings: QSettings | None = None,
) -> Path:
    configured = configured_output_directory(settings)
    if configured:
        return validate_output_directory(configured)
    return Path(source_path).expanduser().resolve().parent


def sync_output_directory(base_directory: str | Path, *, create: bool = True) -> Path:
    """Acrescenta a subpasta traduzida para arquivos sincronizados ou extraídos."""
    directory = Path(base_directory) / tr("sync_output_subdirectory")
    if not create:
        return directory
    validate_output_directory(base_directory)
    try:
        directory.mkdir(exist_ok=True)
    except OSError as exc:
        raise OutputDirectoryError(
            tr("output_folder_create_error").format(path=directory)
        ) from exc
    return validate_output_directory(directory)


def sync_output_directory_for(
    source_path: str | Path,
    settings: QSettings | None = None,
    *,
    create: bool = True,
) -> Path:
    """Usa a pasta personalizada diretamente ou a subpasta junto à origem."""
    directory = output_directory_for(source_path, settings)
    if configured_output_directory(settings):
        return directory
    return sync_output_directory(directory, create=create)


def output_path_for(
    source_path: str | Path,
    filename: str,
    settings: QSettings | None = None,
    *,
    create: bool = True,
) -> Path:
    return sync_output_directory_for(source_path, settings, create=create) / filename
