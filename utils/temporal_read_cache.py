"""Instrumentação e reutilização de WAVs de extração idêntica."""
from collections import OrderedDict
from pathlib import Path
from threading import Lock
from time import perf_counter
import os


class TemporalReadProfile:
    """Cache efêmero por análise; não recorta nem reconverte amostras."""

    def __init__(self, *, reuse=False, max_bytes=32 * 1024 * 1024):
        self.reuse = bool(reuse)
        self.max_bytes = max(0, int(max_bytes))
        self._lock = Lock()
        self._keys = {}
        self._cache = OrderedDict()
        self._bytes = 0
        self._peak_bytes = 0
        self._started = perf_counter()
        self._counts = dict(requests=0, extractions=0, hits=0, comparisons=0)
        self._times = dict(extraction_seconds=0., cache_seconds=0., comparison_seconds=0.)

    @staticmethod
    def source_identity(path):
        try:
            st = os.stat(path)
            return (os.path.abspath(path), st.st_dev, st.st_ino, st.st_size,
                    st.st_mtime_ns, st.st_ctime_ns)
        except OSError:
            return None

    @staticmethod
    def _check(cancel_check):
        if cancel_check is not None and cancel_check():
            raise InterruptedError("Análise cancelada.")

    def _add(self, counter, timing=None, elapsed=0.):
        with self._lock:
            self._counts[counter] += 1
            if timing:
                self._times[timing] += elapsed

    def _extract(self, extract, cancel_check):
        self._check(cancel_check)
        start = perf_counter()
        try:
            extract()
        finally:
            self._add("extractions", "extraction_seconds", perf_counter() - start)

    def read_into(self, path, output, start, duration, index, extract, cancel_check=None):
        """Executa a extração original ou restaura exatamente o WAV anterior."""
        self._add("requests")
        self._check(cancel_check)
        if not self.reuse or not self.max_bytes:
            self._extract(extract, cancel_check)
            return
        identity = self.source_identity(path)
        if identity is None:
            self._extract(extract, cancel_check)
            return
        # Mesmas strings do comando FFmpeg; nunca arredondar mais grosseiramente.
        key = (os.fspath(path), identity, f"{start:.3f}", f"{duration:.3f}", index)
        with self._lock:
            gate = self._keys.setdefault(key, Lock())
        # Refinamentos paralelos da mesma referência podem compartilhar o WAV.
        # Janelas distintas não aguardam a extração umas das outras.
        with gate:
            self._check(cancel_check)
            if self.source_identity(path) != identity:
                self._extract(extract, cancel_check)
                return
            with self._lock:
                payload = self._cache.get(key)
                if payload is not None:
                    self._cache.move_to_end(key)
            if payload is not None:
                started = perf_counter()
                Path(output).write_bytes(payload)
                self._check(cancel_check)
                self._add("hits", "cache_seconds", perf_counter() - started)
                return
            self._extract(extract, cancel_check)
            self._check(cancel_check)
            # Só arquivos finalizados e com a origem inalterada são elegíveis.
            try:
                if self.source_identity(path) != identity or not 44 < os.path.getsize(output) <= self.max_bytes:
                    return
                payload = Path(output).read_bytes()
            except OSError:
                return
            if len(payload) > self.max_bytes or self.source_identity(path) != identity:
                return
            with self._lock:
                while self._cache and self._bytes + len(payload) > self.max_bytes:
                    _, previous = self._cache.popitem(last=False)
                    self._bytes -= len(previous)
                self._cache[key] = payload
                self._bytes += len(payload)
                self._peak_bytes = max(self._peak_bytes, self._bytes)

    def compare(self, function, *args, **kwargs):
        started = perf_counter()
        try:
            return function(*args, **kwargs)
        finally:
            self._add("comparisons", "comparison_seconds", perf_counter() - started)

    def snapshot(self):
        with self._lock:
            return dict(self._counts, **self._times, reuse=self.reuse,
                        elapsed_seconds=perf_counter() - self._started,
                        peak_cache_bytes=self._peak_bytes)

    def clear(self):
        with self._lock:
            self._cache.clear()
            self._keys.clear()
            self._bytes = 0
