"""Identifica falhas por falta de espaço e apresenta orientação para a exportação."""

import errno
import os
from pathlib import Path
import re

from utils.translations import tr


_DISK_FULL_TEXT = re.compile(
    r"\[errno 28\]|\[winerror (?:39|112)\]|"
    r"no space left on device|\bdisk is full\b|"
    r"not enough (?:free )?space on (?:the )?disk|\bnot enough disk space\b|"
    r"não há espaço (?:suficiente )?no disco|espaço insuficiente no disco|"
    r"espaço em disco insuficiente|não resta espaço no dispositivo|"
    r"o disco está cheio|el disco está lleno|no queda espacio en el dispositivo|"
    r"no hay suficiente espacio en el disco|espacio en disco insuficiente",
    re.IGNORECASE,
)


class ExportDiskFull(RuntimeError):
    def __init__(self, detail, path=None, *, temporary=False):
        super().__init__(detail)
        self.path = path
        self.temporary = temporary

    def notice(self, *, audio_only):
        message = tr("export_disk_full_audio" if audio_only else "export_disk_full_video")
        if self.temporary:
            instructions = tr("export_disk_full_temporary")
        elif self.path:
            instructions = tr("export_disk_full_destination")
        else:
            instructions = tr("export_disk_full_retry")
        if self.path:
            try:
                location = Path(self.path).resolve().anchor
            except (OSError, ValueError):
                location = Path(self.path).anchor
            if location:
                message += "\n" + tr("export_disk_full_location").format(location=location)
        return message + "\n\n" + instructions


def export_disk_full(error=None, *, path=None, temporary=False, process=None, ffmpeg=False):
    """Usa o erro original, seu encadeamento ou o diagnóstico do subprocesso."""
    returncode = getattr(process, "returncode", None)
    output = "\n".join(
        value for value in (getattr(process, "stdout", None), getattr(process, "stderr", None))
        if isinstance(value, str) and value
    )
    if process is not None and returncode:
        code = ffmpeg and returncode in (-errno.ENOSPC, (1 << 32) - errno.ENOSPC)
        if code or _DISK_FULL_TEXT.search(output):
            return ExportDiskFull(f"exit={returncode}\n{output[-3000:]}", path, temporary=temporary)

    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        if isinstance(error, ExportDiskFull):
            return error
        detail = str(error)
        os_error = (isinstance(error, OSError)
                    and (error.errno == errno.ENOSPC or getattr(error, "winerror", None) in (39, 112)))
        if os_error or _DISK_FULL_TEXT.search(detail):
            filename = getattr(error, "filename2", None) or getattr(error, "filename", None)
            if isinstance(filename, (str, os.PathLike)) and Path(filename).is_absolute():
                path = filename
            return ExportDiskFull(detail, path, temporary=temporary)
        error = getattr(error, "__cause__", None) or getattr(error, "__context__", None)
    return None


def is_export_disk_full_notice(message):
    return isinstance(message, str) and message.startswith((
        tr("export_disk_full_audio"), tr("export_disk_full_video"),
    ))
