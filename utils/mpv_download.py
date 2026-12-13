"""Opt-in external libmpv acquisition; no download or installation on import."""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import shutil
import struct
import subprocess
import sys
import tempfile
from pathlib import Path, PurePosixPath
from threading import Timer
from urllib.parse import urlparse
from urllib.request import Request, urlopen
from uuid import uuid4

from PySide6.QtCore import QThread, Signal
from utils.mpv_settings import (
    MpvConfigurationError, resolve_mpv_library, validate_external_folder,
    validate_mpv_library, replace_managed_installation,
)
from utils.mpv_texts import mtr

RELEASE_API = "https://api.github.com/repos/shinchiro/mpv-winbuild-cmake/releases/latest"
MAX_ARCHIVE_BYTES = 160 * 1024 * 1024
MAX_EXTRACTED_BYTES = 500 * 1024 * 1024
MAX_METADATA_BYTES = 2 * 1024 * 1024
_ALLOWED_HOSTS = {"api.github.com", "github.com", "release-assets.githubusercontent.com", "objects.githubusercontent.com"}


def _check_url(url: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme != "https" or parsed.hostname not in _ALLOWED_HOSTS or parsed.username:
        raise MpvConfigurationError(mtr("download_metadata"))


def _open(url: str):
    _check_url(url)
    response = urlopen(Request(url, headers={"User-Agent": "DublaSync-libmpv", "Accept": "application/vnd.github+json"}), timeout=30)
    try:
        _check_url(response.geturl())
    except Exception:
        response.close()
        raise
    return response


def windows_architecture() -> str:
    if struct.calcsize("P") == 4:
        return "i686"
    machine = platform.machine().lower()
    # An x64 Python on ARM Windows still needs x64 DLLs.
    python_platform = __import__("sysconfig").get_platform().lower()
    if "arm64" in python_platform:
        return "aarch64"
    if "amd64" in python_platform or "x86_64" in python_platform:
        return "x86_64"
    return "aarch64" if machine == "aarch64" else "x86_64"


def select_windows_asset(release: dict, architecture: str) -> dict:
    """Only baseline mpv-dev packages, never mpv.exe or x86_64-v3 packages."""
    pattern = re.compile(rf"^mpv-dev-{re.escape(architecture)}-\d{{8}}-git-[a-z0-9]+\.7z$")
    for asset in release.get("assets", []):
        if not isinstance(asset, dict) or not pattern.fullmatch(str(asset.get("name", ""))):
            continue
        digest = str(asset.get("digest", ""))
        size = asset.get("size", 0)
        if not re.fullmatch(r"sha256:[0-9a-fA-F]{64}", digest) or not isinstance(size, int) or not 0 < size <= MAX_ARCHIVE_BYTES:
            continue
        url = str(asset.get("browser_download_url", ""))
        _check_url(url)
        if not url.startswith("https://github.com/shinchiro/mpv-winbuild-cmake/releases/download/"):
            continue
        return dict(asset, sha256=digest.split(":", 1)[1].lower())
    raise MpvConfigurationError(mtr("download_metadata"))


def safe_archive_member(name: str) -> PurePosixPath:
    normalized = str(name).replace("\\", "/")
    parts = normalized.rstrip("/").split("/")
    # Provider packages have ordinary names. Refuse wildcard selectors and ADS.
    if not normalized or normalized.startswith("/") or any(part in {"", ".", ".."} for part in parts) or not re.fullmatch(r"[A-Za-z0-9._ /-]+", normalized) or ":" in normalized:
        raise MpvConfigurationError(mtr("archive_invalid"))
    return PurePosixPath(normalized)


def _hidden_process_options():
    return {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}


def _remove_owned_directory(path: Path, parent: Path) -> None:
    resolved = path.resolve()
    root = parent.resolve()
    if resolved == root or not resolved.is_relative_to(root):
        raise MpvConfigurationError(mtr("archive_invalid"))
    shutil.rmtree(resolved, ignore_errors=True)


def available_extractors() -> list[tuple[str, str]]:
    choices = []
    for name in ("7z", "7zz", "7za"):
        found = shutil.which(name)
        if found and ("7z", found) not in choices:
            choices.append(("7z", found))
    if os.name == "nt":
        for base in (os.environ.get("ProgramFiles", ""), os.environ.get("ProgramFiles(x86)", "")):
            candidate = Path(base) / "7-Zip" / "7z.exe"
            if base and candidate.is_file() and ("7z", str(candidate)) not in choices:
                choices.append(("7z", str(candidate)))
        candidate = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "tar.exe"
        if candidate.is_file():
            choices.append(("tar", str(candidate)))
    found = shutil.which("bsdtar")
    if found and ("tar", found) not in choices:
        choices.append(("tar", found))
    return choices


def _list_members(kind: str, executable: str, archive: Path) -> list[str]:
    args = [executable, "l", "-slt", "-sccUTF-8", str(archive)] if kind == "7z" else [executable, "-tf", str(archive)]
    result = subprocess.run(args, capture_output=True, timeout=45, **_hidden_process_options())
    if result.returncode or len(result.stdout) > MAX_METADATA_BYTES:
        raise MpvConfigurationError(mtr("extract_error"))
    listing = result.stdout.decode("utf-8", errors="strict").replace("\r\n", "\n")
    if kind == "7z":
        members = []
        if "----------" not in listing:
            raise MpvConfigurationError(mtr("archive_invalid"))
        for block in listing.split("----------", 1)[1].strip().split("\n\n"):
            fields = dict(line.strip().split(" = ", 1) for line in block.splitlines() if " = " in line)
            if not fields:
                continue
            if fields.get("Symbolic Link") or fields.get("Hard Link"):
                raise MpvConfigurationError(mtr("archive_invalid"))
            name = fields.get("Path", "")
            safe_archive_member(name)
            if fields.get("Folder") != "+" and not fields.get("Attributes", "").startswith("D"):
                members.append(name)
    else:
        members = [line.rstrip("\r") for line in listing.splitlines() if line and not line.endswith("/")]
        for name in members:
            safe_archive_member(name)
    if len(members) > 128:
        raise MpvConfigurationError(mtr("archive_invalid"))
    return members


def _copy_member(kind: str, executable: str, archive: Path, member: str, target: Path, cancelled) -> int:
    args = [executable, "e", "-so", str(archive), member] if kind == "7z" else [executable, "-xOf", str(archive), member]
    process = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, **_hidden_process_options())
    # Bound hangs even while stdout.read is waiting for an extractor.
    watchdog = Timer(90, process.kill)
    watchdog.daemon = True
    watchdog.start()
    written = 0
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("xb") as output:
            while chunk := process.stdout.read(1024 * 1024):
                if cancelled():
                    raise MpvConfigurationError(mtr("cancelled"))
                written += len(chunk)
                if written > MAX_EXTRACTED_BYTES:
                    raise MpvConfigurationError(mtr("download_limit"))
                output.write(chunk)
        if process.wait(timeout=5) != 0 or not written:
            raise MpvConfigurationError(mtr("extract_error"))
        return written
    finally:
        watchdog.cancel()
        if process.poll() is None:
            process.kill()
        process.wait(timeout=5)
        if process.stdout:
            process.stdout.close()


