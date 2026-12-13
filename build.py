import os
import shutil
import subprocess
import sys
from pathlib import Path

from utils.app_identity import APP_ID, APP_NAME, DESKTOP_FILE_NAME, linux_desktop_entry
from utils.help_manual import HelpManual, ManualError


def _manual_publication_files(project_dir: Path) -> list[Path]:
    """Valida os dois idiomas antes do build e inclui apenas recursos publicados."""
    source = project_dir / "manual"
    files = set()
    for language in ("pt-BR", "en"):
        manual = HelpManual(source, locale=language)
        if manual.locale != language:
            raise ManualError(f"Idioma indisponível: {language}")
        files.update(manual.publication_files())
    return [source / name for name in sorted(files)]


def _distribution_directory(project_dir: Path, mode: str) -> Path:
    # Evita conflito de nomes entre o binário OneFile e a pasta OneDir no Linux.
    return project_dir / "dist" / "portable" if mode == "onedir" else project_dir / "dist"


def _build_command(project_dir: Path, platform: str, mode: str = "onefile") -> list[str]:
    if mode not in ("onefile", "onedir"):
        raise ValueError(f"Formato de distribuição inválido: {mode}")
    icon_file = project_dir / "assets" / "DublaSync.ico"
    cmd = [
        sys.executable, "-m", "PyInstaller", "--noconfirm",
        f"--{mode}", "--windowed", "--name", APP_NAME,
    ]
    if mode == "onedir":
        cmd.extend(["--contents-directory", "_internal", "--distpath",
                    str(_distribution_directory(project_dir, mode))])
    if platform == "darwin":
        cmd.extend(["--icon", str(project_dir / "assets" / "DublaSync.icns"),
                    "--osx-bundle-identifier", APP_ID])
    elif platform == "win32":
        cmd.extend(["--icon", str(icon_file)])
    cmd.extend([
        "--hidden-import", "PySide6.QtMultimedia",
        "--hidden-import", "PySide6.QtMultimediaWidgets",
        "--hidden-import", "PySide6.support.deprecated",
    ])
    # O PyInstaller já inclui os módulos importados. Empacota apenas os recursos
    # visuais usados pela interface e os arquivos publicados da Central de Ajuda.
    for directory in (project_dir / "assets", project_dir / "ui"):
        for resource in sorted(directory.rglob("*")):
            if resource.is_file() and resource.suffix.lower() in {".png", ".ico", ".icns", ".svg", ".jpg", ".jpeg"}:
                target = resource.parent.relative_to(project_dir)
                cmd.extend(["--add-data", f"{resource}{os.pathsep}{target}"])
    for resource in _manual_publication_files(project_dir):
        target = resource.parent.relative_to(project_dir)
        cmd.extend(["--add-data", f"{resource}{os.pathsep}{target}"])
    cmd.append("main.py")
    return cmd


def _write_linux_metadata(project_dir: Path, mode: str = "onefile") -> None:
    distribution = _distribution_directory(project_dir, mode)
    if mode == "onedir":
        distribution = distribution / APP_NAME
    icon = distribution / f"{APP_NAME}.png"
    shutil.copyfile(project_dir / "assets" / "DublaSync.png", icon)
    # O auxiliar é independente de Qt e não gera nem altera executáveis.
    shutil.copyfile(project_dir / "utils" / "app_identity.py",
                    distribution / "install_linux_launcher.py")
    (distribution / DESKTOP_FILE_NAME).write_text(
        linux_desktop_entry(distribution / APP_NAME, icon), encoding="utf-8")


def build_executable(mode: str = "onefile"):
    project_dir = Path(__file__).resolve().parent
    icon_file = project_dir / "assets" / "DublaSync.ico"
    if not icon_file.is_file():
        print(f"Ícone não encontrado: {icon_file}")
        sys.exit(1)

    native_icon = project_dir / "assets" / ("DublaSync.icns" if sys.platform == "darwin"
                                             else "DublaSync.png")
    if sys.platform != "win32" and not native_icon.is_file():
        print(f"Ícone não encontrado: {native_icon}")
        sys.exit(1)

    try:
        # Valida o manual antes de iniciar o PyInstaller, sem produzir distribuição parcial.
        cmd = _build_command(project_dir, sys.platform, mode=mode)
        print("Iniciando compilação do PyInstaller...")
        subprocess.run(cmd, check=True, cwd=project_dir)
        if sys.platform.startswith("linux"):
            _write_linux_metadata(project_dir, mode=mode)
        print("\n✅ Build finalizado com sucesso!")
        distribution = _distribution_directory(project_dir, mode)
        suffix = ".exe" if sys.platform == "win32" else ".app" if sys.platform == "darwin" else ""
        if mode == "onedir" and sys.platform != "darwin":
            distribution = distribution / APP_NAME
        print(f"📁 O aplicativo foi gerado em: '{distribution / (APP_NAME + suffix)}'")
        print("Manual incluído nos recursos do PyInstaller (sem pasta manual externa).")
        if (project_dir / "dist" / "manual").exists():
            print("Aviso: dist/manual de uma compilação anterior foi preservada; não é necessária para a nova distribuição.")
    except (subprocess.CalledProcessError, ManualError, OSError, ValueError) as e:
        print(f"\n❌ Erro durante o build: {e}")
        sys.exit(1)


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    formats = parser.add_mutually_exclusive_group()
    formats.add_argument("--onefile", dest="mode", action="store_const", const="onefile",
                         help="Gera um executável único (padrão).")
    formats.add_argument("--onedir", "--portable", dest="mode", action="store_const", const="onedir",
                         help="Gera a versão portátil em dist/portable, com recursos em _internal no Windows/Linux.")
    parser.set_defaults(mode="onefile")
    parser.add_argument("--check-only", action="store_true",
                        help="Valida o manual e o comando de empacotamento sem gerar executáveis.")
    args = parser.parse_args()
    if args.check_only:
        _build_command(Path(__file__).resolve().parent, sys.platform, mode=args.mode)
        print("Recursos do manual para empacotamento verificados.")
    else:
        build_executable(mode=args.mode)
