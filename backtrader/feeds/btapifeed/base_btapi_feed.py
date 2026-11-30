"""Shared base Feed and the ``BtApiFeed`` implementation for bt_api_py live feeds.

``BaseBtApiFeed`` (T-025) inherits ``(LiveBarCohortFeedMixin, LiveFeedBase)``
cleanly with zero metaclass conflict and provides:
- Immutable ``LiveRunBinding`` storage and verification against its Store.
- Mode-specific ``MarketSourcePort`` and ``CalendarQueryPort`` attachment.
- Unbound helper classmethods (``historical_warmup_active``,
  ``gateway_trade_qualification``) so internal callers can safely check
  ``isinstance(feed, BaseBtApiFeed)`` across ``BtApiFeed``,
  ``DirectBtApiFeed``, and ``GatewayBtApiFeed``.

``BtApiFeed`` (moved here from the retired ``btapifeed.py``, iteration 77
G3a/I77-20) is the mode-neutral implementation. Production code must use the
concrete mode subclasses ``DirectBtApiFeed`` / ``GatewayBtApiFeed``; the
mode-neutral class is an internal intermediate and is not for production use.
"""

from __future__ import annotations

from typing import Any, Optional

from ...errors import LiveCompositionError
from ...stores.btapistore.btapi_composition import LiveRunBinding, verify_run_binding
from ._btapi_cohort import LiveBarCohortFeedMixin
from ._calendar_query_port import CalendarQueryPort
from ._market_source_port import MarketSourcePort
from ..livefeed import LiveFeedBase

# ---------------------------------------------------------------------------
# BtApiFeed implementation (moved from btapifeed.py, iteration 77 G3a/I77-20)
# ---------------------------------------------------------------------------
import collections
import threading
import time as _time

from ...channel import Event
from ...dataseries import TimeFrame
from ...utils.bar_projection import normalize_bar as _normalize_bar  # noqa: F401
from ...utils.redaction import redact_diagnostic as _redact_diagnostic  # noqa: F401
from ...utils.log_message import get_logger
from .barrier import BarEvidence  # noqa: F401
from .market_tick_adapter import (  # noqa: F401
    MarketTickAdapterError,
    adapt_market_tick_event,
    ingest_market_tick_event,
    qualify_market_tick_event,
)
from ._btapi_cohort import (
    _COHORT_MISSING,
    _LIVE_COHORT_EXTRA_LINES,
)

# Tick-quality flags, qualification DTOs and shared time helpers were moved to
# sibling modules (iteration 77 G3a/I77-20); every original name is re-exported
# here unchanged so existing callers keep a single import surface.
from ._btapi_feed_flags import (  # noqa: F401
    FeedLineBarQuality,
    FeedTradeQualification,
    _ATTESTED_CONTINUITY,
    _BAR_CONSTRUCTION_TICK_FLAGS,
    _BAR_HEALTH_MISSING,
    _GATEWAY_IDLE_POLL_SECONDS,
    _INCOMPLETE_VOLUME_BAR_MODES,
    _LOGGING_HEALTH,
    _MAX_DIAGNOSTIC_TEXT,
    _QUOTE_WARNING_TICK_FLAGS,
    _SHANGHAI,
    _TICK_PRICE_FIELDS,
    _TRADE_ONLY_TICK_FLAGS,
    _UNHEALTHY_CONTINUITY,
    _UTC,
    _VOLUME_ACCOUNTING_TICK_FLAGS,
    _VOLUME_INCOMPLETE_BAR_FLAGS,
    _data_quality_flags,
    _limit_locked_side,
    _quote_warning_flags,
    _safe_log,
    _separates_trade_qualification,
    _tick_continuity,
    _trade_only_flags,
)
from ._btapi_feed_calendar import (  # noqa: F401
    FeedGatewayCalendarBinding,
    FeedGatewayCalendarRangePolicy,
    FeedTradingCalendarState,
    FeedTradingSession,
    FeedTradingWindowGap,
    FeedTradingWindows,
    _CALENDAR_REASON_CODES,
    _CALENDAR_WINDOW_MAX_DAYS,
    _FeedCalendarBinding,
    _FeedGatewayQuery,
    _FeedGatewayWindow,
    _UNBOUND_CALENDAR,
    _bounded_calendar_reason,
    _retained_coverage_end,
)
from ._btapi_feed_time import (  # noqa: F401
    _as_utc_datetime,
    _bounded_context_value,
    _causal_event_kwargs,
    _finite_market_number,
    _local_bar_source,
    _log_invalid_market_datetime,
    _normalize_bar_with_finality,
    _set_tick_value,
    _tick_datetime,
    _tick_mark_source,
    _tick_timestamp,
)

import backtrader.feeds.btapifeed._btapi_feed_calendar_methods as _calendar_methods
import backtrader.feeds.btapifeed._btapi_feed_health as _feed_health
import backtrader.feeds.btapifeed._btapi_feed_ticks as _feed_ticks

__all__ = [
    "BaseBtApiFeed",
    "BtApiFeed",
    "FeedGatewayCalendarBinding",
    "FeedGatewayCalendarRangePolicy",
    "FeedLineBarQuality",
    "FeedTradeQualification",
    "FeedTradingCalendarState",
    "FeedTradingSession",
    "FeedTradingWindowGap",
    "FeedTradingWindows",
]

logger = get_logger(__name__)


class BaseBtApiFeed(LiveBarCohortFeedMixin, LiveFeedBase):
    """Shared base class for ``BtApiFeed``, ``DirectBtApiFeed``, and ``GatewayBtApiFeed``."""

    _run_binding: Optional[LiveRunBinding] = None
    _market_source_port: Optional[MarketSourcePort] = None
    _calendar_query_port: Optional[CalendarQueryPort] = None

    @property
    def run_binding(self) -> Optional[LiveRunBinding]:
        return self._run_binding

    @property
    def live_mode(self) -> Optional[str]:
        if self._run_binding is not None:
            return self._run_binding.mode
        if self._market_source_port is not None:
            return self._market_source_port.mode
        store = getattr(self, "store", None)
        if store is not None:
            return getattr(store, "live_mode", None)
        return None

    @property
    def market_source_port(self) -> Optional[MarketSourcePort]:
        return self._market_source_port

    @property
    def calendar_query_port(self) -> Optional[CalendarQueryPort]:
        return self._calendar_query_port

    def verify_run_binding_for(self, expected: LiveRunBinding) -> None:
        verify_run_binding(expected, self._run_binding)

    @staticmethod
    def check_historical_warmup_active(feed: "BaseBtApiFeed") -> bool:
        """Non-overridable helper mirroring ``BtApiFeed.historical_warmup_active``."""
        if not isinstance(feed, BtApiFeed):
            raise LiveCompositionError("MODE_CONFLICT", detail="feed_not_btapi")
        return bool(BtApiFeed.historical_warmup_active(feed))

    @staticmethod
    def check_gateway_trade_qualification(
        feed: "BaseBtApiFeed",
        *,
        expected_store: Any,
        expected_instrument: Any,
    ) -> Any:
        """Non-overridable helper mirroring ``BtApiFeed.gateway_trade_qualification``."""
        if not isinstance(feed, BtApiFeed):
            raise LiveCompositionError("MODE_CONFLICT", detail="feed_not_btapi")
        return BtApiFeed.gateway_trade_qualification(
            feed,
            expected_store=expected_store,
            expected_instrument=expected_instrument,
        )


