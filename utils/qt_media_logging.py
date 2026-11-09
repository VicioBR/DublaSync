"""Reduz apenas informações do player, mantendo avisos e erros visíveis."""

import ctypes
import os
from pathlib import Path

import PySide6
from PySide6.QtCore import QLoggingCategory


_configured = False
_avutil = None


def configure_qt_media_logging():
    global _configured, _avutil
    if _configured or "QT_FFMPEG_DEBUG" in os.environ:
        return
    _configured = True
    QLoggingCategory.setFilterRules("qt.multimedia.ffmpeg*.info=false")

    # O dump 'Input #0 / Metadata / Stream' é escrito pelo FFmpeg do Qt,
    # fora do logger Python. Usa somente a biblioteca já distribuída no Qt;
    # não procura DLLs no PATH nem depende de outro programa instalado.
    root = Path(PySide6.__file__).resolve().parent
    patterns = ("avutil-*.dll", "Qt/lib/libavutil.so*", "Qt/lib/libavutil*.dylib")
    for pattern in patterns:
        for path in sorted(root.glob(pattern)):
            try:
                library = ctypes.CDLL(str(path))
                library.av_log_get_level.argtypes = []
                library.av_log_get_level.restype = ctypes.c_int
                library.av_log_set_level.argtypes = [ctypes.c_int]
                library.av_log_set_level.restype = None
                # AV_LOG_WARNING = 24. Mantém níveis mais restritivos,
                # sem substituir callbacks nem descartar avisos ou erros.
                library.av_log_set_level(min(library.av_log_get_level(), 24))
                _avutil = library
                return
            except (OSError, AttributeError):
                continue
