"""Cache descartável em disco para os extremos da waveform em cada resolução."""

from hashlib import sha256
import json
import math
import os
from pathlib import Path
from uuid import uuid4
from zipfile import BadZipFile

import numpy as np

from utils.app_paths import app_data_directory
from utils.crash_journal import record_event
from utils.storage_manager import cache_guard, load_policy, prune_waveforms


_FORMAT = 1
_MAX_PEAKS = 60 * 48000 + 1


def _cache_path(key):
    sources, parameters = key
    identities = []
    for name in sources:
        path = Path(name).resolve()
        stat = path.stat()
        identities.append((str(path), stat.st_size, stat.st_mtime_ns))
    digest = sha256(json.dumps(
        [_FORMAT, identities, parameters], sort_keys=True, default=str
    ).encode("utf-8")).hexdigest()
    return app_data_directory() / "waveform-peaks" / f"{digest}.npz"


def _read(path):
    with np.load(path, allow_pickle=False) as data:
        start, end, step = map(float, data["interval"])
        peaks = data["peaks"]
        if (not all(math.isfinite(value) for value in (start, end, step))
                or start < 0 or end <= start or step < 1 / 48000
                or peaks.dtype != np.float32 or peaks.ndim != 2 or peaks.shape[1] != 2
                or not 0 < len(peaks) <= _MAX_PEAKS or abs((end - start) / step - len(peaks)) > 1.01):
            raise ValueError("Dados inválidos no cache de waveform")
        rows = data["splice_rows"].tolist()
        times = data["splice_times"].tolist()
    return {"start": start, "end": end, "step": step, "peaks": peaks,
            "splice_times": dict(zip(rows, times))}


def _prune(directory):
    # Called with the cache guard held; enforce both limits after each write.
    prune_waveforms(directory, load_policy(), locked=True)


def cached_peaks(key, decode, check_cancelled, *, interval=None, on_stage=None):
    """Um bloco completo por arquivo. A publicação atômica permite leitores concorrentes."""
    check_cancelled()
    try:
        path = _cache_path(key)
    except OSError:
        if on_stage:
            on_stage("wave_generating")
        return decode()
    if on_stage:
        on_stage("wave_cache_loading")
    with cache_guard(path.parent, wait=True) as acquired:
        result = None
        if acquired:
            try:
                from time import time
                days = load_policy().waveform_days
                if not days or path.stat().st_mtime >= time() - days * 86400:
                    result = _read(path)
                if result is not None and interval is not None and any(
                        abs(result[field] - expected) > 1e-8
                        for field, expected in zip(("start", "end", "step"), interval)):
                    result = None
            except (OSError, ValueError, KeyError, EOFError, TypeError, BadZipFile):
                result = None
            if result is not None:
                check_cancelled()
                record_event("waveform.cache.hit", path=str(path))
                try:
                    os.utime(path)
                except OSError:
                    pass
                return result

    record_event("waveform.cache.miss", path=str(path))
    if on_stage:
        on_stage("wave_generating")
    result = decode()
    check_cancelled()
    temporary = path.with_name(f".{path.stem}-{uuid4().hex}.part")
    with cache_guard(path.parent, wait=True) as acquired:
        if not acquired:
            return result
        try:
            # Evita publicar sob uma assinatura antiga se a mídia mudou na leitura.
            if path == _cache_path(key) and len(result["peaks"]):
                path.parent.mkdir(exist_ok=True)
                splice_times = result.get("splice_times", {})
                with temporary.open("xb") as output:
                    np.savez(output, interval=(result["start"], result["end"], result["step"]),
                             peaks=result["peaks"], splice_rows=list(splice_times),
                             splice_times=list(splice_times.values()))
                check_cancelled()
                os.replace(temporary, path)
                _prune(path.parent)
        except OSError:
            pass
        finally:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
    return result
