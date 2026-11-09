"""Caminhos persistentes graváveis usados pelo DublaSync."""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path
from uuid import uuid4


def app_data_directory() -> Path:
    """Retorna uma pasta estável do usuário, inclusive no executável empacotado."""
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        state_home = os.environ.get("XDG_STATE_HOME", "")
        base = (
            Path(state_home) if state_home and Path(state_home).is_absolute()
            else Path.home() / ".local" / "state"
        )
    directory = base / "DublaSync"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _onedir_executable_directory() -> Path | None:
    """Identifica OneDir pelo layout do PyInstaller, incluindo bundles macOS."""
    bundle_path = getattr(sys, "_MEIPASS", None)
    if not getattr(sys, "frozen", False) or not bundle_path:
        return None
    # No OneFile, o bootloader comunica a pasta de extração ao processo filho.
    # A verificação também cobre --runtime-tmpdir dentro da pasta do programa.
    if os.environ.get("_PYI_APPLICATION_HOME_DIR"):
        return None
    executable_directory = Path(sys.executable).resolve().parent
    # O bootloader atual redefine essas variáveis ao iniciar outro aplicativo.
    # Com arquivo de origem definido e sem pasta temporária, o formato é OneDir.
    if os.environ.get("_PYI_ARCHIVE_FILE"):
        return executable_directory
    bundle_directory = Path(bundle_path).resolve()
    # OneDir antigo: recursos ao lado do executável. OneDir atual: _internal
    # ou outra subpasta escolhida com --contents-directory.
    if bundle_directory == executable_directory or bundle_directory.parent == executable_directory:
        # OneFile de versões antigas usa _MEI..., mesmo com tempdir personalizado.
        if bundle_directory != executable_directory and bundle_directory.name.startswith("_MEI"):
            return None
        return executable_directory
    if (
        sys.platform == "darwin"
        and executable_directory.name == "MacOS"
        and executable_directory.parent.name == "Contents"
        and bundle_directory == executable_directory.parent / "Frameworks"
    ):
        return executable_directory
    return None


def sync_log_path(*, migrate_legacy: bool = False) -> Path:
    """OneDir grava junto ao executável; OneFile e código-fonte usam dados do usuário."""
    directory = _onedir_executable_directory()
    if directory is None:
        directory = app_data_directory()
    destination = directory / "SyncLog.log"
    if migrate_legacy and not destination.exists():
        legacy = Path.cwd() / "SyncLog.log"
        if legacy.is_file() and legacy.resolve() != destination.resolve():
            temporary = destination.with_suffix(".log.migrating")
            shutil.copy2(legacy, temporary)
            os.replace(temporary, destination)
    return destination


def write_text_atomic(path: str | Path, content: str, *, encoding: str = "utf-8") -> None:
    """Substitui um texto somente depois de a gravação temporária concluir."""
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(
        f".{destination.name}.write-{uuid4().hex}"
    )
    try:
        temporary.write_text(content, encoding=encoding)
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)