def extract_windows_library(archive: Path, destination: Path, cancelled=lambda: False) -> Path:
    """Stream selected files into fresh regular files; never extract paths/links."""
    extractors = available_extractors()
    if not extractors:
        raise MpvConfigurationError(mtr("extractor_missing"))
    for kind, executable in extractors:
        attempt = destination / f"extract-{uuid4().hex}"
        attempt.mkdir()
        try:
            members = _list_members(kind, executable, archive)
            selected = [name for name in members if Path(name).suffix.lower() == ".dll" or Path(name).name.lower().startswith(("copyright", "copying", "license"))]
            total = 0
            seen = set()
            for member in selected:
                relative = safe_archive_member(member)
                key = str(relative).lower()
                if key in seen:
                    raise MpvConfigurationError(mtr("archive_invalid"))
                seen.add(key)
                target = attempt.joinpath(*relative.parts)
                if not target.resolve().is_relative_to(attempt.resolve()):
                    raise MpvConfigurationError(mtr("archive_invalid"))
                total += _copy_member(kind, executable, archive, member, target, cancelled)
                if total > MAX_EXTRACTED_BYTES:
                    raise MpvConfigurationError(mtr("download_limit"))
            # The provider currently stores DLL at root; accept bin/lib layouts too.
            resolve_mpv_library(attempt)
            return attempt
        except Exception:
            _remove_owned_directory(attempt, destination)
            if cancelled():
                raise MpvConfigurationError(mtr("cancelled"))
    raise MpvConfigurationError(mtr("extract_error"))


