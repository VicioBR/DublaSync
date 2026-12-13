"""Decoder status (not renderer status); no Qt, disk I/O or native calls here."""
from time import monotonic


def normalize_decoder(value):
    """Only a named actual hwdec-current backend is hardware; missing is unknown."""
    value = str(value or "").strip().lower()
    return "" if value in ("", "auto", "auto-safe", "auto-copy", "yes", "none", "unknown") else value


def player_label(name, hardware=False):
    return name + "/HW" if hardware else name


class DecoderMonitor:
    """Poll the actual decoder at most twice a second and emit only changes."""
    def __init__(self):
        self.current = ""
        self.next_poll = 0.0

    def poll(self, read, notify, *, now=None):
        now = monotonic() if now is None else now
        if now < self.next_poll:
            return
        self.next_poll = now + 0.5
        current = normalize_decoder(read())
        if current != self.current:
            self.current = current
            notify(current)
