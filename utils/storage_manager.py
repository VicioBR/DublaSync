"""Retention of disposable DublaSync data; never traverse media/project folders."""
from contextlib import contextmanager
from collections import Counter
from dataclasses import dataclass, fields
from datetime import datetime, timedelta
import os
from pathlib import Path
import re
import stat
import threading
import time

from utils.app_paths import app_data_directory, sync_log_path, write_text_atomic
from uuid import uuid4

MIB = 1024 * 1024
SEPARATOR = '###############################################'
LOG_LOCK = threading.RLock()
_CACHE_LOCK = threading.RLock()


@dataclass(frozen=True)
class StoragePolicy:
    log_days: int = 7
    log_mib: int = 20
    waveform_days: int = 7
    waveform_mib: int = 512
    dump_days: int = 7
    dump_mib: int = 256
    temporary_hours: int = 24
    startup: bool = True


def load_policy():
    try:
        from PySide6.QtCore import QSettings
    except ImportError:
        return StoragePolicy()
    settings = QSettings('Vicio', 'DublaSync')
    values = {}
    for field in fields(StoragePolicy):
        default = getattr(StoragePolicy(), field.name)
        try:
            value = settings.value('storage/' + field.name, default, type=type(default))
            values[field.name] = value if isinstance(default, bool) else max(0, min(1048576 if field.name.endswith("_mib") else 36500, value))
        except (TypeError, ValueError):
            values[field.name] = default
    return StoragePolicy(**values)


def save_policy(policy):
    from PySide6.QtCore import QSettings
    settings = QSettings('Vicio', 'DublaSync')
    for field in fields(policy):
        settings.setValue('storage/' + field.name, getattr(policy, field.name))
    settings.sync()


@contextmanager
def cache_guard(directory, *, wait=False):
    """Nonblocking interprocess lock; skip caching/maintenance if busy."""
    directory = Path(directory)
    if not _CACHE_LOCK.acquire(blocking=wait):
        yield False
        return
    handle = None
    acquired = False
    try:
        try:
            directory.mkdir(parents=True, exist_ok=True)
            if directory.is_symlink():
                yield False
                return
            handle = (directory / '.maintenance.lock').open('a+b')
            if os.name == 'nt':
                import msvcrt
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            acquired = True
        except OSError:
            pass
        yield acquired
    finally:
        if handle is not None:
            handle.close()
        _CACHE_LOCK.release()


@dataclass
class CleanupResult:
    removed: int = 0
    freed: int = 0
    skipped: int = 0
    remaining: int = 0
    def merge(self, other):
        self.removed += other.removed
        self.freed += other.freed
        self.skipped += other.skipped
        return self


def _files(directory, predicate):
    try:
        if directory.is_symlink():
            return []
        entries = list(directory.iterdir())
    except OSError:
        return []
    result = []
    for path in entries:
        if not predicate(path):
            continue
        try:
            info = path.lstat()
            if stat.S_ISREG(info.st_mode):
                result.append((info.st_mtime, info.st_size, path))
        except OSError:
            continue
    return sorted(result)


def _remove(item, result):
    _, size, path = item
    try:
        path.unlink()
    except FileNotFoundError:
        return True
    except OSError:
        result.skipped += 1
        return False
    result.removed += 1
    result.freed += size
    return True


def _prune(items, *, seconds, max_bytes, clear=False, protect=(), now=None):
    result = CleanupResult()
    now = time.time() if now is None else now
    total = sum(item[1] for item in items)
    for item in items:
        stamp, size, path = item
        if not (clear or (seconds and stamp < now - seconds) or (max_bytes and total > max_bytes)):
            continue
        if path in protect:
            if clear:
                result.skipped += 1
            continue
        if _remove(item, result):
            total -= size
    result.remaining = total
    return result


def waveform_usage(directory=None):
    directory = Path(directory) if directory is not None else app_data_directory() / 'waveform-peaks'
    return sum(size for _, size, _ in _files(directory, lambda p: p.suffix == '.npz'))


