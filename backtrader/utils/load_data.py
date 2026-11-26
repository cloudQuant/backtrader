#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Shared data-loading helpers for functional tests and examples."""

from __future__ import absolute_import, division, print_function, unicode_literals

from copy import deepcopy
from functools import lru_cache
from pathlib import Path

from .date import normalize_utc_index, parse_utc_timestamp, require_utc_index

_BASE_COLUMNS = ["open", "high", "low", "close", "volume", "openinterest"]
_AUGMENT_COLUMNS = ("tick_volume", "real_volume", "spread")

__all__ = [
    "normalize_utc_index",
    "require_utc_index",
    "parse_utc_timestamp",
    "copy_frame_with_owned_index",
    "shallow_copy_frame",
    "astype_frame",
    "numeric_column",
    "reject_infinite",
    "validate_float_frame",
    "validate_bool_frame",
    "read_csv_frame",
    "load_mt5_csv",
    "augment_mt5_csv_columns",
    "load_config",
    "resolve_repo_paths",
]


def copy_frame_with_owned_index(frame):
    """Deep-copy a DataFrame including an independently owned index."""
    copied = frame.copy(deep=True)
    copied.index = copied.index.copy(deep=True)
    return copied


def shallow_copy_frame(frame):
    """Create an independent frame wrapper and axes while borrowing values."""
    result = frame.copy(deep=False)
    result.attrs = deepcopy(frame.attrs)
    result.index = frame.index.copy(deep=False)
    result.columns = frame.columns.copy(deep=False)
    return result


def astype_frame(frame, dtype, pd):
    """Convert frame dtype while respecting pandas copy-on-write settings."""
    try:
        copy_on_write = pd.get_option("mode.copy_on_write")
    except (AttributeError, KeyError):
        copy_on_write = False
    if copy_on_write is True:
        return frame.astype(dtype)
    return frame.astype(dtype, copy=False)


def numeric_column(frame, name):
    """Return a finite float64 column copy, mapping non-finite values to NaN."""
    import numpy as np

    values = frame[name].to_numpy(dtype="float64", copy=True) if name in frame else None
    if values is None:
        return None
    values[~np.isfinite(values)] = np.nan
    return values


def reject_infinite(frame, *, name, error_factory):
    """Raise the caller's error type if a frame contains infinite values."""
    import numpy as np

    if np.isinf(frame.to_numpy(dtype="float64", copy=False)).any():
        raise error_factory("%s contains infinite values" % name)


def validate_float_frame(frame, *, name, columns, index, pd,
                         config_error_factory, dataset_error_factory):
    """Validate and normalize a float panel frame using caller-owned errors."""
    if not isinstance(frame, pd.DataFrame):
        raise config_error_factory("%s must be a pandas DataFrame" % name)
    if tuple(frame.columns) != tuple(columns):
        raise config_error_factory(
            "%s columns must be exactly the declared order %s" % (name, list(columns))
        )
    if not frame.index.equals(index):
        raise dataset_error_factory("%s index must equal the panel grid index" % name)
    result = shallow_copy_frame(frame)
    if not all(dtype == "float64" for dtype in frame.dtypes):
        result = astype_frame(result, "float64", pd)
    result.index = pd.DatetimeIndex(index.copy(deep=False), name="close_time", freq=None)
    result.columns = frame.columns.copy(deep=False)
    values = result.to_numpy(dtype="float64", copy=False)
    if (abs(values) == float("inf")).any():
        raise dataset_error_factory("%s contains non-finite infinite values" % name)
    return result


def validate_bool_frame(frame, *, name, index, columns, pd,
                        config_error_factory, dataset_error_factory):
    """Validate and normalize a boolean panel frame using caller-owned errors."""
    if not isinstance(frame, pd.DataFrame):
        raise config_error_factory("%s must be a pandas DataFrame" % name)
    if tuple(frame.columns) != tuple(columns):
        raise config_error_factory("%s columns must be exactly the declared targets" % name)
    if not frame.index.equals(index):
        raise dataset_error_factory("%s index must cover the study window exactly" % name)
    if frame.isna().any().any() or not all(
        pd.api.types.is_bool_dtype(dtype) for dtype in frame.dtypes
    ):
        raise dataset_error_factory("%s must contain non-missing boolean values" % name)
    result = shallow_copy_frame(frame)
    if not all(dtype == "bool" for dtype in frame.dtypes):
        result = astype_frame(result, bool, pd)
    result.index = index.copy(deep=False)
    result.columns = result.columns.copy(deep=False)
    result.columns.name = None
    return result


def read_csv_frame(path, pd, *, dtype=None, float_precision="round_trip"):
    """Read a CSV frame with the shared dtype/precision policy."""
    return pd.read_csv(path, dtype=dtype, float_precision=float_precision)


def resolve_repo_paths(node, repo=None, placeholder="{repo}"):
    """Resolve repo placeholders inside nested config data."""
    if repo is None:
        return node

    repo_text = str(repo)

    if isinstance(node, dict):
        return {
            key: resolve_repo_paths(value, repo=repo_text, placeholder=placeholder)
            for key, value in node.items()
        }

    if isinstance(node, list):
        return [
            resolve_repo_paths(value, repo=repo_text, placeholder=placeholder) for value in node
        ]

    if isinstance(node, tuple):
        return tuple(
            resolve_repo_paths(value, repo=repo_text, placeholder=placeholder) for value in node
        )

    if isinstance(node, str):
        return node.replace(placeholder, repo_text)

    return node


