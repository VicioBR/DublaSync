"""External, optional libmpv configuration. No libraries are bundled."""

from __future__ import annotations

import ctypes
import os
import re
import sys
from pathlib import Path
from threading import RLock

BACKEND_KEY = "player/backend"
FOLDER_KEY = "player/mpv_folder"
_LIBRARIES = {}
_DLL_DIRECTORIES = {}
_LOAD_LOCK = RLock()
_LIBRARY_NAME = re.compile(r"^(?:lib)?mpv(?:-\d+)?\.dll$|^libmpv(?:\.\d+)*\.dylib$|^libmpv\.so(?:\.\d+)*$", re.I)
_REQUIRED_SYMBOLS = (
    "mpv_client_api_version", "mpv_create", "mpv_initialize",
    "mpv_set_option_string", "mpv_command", "mpv_get_property",
    "mpv_set_property", "mpv_observe_property", "mpv_wait_event",
    "mpv_set_property_string", "mpv_get_property_string", "mpv_free",
    "mpv_error_string", "mpv_set_wakeup_callback",
    "mpv_terminate_destroy", "mpv_render_context_create",
    "mpv_render_context_render", "mpv_render_context_update",
    "mpv_render_context_free",
    "mpv_render_context_set_update_callback", "mpv_render_context_report_swap",
)


class MpvConfigurationError(RuntimeError):
    """The selected installation cannot supply a compatible libmpv."""


def _settings(settings=None):
    if settings is not None:
        return settings
    from PySide6.QtCore import QSettings
    return QSettings("Vicio", "DublaSync")


def configured_backend(settings=None) -> str:
    value = str(_settings(settings).value(BACKEND_KEY, "default") or "default")
    return "mpv" if value == "mpv" else "default"


def configured_library_path(settings=None) -> Path | None:
    folder = str(_settings(settings).value(FOLDER_KEY, "") or "").strip()
    if not folder:
        return None
    try:
        return resolve_mpv_library(folder)
    except MpvConfigurationError:
        return None


def resolve_mpv_library(folder: str | Path) -> Path:
    """Search the selected directory and a small set of bin/lib subdirectories."""
    from utils.mpv_texts import mtr
    root = Path(folder).expanduser()
    if root.is_file() and _LIBRARY_NAME.fullmatch(root.name):
        return root.resolve()
    if not root.is_dir():
        raise MpvConfigurationError(mtr("folder_missing", path=str(root)))
    candidates = [root, root / "bin", root / "lib", root / "lib64"]
    # Linux multiarch directories and ordinary extracted package directories.
    try:
        candidates.extend(child for child in (root / "lib").iterdir() if child.is_dir())
    except OSError:
        pass
    for directory in candidates[:64]:
        try:
            matches = sorted((p for p in directory.iterdir()
                              if p.is_file() and _LIBRARY_NAME.fullmatch(p.name)),
                             key=lambda p: (len(p.name), p.name.lower()))
        except OSError:
            continue
        if matches:
            return matches[0].resolve()
    raise MpvConfigurationError(mtr("library_missing"))


def load_mpv_library(path_or_folder: str | Path):
    """Load with the process architecture and retain handles needed by Windows."""
    from utils.mpv_texts import mtr
    path = resolve_mpv_library(path_or_folder)
    try:
        stat = path.stat()
        cache_key = (str(path), stat.st_mtime_ns, stat.st_size)
    except OSError as exc:
        raise MpvConfigurationError(mtr("folder_missing", path=str(path))) from exc
    with _LOAD_LOCK:
        if cache_key in _LIBRARIES:
            return _LIBRARIES[cache_key]
        dll_directory = None
        try:
            if os.name == "nt" and hasattr(os, "add_dll_directory"):
                dll_directory = os.add_dll_directory(str(path.parent))
            library = ctypes.CDLL(str(path))
            for symbol in _REQUIRED_SYMBOLS:
                getattr(library, symbol)
            version_function = library.mpv_client_api_version
            version_function.argtypes = []
            version_function.restype = ctypes.c_ulong
            if int(version_function()) >> 16 < 2:
                raise ValueError("libmpv client API < 2")
        except (OSError, AttributeError, ValueError) as exc:
            if dll_directory is not None:
                dll_directory.close()
            raise MpvConfigurationError(mtr("library_invalid")) from exc
        _LIBRARIES[cache_key] = library
        if dll_directory is not None:
            _DLL_DIRECTORIES[cache_key] = dll_directory
        return library


def validate_mpv_library(path_or_folder: str | Path) -> Path:
    """Confirm architecture, dependencies and API symbols without opening media."""
    path = resolve_mpv_library(path_or_folder)
    load_mpv_library(path)
    return path


def validate_external_folder(folder: str | Path, *, create_missing: bool = False) -> Path:
    from utils.mpv_texts import mtr
    path = Path(folder).expanduser()
    try:
        path = path.resolve()
        blocked = [Path(__file__).resolve().parents[1]]
        if getattr(sys, "frozen", False):
            blocked.append(Path(sys.executable).resolve().parent)
            if getattr(sys, "_MEIPASS", None):
                blocked.append(Path(sys._MEIPASS).resolve())
        # Check protected locations before creating even a missing destination.
        if any(path == root or path.is_relative_to(root) for root in blocked):
            raise MpvConfigurationError(mtr("external_folder_required"))
        if not path.is_dir():
            if not create_missing:
                raise MpvConfigurationError(mtr("folder_missing", path=str(path)))
            path.mkdir(parents=True, exist_ok=True)
        return path
    except OSError as exc:
        raise MpvConfigurationError(mtr("download_folder_error", path=str(path))) from exc


def save_mpv_configuration(backend: str, folder: str | Path = "", settings=None) -> None:
    """Persist the selected player and its optional external library folder."""
    from utils.mpv_texts import mtr
    if backend not in {"default", "mpv"}:
        raise ValueError("Unsupported video backend")
    value = str(folder or "").strip()
    if backend == "mpv":
        if not value:
            raise MpvConfigurationError(mtr("library_missing"))
        validate_external_folder(value)
        validate_mpv_library(value)
    target = _settings(settings)
    target.setValue(BACKEND_KEY, backend)
    target.setValue(FOLDER_KEY, value)
    target.sync()


def restore_default_if_mpv_missing(settings=None) -> bool:
    """Volta ao player padrão quando a biblioteca salva foi removida."""
    target = _settings(settings)
    backend = configured_backend(target)
    folder = str(target.value(FOLDER_KEY, "") or "").strip()
    if backend != "mpv" and not folder:
        return False
    if configured_library_path(target) is not None:
        return False
    save_mpv_configuration("default", "", target)
    return True


def default_download_directory() -> Path:
    """Automatic external download destination; this function creates nothing."""
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    return base / "DublaSync-player"