class BtApiFeed(BaseBtApiFeed):
    """Data feed that backfills and streams bars through BtApiStore.

    ``orderbook_as_ticks=True`` exposes each depth snapshot as a zero-volume
    midpoint tick bar before calling ``notify_orderbook``. This gives native
    broker orders a valid feed price and clock even without trade/bar streams.
    It requires ``timeframe=TimeFrame.Ticks`` for legacy non-SDK adapters.
    SDK order-book events retain their unknown clock/freshness and are delivered
    only to notification callbacks; they never create midpoint bars.
    """

    # These fixed numeric slots are used by the opt-in research cohort path.
    # They remain NaN unless the exact registered member maps each field to a
    # validated raw numeric field. Ordinary feeds keep their historical loader.
    lines = _LIVE_COHORT_EXTRA_LINES

    params = (
        ("store", None),
        ("provider", "btapi"),
        # Iteration 67 (D67-11): explicit read-only calendar query scope.
        # These values are caller declarations; the Feed never derives a
        # trading day from the symbol or from wall-clock weekdays, and an
        # absent scope yields an explicit unavailable result. ``calendar_route``
        # falls back only to the Store's explicit symbol route or its single
        # configured route.
        ("calendar_route", None),
        ("calendar_venue", None),
        ("calendar_kind", None),
        ("calendar_product", None),
        ("calendar_contract", None),
        ("replay_market_tick_port", None),
        ("historical_bars", None),
        ("live_bars", None),
        # Explicit cohort mode keeps saved source events raw until the cohort
        # validates them. Ordinary feeds retain their historical tolerant
        # normalization path.
        ("cohort_source_mode", False),
        # Optional SDK-resolved factor source binding. Kept out of ordinary
        # imports and behavior unless the caller explicitly supplies it.
        ("market_factor_source_binding", None),
        # Adapter-authored origin claim; cohort matching does not prove exchange completeness.
        ("cohort_source_origin", None),
        ("backfill_start", True),
        ("dispatch_ticks", True),
        ("dispatch_orderbooks", True),
        ("dispatch_bars", True),
        # Iteration 75: optional mode profile for the same strategy class on
        # live Direct/Gateway feeds.  None keeps the established behavior.
        # "tick" suppresses bar-driven strategy steps (no minute clock);
        # "mix" keeps completed-bar steps.  The profile never grants write
        # permission or substitutes missing source capabilities.
        ("event_profile", None),
        ("orderbook_as_ticks", False),
        ("market_channels", None),
        ("orderbook_depth", None),
        ("bar_watermark_ms", 500),
        ("event_time_max_age", 2.0),
        ("receive_time_max_age", 2.0),
        # Opt-in (default off): allow a Gateway market feed whose latest tick
        # carries a stale event time (e.g. SimNow 7x24 replay) to still qualify
        # for dispatch. Only the event-age freshness bound is dropped; clock
        # binding, session validity and expiry still gate the qualification.
        ("allow_stale_market_feed", False),
        ("gateway_clock_verification", None),
        # D62-38: consecutive real-time ticks whose exchange time went
        # backwards before the feed degrades; fewer are dropped and counted.
        ("event_time_regression_limit", 3),
        # Iteration 62 decision 2 (2026-11-06): a closed bar whose only defects
        # are volume accounting (VOLUME_INCOMPLETE, VOLUME_BASELINE,
        # VOLUME_DISCONTINUITY, ORDERING_VOLUME_GAP) enters the data lines
        # ("lines", default) or is only sent to notify_bar ("notify_only").
        # Its BarEvent keeps complete=False and the flags either way; the line
        # bar's quality is readable through line_bar_quality().
        ("incomplete_volume_bars", "lines"),
        # D62-38 decision 3 (user 2026-11-06): opt-in strict volume continuity
        # per strategy/feed. When True, volume-accounting defects
        # (VOLUME_INCOMPLETE, VOLUME_DISCONTINUITY and a VOLUME_BASELINE tick)
        # block like data defects again, as before D62-38: the feed degrades
        # and the tick is not tradable. Default False (bar-only flags).
        ("strict_volume_continuity", False),
        ("price_tick", None),
        ("clock", None),
        # Optional bounded per-bucket quote capture for the strict options
        # adapters: each prepared tick inside a bucket is frozen (with its
        # stamped provenance) onto the sealed bar event's ``quote_events`` so
        # examples can build minute quote windows without inventing them.
        # Default off; overflow drops the oldest record and flags the bucket.
        ("closed_bar_quote_capture", False),
        ("closed_bar_quote_limit", 240),
        # A caller-owned, calibrated provider invoked at the synchronous
        # strategy-dispatch boundary for SDK-qualified market ticks. It must
        # return MarketCohortNow in the event's exact monotonic clock domain.
        # There is deliberately no process-clock fallback here.
        ("market_decision_now_provider", None),
        # A caller-owned adapter from a Feed-owned, immutable closed BarEvent
        # to the public BarEvidence hand-off.  The Feed only attaches a
        # successfully validated object; it never invents a clock mapping or
        # candidate scope from process-local state.
        ("closed_bar_evidence_provider", None),
    )

    def __init__(self, *args, **kwargs):
        """Initialize the feed, normalize inputs, and prepare internal state.

        The constructor performs three pieces of work:

        1. Resolves the :class:`BtApiStore` instance and the data provider
           tag from the parsed parameters and stashes them on the instance
           for quick access during :meth:`start` / :meth:`_load`.
        2. Normalizes the optional pre-supplied ``historical_bars`` and
           ``live_bars`` parameters into :class:`collections.deque`
           instances so that :meth:`_load` can ``popleft`` from them in O(1).
        3. Initializes the runtime flags that govern backfill behavior
           (``_history_backfilled``) and bar aggregation
           (``_bar_builder``).

        Args:
            *args: Positional arguments forwarded to the
                :class:`backtrader.feed.DataBase` constructor. Typically
                this is just the ``dataname`` (symbol/contract identifier).
            **kwargs: Parameter overrides. Any key matching a name in
                :attr:`params` overrides the corresponding default; unknown
                keys are forwarded to the base class unchanged.
        """
        super().__init__(*args, **kwargs)
        profile = self.p.event_profile
        if profile not in (None, "tick", "mix"):
            raise ValueError("event_profile must be None, 'tick' or 'mix'")
        self._event_profile = profile
        regression_limit = self.p.event_time_regression_limit
        if type(regression_limit) is not int or regression_limit < 1:
            raise ValueError("event_time_regression_limit must be an int >= 1")
        self._event_time_regression_limit = regression_limit
        self._event_time_regression_run = 0
        incomplete_volume_bars = self.p.incomplete_volume_bars
        if type(incomplete_volume_bars) is not str or incomplete_volume_bars not in (
            _INCOMPLETE_VOLUME_BAR_MODES
        ):
            raise ValueError("incomplete_volume_bars must be 'lines' or 'notify_only'")
        self._incomplete_volume_bars = incomplete_volume_bars
        if type(self.p.strict_volume_continuity) is not bool:
            raise ValueError("strict_volume_continuity must be a bool")
        self._strict_volume_continuity = self.p.strict_volume_continuity
        self._line_bar_quality = None
        if self.p.closed_bar_evidence_provider is not None and not callable(
            self.p.closed_bar_evidence_provider
        ):
            raise ValueError("closed_bar_evidence_provider must be callable")
        self.store = self.p.store
        self.provider = self.p.provider
        self._calendar_scope = {
            "route": self.p.calendar_route,
            "venue": self.p.calendar_venue,
            "kind": self.p.calendar_kind,
            "product": self.p.calendar_product,
            "contract": self.p.calendar_contract,
        }
        for name, value in self._calendar_scope.items():
            if value is not None and (
                type(value) is not str or not value or value != value.strip()
            ):
                raise ValueError(f"calendar_{name} must be non-empty trimmed text or None")
        self._calendar_lock = threading.Lock()
        self._calendar_binding = _FeedCalendarBinding()
        self._replay_tick_adapter = None
        replay_port = self.p.replay_market_tick_port
        if replay_port is not None or self.provider == "local_replay":
            if replay_port is None or self.provider != "local_replay" or self.store is not None:
                raise ValueError("local_replay requires replay_market_tick_port and store=None")
            if (
                self.p.cohort_source_mode is True
                or self.p.market_factor_source_binding is not None
                or self.p.closed_bar_evidence_provider is not None
                or self.p.market_decision_now_provider is not None
                or bool(self.p.closed_bar_quote_capture)
                or bool(self.p.orderbook_as_ticks)
            ):
                raise ValueError("replay market input cannot use live-only feed bindings")
            if self.p.backfill_start is not False:
                raise ValueError("replay market input requires backfill_start=False")
            for name, rows in (
                ("historical_bars", self.p.historical_bars),
                ("live_bars", self.p.live_bars),
            ):
                if rows is not None and (
                    type(rows) not in (tuple, list, collections.deque) or rows
                ):
                    raise ValueError(f"replay market input rejects preloaded {name}")
            from .replay_market_adapter import ReplayMarketTickAdapter

            self._replay_tick_adapter = ReplayMarketTickAdapter(replay_port, self._dataname)
        history_source = self.p.historical_bars
        live_source = self.p.live_bars
        if history_source is None:
            history_source = ()
        if live_source is None:
            live_source = ()
        cohort_source_mode = self.p.cohort_source_mode
        if type(cohort_source_mode) is not bool:
            raise ValueError("cohort_source_mode must be an exact bool")
        source_binding = self.p.market_factor_source_binding
        if source_binding is None:
            self._market_factor_source_binding = None
            self._market_factor_source_projector = None
            self._market_factor_source_error_type = None
        else:
            # Import only for this explicit live-source mode so a normal
            # BtApiFeed import remains compatible with Python 3.8 and does
            # not load the futures-session implementation.
            from .market_factor_source import (
                MarketFactorSourceBinding,
                MarketFactorSourceError,
                project_market_factor_tick,
            )

            if not isinstance(source_binding, MarketFactorSourceBinding):
                raise ValueError("market_factor_source_binding has an unsupported type")
            if not cohort_source_mode:
                raise ValueError("market factor source binding requires cohort_source_mode=True")
            self._market_factor_source_binding = source_binding
            self._market_factor_source_projector = project_market_factor_tick
            self._market_factor_source_error_type = MarketFactorSourceError
        self._market_factor_source_last_cursor_sequence = 0
        if cohort_source_mode:
            if type(history_source) is not tuple or type(live_source) is not tuple:
                raise ValueError("cohort_source_mode requires immutable tuple bar sources")
            if self.p.backfill_start:
                raise ValueError(
                    "cohort_source_mode requires backfill_start=False and explicit source tuples"
                )
        # Keep the caller's raw event objects available for the opt-in cohort
        # path without materializing an arbitrary iterator. Cohort mode accepts
        # replayable finite sequences here; live stores remain polled directly.
        self._cohort_history_source = (
            history_source if isinstance(history_source, (tuple, list)) else None
        )
        self._cohort_live_source = live_source if isinstance(live_source, (tuple, list)) else None
        self._live_bar_cohort = None
        self._cohort_clock = None
        self._cohort_history_iter = None
        self._cohort_live_iter = None
        self._cohort_history_exhausted = False
        self._cohort_live_exhausted = False
        self._cohort_history_lookahead = _COHORT_MISSING
        self._cohort_live_lookahead = _COHORT_MISSING
        self._cohort_store_lookahead = _COHORT_MISSING
        self._cohort_completed_lookahead = _COHORT_MISSING
        self._cohort_slot_index_by_close = {}
        self._cohort_last_delivered_slot_index = -1
        self._cohort_armed_envelope = None
        self._cohort_staged_delivery = None
        self._cohort_delivery_failed = False
        self._cohort_stream_health_baseline = None
        if cohort_source_mode:
            # The sealed cohort owns the strict validation boundary. Preserve
            # exact raw tuples and leave the legacy normalized queues empty so
            # malformed numbers cannot be silently coerced before capture.
            self._history = collections.deque()
            self._live = collections.deque()
        else:
            self._history = collections.deque(
                _normalize_bar_with_finality(bar) for bar in history_source
            )
            self._live = collections.deque(_normalize_bar_with_finality(bar) for bar in live_source)
        self._live_notified = False
        self._bar_builder = None
        self._bar_builders = collections.OrderedDict()
        self._initial_volume_baseline_scope = None
        self._initial_volume_baseline_start = None
        self._bar_quality_overrides = collections.defaultdict(set)
        self._max_event_timestamp = None
        self._last_ingest_monotonic_ns = None
        self._replay_started = False
        self._last_closed_bucket_end = None
        self._last_connection_generation = None
        self._last_market_scope = None
        self._highest_market_scope = None
        self._last_published_bar = None
        self._bar_integrity = {
            "duplicates": 0,
            "late": 0,
            "revisions_refused": 0,
            "unfinished": 0,
            "unknown_finality": 0,
        }
        self._bar_sequence = 0
        # Per-feed opaque marker proves that a strategy callback received the
        # sealed event from this exact Feed instance, rather than a caller
        # constructing a look-alike object around a BarEvidence value.
        self._closed_bar_evidence_dispatch_token = object()
        # This short-lived identity binding is populated immediately before
        # synchronous strategy dispatch and cleared immediately afterward.
        # It prevents a callback hook from retaining the event marker while
        # replacing the immutable evidence object with a different one.
        self._sealed_closed_bar_evidence_by_event_id = {}
        self._tick_consumer_claimed = False
        self._history_backfilled = bool(self._cohort_history_source) or bool(self._history)
        self._continuity_degraded = False
        self._stream_recovery_reader = None
        self._session_active = False
        # (last admitted real-time tick's MarketTickQualification or None,
        #  ingestion error code seen after it or None). Replaced as one
        # immutable tuple so a reader on another thread sees a whole pair.
        self._tick_trade_state = (None, None)
        self._tick_ingest_errors = collections.Counter()

    @property
    def live_bar_cohort(self):
        """Return the exact cohort installed by Cerebro for this feed, if any."""
        return self._live_bar_cohort

    def _gateway_market_enabled_for_store(self, store):
        """The Gateway feed path uses its own SDK subscription, not Store polling."""
        return (
            store is self.store
            and getattr(store, "_gateway_strategy_config", None) is not None
            and self._replay_tick_adapter is None
        )

    def start(self):
        """Start the feed, register it, and backfill if configured."""
        if self.p.orderbook_as_ticks and self._timeframe != TimeFrame.Ticks:
            raise ValueError("orderbook_as_ticks requires timeframe=TimeFrame.Ticks")
        if self._tick_aggregation_configured():
            # Reject an unsupported tick aggregation before starting a Store
            # or installing any external market-data subscription.
            self._validate_tick_bucket_config()
        new_session = not self._session_active
        if new_session:
            self._live_notified = False
            self._continuity_degraded = False
            self._tick_trade_state = (None, None)
        # D62-38 point 7: the Store's reason why its tick channel delivers
        # nothing (absent on stores without an SDK market stream).
        self._stream_recovery_reader = getattr(self.store, "tick_stream_recovery_reason", None)
        claimed_this_start = False
        try:
            super().start()
            if self.p.cohort_source_mode and self._live_bar_cohort is None:
                raise ValueError("cohort_source_mode requires Cerebro live cohort activation")

            if self._replay_tick_adapter is not None:
                if self.store is not None or getattr(self, "_store", None) is not None:
                    raise ValueError("replay feed cannot bind a Store")
                if self._history or self._live or self.p.backfill_start:
                    raise ValueError("replay feed cannot mix Store or preloaded bar sources")
                self._replay_tick_adapter.start()
                self._replay_started = True
                self._session_active = True
                return

            if self.store is None:
                self.store = getattr(self, "_store", None)

            if self.p.cohort_source_mode:
                self._validate_cohort_store_raw_mode(self.store)

            if self.store is None:
                self._session_active = True
                return

            self.store.start(data=self)
            if self._gateway_market_enabled_for_store(self.store):
                if (
                    self.p.backfill_start
                    or self._history
                    or self._live
                    or self.p.cohort_source_mode
                    or self.p.orderbook_as_ticks
                ):
                    raise ValueError("GATEWAY_MARKET_FEED_CONFIGURATION_UNSUPPORTED")
                from .gateway_market_adapter import GatewayMarketAdapter

                adapter = GatewayMarketAdapter(
                    self.store,
                    self._dataname,
                    self,
                    clock_verification=self.p.gateway_clock_verification,
                )
                self._gateway_market_adapter = adapter
                try:
                    adapter.start()
                except BaseException:
                    adapter.close()
                    self.__dict__.pop("_gateway_market_adapter", None)
                    raise
                self._stream_recovery_reader = adapter.recovery_reason
                if adapter.recovery_reason():
                    self.put_notification(self.DELAYED, stale_reason=adapter.recovery_reason())
                    self._continuity_degraded = True
                self._session_active = True
                return
            if self._live_bar_cohort is not None:
                try:
                    baseline = self._read_cohort_stream_health()
                except Exception:
                    self._freeze_cohort_source(
                        "store_stream_health_invalid",
                        "cohort Store stream health is invalid at startup",
                    )
                if baseline is not None and (
                    baseline[1] not in (None, 0) or baseline[2] not in (None, 0) or baseline[3]
                ):
                    self._freeze_cohort_source(
                        "store_stream_degraded_before_cohort_start",
                        "cohort Store stream was already degraded at startup",
                    )
                self._cohort_stream_health_baseline = baseline
            self.store.register(self)

            service_read_only = bool(getattr(self.store, "_service_read_only", False))
            if service_read_only:
                # Establish the bounded live cursor before history so bars
                # published during backfill can be replayed and deduplicated.
                self.store.subscribe(
                    self._dataname,
                    channels=self.p.market_channels,
                    orderbook_depth=self.p.orderbook_depth,
                )

            if self.p.backfill_start and not self._history and not self._history_backfilled:
                if service_read_only:
                    bars = self.store.fetch_history(
                        self._dataname,
                        timeframe=self._timeframe,
                        compression=self._compression,
                    )
                    if self._live_bar_cohort is not None:
                        self._cohort_history_iter = iter(bars)
                        self._cohort_history_exhausted = False
                    else:
                        self._history.extend(bars)
                    self._history_backfilled = True
                else:
                    try:
                        bars = self.store.fetch_history(
                            self._dataname,
                            timeframe=self._timeframe,
                            compression=self._compression,
                        )
                        if self._live_bar_cohort is not None:
                            self._cohort_history_iter = iter(bars)
                            self._cohort_history_exhausted = False
                        else:
                            self._history.extend(bars)
                        self._history_backfilled = True
                    except Exception as e:
                        _safe_log("warning", "btapifeed:312 fallback on Exception")
                        _safe_log("debug", "Failed to backfill history: %s", e)

            if not service_read_only:
                if self._uses_sdk_market_streams():
                    self.store.subscribe(
                        self._dataname,
                        channels=self.p.market_channels,
                        orderbook_depth=self.p.orderbook_depth,
                    )
                    claim = getattr(self.store, "claim_tick_consumer", None)
                    supports_ticks = getattr(self.store, "supports_live_ticks", None)
                    if (
                        callable(claim)
                        and callable(supports_ticks)
                        and supports_ticks(self._dataname)
                        and not self._tick_consumer_claimed
                    ):
                        claim(self._dataname, self)
                        self._tick_consumer_claimed = True
                        claimed_this_start = True
                else:
                    claim = getattr(self.store, "claim_tick_consumer", None)
                    if (
                        callable(claim)
                        and not self.p.orderbook_as_ticks
                        and not self._tick_consumer_claimed
                    ):
                        claim(self._dataname, self)
                        self._tick_consumer_claimed = True
                        claimed_this_start = True
                    self.store.subscribe(
                        self._dataname,
                        channels=self.p.market_channels,
                        orderbook_depth=self.p.orderbook_depth,
                    )
            self._session_active = True
        except Exception:
            _safe_log("error", "btapifeed:326 exception before re-raise (Exception)")
            if claimed_this_start and self.store is not None:
                release = getattr(self.store, "release_tick_consumer", None)
                if callable(release):
                    release(self._dataname, self)
                self._tick_consumer_claimed = False
            if new_session:
                self._session_active = False
            raise

    def stop(self):
        """Stop the feed."""
        try:
            super().stop()
        finally:
            gateway_adapter = self.__dict__.get("_gateway_market_adapter")
            if self._tick_consumer_claimed and self.store is not None:
                release = getattr(self.store, "release_tick_consumer", None)
                if callable(release):
                    release(self._dataname, self)
            # A live partial bucket is not a completed market bar.  Clear it
            # during teardown without dispatching a synthetic notify_bar after
            # Cerebro has already stopped the strategy.
            self._bar_builders.clear()
            self._bar_builder = None
            self._bar_quality_overrides.clear()
            self._max_event_timestamp = None
            self._last_ingest_monotonic_ns = None
            self._last_closed_bucket_end = None
            self._last_connection_generation = None
            self._initial_volume_baseline_scope = None
            self._initial_volume_baseline_start = None
            self._last_market_scope = None
            self._highest_market_scope = None
            self._event_time_regression_run = 0
            self._tick_consumer_claimed = False
            self._session_active = False
            self._tick_trade_state = (None, None)
            self._gateway_last_data_event = None
            if self._replay_started:
                self._replay_tick_adapter.close()
                self._replay_started = False
            if gateway_adapter is not None:
                gateway_adapter.close()
                self.__dict__.pop("_gateway_market_adapter", None)

    def islive(self) -> bool:
        """Return whether this feed has a configured live data source."""
        if self._replay_tick_adapter is not None:
            # Cerebro must poll this finite source, but replay never emits a
            # LIVE readiness notification or a live market-clock assertion.
            return True
        if self._live_bar_cohort is not None:
            return True
        dataname = getattr(self, "_dataname", None)

        if self._live:
            return True

        store = self.store or getattr(self, "_store", None)
        if store is None:
            return bool(self.p.live_bars)

        # Cerebro queries islive before Store.start. A public BtApi event
        # source is live without the legacy supports_live_* duck protocol.
        if getattr(store, "_sdk_mode", False):
            return True

        has_pending_live_bar = getattr(store, "has_pending_live_bar", None)
        if (
            dataname is not None
            and callable(has_pending_live_bar)
            and has_pending_live_bar(dataname)
        ):
            return True

        api = getattr(store, "_api", None)
        if api is not None and dataname is not None:
            api_live = self._api_indicates_live(api, dataname)
            if api_live is not None:
                return api_live

        if getattr(store, "_api_cls", None) is not None:
            return True

        if api is None:
            return True

        return False

    @staticmethod
    def _api_indicates_live(api, dataname):
        """Whether the store API reports a live source for ``dataname``.

        Returns True/False when the API gives a definitive answer, or None when
        it has no opinion (caller falls through to other heuristics). Extracted
        from islive() to flatten the repeated supports_live_* probes.
        """
        for capability in (
            "supports_live_streaming",
            "supports_live_ticks",
            "supports_live_orderbook",
        ):
            if hasattr(api, capability):
                try:
                    if bool(getattr(api, capability)(dataname)):
                        return True
                except Exception as e:
                    _safe_log("warning", "btapifeed:411 fallback on Exception")
                    _safe_log("debug", "%s check failed: %s", capability, e)

        live_ticks = getattr(api, "live_ticks", None)
        if live_ticks is not None:
            return dataname in live_ticks

        live_orderbooks = getattr(api, "live_orderbooks", None)
        if live_orderbooks is not None:
            return dataname in live_orderbooks

        live_bars = getattr(api, "live", None)
        if live_bars is not None:
            return dataname in live_bars

        return None

    def haslivedata(self) -> bool:
        """Return whether a completed live bar is immediately available.

        Pending raw ticks/orderbooks are realtime traffic, but they do not
        advance the strategy clock until they aggregate into a completed bar.
        Treating them as live data here makes Cerebro skip qcheck and spin while
        repeatedly draining ticks that produce no bar.
        """
        if self._live_bar_cohort is not None:
            return False
        if self._live:
            return True

        store = self.store or getattr(self, "_store", None)
        if store is None:
            return False

        has_pending_live_bar = getattr(store, "has_pending_live_bar", None)
        return (
            bool(has_pending_live_bar(self._dataname)) if callable(has_pending_live_bar) else False
        )

    def _load_history(self) -> bool:
        """Load the next publishable historical bar, if any."""
        while self._history:
            if self._publish_bar(self._history.popleft()):
                return True
        return False

    # -- published-bar integrity (iteration 60, acceptance report P1-6) -------
    #
    # Provider bars are closed intervals (Base ``MarketBar``) whose identity is
    # the feed plus the bar's open time. Once a bar is published to the line
    # buffers it is never rewritten: a later bar with an earlier time is late,
    # one with the same time and identical OHLCV is a duplicate (for example
    # the history/live overlap), and one with the same time but different
    # values is a refused revision. All three are dropped, counted and logged;
    # Tick-timeframe feeds (many events per timestamp) are not checked.

    # -- _feed_health logic moved to _feed_health.py (plan-B, iter 77 G3a); thin shells:

    def bar_integrity_counts(self):
        """Counts of dropped bars, including unknown and unfinished finality."""
        return _feed_health.bar_integrity_counts(self)

    def tick_ingest_error_counts(self):
        """Counts of real-time SDK ticks dropped per finite ingestion error code.

        ``OUT_OF_ORDER_EVENT_TIME`` counts ticks dropped because their exchange
        time went backwards (D62-38).
        """
        return _feed_health.tick_ingest_error_counts(self)

    def _record_tick_ingest_error(self, event, code):
        """Drop one SDK tick that cannot enter data lines (D62-27).

        The tick is never projected with a substituted time. The feed stays
        non-tradable until a later tick is admitted; the drop is counted,
        closed in Store accounting, and logged through the throttled logger
        (full message once per code, repeats summarized).
        """
        return _feed_health._record_tick_ingest_error(self, event, code)

    def _drop_regressed_tick(self, tick):
        """Drop one real-time tick whose exchange time went backwards (D62-38).

        Counted under ``OUT_OF_ORDER_EVENT_TIME`` in
        :meth:`tick_ingest_error_counts`, closed in Store accounting and logged
        through the throttled logger. It is not dispatched, does not enter a
        bar, does not move the event-time watermark and does not replace the
        last admitted tick's trade qualification.
        """
        return _feed_health._drop_regressed_tick(self, tick)

    @staticmethod
    def _bar_health_failure(bar):
        """Return a finite reason when a bar carries invalid continuity evidence."""
        return _feed_health._bar_health_failure(bar)

    def _live_store_health_failure(self):
        """Read optional Store readiness without breaking legacy Store adapters."""
        return _feed_health._live_store_health_failure(self)

    def _mark_stream_unhealthy(self, reason):
        """Project a finite Store/bar failure through the existing status path."""
        return _feed_health._mark_stream_unhealthy(self, reason)

    def _recover_live_bar_continuity(self, bar):
        """Restore a delayed Feed only after an accepted bar attests recovery."""
        return _feed_health._recover_live_bar_continuity(self, bar)

    def _mark_live_bar_dropped(self, bar, reason, *, preserve_current_health=False):
        """Optionally close Store accounting for one refused live bar."""
        return _feed_health._mark_live_bar_dropped(
            self, bar, reason, preserve_current_health=preserve_current_health
        )

    def _record_line_bar_quality(self, bar, line_time, source):
        """Remember the quality of the bar about to be written to the lines."""
        return _feed_health._record_line_bar_quality(self, bar, line_time, source)

    def line_bar_quality(self):
        """Quality of the bar now at ``[0]`` on this feed's lines (iteration 62).

        Returns a :class:`FeedLineBarQuality`, or ``None`` when no bar was
        published by this feed or the lines no longer hold the bar it
        published last. A bar that entered the lines with incomplete volume
        (``incomplete_volume_bars="lines"``) has ``complete=False``,
        ``volume_complete=False`` and its volume flags in ``quality_flags``;
        the same facts are on its BarEvent in ``notify_bar``.
        """
        return _feed_health.line_bar_quality(self)

    def valuation_mark(self, max_age=None):
        """Price on this feed's lines for strategy valuation (iteration 60, 60.11-A5/F6).

        Returns ``(price: Decimal, as_of_utc: datetime, source: str)``.
        ``as_of_utc`` is the provider/exchange event time the price belongs
        to: a bar's close time, or a tick's own event time. Eligible only
        when the value on the lines is the one this feed itself published
        from an accepted source (:attr:`valuation_mark_sources`), its price
        is finite and positive, and ``now - as_of_utc`` (``now`` from this
        feed's injected ``clock`` param, the wall clock otherwise) is neither
        negative beyond ``receive_time_max_age`` nor greater than the
        tighter of :attr:`valuation_mark_max_age` and ``max_age`` seconds.
        Otherwise raises ``ValueError`` whose ``code`` attribute is a finite
        reason; never guesses.
        """
        return _feed_health.valuation_mark(self, max_age)

    def _mark_event_dropped(self, event_data, reason):
        """Close Store conservation accounting for an undispatched feed event."""
        return _feed_health._mark_event_dropped(self, event_data, reason)

    def _handle_event_health(self, event_data):
        """Emit feed status transitions and tell callers whether data is unsafe."""
        return _feed_health._handle_event_health(self, event_data)

    def _note_stream_recovery(self):
        """Leave LIVE while the Store's tick channel is in recovery (D62-38 point 7).

        A disconnected source delivers no tick, so no tick can degrade this
        feed: SimNow 2026-11-07 showed a feed staying LIVE through a front
        disconnect. When a poll returns nothing and the Store reports its
        channel in recovery (e.g. a lost CTP source being replaced), the feed
        turns DELAYED; the next healthy tick of the resynced channel makes it
        LIVE again (see ``_handle_event_health``). Called only while LIVE.
        """
        return _feed_health._note_stream_recovery(self)

    def _log_degraded(self, event_data, continuity, stale):
        """Log at a LIVE -> DELAYED transition why the feed left LIVE.

        The DELAYED status alone does not say whether the provider's continuity,
        a stale clock or this feed's own data checks stopped it; e.g. every
        price off the configured ``price_tick`` grid (a contract configured
        with the wrong tick) keeps a feed DELAYED with no order ever tried.
        Throttled per feed: repeated transitions of a flapping source within
        the throttle window are summarized, not logged one by one.
        """
        return _feed_health._log_degraded(self, event_data, continuity, stale)

    def _warn_delayed(self, cause, stale_reason, flags):
        """One throttled DELAYED line per feed: cause, reason, quality flags, tick."""
        return _feed_health._warn_delayed(self, cause, stale_reason, flags)

    def get_logging_health(self):
        """Return the number of feed log-sink failures observed in this process."""
        return _feed_health.get_logging_health(self)

    def historical_warmup_active(self):
        """Whether historical bars are still being replayed (D62-15a).

        True while backfilled historical bars are still queued for delivery to
        the strategy.  A live feed that is merely quiet (closed market, no
        ticks) is not warming up.
        """
        return bool(self._history)

    # -- read-only trading-calendar projection (iteration 67, D67-11) ---------
    #
    # One Feed keeps one per-process binding to a published calendar version
    # for an explicit trading day. Reads go only through the owning Store's
    # read-only ``trading_calendar_query()``; the Feed never writes the
    # calendar store and never runs updater or scheduler code. A newer day
    # re-reads CURRENT once; a failed re-read retains the previous version and
    # reports STALE. Nothing here binds a strategy, authenticates a source or
    # authorizes trading.

    # -- _calendar_methods logic moved to _calendar_methods.py (plan-B, iter 77 G3a); thin shells:

    def _calendar_query_scope(self, overrides):
        """Resolve one exact query scope without deriving it from the symbol."""
        return _calendar_methods._calendar_query_scope(self, overrides)

    def _calendar_query(self, scope, trading_day):
        """Query one exact trading day; failures become finite reason codes."""
        return _calendar_methods._calendar_query(self, scope, trading_day)

    @staticmethod
    def _calendar_binding_from(scope, trading_day, result):
        """Capture one Store-validated COMPLETE result as an immutable binding."""
        return _calendar_methods._calendar_binding_from(scope, trading_day, result)

    def trading_calendar_binding(self):
        """Return this Feed's current calendar binding without any I/O.

        The value is a :class:`FeedTradingCalendarState`: ``UNBOUND`` before
        the first read, ``BOUND`` after a COMPLETE read, ``STALE`` while a
        previous published version is retained after a failed re-read, and
        ``UNAVAILABLE`` when none could be read. A Gateway result is a prior
        observation, reported as STALE until the next explicit query. This
        accessor performs no I/O or source authentication.
        """
        return _calendar_methods.trading_calendar_binding(self)

    def refresh_trading_calendar(
        self,
        trading_day=None,
        *,
        route=None,
        venue=None,
        kind=None,
        product=None,
        contract=None,
        force=False,
    ):
        """Re-read CURRENT when the qualified trading day advances (D67-05 B).

        ``trading_day`` is an exact ``datetime.date`` and must be supplied by
        the caller (for example from a provider/BT qualified day switch). It is
        never derived from the wall clock or weekday rules. A call for the
        bound day does not re-read unless ``force=True``; a call for an earlier
        day is refused as ``TRADING_DAY_REGRESSION`` so the binding never
        rewinds silently. When the day advances, one Store query reads
        CURRENT; COMPLETE replaces the binding, while failure keeps the
        previous version and reports ``STALE`` with the bounded failure code.
        Gateway instead makes a bounded SDK query on each explicit call; it
        does not reuse local cached windows or fall back to local CURRENT.
        Scope keywords default to the Feed's ``calendar_*`` parameters. The
        method is read-only: it does not write the calendar store or start an
        updater.
        """
        return _calendar_methods.refresh_trading_calendar(
            self,
            trading_day,
            route=route,
            venue=venue,
            kind=kind,
            product=product,
            contract=contract,
            force=force,
        )

    def trading_session(
        self,
        at=None,
        *,
        trading_day=None,
        route=None,
        venue=None,
        kind=None,
        product=None,
        contract=None,
    ):
        """Return this Feed's neutral read-only session projection (D67-11).

        ``trading_day`` is an exact ``datetime.date``. ``at`` may be a
        timezone-aware ``datetime`` (phase/active lookup inside that day's
        windows) or a ``date`` (equivalent to ``trading_day``); leaving both
        unset uses the Feed's bound trading day. A ``datetime`` never derives
        the trading day: overnight windows belong to their published trading
        day, so the day must be bound or supplied. With an explicit day that
        differs from the binding, the day-advance rule above re-reads CURRENT.

        Returns a :class:`FeedTradingSession`. ``COMPLETE`` describes the
        window query; empty windows or an instant outside the returned windows
        do not establish a closed session. A missing or unavailable calendar
        yields ``UNKNOWN`` with no fabricated default session or weekday guess.
        """
        return _calendar_methods.trading_session(
            self,
            at,
            trading_day=trading_day,
            route=route,
            venue=venue,
            kind=kind,
            product=product,
            contract=contract,
        )

    def _gateway_calendar_windows(self, scope, start_utc, end_utc):
        """Project a single SDK-validated fixed-view range without re-querying days."""
        return _calendar_methods._gateway_calendar_windows(self, scope, start_utc, end_utc)

    def trading_windows(
        self,
        start,
        end,
        *,
        route=None,
        venue=None,
        kind=None,
        product=None,
        contract=None,
        simulation_closure=None,
        range_policy=None,
    ):
        """Return published windows intersecting ``[start, end)`` in UTC (D67-11).

        ``start``/``end`` are timezone-aware datetimes; the range is half-open
        and converted to UTC. Direct reads query bounded ``Asia/Shanghai``
        local dates; Gateway uses one bounded RPC against a fixed view and its
        declared simulation policy. Windows keep their original half-open
        boundaries and are returned only when they intersect the range.

        Returns a :class:`FeedTradingWindows`: direct range reads require an
        explicit ``simulation_closure`` and ``range_policy`` for COMPLETE;
        these are unverified simulation declarations, not venue authority.
        Without them a direct read is ``PARTIAL`` with ``gaps``;
        ``STALE`` for an explicitly stale Gateway view, and ``UNKNOWN`` for
        an unanswered Gateway day or unavailable calendar. A concurrent version
        change across days discards the whole read as
        ``CONFIGURATION_CHANGED`` instead of mixing versions. Gateway makes one
        SDK call with a five-second total timeout and never reuses local cached
        windows. The policy is a deployment declaration, not source proof. This
        read-only method never changes the Feed's day binding.
        """
        return _calendar_methods.trading_windows(
            self,
            start,
            end,
            route=route,
            venue=venue,
            kind=kind,
            product=product,
            contract=contract,
            simulation_closure=simulation_closure,
            range_policy=range_policy,
        )

    def instrument_status_observation(self, *, timeout_seconds=5.0):
        """Read only this active Gateway binding; the result grants no trading authority.

        Before a Gateway subscription is bound, or after it is cleared, there
        is no exact instrument to put in the SDK result and ValueError is raised.
        An existing binding that becomes invalid returns SDK UNAVAILABLE.
        """
        return _calendar_methods.instrument_status_observation(
            self, timeout_seconds=timeout_seconds
        )

    def gateway_trade_qualification(self, *, expected_store, expected_instrument):
        """Qualify only the Gateway Feed bound to this Store and instrument."""
        return _feed_health.gateway_trade_qualification(
            self, expected_store=expected_store, expected_instrument=expected_instrument
        )

    def trade_qualification(self, now_monotonic_ns=None):
        """Whether this feed's data may back a live order now (D62-21/27/28).

        Separate from LIVE status (D62-15b) and computed afresh on every call:
        a quiet market makes the last tick expire. ``now_monotonic_ns``
        defaults to this feed's monotonic clock (the ``clock`` param when
        injected, otherwise ``time.monotonic_ns()``); it must be in the same
        monotonic domain as the ticks' ``received_monotonic_ns``. Never raises
        for an unusable input: it is reported as a finite reason.

        Returns:
            FeedTradeQualification: ``ok`` and the finite failure ``reasons``.
        """
        return _feed_health.trade_qualification(self, now_monotonic_ns)

    def _gateway_clock_trade_qualification(self, adapter, now_monotonic_ns):
        return _feed_health._gateway_clock_trade_qualification(self, adapter, now_monotonic_ns)

    def _publish_bar(self, bar, *, live_source=False) -> bool:
        return _feed_health._publish_bar(self, bar, live_source=live_source)

    #: Upper bound in seconds on how old the close of the current bar may be
    #: for :meth:`valuation_mark`; ``None`` means one bar period plus
    #: ``receive_time_max_age``. A caller may only tighten it.
    valuation_mark_max_age = None

    #: Line sources :meth:`valuation_mark` accepts: a provider bar that the
    #: provider declared final (``bar_final=True``), a bar this feed closed
    #: from typed, quality-checked ticks by the event-time watermark, and,
    #: on a Tick timeframe, one typed tick whose own source and quality made
    #: it bar-eligible. Replayed bars and anything built from legacy
    #: (untyped) ticks are never a live mark.
    valuation_mark_sources = frozenset({"provider_bar", "local_aggregation", "market_tick"})

    def _now_wall_ns(self):
        return _feed_health._now_wall_ns(feed=self)

    def _drop_bar(self, kind) -> bool:
        self._bar_integrity[kind] += 1
        _safe_log("warning", "btapifeed: dropped %s bar for %s", kind, self._dataname)
        return False

    def _load(self) -> bool:
        """Load the next historical or live bar."""
        if self._live_bar_cohort is not None:
            # Only Cerebro may arm the exact envelope after every member has
            # passed preflight.  In particular, do not consume a side queue or
            # sleep from this path while another cohort member is pending.
            return self._load_live_bar_cohort_envelope()

        if self._history and self._load_history():
            return True

        # Preserve the causal pair between a completed bar callback and the
        # matching data-line advance.  Do not consume newer ticks while an
        # already completed bar is waiting for Strategy.next().
        while self._live:
            if self._publish_bar(self._live.popleft(), live_source=True):
                self._mark_live()
                return True

        if self.p.orderbook_as_ticks and not self._uses_sdk_market_streams():
            if self._load_orderbook_tick():
                return True
            if self._qcheck > 0:
                _time.sleep(self._qcheck)
            return None

        drained_ticks = self._drain_live_ticks()
        drained_orderbooks = self._drain_live_orderbooks()
        self._flush_ready_bars(reason="load")
        # If this turn already produced a line bar, deliver it before an EOF
        # watermark is allowed to close the following bucket.
        source_exhausted = False if self._live else self._handle_source_exhaustion()

        if self._live:
            bar = self._live.popleft()
        elif self.store is not None and self.__dict__.get("_gateway_market_adapter") is None:
            bar = self.store.poll_live(self._dataname)
        else:
            bar = None

        if bar is None:
            if source_exhausted and not self._bar_builders:
                return False
            store_failure = self._live_store_health_failure()
            if store_failure is not None:
                self._mark_stream_unhealthy(store_failure)
            if drained_ticks or drained_orderbooks:
                self._mark_live()
            if self._qcheck > 0:
                _time.sleep(self._qcheck)
            elif (
                self.__dict__.get("_gateway_market_adapter") is not None
                and not drained_ticks
                and not drained_orderbooks
            ):
                # No ``qcheck`` was configured and the Gateway had nothing
                # for this feed. Without a pause the live loop asks the SDK
                # owner thread again at once, thousands of times per second:
                # the 007_ctp Gateway example kept one core busy and starved
                # its own SDK threads (SimNow 2026-11-10).
                _time.sleep(_GATEWAY_IDLE_POLL_SECONDS)
            return None

        if self._publish_bar(bar, live_source=True):
            self._mark_live()
            return True
        return None

    def _check(self, forcedata=None):
        """Drain live ticks while waiting for the next completed bar."""
        if self._live_bar_cohort is not None:
            # The cohort runner owns bounded collection and the one shared
            # wait.  Feed._check must not consume events or sleep per member.
            return
        super()._check(forcedata=forcedata)
        if self.p.orderbook_as_ticks and not self._uses_sdk_market_streams():
            return  # _load must establish the feed clock before the callback.
        if self._live:
            return  # _load must pair the queued callback with its line bar.
        # The historical Tick-timeframe check path drains every available tick.
        stop_after_queued_bar = self._timeframe != TimeFrame.Ticks
        drained_ticks = self._drain_live_ticks(stop_after_queued_bar=stop_after_queued_bar)
        drained_orderbooks = self._drain_live_orderbooks()
        self._flush_ready_bars(reason="idle")
        self._handle_source_exhaustion()
        if not self._history and (drained_ticks or drained_orderbooks):
            self._mark_live()

    # -- _feed_ticks logic moved to _feed_ticks.py (plan-B, iter 77 G3a); thin shells:

    def _load_orderbook_tick(self):
        """Load one snapshot per turn so neither another venue nor the broker starves."""
        return _feed_ticks._load_orderbook_tick(self)

    def _uses_sdk_market_streams(self) -> bool:
        """Read the Store's explicit stream-mode contract without API probing."""
        return _feed_ticks._uses_sdk_market_streams(self)

    def _tick_aggregation_configured(self) -> bool:
        """Whether this feed configuration can deliver ticks for bar building."""
        return _feed_ticks._tick_aggregation_configured(self)

    def _load_bar(self, bar) -> bool:
        """Write a normalized bar into line buffers."""
        return _feed_ticks._load_bar(self, bar)

    def _drain_live_ticks(
        self,
        limit=None,
        *,
        stop_after_queued_bar=True,
        deadline_ns=None,
        quote_only=False,
    ):
        """Drain available ticks subject to the caller's count and bar bounds.

        Normal load and cohort collection stop after the next queued bar so
        its callback stays paired with the matching line turn.  The legacy
        Tick-timeframe ``_check`` path may opt out of that queued-bar stop.
        Completed aggregate bars still end a drain on every path.  The private
        quote-only mode is reserved for a bounded, already-armed cohort
        winddown: it uses the same source validation and tick dispatch but
        never mutates or closes a bar builder.  Its integer return is the
        number of source ticks consumed; the ordinary path keeps its historic
        boolean return contract.
        """
        return _feed_ticks._drain_live_ticks(
            self,
            limit,
            stop_after_queued_bar=stop_after_queued_bar,
            deadline_ns=deadline_ns,
            quote_only=quote_only,
        )

    def _record_initial_volume_baseline(self, tick):
        """Handle the bucket of a healthy volume-baseline tick (delta 0, incomplete).

        Such a tick (first after subscribe, reconnect or a trading-day change,
        or a volume reset) carries no volume of its own, so its bucket was only
        partially observed. An ordinary feed builds that bucket and marks it
        ``VOLUME_BASELINE`` (iteration 62 decision 2: it then follows
        ``incomplete_volume_bars``). The live bar cohort keeps skipping the
        first such bucket of a scope (cold start).
        """
        return _feed_ticks._record_initial_volume_baseline(self, tick)

    def _cohort_drain_winddown_quotes(self, *, limit, deadline_ns):
        """Consume a bounded source-backed quote prefix without bar work."""
        return _feed_ticks._cohort_drain_winddown_quotes(self, limit=limit, deadline_ns=deadline_ns)

    def _validate_raw_cohort_tick_price(self, tick):
        """Reject an invalid neutral quote before tolerant line conversion."""
        return _feed_ticks._validate_raw_cohort_tick_price(self, tick)

    def _handle_source_exhaustion(self):
        """Finalize an explicitly finite source and report natural EOF.

        Live transports do not expose this contract and therefore continue to
        return ``None`` while idle.  Deterministic replay sources may declare
        both exhaustion and their final event-time watermark.  A missing or
        insufficient watermark invalidates any residual bucket rather than
        promoting a partial bar to executable data.
        """
        return _feed_ticks._handle_source_exhaustion(self)

    def _drain_live_orderbooks(self, limit=None, *, deadline_ns=None):
        return _feed_ticks._drain_live_orderbooks(self, limit, deadline_ns=deadline_ns)

    def _ingest_tick(self, tick):
        """Update the current bar builder from a live tick."""
        return _feed_ticks._ingest_tick(self, tick)

    def _new_bar_builder(self, bucket_start, tick, price, volume, openinterest):
        """Create the mutable state for an in-progress aggregated bar."""
        return _feed_ticks._new_bar_builder(self, bucket_start, tick, price, volume, openinterest)

    def _capture_quote(self, builder, tick):
        """Freeze one prepared tick into the bucket's bounded quote window."""
        return _feed_ticks._capture_quote(self, builder, tick)

    def _evidence_symbol(self):
        """Return the display identity used by legacy bars and quote evidence.

        ``dataname`` remains the provider subscription key.  Cerebro's
        explicit feed name is preserved for ordinary display and quote-window
        records when present.  Cohort bars use the exact source route instead.
        """
        return _feed_ticks._evidence_symbol(self)

    def _completed_bar_symbol(self):
        """Use the exact provider route for cohort bars, display name otherwise."""
        return _feed_ticks._completed_bar_symbol(self)

    def _quote_capture_mapping(self, tick):
        """Project the tick with this Feed's configured display identity."""
        return _feed_ticks._quote_capture_mapping(self, tick)

    def _attach_closed_bar_evidence(self, bar_event):
        """Attach only a scope-consistent caller-produced BarEvidence object.

        The adapter receives a detached snapshot after the Feed has frozen
        its closed-bar metadata but before the channel callback.  Validation
        remains against the Feed-owned event, so a provider cannot mutate its
        input and make a forged result appear scope-consistent.  The hand-off
        stays narrow: unlike a strategy it cannot reconstruct evidence from
        mutable line buffers, and unlike the Feed it cannot invent a clock
        mapping or candidate identity.
        """
        return _feed_ticks._attach_closed_bar_evidence(self, bar_event)

    def _has_sealed_closed_bar_evidence(self, bar_event, evidence):
        """Return whether this exact event/evidence pair is still in dispatch."""
        return _feed_ticks._has_sealed_closed_bar_evidence(self, bar_event, evidence)

    def _enqueue_bar_event(self, bar_event, bar_datetime, *, deliver_lines=True, bar_source=None):
        """Queue a completed bar for both notify_bar and line delivery.

        ``bar_source`` names where the line value came from, for
        :meth:`valuation_mark`; by default it is derived from the event:
        replayed bars are ``replay``, local bars built from any legacy
        (untyped) tick are ``local_aggregation_legacy``, otherwise
        ``local_aggregation``.
        """
        return _feed_ticks._enqueue_bar_event(
            self, bar_event, bar_datetime, deliver_lines=deliver_lines, bar_source=bar_source
        )

    def _now_monotonic_ns(self):
        return _feed_ticks._now_monotonic_ns(self)

    def _event_time_watermark(self):
        return _feed_ticks._event_time_watermark(self)

    def _cached_price_tick(self):
        return _feed_ticks._cached_price_tick(self)

    @staticmethod
    def _on_price_grid(value, price_tick):
        return _feed_ticks._on_price_grid(value, price_tick)

    def _add_bar_quality_override(self, bucket_start, *flags):
        """Retain blocking evidence only while its bucket can still be built."""
        return _feed_ticks._add_bar_quality_override(self, bucket_start, *flags)

    def _prune_bar_quality_overrides(self, watermark=None):
        """Discard override-only buckets after their watermark can no longer admit data."""
        return _feed_ticks._prune_bar_quality_overrides(self, watermark)

    def _prepare_tick(self, tick, *, quote_only=False):
        """Normalize one tick's schema, quality, ordering and volume semantics."""
        return _feed_ticks._prepare_tick(self, tick, quote_only=quote_only)

    def _flush_ready_bars(self, *, reason, force_invalid=False):
        """Close trade-backed buckets once the event-time watermark has passed."""
        return _feed_ticks._flush_ready_bars(self, reason=reason, force_invalid=force_invalid)

    def _validate_tick_bucket_config(self):
        """Reject tick aggregation periods without a defined bucket model."""
        return _feed_ticks._validate_tick_bucket_config(self)

    @staticmethod
    def _floor_tick_bucket_boundary(dt_value, interval_seconds):
        """Floor a timestamp to an interval anchored at the Unix epoch."""
        return _feed_ticks._floor_tick_bucket_boundary(dt_value, interval_seconds)

    def _get_bucket_start(self, dt_value):
        """Floor a tick timestamp to its UTC-epoch aggregation interval.

        Daily compression represents fixed 24-hour UTC intervals anchored at
        the Unix epoch. It does not represent an exchange trading-session day.
        Naive timestamps are interpreted as UTC. Provider-supplied bars use
        their own timestamps and are not bucketed through this method.
        """
        return _feed_ticks._get_bucket_start(self, dt_value)

    def _get_bucket_end(self, bucket_start):
        """Return the exclusive right edge for a feed bucket."""
        return _feed_ticks._get_bucket_end(self, bucket_start)

    def _get_tick_bucket_end(self, bucket_start):
        """Return the UTC elapsed-time edge for a supported tick bucket."""
        return _feed_ticks._get_tick_bucket_end(self, bucket_start)

    def _dispatch_event(self, channel_type, priority, event_data):
        """Dispatch a tick/bar event into Cerebro's channel callback surface."""
        env = getattr(self, "_env", None)
        if env is None or not hasattr(env, "dispatch_channel_event"):
            self._mark_event_dropped(event_data, "strategy_dispatch_unavailable")
            return False

        if channel_type == "tick":
            self._attach_market_decision_now(event_data)

        event_timestamp = _tick_timestamp(event_data)
        if (
            getattr(event_data, "execution_eligible", None) is False
            and getattr(event_data, "event_time_utc", None) is None
        ):
            event_timestamp = None
        event = Event(
            timestamp=event_timestamp,
            priority=priority,
            channel_type=channel_type,
            channel_name=self._dataname,
            data=event_data,
        )
        # Only feed-origin events carry this private reference. Channel queues
        # already drive the matching broker in their own event loop.
        event._source_feed = (
            None if getattr(event_data, "execution_eligible", None) is False else self
        )
        sealed_evidence = (
            getattr(event_data, "closed_bar_evidence", None) if channel_type == "bar" else None
        )
        if sealed_evidence is not None:
            self._sealed_closed_bar_evidence_by_event_id[id(event_data)] = sealed_evidence
        try:
            env.dispatch_channel_event(event)
        except Exception:
            _safe_log("error", "btapifeed:1390 exception before re-raise (Exception)")
            self._mark_event_dropped(event_data, "strategy_dispatch_failed")
            raise
        finally:
            # Native callbacks are synchronous.  Do not retain evidence
            # identity after their dispatch window has closed.
            self._sealed_closed_bar_evidence_by_event_id.pop(id(event_data), None)
        if self.store is not None and hasattr(self.store, "mark_strategy_delivered"):
            self.store.mark_strategy_delivered(event_data)
        return True

    def _attach_market_decision_now(self, tick):
        """Attach caller-owned decision-boundary time to a qualified SDK tick.

        Parent receipt time is useful evidence but cannot measure time spent
        in the Store/Feed path.  A live caller must explicitly provide a
        calibrated same-domain provider; raw tick fields never supply this
        boundary.  Replay code can provide its own deterministic evidence
        without involving this Feed.
        """
        return _feed_health._attach_market_decision_now(self, tick)

    def _mark_live(self):
        """Emit the LIVE status exactly once when real-time traffic begins."""
        if self._replay_tick_adapter is not None or self._continuity_degraded:
            return
        if not self._live_notified:
            self.put_notification(self.LIVE)
            self._live_notified = True