def prune_waveforms(directory=None, policy=None, *, clear=False, locked=False):
    directory = Path(directory) if directory is not None else app_data_directory() / 'waveform-peaks'
    policy = policy or load_policy()
    if not locked:
        with cache_guard(directory) as acquired:
            if not acquired:
                return CleanupResult(skipped=1, remaining=waveform_usage(directory))
            return prune_waveforms(directory, policy, clear=clear, locked=True)
    peaks = _files(directory, lambda p: p.suffix == '.npz')
    result = _prune(peaks, seconds=policy.waveform_days * 86400,
                    max_bytes=policy.waveform_mib * MIB, clear=clear)
    parts = _files(directory, lambda p: p.name.startswith('.') and p.suffix == '.part')
    result.merge(_prune(parts, seconds=policy.temporary_hours * 3600, max_bytes=0, clear=clear))
    return result


_NATIVE = re.compile(r'^TemporalCrash-(\d+)-[0-9a-f]+\.')
_DIAGNOSTIC = re.compile(r'^Temporal(?:Crash-\d+-|Freeze-|Error-)[0-9a-f]+\.(?:log|context|native|monitor|events(?:\.1)?|stop|dmp)(?:\.part)?$')


def _pid_running(pid):
    if pid <= 0:
        return True
    if pid == os.getpid():
        return True
    if os.name == 'nt':
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel.OpenProcess(0x1000, False, pid)
        if not handle:
            return ctypes.get_last_error() != 87  # access denied or unknown: protect
        try:
            code = wintypes.DWORD()
            kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
            return not kernel.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value == 259
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except OSError:
        return True


def prune_old_dumps(directory):
    """Keep only the newest consolidated dump; never touch pending/active reports."""
    dumps = _files(Path(directory), lambda p: bool(_DIAGNOSTIC.fullmatch(p.name)) and p.suffix == '.dmp')
    result = CleanupResult()
    if not dumps:
        return result
    consolidated = []
    for item in dumps:
        path = item[2]
        match = _NATIVE.match(path.name)
        if match and not _pid_running(int(match[1])) and not path.with_suffix('.log').exists():
            consolidated.append(item)
    for item in consolidated[:-1]:
        _remove(item, result)
    return result


def prune_diagnostics(directory=None, policy=None, *, clear=False, all_data=False,
                      categories=("dumps", "reports", "temporary")):
    directory = Path(directory) if directory is not None else sync_log_path().parent
    policy = policy or load_policy()
    items = _files(directory, lambda p: bool(_DIAGNOSTIC.fullmatch(p.name)))
    active = set()
    for _, _, path in items:
        match = _NATIVE.match(path.name)
        if match and _pid_running(int(match[1])):
            active.add(path)
        # Freeze captures have no PID in their filename. Their first line(s)
        # include the owner; conservatively protect unreadable captures.
        if path.name.startswith('TemporalFreeze-') and path.suffix == '.log':
            try:
                with path.open(encoding='utf-8', errors='replace') as source:
                    header = source.read(512)
                owner = re.search(r'PID: (\d+)', header)
                if not owner or _pid_running(int(owner[1])):
                    active.add(path)
            except OSError:
                active.add(path)
    dumps = [item for item in items if item[2].suffix == '.dmp']
    result = CleanupResult()
    if "dumps" in categories:
        if clear:
            result.merge(_prune(dumps, seconds=0, max_bytes=0, clear=True, protect=active))
        else:
            result.merge(prune_old_dumps(directory))
    parts = [item for item in items if item[2].suffix == '.part']
    if "temporary" in categories:
        result.merge(_prune(parts, seconds=policy.temporary_hours * 3600, max_bytes=0,
                            clear=all_data, protect=active))
    # Old diagnostic sidecars must not resurrect expired/cleared history.
    reports = [item for item in items if item[2].suffix not in ('.dmp', '.part')]
    if "reports" in categories:
        if all_data:
            result.merge(_prune(reports, seconds=0, max_bytes=0, clear=True, protect=active))
        else:
            # Não apague relatórios ainda não consolidados por uma política de idade.
            # Apenas sidecars órfãos sem o .log correspondente podem expirar.
            orphaned = [item for item in reports if item[2].suffix != '.log'
                        and not item[2].with_name(item[2].name.split('.', 1)[0] + '.log').exists()]
            result.merge(_prune(orphaned, seconds=policy.temporary_hours * 3600,
                                max_bytes=0, protect=active))
    # Only atomic scratch files belonging to our known log/diagnostic names.
    scratch = _files(directory, lambda p: bool(re.fullmatch(
        r'\.(?:SyncLog\.log|Temporal(?:Crash-\d+-|Freeze-|Error-)[0-9a-f]+\.(?:log|context))\.write-[0-9a-f]+', p.name)))
    # Never remove a writer's fresh scratch file, even for manual cleanup.
    if "temporary" in categories and policy.temporary_hours:
        result.merge(_prune(scratch, seconds=policy.temporary_hours * 3600, max_bytes=0))
    return result


