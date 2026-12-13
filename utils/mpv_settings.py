"""External, optional libmpv configuration. No libraries are bundled."""

from __future__ import annotations

import ctypes
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from threading import Event, RLock

from utils.crash_journal import record_event

BACKEND_KEY = "player/backend"
FOLDER_KEY = "player/mpv_folder"
FORCE_CPU_KEY = "player/mpv_force_cpu"
DECODING_KEY = "player/mpv_decoding"
_LIBRARIES = {}
_DLL_DIRECTORIES = {}
_LOAD_LOCK = RLock()
_NATIVE_LOAD_ATTEMPT = None
_RUNTIME_BLOCKED = Event()
VALIDATION_TIMEOUT = 10
# The isolated probe and the real client must use the same startup options.
MPV_CLIENT_OPTIONS = {"config": "no", "vo": "libmpv", "pause": "yes", "idle": "yes",
                      "keep-open": "yes", "aid": "no", "sid": "no", "mute": "yes",
                      "terminal": "no", "input-default-bindings": "no",
                      "input-vo-keyboard": "no", "osc": "no", "osd-level": "0",
                      "hwdec": "auto-safe", "hwdec-software-fallback": "3", "rebase-start-time": "yes", "hr-seek": "yes",
                      "hr-seek-framedrop": "no", "video-timing-offset": "0"}


def block_mpv_runtime(reason):
    """Do not start another native client after an unresponsive one."""
    _RUNTIME_BLOCKED.set()
    record_event("mpv.runtime.blocked", reason=str(reason))


def ensure_mpv_runtime_available():
    if _RUNTIME_BLOCKED.is_set():
        from utils.mpv_texts import mtr
        raise MpvConfigurationError(mtr("runtime_restart_required"))

_MANAGED_NAME = re.compile(r"^libmpv-(?:x86_64|i686|aarch64)-\d{8}-git-[a-z0-9]+-[0-9a-f]{8}$")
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
    global _NATIVE_LOAD_ATTEMPT
    ensure_mpv_runtime_available()
    path = resolve_mpv_library(path_or_folder)
    try:
        stat = path.stat()
        cache_key = (str(path), stat.st_mtime_ns, stat.st_size)
    except OSError as exc:
        raise MpvConfigurationError(mtr("folder_missing", path=str(path))) from exc
    # Do not queue behind a native loader which may itself be blocked.
    if not _LOAD_LOCK.acquire(blocking=False):
        raise MpvConfigurationError(mtr("runtime_restart_required"))
    try:
        ensure_mpv_runtime_available()
        if _NATIVE_LOAD_ATTEMPT is not None and _NATIVE_LOAD_ATTEMPT != cache_key:
            record_event("mpv.load.version_conflict", path=str(path), previous=_NATIVE_LOAD_ATTEMPT[0])
            raise MpvConfigurationError(mtr("runtime_restart_required"))
        if cache_key in _LIBRARIES:
            return _LIBRARIES[cache_key]
        dll_directory = None
        try:
            if os.name == "nt" and hasattr(os, "add_dll_directory"):
                dll_directory = os.add_dll_directory(str(path.parent))
            _NATIVE_LOAD_ATTEMPT = cache_key
            record_event("mpv.load.begin", path=str(path))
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
            if _NATIVE_LOAD_ATTEMPT == cache_key:
                block_mpv_runtime("native library load failed")
            record_event("mpv.load.error", path=str(path), error=str(exc))
            raise MpvConfigurationError(mtr("library_invalid")) from exc
        _LIBRARIES[cache_key] = library
        if dll_directory is not None:
            _DLL_DIRECTORIES[cache_key] = dll_directory
        record_event("mpv.load.end", path=str(path))
        return library
    finally:
        _LOAD_LOCK.release()


def mpv_restart_required(path_or_folder):
    if _RUNTIME_BLOCKED.is_set():
        return True
    previous = _NATIVE_LOAD_ATTEMPT
    if previous is None:
        return False
    try:
        path = resolve_mpv_library(path_or_folder)
        stat = path.stat()
        return previous != (str(path), stat.st_mtime_ns, stat.st_size)
    except (OSError, MpvConfigurationError):
        return True


def validate_mpv_library(path_or_folder: str | Path) -> Path:
    """Probe native loading and client initialization in a bounded child process."""
    from utils.mpv_texts import mtr
    path = resolve_mpv_library(path_or_folder)
    command = [sys.executable]
    if not getattr(sys, "frozen", False):
        command.append(str(Path(__file__).resolve().parents[1] / "main.py"))
    flags = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
    record_event("mpv.probe.begin", path=str(path))
    try:
        result = subprocess.run([*command, "--validate-libmpv", str(path)],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                timeout=VALIDATION_TIMEOUT, **flags)
    except subprocess.TimeoutExpired as exc:
        record_event("mpv.probe.timeout", path=str(path), seconds=VALIDATION_TIMEOUT)
        raise MpvConfigurationError(mtr("validation_timeout")) from exc
    except OSError as exc:
        record_event("mpv.probe.error", path=str(path), error=str(exc))
        raise MpvConfigurationError(mtr("library_invalid")) from exc
    record_event("mpv.probe.end", path=str(path), returncode=result.returncode)
    if result.returncode:
        raise MpvConfigurationError(mtr("library_invalid"))
    return path


