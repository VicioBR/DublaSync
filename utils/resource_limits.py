"""Resource budgets independent of GUI and media dependencies."""
from pathlib import Path
import os
import sys

PROJECT_MAX_BYTES = 64 * 1024 * 1024
HISTORY_MAX_BYTES = 64 * 1024 * 1024


class ResourceLimitError(ValueError):
    """A resource exceeds its configured byte or count budget."""


def check_size(size, limit):
    if not 0 <= size <= limit:
        raise ResourceLimitError(f"Resource size exceeds allowed range (0–{limit} bytes): {size}")


def read_bounded(path, limit=PROJECT_MAX_BYTES):
    """Check the size and enforce the limit on the actual read as well."""
    with Path(path).open('rb') as stream:
        check_size(os.fstat(stream.fileno()).st_size, limit)
        content = stream.read(limit + 1)
    check_size(len(content), limit)
    return content


def snapshot_size(value):
    """Estimate retained Python heap bytes without double-counting references."""
    visited = set()
    stack = [value]
    total = 0
    while stack:
        item = stack.pop()
        identity = id(item)
        if identity in visited:
            continue
        visited.add(identity)
        total += sys.getsizeof(item)
        if isinstance(item, dict):
            stack.extend(item.keys())
            stack.extend(item.values())
        elif isinstance(item, (list, tuple, set, frozenset)):
            stack.extend(item)
    return total