def load_config(config, repo=None, placeholder="{repo}"):
    """Return a deep-copied inline config with repo placeholders resolved."""
    import copy

    return resolve_repo_paths(
        copy.deepcopy(config),
        repo=repo,
        placeholder=placeholder,
    )


def _first_non_empty_line(filepath):
    with open(filepath, "r", encoding="utf-8", errors="ignore") as handle:
        for line in handle:
            line = line.strip()
            if line:
                return line.strip('"')

    raise ValueError("MT5 CSV file is empty: %s" % filepath)


def _read_cleaned_mt5_csv(filepath, sep):
    import io

    import pandas as pd

    with open(filepath, "r", encoding="utf-8", errors="ignore") as handle:
        lines = [line.strip().strip('"') for line in handle if line.strip()]

    if not lines:
        raise ValueError("MT5 CSV file is empty: %s" % filepath)

    return pd.read_csv(io.StringIO("\n".join(lines)), sep=sep)


def _needs_cleaned_read(df):
    if "time" in df.columns:
        return False
    return "<DATE>" not in df.columns or "<TIME>" not in df.columns


def _read_mt5_csv(filepath, bar_shift_minutes=0):
    """Read MT5 data and keep standard plus known raw columns."""
    return _read_mt5_csv_cached(*_mt5_cache_args(filepath, bar_shift_minutes))


def _mt5_cache_args(filepath, bar_shift_minutes):
    path = Path(filepath)
    stat = path.stat()
    return (
        str(path),
        stat.st_mtime_ns,
        stat.st_size,
        int(bar_shift_minutes or 0),
    )


def _datetime_cache_key(value):
    if value is None:
        return None
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)


@lru_cache(maxsize=64)
def _read_mt5_csv_cached(filepath, mtime_ns, size, bar_shift_minutes):
    """Read MT5 data once per file version and timestamp shift."""
    import pandas as pd

    sep = "\t" if "\t" in _first_non_empty_line(filepath) else ","
    df = pd.read_csv(filepath, sep=sep, encoding="utf-8", encoding_errors="ignore")
    if _needs_cleaned_read(df):
        df = _read_cleaned_mt5_csv(filepath, sep)

    if "time" in df.columns:
        parsed = pd.to_datetime(df["time"], errors="coerce", utc=True).dt.tz_convert(None)
    else:
        dt_text = df["<DATE>"].astype(str) + " " + df["<TIME>"].astype(str)
        parsed = pd.to_datetime(dt_text, format="%Y.%m.%d %H:%M", errors="coerce")
        if parsed.isna().any():
            parsed = pd.to_datetime(
                dt_text,
                format="%Y.%m.%d %H:%M:%S",
                errors="coerce",
            )
        if parsed.isna().any():
            parsed = pd.to_datetime(dt_text, errors="coerce")

    if bar_shift_minutes:
        parsed = parsed + pd.to_timedelta(int(bar_shift_minutes), unit="m")

    df["datetime"] = parsed
    df = df.rename(
        columns={
            "<OPEN>": "open",
            "<HIGH>": "high",
            "<LOW>": "low",
            "<CLOSE>": "close",
            "<TICKVOL>": "tick_volume",
            "<VOL>": "real_volume",
            "<SPREAD>": "spread",
        }
    )

    if "volume" not in df.columns:
        if "tick_volume" in df.columns:
            df["volume"] = df["tick_volume"]
        elif "real_volume" in df.columns:
            df["volume"] = df["real_volume"]
        else:
            df["volume"] = 0
    if "openinterest" not in df.columns:
        df["openinterest"] = df["real_volume"] if "real_volume" in df.columns else 0

    columns = ["datetime"] + _BASE_COLUMNS
    columns.extend(column for column in _AUGMENT_COLUMNS if column in df.columns)

    return df[columns].dropna(subset=["datetime"]).set_index("datetime").sort_index()


@lru_cache(maxsize=64)
def _slice_mt5_csv_cached(filepath, mtime_ns, size, bar_shift_minutes, fromdate, todate):
    """Return a cached OHLCV slice for repeated functional-test date windows."""
    import pandas as pd

    df = _read_mt5_csv_cached(filepath, mtime_ns, size, bar_shift_minutes)
    start = 0
    stop = len(df)
    if fromdate is not None:
        start = df.index.searchsorted(pd.Timestamp(fromdate), side="left")
    if todate is not None:
        stop = df.index.searchsorted(pd.Timestamp(todate), side="right")
    return df.iloc[start:stop].loc[:, _BASE_COLUMNS]


def load_mt5_csv(filepath, fromdate=None, todate=None, bar_shift_minutes=0):
    """Load MT5 CSV data into a normalized OHLCV DataFrame."""
    df = _slice_mt5_csv_cached(
        *_mt5_cache_args(filepath, bar_shift_minutes),
        _datetime_cache_key(fromdate),
        _datetime_cache_key(todate),
    )
    return df.copy()


def augment_mt5_csv_columns(frame, filepath, columns, bar_shift_minutes=0):
    """Add selected raw MT5 columns to a DataFrame returned by ``load_mt5_csv``."""
    columns = tuple(columns)
    if not columns:
        return frame.copy()

    unsupported = [column for column in columns if column not in _AUGMENT_COLUMNS]
    if unsupported:
        raise ValueError("Unsupported MT5 augment column: %s" % unsupported[0])

    raw = _read_mt5_csv(filepath, bar_shift_minutes=bar_shift_minutes)
    result = frame.copy()
    available = [column for column in columns if column in raw.columns]
    if available:
        result.loc[:, available] = raw.loc[:, available].reindex(result.index).fillna(0)

    for column in columns:
        if column not in raw.columns:
            result[column] = 0

    return result
