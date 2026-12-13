"""Histórico limitado e validação dos ajustes de checkpoints em memória."""

from copy import deepcopy
import math

from utils.review_texts import review_text
from utils.resource_limits import HISTORY_MAX_BYTES, snapshot_size


def _invalid():
    return ValueError(review_text("invalid"))


def _number(value):
    return type(value) in (int, float) and math.isfinite(value)


def row_map(values, count):
    if not isinstance(values, dict):
        raise _invalid()
    result = {}
    for key, value in values.items():
        if not (type(key) is int or isinstance(key, str) and key.isdecimal()):
            raise _invalid()
        row = int(key)
        if not 0 <= row < count or row in result or not _number(value):
            raise _invalid()
        result[row] = float(value)
    return result


def row_set(values, count):
    if (not isinstance(values, list) or any(type(row) is not int or not 0 <= row < count for row in values)
            or len(set(values)) != len(values)):
        raise _invalid()
    return set(values)


def _smart_sync_results(values, count):
    if not isinstance(values, dict):
        raise _invalid()
    rows = row_map(dict.fromkeys(values, 0), count)
    statuses = {"corrected", "confirmed", "inconclusive", "error"}
    reasons = statuses | {"internal_break", "ambiguous", "insufficient", "no_improvement", "unsafe", "splice",
                          "unsafe_previous", "unsafe_following"}
    result = {}
    for key, entry in values.items():
        if (not isinstance(entry, dict) or entry.get("status") not in statuses
                or entry.get("reason") not in reasons
                or not all(_number(entry.get(k)) for k in ("start", "end", "before", "elapsed"))
                or not 0 <= entry["start"] < entry["end"] or entry["elapsed"] < 0
                or not isinstance(entry.get("signature"), str) or len(entry["signature"]) != 64
                or any(ch not in "0123456789abcdef" for ch in entry["signature"])
                or entry["reason"] == "internal_break" and "break_time" not in entry
                or entry["status"] == "corrected" and not all(k in entry for k in ("after", "delta"))
                or "detail" in entry and (not isinstance(entry["detail"], str) or len(entry["detail"]) > 350)
                or any(k in entry and not _number(entry[k])
                       for k in ("candidate", "after", "delta", "break_time", "splice_time"))):
            raise _invalid()
        result[int(key)] = entry.copy()
    return {row: result[row] for row in rows}


