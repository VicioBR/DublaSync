"""Filtra oscilações de relógio antes de interromper os buffers de áudio."""

from time import monotonic


class PlaybackAudioSync:
    def __init__(self, tolerance_ms=150, drift_time=0.3, seek_interval=0.5):
        self.tolerance_ms = tolerance_ms
        self.drift_time = drift_time
        self.seek_interval = seek_interval
        self.reset()

    def reset(self):
        self.drift_since = None
        self.direction = 0
        self.last_seek_at = None

    def should_seek(self, target, position, *, playing, force=False, now=None):
        now = monotonic() if now is None else now
        if force or not playing:
            self.reset()
            if force or target != position:
                self.last_seek_at = now
                return True
            return False

        drift = target - position
        if (abs(drift) <= self.tolerance_ms
                or (self.last_seek_at is not None
                    and now - self.last_seek_at < self.seek_interval)):
            self.drift_since = None
            self.direction = 0
            return False
        direction = 1 if drift > 0 else -1
        if self.drift_since is None or direction != self.direction:
            self.drift_since = now
            self.direction = direction
            return False
        if now - self.drift_since < self.drift_time:
            return False
        self.reset()
        self.last_seek_at = now
        return True
