#!/usr/bin/env python
"""Data Feeds Module - Data source implementations.

This module provides data feed implementations for various data sources
including CSV files, pandas DataFrames, Yahoo Finance, Quandl, InfluxDB,
lazy streaming dynamic CSV/shard feeds, InstrumentCatalog, and the unified
bt_api_py live interface.

Data Feed Types:
    - CSV Feeds: GenericCSVData, BTCSV, MT4CSV, SierraChart, VChartCSV
    - Dynamic Lifecycle: InstrumentCatalog, StreamingSingleFileCSVData,
      StreamingShardByteRangeCSVData, StreamingCSVFeedFactory
    - Pandas: PandasData for pandas DataFrame integration
    - Online: Yahoo Finance, Quandl, BtApiFeed
    - Utilities: Chainer, RollOver for data manipulation

Example:
    Loading data from a CSV file:
    >>> data = bt.feeds.GenericCSVData(
    ...     dataname='data.csv',
    ...     datetime=0,
    ...     open=1,
    ...     high=2,
    ...     low=3,
    ...     close=4,
    ...     volume=5
    ... )
    >>> cerebro.adddata(data)
"""

import importlib as _importlib

from .btcsv import *
from .chainer import Chainer as Chainer
from .cryptohftdata import CryptoHFTData as CryptoHFTData
from .csvgeneric import *
from .event_feed import EventFeed as EventFeed
from .influxfeed import *
from .mixed_channel import MixedChannel as MixedChannel
from .mixed_channel import build_mixed_channel as build_mixed_channel
from .mixfeed import MixFeed as MixFeed
from .mt4csv import *
from .pandafeed import *
from .quandl import *
from .rollover import RollOver as RollOver
from .sierrachart import *
from .tickfeed import TickFeed as TickFeed
from .vchart import *
from .vchartcsv import *
from .vchartfile import VChartFile as VChartFile
from .yahoo import *

_BARRIER_EXPORT_MODULES = dict.fromkeys(
    (
        "BarBarrierPolicy",
        "BarBarrierReason",
        "BarBarrierResult",
        "BarEvidence",
        "BarLeg",
        "ClockMapping",
        "MinuteDecisionInput",
        "MultiLegBarBarrier",
        "QuoteCutoffResult",
        "validate_quote_against_bar",
    ),
    "._bar_barrier.barrier",
)
_BARRIER_EXPORTS = frozenset(_BARRIER_EXPORT_MODULES)

_DYNAMIC_LIFECYCLE_EXPORT_MODULES = {
    **dict.fromkeys(
        (
            "AssetClass",
            "BENCHMARK_PROFILE_BUDGETS",
            "BenchmarkProfileBudget",
            "DataLifecycleEvent",
            "FeedFactoryCallable",
            "InstrumentMetadata",
            "InstrumentStatus",
            "OptionCalibrationSnapshot",
            "OptionType",
            "RetirementPolicy",
            "SettlementEvent",
            "SettlementEventSequence",
            "SettlementOutcome",
            "SourceLayout",
            "SourceLocator",
            "TermsAmendment",
            "TimestampInput",
            "coerce_optional_timestamp_num",
            "coerce_timestamp_num",
            "compute_option_calibration_reference",
        ),
        ".dynamic_types",
    ),
    **dict.fromkeys(
        (
            "EVENT_KIND_ACTIVATE",
            "EVENT_KIND_AMEND_EFFECTIVE",
            "EVENT_KIND_LAST_TRADE",
            "EVENT_KIND_ORDER_CUTOFF",
            "ActiveInstrumentIndex",
            "CatalogEventCursor",
            "CatalogLifecycleEvent",
            "InstrumentCatalog",
            "SessionTradingDayResolver",
        ),
        ".catalog",
    ),
    **dict.fromkeys(
        (
            "FeedReadMetrics",
            "ParsedBarRow",
            "ShardHandlePool",
            "StreamingCSVFeedFactory",
            "StreamingShardByteRangeCSVData",
            "StreamingSingleFileCSVData",
            "compute_file_sha256",
        ),
        ".streaming_csv",
    ),
}
_DYNAMIC_LIFECYCLE_EXPORTS = frozenset(_DYNAMIC_LIFECYCLE_EXPORT_MODULES)

_MARKET_FACTOR_SOURCE_EXPORTS = frozenset(
    {
        "MarketFactorSourceBinding",
        "MarketFactorSourceCalendar",
        "MarketFactorSourceError",
        "MarketFactorTickProjection",
        "project_market_factor_tick",
    }
)

_MARKET_COHORT_EXPORTS = frozenset(
    {
        "MarketCohortLeg",
        "MarketCohortNow",
        "MarketCohortPolicy",
        "MarketCohortReason",
        "MarketCohortResult",
        "MarketQuoteCohort",
        "MarketQuoteCohortValidator",
        "MarketQuoteEvidence",
        "MarketQuoteValidation",
        "validate_market_quote",
    }
)

_OPTIONAL_FEED_EXPORT_MODULES = {
    "BaseBtApiFeed": ".btapifeed.base_btapi_feed",
    "BtApiFeed": ".btapifeed.base_btapi_feed",
    "DirectBtApiFeed": ".direct_btapi_feed",
    "GatewayBtApiFeed": ".gateway_btapi_feed",
    "ReplayBtApiFeed": ".btapifeed.replay_btapi_feed",
}
_OPTIONAL_FEED_EXPORTS = frozenset(_OPTIONAL_FEED_EXPORT_MODULES)
_DEPRECATED_FEED_EXPORTS = frozenset({"BlazeData"})


def __getattr__(name):
    """Resolve optional feed and SDK-backed exports on explicit access."""

    if name in _OPTIONAL_FEED_EXPORT_MODULES:
        module = _importlib.import_module(_OPTIONAL_FEED_EXPORT_MODULES[name], __name__)
    elif name in _BARRIER_EXPORT_MODULES:
        module = _importlib.import_module(_BARRIER_EXPORT_MODULES[name], __name__)
    elif name in _DYNAMIC_LIFECYCLE_EXPORT_MODULES:
        module = _importlib.import_module(_DYNAMIC_LIFECYCLE_EXPORT_MODULES[name], __name__)
    elif name in _DEPRECATED_FEED_EXPORTS:
        module = _importlib.import_module(".blaze", __name__)
    elif name in _MARKET_COHORT_EXPORTS:
        module = _importlib.import_module("._bar_barrier.market_cohort", __name__)
    elif name in _MARKET_FACTOR_SOURCE_EXPORTS:
        module = _importlib.import_module("._bar_barrier.market_factor_source", __name__)
    else:
        raise AttributeError("module {!r} has no attribute {!r}".format(__name__, name))
    value = getattr(module, name)
    globals()[name] = value
    return value


def __dir__():
    return sorted(
        set(globals())
        | _MARKET_FACTOR_SOURCE_EXPORTS
        | _MARKET_COHORT_EXPORTS
        | _OPTIONAL_FEED_EXPORTS
        | _BARRIER_EXPORTS
        | _DYNAMIC_LIFECYCLE_EXPORTS
        | _DEPRECATED_FEED_EXPORTS
    )


# Preserve the public star-import surface; optional SDK and factor names resolve
# lazily while deprecated Blaze remains an explicit-only compatibility export.
__all__ = sorted(
    {name for name in globals() if not name.startswith("_")}
    | _MARKET_COHORT_EXPORTS
    | _MARKET_FACTOR_SOURCE_EXPORTS
    | _OPTIONAL_FEED_EXPORTS
    | _BARRIER_EXPORTS
    | _DYNAMIC_LIFECYCLE_EXPORTS
)