def normalize_review_state(state, count, kind):
    if not isinstance(state, dict):
        raise _invalid()
    result = deepcopy(state)
    offset_ms = state.get("initial_move_ms", 0)
    moves = state.get("audio_moves", ())
    if (type(offset_ms) is not int or not isinstance(moves, (tuple, list))
            or any(not isinstance(move, (tuple, list)) or len(move) != 3
                   or not all(_number(time) for time in move[:2])
                   or not 0 <= move[0] < move[1]
                   or type(move[2]) is not int or not move[2] for move in moves)):
        raise _invalid()
    result["initial_move_ms"] = offset_ms
    result["audio_moves"] = tuple(tuple(move) for move in moves)
    if (type(state.get("automatic_initial_offset_applied", True)) is not bool
            or type(state.get("initial_delay_reviewed", False)) is not bool):
        raise _invalid()
    if "initial_sync" in state:
        initial = state["initial_sync"]
        if (not isinstance(initial, (tuple, list)) or len(initial) != 2
                or not all(_number(value) for value in initial)):
            raise _invalid()
        result["initial_sync"] = tuple(initial)
    if "smart_sync_initial_result" in state:
        entry = _smart_sync_results({0: state["smart_sync_initial_result"]}, 1)[0]
        if entry["start"] != 0.:
            raise _invalid()
        result["smart_sync_initial_result"] = entry
    count -= len(row_set(state.get("removed_detected_rows", []), count))
    manual = result.get("manual_breaks", [])
    if not isinstance(manual, list):
        raise _invalid()
    offset = result.get("manual_break_initial_offset")
    if offset is not None and not _number(offset):
        raise _invalid()
    for entry in manual:
        if (not isinstance(entry, list) or len(entry) not in (3, 5)
                or type(entry[0]) is not int or not 0 <= entry[0] <= count
                or not all(_number(value) for value in entry[1:])):
            raise _invalid()
        count += 1
    for key in ("selected", "loops"):
        result[key] = sorted(row_set(state.get(key), count))
    times = state.get("video_times")
    if not isinstance(times, list) or len(times) != count or any(not isinstance(v, str) or len(v) > 40 for v in times):
        raise _invalid()
    for key in ("jump_drafts", "video_refined_times", "video_refined_cuts"):
        result[key] = row_map(state.get(key), count)
    intervals = state.get("preview_intervals", {})
    if not isinstance(intervals, dict) or any(
            not isinstance(pair, (list, tuple)) or len(pair) != 2
            or any(not isinstance(value, str) or len(value) > 40 for value in pair)
            for pair in intervals.values()):
        raise _invalid()
    row_map({row: 0 for row in intervals}, count)
    if intervals:
        result["preview_intervals"] = {int(row): tuple(pair) for row, pair in intervals.items()}
    origins = state.get("splice_move_origins", {})
    if not isinstance(origins, dict) or any(
            not isinstance(pair, (list, tuple)) or len(pair) != 2
            or not all(_number(value) for value in pair) for pair in origins.values()):
        raise _invalid()
    row_map({row: 0 for row in origins}, count)
    if origins:
        result["splice_move_origins"] = {int(row): tuple(pair) for row, pair in origins.items()}
    previews = state.get("audio_previews", {})
    if not isinstance(previews, dict):
        raise _invalid()
    row_map({row: 0 for row in previews}, count)
    for preview in previews.values():
        if (not isinstance(preview, dict) or not isinstance(preview.get("plan"), dict)
                or not _number(preview["plan"].get("center"))
                or not _number(preview.get("start")) or not _number(preview.get("end"))
                or not 0 <= preview["start"] < preview["end"]):
            raise _invalid()
    result["audio_previews"] = {int(row): deepcopy(preview) for row, preview in previews.items()}
    if "smart_sync_results" in state:
        result["smart_sync_results"] = _smart_sync_results(state["smart_sync_results"], count)
    if "smart_sync_move_rows" in state:
        associations = row_map(state["smart_sync_move_rows"], count)
        if (len(set(associations.values())) != len(associations)
                or any(not index.is_integer() or not 0 <= index < len(moves) for index in associations.values())):
            raise _invalid()
        result["smart_sync_move_rows"] = {row: int(index) for row, index in associations.items()}
    if kind == "breaks":
        for key in ("delay_values", "correction_drafts"):
            result[key] = row_map(state.get(key), count)
        if len(result["delay_values"]) != count:
            raise _invalid()
        result["reviewed_rows"] = sorted(row_set(state.get("reviewed_rows"), count))
        modes = state.get("fill_modes", {row: "loop" for row in result["loops"]})
        if (not isinstance(modes, dict) or any(
                not isinstance(mode, str) or mode not in {"auto", "silencio", "loop"}
                for mode in modes.values())):
            raise _invalid()
        row_map({row: 0 for row in modes}, count)
        result["fill_modes"] = {int(row): mode for row, mode in modes.items()}
    return result


class ReviewHistory:
    """Snapshots independentes; uma nova edição elimina somente os refazeres."""

    def __init__(self, state, limit=100, byte_limit=HISTORY_MAX_BYTES):
        self.limit = max(2, limit)
        self.byte_limit = max(1, int(byte_limit))
        self.states = [deepcopy(state)]
        self._sizes = [snapshot_size(self.states[0])]
        self.index = 0

    def push(self, state):
        if state == self.states[self.index]:
            return
        snapshot = deepcopy(state)
        self.states[self.index + 1:] = [snapshot]
        self._sizes[self.index + 1:] = [snapshot_size(snapshot)]
        # Always retain the current state, even if it alone exceeds the budget.
        while len(self.states) > 1 and (len(self.states) > self.limit
                                      or sum(self._sizes) > self.byte_limit):
            self.states.pop(0)
            self._sizes.pop(0)
        self.index = len(self.states) - 1

    def move(self, step):
        target = self.index + step
        if not 0 <= target < len(self.states):
            return None
        self.index = target
        return deepcopy(self.states[target])
