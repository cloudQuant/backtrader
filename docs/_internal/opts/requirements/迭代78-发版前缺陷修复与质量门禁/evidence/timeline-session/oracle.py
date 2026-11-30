"""Independently check archived TimeLine traces against three close-mean contracts.

Run with the repository root as cwd using the configured Python interpreter::

    /Users/yunjinqi/opt/anaconda3/bin/conda run -n base python <this-file> --traces <this-directory> --data tests/datas/RB889.csv

The CSV fixture does not carry an exchange trading-day field.  The wall-clock
formula here is deliberately independent of exchange holidays or sessions.
"""

import argparse
import collections
import csv
import datetime as dt
import gzip
import json
from pathlib import Path


def load_trace(path):
    with gzip.open(path, "rt", encoding="utf-8") as stream:
        return json.load(stream)["observations"]


def expected_from_csv(path):
    with path.open(newline="", encoding="utf-8-sig") as stream:
        rows = list(csv.DictReader(stream))
    # Mirrors only the published fixture selection, not the indicator code.
    rows.sort(key=lambda row: row["datetime"])
    seen = set()
    old, natural, wall = [], [], []
    previous_day, previous_end, previous_window = None, False, None
    expected = {}
    for row in rows:
        stamp = dt.datetime.fromisoformat(row["datetime"])
        if stamp in seen:
            continue
        seen.add(stamp)
        if stamp < dt.datetime(2020, 6, 1) or float(row["open"]) <= 0 or float(row["close"]) <= 0:
            continue
        current_day = stamp.date()
        window = (
            current_day + dt.timedelta(days=1)
            if (stamp.hour, stamp.minute) > (15, 0)
            else current_day
        )
        if previous_end:
            old = []
        if current_day != previous_day or previous_end:
            natural = []
        if window != previous_window:
            wall = []
        close = float(row["close"])
        for samples in (old, natural, wall):
            samples.append(close)
        expected[stamp.isoformat()] = {
            "old": sum(old) / len(old),
            "natural": sum(natural) / len(natural),
            "wall": sum(wall) / len(wall),
        }
        previous_day = current_day
        previous_end = (stamp.hour, stamp.minute) == (15, 0)
        previous_window = window
    return expected


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--traces", type=Path, required=True)
    parser.add_argument("--data", type=Path, required=True)
    args = parser.parse_args()
    expected = expected_from_csv(args.data)
    traces = {
        name: load_trace(args.traces / f"{name}-false.json.gz")
        for name in ("old", "natural", "wall")
    }
    maxima = {name: 0.0 for name in traces}
    changed = collections.Counter()
    for rows in zip(*traces.values(), strict=True):
        stamps = {row[0] for row in rows}
        if len(stamps) != 1:
            raise AssertionError(f"trace timestamp mismatch: {stamps}")
        stamp = rows[0][0]
        truth = expected[stamp]
        for name, row in zip(traces, rows, strict=True):
            maxima[name] = max(maxima[name], abs(row[2] - truth[name]))
        if abs(rows[0][2] - rows[2][2]) > 1e-8:
            changed[dt.datetime.fromisoformat(stamp).strftime("%a")] += 1
    if any(error > 1e-7 for error in maxima.values()):
        raise AssertionError(f"independent formula mismatch: {maxima}")
    print(
        json.dumps(
            {
                "rows": len(traces["old"]),
                "max_absolute_error": maxima,
                "old_vs_wall_changed_weekdays": changed,
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
