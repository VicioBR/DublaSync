"""Run the Temporal worker on repeatable WAV pairs and optional real media."""

import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import perf_counter
import zipfile

import numpy as np
from scipy.io import wavfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


RATE = 8000
CASES = {
    "stable": (250., 0., 0., ()),
    "positive": (250., .34, 0., ()),
    "negative": (250., -.34, 0., ()),
    "small": (250., 0., 0., ((103.4, .16),)),
    "short_block": (250., 0., 0., ((99.4, .18), (143.7, -.18))),
    "drift": (250., 0., .0015, ()),
    "mixed": (250., 0., .0015, ((113.4, -.55),)),
    "full_span": (780., 0., 0., ((20., -.26), (410.4, -.18), (735., .3))),
}


def media_pair(directory, case):
    duration, offset, slope, edits = CASES[case]
    length = round(duration * RATE)
    rng = np.random.default_rng(1922)
    carrier = rng.integers(-22000, 22000, length, dtype=np.int16)
    blocks = rng.uniform(.3, 1., (length + 399) // 400)
    original = (carrier * np.repeat(blocks, 400)[:length]).astype(np.int16)
    # Edits are specified in the reference clock. A positive jump skips
    # reference samples and a negative jump repeats them in the source dub.
    source = np.arange(length, dtype=np.float64)
    reference = source * (1. + slope) + offset * RATE
    current = offset
    for when, jump in edits:
        edge = round((when - current) * RATE / (1. + slope))
        reference[edge:] += jump * RATE
        current += jump
    dubbed = np.interp(reference, source, original, left=0, right=0).astype(np.int16)
    ref, dub = directory / "reference.wav", directory / "dub.wav"
    wavfile.write(ref, RATE, original)
    wavfile.write(dub, RATE, dubbed)
    return (str(ref), str(dub), duration, duration), edits


def measure(paths, truth, *, video=False, reference_track=0, dubbing_track=0):
    from workers.tasks import TemporalSyncWorker

    worker = TemporalSyncWorker(*paths, reference_track, dubbing_track,
                                reference_has_video=video)
    results, errors = [], []
    worker.finished.connect(results.append)
    worker.error.connect(errors.append)
    started = perf_counter()
    worker.run()
    elapsed = perf_counter() - started
    if errors or len(results) != 1:
        return {"seconds": elapsed, "errors": errors or ["missing result"]}
    result = results[0]
    transitions = result.get("transitions", [])
    report = {"seconds": elapsed, "performance": result.get("temporal_performance"),
              "offset": result.get("first_offset"), "scale": result.get("scale"),
              "diagnosis": result.get("temporal_diagnosis"), "anchors": len(result.get("anchors", [])),
              "inconclusive": result.get("alignment_inconclusive"), "cuts_ok": result.get("cuts_ok"),
              "transitions": transitions, "confirmed": sum(not t["estimated"] for t in transitions),
              "estimated": sum(t["estimated"] for t in transitions)}
    if truth is not None:
        edges = sorted((abs(row.get("acoustic_time", row["time"]) - t), i, j)
                       for i, row in enumerate(transitions) for j, (t, jump) in enumerate(truth)
                       if row["jump"] * jump > 0.)
        actual, expected = set(), set()
        matches = []
        for error, i, j in edges:
            if error > 10. or i in actual or j in expected:
                continue
            actual.add(i)
            expected.add(j)
            matches.append({"location_error_seconds": error,
                            "jump_error_seconds": abs(transitions[i]["jump"] - truth[j][1])})
        report.update(matches=matches, missed=len(truth) - len(matches),
                      false_positives=len(transitions) - len(matches))
    return report


def duration(path):
    return float(subprocess.check_output([
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=nw=1:nk=1", path], text=True).strip())


@contextmanager
def benchmark_sources(archive):
    if archive is None:
        yield Path(__file__).resolve().parents[1]
        return
    with TemporaryDirectory() as temp, zipfile.ZipFile(archive) as backup:
        root = Path(temp).resolve()
        for member in backup.infolist():
            path = Path(member.filename)
            if (not path.parts or path.parts[0] not in {"workers", "utils", "ui", "controllers"}
                    or path.suffix != ".py" or member.is_dir()):
                continue
            dest = (root / path).resolve()
            if not dest.is_relative_to(root):
                raise ValueError(f"Invalid source path in benchmark backup: {path}")
            dest.parent.mkdir(parents=True, exist_ok=True)
            with backup.open(member) as source, dest.open("wb") as output:
                shutil.copyfileobj(source, output)
        # Namespace packages (workers, utils) need precedence over the checkout.
        paths = sys.path[:]
        repository = Path(__file__).resolve().parents[1]
        sys.path[:] = [str(root)] + [p for p in paths if Path(p).resolve() != repository]
        try:
            yield root
        finally:
            sys.path[:] = paths


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--case", choices=CASES, action="append")
    parser.add_argument("--real", nargs=2, metavar=("REFERENCE", "DUBBING"))
    parser.add_argument("--reference-track", type=int, default=0)
    parser.add_argument("--dubbing-track", type=int, default=0)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--baseline-archive", type=Path, help="Use Python sources from a project backup ZIP")
    args = parser.parse_args()
    if args.repeat < 1:
        parser.error("--repeat must be positive")
    with benchmark_sources(args.baseline_archive) as root:
        report = run_cases(root, args)
    output = json.dumps(report, indent=2)
    if args.output is None:
        print(output)
    else:
        args.output.write_text(output + "\n", encoding="utf-8")


def run_cases(root, args):
    source = root / "workers" / "tasks.py"
    report = {"worker_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
              "python": sys.version.split()[0], "platform": platform.platform(), "cache": "per analysis",
              "exact_cache": os.environ.get("DUBLASYNC_TEMPORAL_EXACT_CACHE", "1"),
              "ffmpeg": subprocess.check_output(["ffmpeg", "-version"], text=True).splitlines()[0],
              "cases": {}}
    with TemporaryDirectory() as tmp:
        for case in args.case or CASES:
            paths, truth = media_pair(Path(tmp), case)
            report["cases"][case] = [measure(paths, truth) for _ in range(args.repeat)]
        if args.real:
            report["cases"]["real"] = [measure((*args.real, *map(duration, args.real)), None,
                                                 video=True, reference_track=args.reference_track,
                                                 dubbing_track=args.dubbing_track)
                                       for _ in range(args.repeat)]
    return report


if __name__ == "__main__":
    main()
