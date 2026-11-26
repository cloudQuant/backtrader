"""Tests for shared UTC/frame helpers used by factor research."""

from datetime import datetime, timedelta, timezone

import pytest

import pandas as pd

from backtrader.utils import (
    astype_frame,
    copy_frame_with_owned_index,
    normalize_utc_index,
    numeric_column,
    parse_utc_timestamp,
    read_csv_frame,
    reject_infinite,
    require_utc_index,
    shallow_copy_frame,
    validate_bool_frame,
    validate_float_frame,
)


class DomainError(Exception):
    pass


def _error(message):
    return DomainError(message)


def test_normalize_utc_index_localizes_naive_values():
    index = normalize_utc_index(
        ["2026-01-01T00:00:00", "2026-01-01T00:01:00"],
        pd,
        label="grid",
        error_factory=_error,
        source_timezone="UTC",
    )
    assert isinstance(index, pd.DatetimeIndex)
    assert str(index.tz) == "UTC"


def test_normalize_utc_index_rejects_missing_timestamp():
    with pytest.raises(DomainError, match="grid contains invalid or missing timestamps"):
        normalize_utc_index(["bad"], pd, label="grid", error_factory=_error,
                            source_timezone="UTC")


def test_require_utc_index_zero_offset_and_uniqueness():
    index = pd.DatetimeIndex(["2026-01-01T00:00:00Z", "2026-01-01T00:01:00Z"])
    out = require_utc_index(index, pd, name="close_time", config_error_factory=_error,
                            dataset_error_factory=_error, zero_offset=True,
                            unique=True, monotonic=True)
    assert out.equals(index)


def test_require_utc_index_rejects_non_utc_offset():
    index = pd.DatetimeIndex(
        [datetime(2026, 1, 1, tzinfo=timezone(timedelta(hours=8)))]
    )
    with pytest.raises(DomainError, match="must use UTC \\(zero offset\\)"):
        require_utc_index(index, pd, name="close_time", config_error_factory=_error,
                          zero_offset=True)


def test_parse_utc_timestamp_requires_timezone():
    with pytest.raises(DomainError, match="must include a timezone"):
        parse_utc_timestamp("2026-01-01T00:00:00", pd, field_name="start", error_factory=_error)


def test_frame_copy_helpers_are_independent():
    frame = pd.DataFrame({"a": [1.0]}, index=pd.Index([0]))
    deep = copy_frame_with_owned_index(frame)
    shallow = shallow_copy_frame(frame)
    deep.index = pd.Index([9])
    shallow.attrs["x"] = 1
    assert list(frame.index) == [0]
    assert "x" not in frame.attrs


def test_numeric_column_maps_non_finite_to_nan():
    frame = pd.DataFrame({"a": [1.0, float("inf"), float("nan")]})
    values = numeric_column(frame, "a")
    assert values[0] == 1.0
    assert values[1] != values[1]
    assert values[2] != values[2]


def test_validate_float_and_bool_frames_preserve_errors():
    index = pd.DatetimeIndex(["2026-01-01T00:00:00Z"])
    float_frame = pd.DataFrame({"A": [1.0]}, index=index)
    bool_frame = pd.DataFrame({"A": [True]}, index=index)
    assert validate_float_frame(
        float_frame, name="prices", columns=["A"], index=index, pd=pd,
        config_error_factory=_error, dataset_error_factory=_error,
    ).equals(float_frame)
    assert validate_bool_frame(
        bool_frame, name="universe", index=index, columns=["A"], pd=pd,
        config_error_factory=_error, dataset_error_factory=_error,
    ).equals(bool_frame)


def test_reject_infinite_and_read_csv_frame(tmp_path):
    frame = pd.DataFrame({"a": [float("inf")]})
    with pytest.raises(DomainError, match="contains infinite values"):
        reject_infinite(frame, name="x", error_factory=_error)

    path = tmp_path / "sample.csv"
    path.write_text("a\n1.0\n", encoding="utf-8")
    assert list(read_csv_frame(path, pd)["a"]) == [1.0]


def test_astype_frame_respects_copy_on_write(monkeypatch):
    frame = pd.DataFrame({"a": [1]})
    monkeypatch.setattr(pd, "get_option", lambda key: True)
    out = astype_frame(frame, "float64", pd)
    assert out["a"].dtype == "float64"