_FULL = re.compile(r'(?<!\d)(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d|\d\d/\d\d/\d{4} \d\d:\d\d:\d\d)')


def _date(line):
    match = _FULL.search(line)
    if match:
        try:
            return datetime.strptime(match[0], '%Y-%m-%d %H:%M:%S' if '-' in match[0] else '%d/%m/%Y %H:%M:%S')
        except ValueError:
            pass
    return None


def _record_date(line):
    if re.match(r'^\[\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\]', line):
        return _date(line)
    if line.startswith(('Iniciado em:', 'Started at:', 'Inicio:', '[CRASH]', '[TEMPORAL]')):
        return _date(line)
    return None


def retain_log(content, policy=None, *, fallback=None, now=None):
    """Keep dated records individually; legacy undated groups use file mtime.

    Preserve original display order. Size cap retains newest records first.
    """
    policy = policy or load_policy()
    now = now or datetime.now()
    fallback = fallback or now
    cutoff = now - timedelta(days=min(policy.log_days, (now - datetime.min).days)) if policy.log_days else datetime.min
    records = []
    for block in content.split(SEPARATOR):
        if not block.strip():
            continue
        lines = block.strip().splitlines()
        # Use actual record headers, not arbitrary dates in paths/messages.
        header = next((d for line in lines[:8] if (d := _record_date(line))), None)
        stamp = header or fallback
        if header is None:
            lines.insert(0, f"[{stamp:%Y-%m-%d %H:%M:%S}] [LEGACY]")
        current = []
        first = True
        for line in lines:
            explicit = _record_date(line)
            if explicit and explicit != stamp and current:
                records.append((stamp, '\n'.join(current), first))
                current = []
                first = False
            if explicit:
                stamp = explicit
            current.append(line)
        if current:
            records.append((stamp, '\n'.join(current), first))
    selected = {i for i, (stamp, _, _) in enumerate(records) if stamp >= cutoff}
    def render(indices):
        chunks = []
        for i in sorted(indices):
            _, body, first = records[i]
            if chunks and (first or i - 1 not in indices):
                chunks.append("\n" + SEPARATOR + "\n")
            chunks.append(body)
        return '\n'.join(chunks).strip()
    content = render(selected)
    limit = policy.log_mib * MIB
    if limit and len(content.encode('utf-8')) > limit:
        # Account for separators conservatively and retain only complete records.
        used = 0
        keep = set()
        for i in sorted(selected, key=lambda i: (records[i][0], i), reverse=True):
            size = len(records[i][1].encode('utf-8')) + len(SEPARATOR) + 2
            if used + size <= limit:
                keep.add(i)
                used += size
        content = render(keep)
    return content


