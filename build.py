import os
import shutil
import subprocess
import sys
from pathlib import Path

from utils.app_identity import APP_ID, APP_NAME, DESKTOP_FILE_NAME, linux_desktop_entry


def _build_command(project_dir: Path, platform: str) -> list[str]:
    icon_file = project_dir / "assets" / "DublaSync.ico"
    cmd = [
        sys.executable, "-m", "PyInstaller", "--noconfirm",
        "--onefile", "--windowed", "--name", APP_NAME,
    ]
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
    # O PyInstaller já inclui os módulos importados. Só os recursos visuais
    # precisam de cópias externas; pastas inteiras duplicavam .py e caches.
    for directory in (project_dir / "assets", project_dir / "ui"):
        for resource in sorted(directory.rglob("*")):
            if resource.is_file() and resource.suffix.lower() in {".png", ".ico", ".icns", ".svg", ".jpg", ".jpeg"}:
                target = resource.parent.relative_to(project_dir)
                cmd.extend(["--add-data", f"{resource}{os.pathsep}{target}"])
    cmd.append("main.py")
    return cmd


def _write_linux_metadata(project_dir: Path) -> None:
    distribution = project_dir / "dist"
    icon = distribution / f"{APP_NAME}.png"
    shutil.copyfile(project_dir / "assets" / "DublaSync.png", icon)
    # O auxiliar é independente de Qt e não gera nem altera executáveis.
    shutil.copyfile(project_dir / "utils" / "app_identity.py",
                    distribution / "install_linux_launcher.py")
    (distribution / DESKTOP_FILE_NAME).write_text(
        linux_desktop_entry(distribution / APP_NAME, icon), encoding="utf-8")


def build_executable():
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

    print("Iniciando compilação do PyInstaller...")
    cmd = _build_command(project_dir, sys.platform)

    try:
        subprocess.run(cmd, check=True, cwd=project_dir)
        if sys.platform.startswith("linux"):
            _write_linux_metadata(project_dir)
        print("\n✅ Build finalizado com sucesso!")
        suffix = ".exe" if sys.platform == "win32" else ".app" if sys.platform == "darwin" else ""
        print(f"📁 O aplicativo foi gerado em: 'dist/{APP_NAME}{suffix}'")
    except subprocess.CalledProcessError as e:
        print(f"\n❌ Erro durante o build: {e}")


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--check-only", action="store_true",
                        help="Executa as verificações sem gerar executáveis.")
    if parser.parse_args().check_only:
        subprocess.run([sys.executable, "-B", str(Path(__file__).with_name("validate_release.py"))], check=True)
    else:
        build_executable()
