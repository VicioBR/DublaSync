"""Identidade compartilhada pelas janelas e pelos lançadores do DublaSync."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path, PureWindowsPath


APP_NAME = "DublaSync"
APP_ID = "com.vicio.dublasync"
DESKTOP_FILE_NAME = f"{APP_ID}.desktop"


def analysis_window_title(label: str, reference_path=None) -> str:
    """Identifica a mídia de referência sem mostrar o caminho ou a extensão."""
    if not reference_path:
        return label
    path = str(reference_path)
    name = (PureWindowsPath(path) if "\\" in path else Path(path)).stem
    return f"{label} - {APP_NAME} | {name}" if name else label


def configure_application_identity(app) -> None:
    """Configura o Qt antes de criar janelas, sem alterar preferências salvas."""
    app.setApplicationName(APP_NAME)
    app.setApplicationDisplayName(APP_NAME)
    if sys.platform.startswith("linux"):
        app.setDesktopFileName(APP_ID)


def _desktop_string(value: str) -> str:
    return (value.replace("\\", "\\\\").replace("\n", "\\n")
            .replace("\r", "\\r").replace("\t", "\\t"))


def _desktop_exec_argument(value: str) -> str:
    # O campo Exec tem duas camadas de escape: valor .desktop e argumento
    # entre aspas. %% representa um percentual literal, não um field code.
    value = value.replace("%", "%%")
    for character in ("\\", '"', "`", "$"):
        value = value.replace(character, "\\" + character)
    return _desktop_string(f'"{value}"')


def linux_desktop_entry(executable: Path, icon: Path) -> str:
    if "=" in str(executable):
        raise ValueError("O caminho do programa não pode conter '=' em um lançador .desktop.")
    return (
        "[Desktop Entry]\n"
        "Version=1.0\n"
        "Type=Application\n"
        f"Name={APP_NAME}\n"
        f"Exec={_desktop_exec_argument(str(executable))}\n"
        f"Icon={_desktop_string(str(icon))}\n"
        "Terminal=false\n"
        "Categories=AudioVideo;Audio;\n"
        "StartupNotify=true\n"
        f"StartupWMClass={APP_NAME}\n"
    )


def install_linux_launcher(executable: Path, applications_dir: Path | None = None) -> Path:
    """Registra o lançador quando solicitado, apontando à pasta definitiva."""
    executable = executable.expanduser().resolve()
    icon = executable.with_name(f"{APP_NAME}.png")
    if not executable.is_file():
        raise FileNotFoundError(f"Programa não encontrado: {executable}")
    if not icon.is_file():
        raise FileNotFoundError(f"Ícone não encontrado: {icon}")
    if applications_dir is None:
        data_home = os.environ.get("XDG_DATA_HOME", "")
        base = (Path(data_home) if data_home and Path(data_home).is_absolute()
                else Path.home() / ".local" / "share")
        applications_dir = base / "applications"
    applications_dir.mkdir(parents=True, exist_ok=True)
    destination = applications_dir / DESKTOP_FILE_NAME
    destination.write_text(linux_desktop_entry(executable, icon), encoding="utf-8")
    return destination


def _main() -> None:
    parser = argparse.ArgumentParser(description="Instala o lançador do DublaSync no menu de aplicativos Linux.")
    parser.add_argument("executable", nargs="?", type=Path,
                        default=Path(__file__).resolve().parent / APP_NAME)
    arguments = parser.parse_args()
    if not sys.platform.startswith("linux"):
        parser.error("Este registro de lançador é exclusivo do Linux.")
    try:
        destination = install_linux_launcher(arguments.executable)
    except (OSError, ValueError) as error:
        parser.exit(1, f"Não foi possível registrar o lançador: {error}\n")
    print(f"Lançador registrado: {destination}")


if __name__ == "__main__":
    _main()
