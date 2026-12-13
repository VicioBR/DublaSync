"""Histórico limitado e persistente de operações, independente de widgets Qt."""

from contextlib import contextmanager
import datetime
from functools import wraps
import json
from pathlib import Path
import threading
from time import monotonic
import traceback
from uuid import uuid4


_journal = None
_MAX_BYTES = 1024 * 1024
_MAX_RECORD = 24000


class CrashJournal:
    """Dois segmentos de até 1 MiB; escritas sem buffer Python sobrevivem ao crash."""

    def __init__(self, path, *, max_bytes=_MAX_BYTES):
        self.path = Path(path)
        self.previous = self.path.with_suffix(self.path.suffix + ".1")
        self.max_bytes = max_bytes
        self.lock = threading.Lock()
        self.sequence = 0
        self.started = monotonic()
        self.file = self.path.open("ab", buffering=0)
        self.size = self.file.tell()

    def record(self, event, fields):
        with self.lock:
            if self.file is None:
                return
            self.sequence += 1
            entry = {"seq": self.sequence,
                     "time": datetime.datetime.now().astimezone().isoformat(timespec="milliseconds"),
                     "elapsed_ms": round((monotonic() - self.started) * 1000),
                     "thread": threading.get_native_id(), "python_thread": hex(threading.get_ident()),
                     "event": str(event), "details": fields}
            data = (json.dumps(entry, ensure_ascii=False, default=str) + "\n").encode("utf-8")
            if len(data) > _MAX_RECORD:
                entry["details"] = {"truncated": True, "summary": str(fields)[:4000]}
                data = (json.dumps(entry, ensure_ascii=False) + "\n").encode("utf-8")
            if self.size + len(data) > self.max_bytes:
                self.file.close()
                self.file = None
                self.path.replace(self.previous)
                self.file = self.path.open("ab", buffering=0)
                self.size = 0
            self.file.write(data)
            self.size += len(data)

    def close(self):
        with self.lock:
            if self.file is not None:
                self.file.close()
                self.file = None


def install_journal(path):
    global _journal
    journal = CrashJournal(path)
    previous, _journal = _journal, journal
    if previous is not None:
        previous.close()
    record_event("session.start")


def close_journal():
    global _journal
    journal, _journal = _journal, None
    if journal is not None:
        journal.close()


def clear_journal():
    """Discard session history without breaking the active crash monitor."""
    journal = _journal
    if journal is not None:
        with journal.lock:
            if journal.file is not None:
                journal.file.truncate(0)
                journal.file.seek(0)
                journal.size = 0
                journal.previous.unlink(missing_ok=True)


def record_event(event, **fields):
    """Diagnóstico nunca propaga falhas para as operações do programa."""
    journal = _journal
    if journal is not None:
        try:
            journal.record(event, fields)
        except Exception:
            pass


def worker_context(worker):
    """Somente atributos Python; não chama getters do backend nem de objetos Qt."""
    state = vars(worker)
    fields = {key: state[key] for key in (
        "file_path", "input_path", "video_path", "audio_path", "ref_path", "dub_path", "dubbed_path",
        "audio_index", "region_start", "duration", "start_time", "end_time", "samples_per_bin",
    ) if key in state}
    plan = state.get("plan")
    if isinstance(plan, dict):
        fields["plan"] = {key: plan[key] for key in (
            "path", "reference_path", "audio_index", "reference_index", "duration", "first_offset",
        ) if key in plan}
        fields["transitions"] = len(plan.get("transitions", ()))
    fields.update(worker=type(worker).__name__, worker_id=hex(id(worker)))
    return fields


@contextmanager
def diagnostic_span(operation, **fields):
    if _journal is None:
        yield
        return
    identifier = uuid4().hex[:12]
    started = monotonic()
    record_event(operation + ".begin", operation_id=identifier, **fields)
    try:
        yield
    except BaseException as error:
        record_event(operation + ".error", operation_id=identifier,
                     error_type=type(error).__name__, error=str(error),
                     traceback="".join(traceback.format_exception(error))[-6000:],
                     duration_ms=round((monotonic() - started) * 1000))
        raise
    else:
        record_event(operation + ".end", operation_id=identifier,
                     duration_ms=round((monotonic() - started) * 1000))


def diagnostic_worker(operation):
    def decorate(function):
        @wraps(function)
        def run(worker, *args, **kwargs):
            try:
                fields = worker_context(worker)
            except Exception:
                fields = {"worker": type(worker).__name__}
            with diagnostic_span(operation, **fields):
                return function(worker, *args, **kwargs)
        return run
    return decorate


def diagnostic_command(function):
    @wraps(function)
    def run(*args, **kwargs):
        command = args[0] if args else kwargs.get("args")
        with diagnostic_span("process." + function.__name__, command=command,
                             timeout=kwargs.get("timeout")):
            result = function(*args, **kwargs)
            record_event("process.result", command=command, returncode=getattr(result, "returncode", None))
            return result
    return run


def read_journal(path, *, limit=256 * 1024):
    """Tolera a última linha incompleta se o processo morreu durante a gravação."""
    path = Path(path)
    records = []
    for segment in (path.with_suffix(path.suffix + ".1"), path):
        try:
            with segment.open("rb") as source:
                source.seek(0, 2)
                size = source.tell()
                source.seek(max(0, size - limit))
                if size > limit:
                    source.readline()
                records.append(source.read().decode("utf-8", "replace"))
        except FileNotFoundError:
            pass
    return "".join(records)
