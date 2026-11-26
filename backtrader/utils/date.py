#!/usr/bin/env python
"""Date/Time Conversion Utilities Module.

This module provides functions for converting between datetime objects
and numeric representations used internally by backtrader. It also
provides timezone handling utilities.

Exports:
    date2num: Convert datetime to internal float representation.
    num2date: Convert internal float to datetime.
    num2dt: Alias for num2date.
    time2num: Convert time to internal float representation.
    num2time: Convert internal float to time.
    tzparse: Parse timezone string.
    Localizer: Timezone localization helper.
    TZLocal: Local timezone instance.
    UTC: UTC timezone instance.
    TIME_MAX/TIME_MIN: Maximum/minimum time values.

Example:
    >>> from backtrader.utils import date2num, num2date
    >>> import datetime
    >>> dt = datetime.datetime(2020, 1, 1)
    >>> num = date2num(dt)
    >>> print(num2date(num))
    2020-01-01 00:00:00+00:00
"""

# from backtrader.utils.cython_func import date2num
# from backtrader.utils.cython_func import num2dt
# from backtrader.utils.cython_func import num2date
# from backtrader.utils.cython_func import time2num
# from backtrader.utils.cython_func import num2time

from datetime import timedelta

from .dateintern import (
    TIME_MAX,
    TIME_MIN,
    UTC,
    Localizer,
    TZLocal,
    date2num,
    datetime2str,
    datetime2timestamp,
    get_last_timeframe_timestamp,
    num2date,
    num2dt,
    num2time,
    str2datetime,
    time2num,
    timestamp2datetime,
    tzparse,
)


def normalize_utc_index(values, pd, *, label, error_factory, source_timezone=None):
    """Build a UTC ``DatetimeIndex`` from values or an existing index.

    ``error_factory`` is supplied by the caller so domain modules keep their
    own error types and messages. This helper only owns the pandas mechanics.
    """
    try:
        index = pd.DatetimeIndex(pd.to_datetime(values, errors="coerce"))
    except (TypeError, ValueError) as exc:
        raise error_factory("%s must contain datetime values" % label) from exc
    if index.isna().any():
        raise error_factory("%s contains invalid or missing timestamps" % label)
    if index.tz is None:
        if source_timezone is None:
            raise error_factory("%s must include a timezone" % label)
        try:
            index = index.tz_localize(
                source_timezone, ambiguous="raise", nonexistent="raise"
            )
        except Exception as exc:
            raise error_factory("%s cannot be localized without ambiguity" % label) from exc
    return index.tz_convert("UTC")


def require_utc_index(index, pd, *, name, config_error_factory, dataset_error_factory=None,
                      zero_offset=False, unique=False, monotonic=False):
    """Validate an existing UTC-aware ``DatetimeIndex`` and return it."""
    if not isinstance(index, pd.DatetimeIndex):
        raise config_error_factory("%s must be a DatetimeIndex" % name)
    if index.tz is None:
        raise config_error_factory("%s must be timezone-aware UTC" % name)
    try:
        converted = index.tz_convert("UTC")
    except (TypeError, ValueError) as exc:
        raise config_error_factory("%s must use UTC timestamps" % name) from exc
    if zero_offset and any(stamp.utcoffset() != timedelta(0) for stamp in index.to_pydatetime()):
        raise config_error_factory("%s must use UTC (zero offset)" % name)
    if unique or monotonic:
        if dataset_error_factory is None:
            raise ValueError("dataset_error_factory is required for unique/monotonic checks")
        if not converted.is_unique or (monotonic and not converted.is_monotonic_increasing):
            raise dataset_error_factory("%s must be unique and strictly increasing" % name)
    return converted


def parse_utc_timestamp(value, pd, *, field_name, error_factory):
    """Parse a timezone-aware ISO string or datetime into UTC."""
    from datetime import datetime

    if isinstance(value, str):
        try:
            stamp = pd.Timestamp(value)
        except (TypeError, ValueError) as exc:
            raise error_factory("%s must be an ISO8601 timestamp" % field_name) from exc
    elif isinstance(value, datetime):
        stamp = pd.Timestamp(value)
    else:
        raise error_factory(
            "%s must be a timezone-aware Timestamp or ISO8601 string" % field_name
        )
    if stamp.tzinfo is None or stamp.utcoffset() is None:
        raise error_factory("%s must include a timezone" % field_name)
    return stamp.tz_convert("UTC")

__all__ = (
    "num2date",
    "num2dt",
    "date2num",
    "time2num",
    "num2time",
    "get_last_timeframe_timestamp",
    "UTC",
    "TZLocal",
    "Localizer",
    "tzparse",
    "TIME_MAX",
    "TIME_MIN",
    "timestamp2datetime",
    "datetime2timestamp",
    "str2datetime",
    "datetime2str",
    "normalize_utc_index",
    "require_utc_index",
    "parse_utc_timestamp",
)
