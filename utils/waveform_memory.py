"""Orçamento dos picos em RAM nas análises integradas."""

import os
import sys


MIB = 1024 * 1024
PEAK_BYTES_PER_BIN = 8
PEAK_CHUNK_OVERHEAD = 512


def _available_memory():
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        class MemoryStatus(ctypes.Structure):
            _fields_ = [
                ("length", wintypes.DWORD),
                ("load", wintypes.DWORD),
                ("total_physical", ctypes.c_ulonglong),
                ("available_physical", ctypes.c_ulonglong),
                ("remaining_fields", ctypes.c_ulonglong * 5),
            ]

        status = MemoryStatus()
        status.length = ctypes.sizeof(status)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return status.available_physical
    else:
        try:
            return os.sysconf("SC_AVPHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")
        except (AttributeError, OSError, ValueError):
            pass
    return 0


def waveform_peak_budget():
    """Usa 5% da RAM disponível ao abrir a análise, entre 8 e 256 MiB."""
    available = _available_memory()
    if available <= 0:
        return 64 * MIB
    return max(8 * MIB, min(256 * MIB, available // 20))


def peak_chunk_bytes(chunk):
    return chunk["peaks"].nbytes + PEAK_CHUNK_OVERHEAD