def download_windows_libmpv(destination: str | Path, progress=lambda text: None, cancelled=lambda: False, *, create_destination: bool = False) -> Path:
    parent = validate_external_folder(destination, create_missing=create_destination)
    if not available_extractors():
        raise MpvConfigurationError(mtr("extractor_missing"))
    progress(mtr("download_working"))
    with _open(RELEASE_API) as response:
        metadata = response.read(MAX_METADATA_BYTES + 1)
    if len(metadata) > MAX_METADATA_BYTES:
        raise MpvConfigurationError(mtr("download_metadata"))
    asset = select_windows_asset(json.loads(metadata), windows_architecture())
    published = None
    with tempfile.TemporaryDirectory(prefix=".dublasync-libmpv-", dir=parent) as temporary:
        staging = Path(temporary)
        archive = staging / asset["name"]
        checksum = hashlib.sha256()
        received = 0
        with _open(asset["browser_download_url"]) as response, archive.open("xb") as output:
            while chunk := response.read(1024 * 1024):
                if cancelled():
                    raise MpvConfigurationError(mtr("cancelled"))
                received += len(chunk)
                if received > MAX_ARCHIVE_BYTES or received > asset["size"]:
                    raise MpvConfigurationError(mtr("download_limit"))
                checksum.update(chunk)
                output.write(chunk)
                progress(mtr("download_progress", percent=min(100, received * 100 // asset["size"])))
        if received != asset["size"] or checksum.hexdigest() != asset["sha256"]:
            raise MpvConfigurationError(mtr("download_hash"))
        progress(mtr("extracting"))
        unpacked = extract_windows_library(archive, staging, cancelled)
        if cancelled():
            raise MpvConfigurationError(mtr("cancelled"))
        # Unique install folder avoids replacing a DLL in use by another preview.
        published = parent / f"libmpv-{asset['name'][8:-3]}-{uuid4().hex[:8]}"
        if not unpacked.resolve().is_relative_to(staging.resolve()) or not published.resolve().is_relative_to(parent):
            raise MpvConfigurationError(mtr("archive_invalid"))
        os.replace(unpacked, published)
        try:
            library = validate_mpv_library(published)
        except Exception:
            _remove_owned_directory(published, parent)
            raise
    replace_managed_installation(parent, library)
    return library.parent


def system_install_command() -> tuple[list[str], str] | None:
    """Fixed argument vectors only. The UI must request installation explicitly."""
    if sys.platform == "darwin":
        executable = shutil.which("brew")
        for prefix in ("/opt/homebrew/bin/brew", "/usr/local/bin/brew"):
            if not executable and Path(prefix).is_file():
                executable = prefix
        return ([executable, "install", "mpv"], "Homebrew") if executable else None
    if not sys.platform.startswith("linux"):
        return None
    managers = (("apt-get", ["install", "-y", "libmpv2"], "APT"),
                ("dnf", ["install", "-y", "mpv-libs"], "DNF"),
                ("pacman", ["-S", "--needed", "--noconfirm", "mpv"], "Pacman"))
    for name, arguments, label in managers:
        executable = shutil.which(name)
        if not executable:
            continue
        command = [executable, *arguments]
        if os.geteuid() != 0:
            pkexec = shutil.which("pkexec")
            if not pkexec:
                return None
            command.insert(0, pkexec)
        return command, label
    return None


def find_system_library(command: list[str]) -> Path:
    candidates = [Path("/usr/lib"), Path("/usr/lib64"), Path("/lib"), Path("/usr/local/lib"), Path("/opt/homebrew/lib")]
    if sys.platform == "darwin":
        result = subprocess.run([command[0], "--prefix", "mpv"], capture_output=True, text=True, timeout=20)
        if result.returncode == 0 and result.stdout.strip():
            candidates.insert(0, Path(result.stdout.strip()) / "lib")
    for folder in candidates:
        try:
            return validate_mpv_library(folder).parent
        except MpvConfigurationError:
            continue
    raise MpvConfigurationError(mtr("library_missing"))


class MpvInstallWorker(QThread):
    status = Signal(str)
    succeeded = Signal(str)
    failed = Signal(str)

    def __init__(self, destination: str = "", install_command: list[str] | None = None, parent=None):
        super().__init__(parent)
        self.destination = destination
        self.install_command = install_command

    def run(self):
        try:
            if self.install_command:
                self.status.emit(mtr("installing"))
                environment = dict(os.environ, HOMEBREW_NO_AUTO_UPDATE="1", HOMEBREW_NO_INSTALL_CLEANUP="1")
                # Keep package-manager logs bounded on disk and do not terminate an
                # active system transaction when the preview dialog is closed.
                with tempfile.TemporaryFile() as output:
                    result = subprocess.run(self.install_command, stdout=output, stderr=subprocess.STDOUT, env=environment)
                if result.returncode:
                    raise MpvConfigurationError(mtr("install_error"))
                folder = find_system_library(self.install_command)
            else:
                folder = download_windows_libmpv(self.destination, self.status.emit, self.isInterruptionRequested, create_destination=True)
            self.succeeded.emit(str(folder))
        except Exception as exc:
            self.failed.emit(str(exc))