@contextmanager
def synclog_guard(path, *, timeout=1.0):
    """Serialize log read/modify/write across threads and cooperating processes.

    The stable sidecar is intentionally never unlinked: replacing a locked
    file would allow two processes to lock different inodes.
    """
    path = Path(path)
    deadline = time.monotonic() + max(0, timeout)
    if not LOG_LOCK.acquire(timeout=max(0, timeout)):
        raise OSError("SyncLog is busy")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.with_name(path.name + ".lock").open("a+b") as handle:
            while True:
                try:
                    if os.name == "nt":
                        import msvcrt
                        handle.seek(0)
                        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError as error:
                    if time.monotonic() >= deadline:
                        raise OSError("SyncLog is busy") from error
                    time.sleep(0.025)
            yield
    finally:
        LOG_LOCK.release()


def merge_session_log(current, previous, persisted, policy):
    """Replace exact previously published session groups, retain external records.

    The disk is authoritative for history. If another process's retention has
    changed a group's content, preserve the unmatched group rather than risk
    discarding records not owned by this session.
    """
    separator = f"\n\n{SEPARATOR}\n\n"
    def groups(text):
        return [block.strip() for block in text.split(SEPARATOR) if block.strip()]
    own = Counter(groups(retain_log(previous, policy)))
    external = []
    for block in groups(persisted):
        if own[block]:
            own[block] -= 1
        else:
            external.append(block)
    return retain_log(separator.join([*groups(current), *external]), policy)


def _log_clear_epoch_path(path):
    path = Path(path)
    return path.with_name(path.name + ".clear")


def read_log_clear_epoch(path):
    """Read under synclog_guard; a missing marker means legacy history."""
    try:
        return _log_clear_epoch_path(path).read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return ""


def clear_shared_log(path):
    """Publish an explicit clear epoch under the same interprocess lock."""
    marker = _log_clear_epoch_path(path)
    previous = read_log_clear_epoch(path)
    epoch = f"{datetime.now().isoformat()} {uuid4().hex}"
    write_text_atomic(marker, epoch)
    try:
        write_text_atomic(path, "")
    except OSError:
        write_text_atomic(marker, previous)
        raise
    return epoch


def _session_after_clear(current, baseline, epoch):
    """Keep new session events, not the already visible pre-clear history."""
    old = Counter(line for line in baseline.splitlines() if line.strip())
    try:
        cutoff = datetime.fromisoformat(epoch.split()[0]).replace(microsecond=0)
    except (ValueError, IndexError):
        cutoff = None
    blocks = []
    for block in current.split(SEPARATOR):
        lines = block.strip().splitlines()
        if not lines:
            continue
        stamped = any(re.match(r'^\[\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\]', line) for line in lines)
        kept = []
        fresh = False
        for line in lines:
            known = old[line] > 0
            if known:
                old[line] -= 1
            if re.match(r'^\[\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\]', line):
                stamp = _record_date(line)
                if known or (cutoff is not None and stamp is not None and stamp < cutoff):
                    continue
                fresh = True
                kept.append(line)
            elif stamped:
                # Keep context headings only when a new dated event survives.
                kept.append(line)
            elif not known and line.strip():
                fresh = True
                kept.append(line)
        if fresh:
            blocks.append("\n".join(kept).strip())
    return f"\n\n{SEPARATOR}\n\n".join(blocks)


@dataclass(frozen=True)
class SessionLogSnapshot:
    """Track raw UI history separately from what this session published."""
    epoch: str = ""
    raw: str = ""
    published: str = ""
    baseline: str = ""
    filtering: bool = False

    def prepare(self, current, persisted, epoch, policy):
        changed = epoch != self.epoch
        baseline = self.raw if changed else self.baseline
        filtering = changed or self.filtering
        visible = _session_after_clear(current, baseline, epoch) if filtering else current
        previous = "" if changed else self.published
        merged = merge_session_log(visible, previous, persisted, policy)
        return merged, SessionLogSnapshot(epoch, current, retain_log(visible, policy), baseline, filtering)
