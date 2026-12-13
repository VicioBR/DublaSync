"""Timing policy for MPV preview; never infer a checkpoint from a fast seek."""
import math


def frame_confirmation_tolerance(frame):
    """Allow sub-ms reporting jitter only when neighbouring PTS disambiguate.

    Unknown neighbours keep the original strict tolerance. A VFR frame is
    identified by its indexed PTS, not an assumed nominal frame duration.
    """
    base = max(1e-6, frame.get('epsilon', 1e-7) * 2)
    target = frame['time']
    gaps = []
    complete = True
    for key, edge in (('previous_time', 'first'), ('next_time', 'last')):
        neighbour = frame.get(key)
        if neighbour is None:
            if not frame.get(edge):
                complete = False
            continue
        gap = abs(neighbour - target)
        if not math.isfinite(gap) or gap <= 0:
            complete = False
            continue
        gaps.append(gap)
    if not gaps:
        return base
    return min(max(base, 0.0005) if complete else base, min(gaps) * 0.25)
