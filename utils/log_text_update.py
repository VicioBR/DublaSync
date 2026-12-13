"""Calculate a minimal text replacement using Qt's UTF-16 positions."""


def text_change_span(previous: str, current: str) -> tuple[int, int, str]:
    """Return UTF-16 start/end offsets and replacement text (no overlapping suffix)."""
    prefix = 0
    limit = min(len(previous), len(current))
    # Skip unchanged large runs in C-level string comparisons.
    chunk = 4096
    while prefix + chunk <= limit and previous[prefix:prefix+chunk] == current[prefix:prefix+chunk]:
        prefix += chunk
    while prefix < limit and previous[prefix] == current[prefix]:
        prefix += 1
    suffix = 0
    while suffix + chunk <= limit - prefix:
        old_stop = len(previous) - suffix
        new_stop = len(current) - suffix
        if previous[old_stop-chunk:old_stop] != current[new_stop-chunk:new_stop]:
            break
        suffix += chunk
    while suffix < limit - prefix and previous[-1 - suffix] == current[-1 - suffix]:
        suffix += 1
    old_end = len(previous) - suffix
    new_end = len(current) - suffix
    start = len(previous[:prefix].encode("utf-16-le", errors="surrogatepass")) // 2
    end = start + len(previous[prefix:old_end].encode("utf-16-le", errors="surrogatepass")) // 2
    return start, end, current[prefix:new_end]