def probe_mpv_client(path):
    """Child process only: exercise actual client creation, options and teardown."""
    lib = load_mpv_library(path)
    for name, restype, argtypes in (
        ("mpv_create", ctypes.c_void_p, []),
        ("mpv_initialize", ctypes.c_int, [ctypes.c_void_p]),
        ("mpv_set_option_string", ctypes.c_int, [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_char_p]),
        ("mpv_terminate_destroy", None, [ctypes.c_void_p]),
    ):
        fn = getattr(lib, name)
        fn.restype, fn.argtypes = restype, argtypes
    handle = lib.mpv_create()
    if not handle:
        raise RuntimeError("mpv_create")
    try:
        for name, value in MPV_CLIENT_OPTIONS.items():
            if lib.mpv_set_option_string(handle, name.encode("ascii"), value.encode("ascii")) < 0:
                raise RuntimeError(name)
        if lib.mpv_initialize(handle) < 0:
            raise RuntimeError("mpv_initialize")
    finally:
        lib.mpv_terminate_destroy(handle)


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


def persist_mpv_configuration(backend: str, folder: str | Path = "", settings=None) -> None:
    """Persist a configuration already validated by the caller."""
    if backend not in {"default", "mpv"}:
        raise ValueError("Unsupported video backend")
    value = str(folder or "").strip()
    target = _settings(settings)
    target.setValue(BACKEND_KEY, backend)
    target.setValue(FOLDER_KEY, value)
    target.sync()


def save_mpv_configuration(backend: str, folder: str | Path = "", settings=None) -> None:
    if backend == "mpv":
        if not str(folder or "").strip():
            from utils.mpv_texts import mtr
            raise MpvConfigurationError(mtr("library_missing"))
        validate_mpv_library(validate_external_folder(folder))
    persist_mpv_configuration(backend, folder, settings)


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



def managed_installations(parent: Path) -> list[Path]:
    """Only direct, real directories named by DublaSync's download routine."""
    parent = Path(parent).resolve()
    try:
        return [child for child in parent.iterdir()
                if _MANAGED_NAME.fullmatch(child.name) and child.is_dir()
                and not child.is_symlink() and not child.is_junction()
                and child.resolve().parent == parent]
    except OSError:
        return []


def _managed_owner(path: str | Path, installations: list[Path]) -> Path | None:
    if not path:
        return None
    try:
        resolved = Path(path).resolve()
    except (OSError, RuntimeError):
        return None
    return next((folder for folder in installations if resolved.is_relative_to(folder)), None)


def _retire_managed_installations(parent: Path, keep: Path) -> None:
    """Remove superseded packages; retry locked directories on next launch."""
    if not _LOAD_LOCK.acquire(blocking=False):
        return
    try:
        for folder in managed_installations(parent):
            if folder == keep:
                continue
            # Never remove any part of a library being used by this process.
            if (any(Path(key[0]).is_relative_to(folder) for key in _LIBRARIES)
                    or (_NATIVE_LOAD_ATTEMPT is not None
                        and Path(_NATIVE_LOAD_ATTEMPT[0]).is_relative_to(folder))):
                continue
            try:
                shutil.rmtree(folder)
            except OSError:
                # Windows can lock a DLL in another process as well.
                # Leave the remainder for startup maintenance instead of failing
                # a successful download or deleting the newly installed package.
                continue
    finally:
        _LOAD_LOCK.release()


def replace_managed_installation(parent: Path, library: Path, settings=None) -> None:
    """Keep the new validated package and migrate only an existing managed path."""
    installations = managed_installations(parent)
    keep = _managed_owner(library, installations)
    if keep is None:
        return
    target = _settings(settings)
    target.sync()
    previous = _managed_owner(str(target.value(FOLDER_KEY, "") or ""), installations)
    if previous is not None and previous != keep:
        # Preserve the selected backend and the Apply workflow. Only repair a
        # saved automatic-download path which is about to become obsolete.
        target.setValue(FOLDER_KEY, str(library.parent))
        target.sync()
        if target.status() != target.Status.NoError:
            return
    _retire_managed_installations(parent, keep)


def cleanup_managed_installations_on_startup(settings=None, *, parent: Path | None = None) -> None:
    """Retry old download cleanup before a new preview can load its DLL."""
    if parent is None:
        if sys.platform != "win32":
            return
        parent = default_download_directory()
    installations = managed_installations(parent)
    if len(installations) < 2:
        return
    target = _settings(settings)
    saved = str(target.value(FOLDER_KEY, "") or "")
    keep = _managed_owner(saved, installations)
    if keep is None:
        # With no managed selection, retain the newest intact downloaded package.
        # A manually selected external folder is never altered.
        valid = []
        for folder in installations:
            try:
                resolve_mpv_library(folder)
                stat = folder.stat()
                valid.append((getattr(stat, "st_birthtime_ns", stat.st_mtime_ns), folder.name, folder))
            except (OSError, MpvConfigurationError):
                continue
        if not valid:
            return
        keep = max(valid)[2]
    else:
        try:
            resolve_mpv_library(saved)
        except MpvConfigurationError:
            # Do not destroy the other packages if the configured one is broken.
            return
    _retire_managed_installations(parent, keep)
