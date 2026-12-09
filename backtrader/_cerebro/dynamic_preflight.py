"""Effective-mode preflight validation and configuration containers (Iteration 52)."""

from __future__ import annotations

import io
from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional, Sequence, Tuple

from ..errors import (
    DynamicModeConfigurationError,
    MissingMasterClockError,
    UnsupportedAnalyzerError,
)
from ..feeds.catalog import InstrumentCatalog
from ..feeds.dynamic_types import InstrumentMetadata, RetirementPolicy, SettlementEvent

_UNSUPPORTED_DYNAMIC_ANALYZER_NAMES = frozenset(
    {
        "PositionsValue",
        "Leverage",
        "GrossLeverage",
        "PyFolio",
        "Transactions",
    }
)

_UNSUPPORTED_DYNAMIC_OBSERVER_NAMES = frozenset(
    {
        "BuySell",
        "Trades",
        "DataTrades",
    }
)


@dataclass(frozen=True, slots=True)
class DynamicUniverseConfig:
    """Declarative configuration registered via Cerebro.add_dynamic_universe()."""

    catalog: InstrumentCatalog
    feed_factory: Callable[[InstrumentMetadata], Any]
    retirement_policy: RetirementPolicy
    fixed_window_budget: int = 64
    settlement_events: Tuple[SettlementEvent, ...] = ()

    def __post_init__(self) -> None:
        if self.catalog is None:
            raise ValueError("catalog cannot be None")
        if not isinstance(self.catalog, InstrumentCatalog):
            object.__setattr__(self, "catalog", InstrumentCatalog(self.catalog))
        if not callable(self.feed_factory):
            raise TypeError("feed_factory must be callable")
        if not isinstance(self.retirement_policy, RetirementPolicy):
            raise TypeError("retirement_policy must be a RetirementPolicy instance")
        if (
            isinstance(self.fixed_window_budget, bool)
            or not isinstance(self.fixed_window_budget, int)
            or self.fixed_window_budget < 1
        ):
            raise ValueError("fixed_window_budget must be a positive integer")
        events = tuple(self.settlement_events)
        if any(not isinstance(ev, SettlementEvent) for ev in events):
            raise TypeError("settlement_events must contain SettlementEvent instances")
        object.__setattr__(self, "settlement_events", events)


def merge_and_snapshot_run_kwargs(cerebro: Any, kwargs: Dict[str, Any]) -> Dict[str, Any]:
    """Snapshot current Cerebro params and apply per-run kwargs overrides.

    Restoring via :func:`restore_run_kwargs_snapshot` in a ``finally`` block
    ensures ``cerebro.run(**kwargs)`` overrides never leak into subsequent
    ``cerebro.run()`` invocations on the same Cerebro instance.
    """
    pkeys = set(cerebro.params._getkeys())  # pylint: disable=protected-access
    snapshot: Dict[str, Any] = {}
    for key, val in kwargs.items():
        if key in pkeys:
            snapshot[key] = getattr(cerebro.params, key)
            setattr(cerebro.params, key, val)
    return snapshot


def restore_run_kwargs_snapshot(cerebro: Any, snapshot: Dict[str, Any]) -> None:
    """Restore Cerebro params modified by a single run(**kwargs) call."""
    for key, val in snapshot.items():
        setattr(cerebro.params, key, val)


def _class_hierarchy_names(cls_or_obj: Any) -> Tuple[str, ...]:
    cls = cls_or_obj if isinstance(cls_or_obj, type) else type(cls_or_obj)
    return tuple(base.__name__ for base in getattr(cls, "__mro__", (cls,)))


def _is_memory_sink(obj: Any) -> bool:
    if obj is None:
        return False
    if isinstance(obj, (io.StringIO, io.BytesIO)):
        return True
    names = _class_hierarchy_names(obj)
    return any(name in {"MemorySink", "CsvSink"} for name in names)


def validate_effective_run_config(  # pylint: disable=too-many-branches,protected-access
    cerebro: Any,
) -> None:
    """Validate effective Cerebro parameters after merging run(**kwargs).

    Implements the Iteration 52 §3.2 fail-closed capability matrix:
    - Evaluates *effective* runtime flags rather than raw constructor defaults
      (e.g., default ``optdatas=True, optreturn=True, broker_coo=True`` passes
      when ``_dooptimize=False`` and ``cheat_on_open=False``).
    - Runs *before* ``if not self.datas: return []`` so missing fixed master
      clocks fail loudly with :class:`MissingMasterClockError`.
    """
    from ..brokers.bbroker import BackBroker
    from ..strategy import SignalStrategy

    dynamic_cfg: Optional[DynamicUniverseConfig] = getattr(
        cerebro, "_dynamic_universe_config", None
    )
    history_policy = getattr(cerebro, "_history_policy", None)
    dynamic_enabled = dynamic_cfg is not None
    archive_enabled = history_policy is not None

    if not dynamic_enabled and not archive_enabled:
        return

    if dynamic_enabled and not archive_enabled:
        raise DynamicModeConfigurationError(
            "Dynamic Data mode requires cerebro.configure_history_policy(...) before run()"
        )

    # 1. Fixed master clock check (must execute before empty self.datas early return)
    if not cerebro.datas:
        raise MissingMasterClockError(
            "Dynamic Data / history archive mode requires at least 1 fixed master-clock Data feed"
        )

    # 2. runonce / preload / oldsync effective check
    if bool(cerebro.p.runonce) or bool(cerebro.p.preload) or bool(cerebro.p.oldsync):
        raise DynamicModeConfigurationError(
            "Effective runonce, preload, and oldsync must all be False "
            f"(got runonce={cerebro.p.runonce!r}, preload={cerebro.p.preload!r}, "
            f"oldsync={cerebro.p.oldsync!r})"
        )

    # 3. exactbars effective check
    raw_exactbars = cerebro.p.exactbars
    if dynamic_enabled:
        if raw_exactbars is False or int(raw_exactbars) < 1:
            raise DynamicModeConfigurationError(
                f"Dynamic Data mode requires effective exactbars >= 1, got {raw_exactbars!r}"
            )
    else:
        if raw_exactbars is not False and int(raw_exactbars) < 0:
            raise DynamicModeConfigurationError(
                "History archive mode does not support plotting-oriented negative exactbars "
                f"(got {raw_exactbars!r})"
            )

    # 4. Strategy count, actual optimization (_dooptimize), and SignalStrategy
    if bool(getattr(cerebro, "_dooptimize", False)):
        raise DynamicModeConfigurationError(
            "Optimization mode (optstrategy / _dooptimize=True) is not supported"
        )
    if bool(getattr(cerebro, "signals", None)):
        raise DynamicModeConfigurationError("Signal definitions (add_signal) are not supported")
    if len(cerebro.strats) > 1:
        raise DynamicModeConfigurationError(
            f"Only a single Strategy is supported, got {len(cerebro.strats)} strategies"
        )
    if len(cerebro.strats) == 1:
        strat_group = cerebro.strats[0]
        if not isinstance(strat_group, list) or len(strat_group) != 1:
            raise DynamicModeConfigurationError(
                "Optimization iterator strategy groups are not supported"
            )
        strat_cls = strat_group[0][0]
        if isinstance(strat_cls, type) and issubclass(strat_cls, SignalStrategy):
            raise DynamicModeConfigurationError("SignalStrategy is not supported")

    # 5. Broker & mutually exclusive live/cohort/event/history channels
    broker = cerebro._broker
    if not isinstance(broker, BackBroker) or getattr(broker, "store", None) is not None:
        raise DynamicModeConfigurationError(
            f"Only offline BackBroker is supported, got {type(broker).__name__}"
        )
    if (
        bool(cerebro.p.live)
        or bool(getattr(cerebro, "_dolive", False))
        or any(bool(d.islive()) for d in cerebro.datas)
    ):
        raise DynamicModeConfigurationError("Live trading mode is not supported")
    if getattr(cerebro, "_live_bar_cohort", None) is not None:
        raise DynamicModeConfigurationError("live_bar_cohort is not supported")
    has_event_feeds = getattr(cerebro, "_has_event_feeds", None)
    if callable(has_event_feeds) and bool(has_event_feeds()):
        raise DynamicModeConfigurationError("Event-pull feeds are not supported")
    if (
        bool(getattr(cerebro, "_ohistory", None))
        or getattr(cerebro, "_fhistory", None) is not None
        or bool(getattr(broker, "_userhist", None))
        or bool(getattr(broker, "_fundhist", None))
    ):
        raise DynamicModeConfigurationError(
            "add_order_history / set_fund_history are not supported"
        )

    comminfo_map: Dict[Any, Any] = getattr(broker, "comminfo", {}) or {}
    if any(bool(getattr(ci, "_requires_shortcash", False)) for ci in comminfo_map.values() if ci):
        if broker.get_param("shortcash") is not True:
            raise DynamicModeConfigurationError(
                "BacktestOptionCommInfo requires BackBroker(shortcash=True)"
            )

    # 6. Cheat-on-open / Cheat-on-close / cheat timers / quicknotify / objcache
    effective_coo = bool(cerebro.p.cheat_on_open) or bool(broker.get_param("coo"))
    effective_coc = bool(broker.get_param("coc"))
    if effective_coo or effective_coc:
        raise DynamicModeConfigurationError(
            "Effective cheat_on_open / broker coo / broker coc are not supported"
        )
    if any(
        bool(getattr(getattr(t, "params", None), "cheat", False))
        for t in getattr(cerebro, "_pretimers", ())
    ):
        raise DynamicModeConfigurationError(
            "Cheat timers (add_timer(..., cheat=True)) are not supported"
        )
    if bool(cerebro.p.quicknotify):
        raise DynamicModeConfigurationError("quicknotify=True is not supported")
    if bool(cerebro.p.objcache):
        raise DynamicModeConfigurationError("objcache=True is not supported")

    # 7. Replay / resample check on fixed feeds (dynamic feeds are checked upon creation)
    if not dynamic_enabled:
        if bool(getattr(cerebro, "_doreplay", False)) or any(
            bool(getattr(d, "replaying", 0)) for d in cerebro.datas
        ):
            raise DynamicModeConfigurationError("Data replay is not supported with history archive")
    else:
        if bool(getattr(cerebro, "_doreplay", False)) or any(
            bool(getattr(d, "replaying", 0)) or bool(getattr(d, "resampling", 0))
            for d in cerebro.datas
        ):
            raise DynamicModeConfigurationError(
                "Replay / resample feeds are not supported in Dynamic Data mode"
            )

    # 8. Writer check
    if dynamic_enabled:
        if bool(cerebro.p.writer) or bool(cerebro.writers):
            raise DynamicModeConfigurationError(
                "writer=True and addwriter() are not supported in Dynamic Data mode"
            )
    else:
        for wrcls, wrargs, wrkwargs in getattr(cerebro, "writers", ()):
            if _is_memory_sink(wrcls):
                raise DynamicModeConfigurationError(
                    "In-memory writers (CsvSink / MemorySink) are not supported"
                )
            out_target = wrkwargs.get("out") if isinstance(wrkwargs, dict) else None
            if out_target is None and wrargs:
                out_target = wrargs[0]
            if _is_memory_sink(out_target):
                raise DynamicModeConfigurationError(
                    "Unbounded in-memory stream writers (StringIO / MemorySink) are not supported"
                )

    # 9. stdstats & Observers
    if dynamic_enabled and bool(cerebro.p.stdstats):
        raise UnsupportedAnalyzerError(
            "stdstats=True automatically attaches unadapted BuySell/Trades observers onto fixed "
            "datas; pass stdstats=False (and optionally addobserver(bt.observers.Broker))"
        )

    observers_cfg: Sequence[Tuple[bool, Any, Tuple[Any, ...], Dict[str, Any]]] = getattr(
        cerebro, "observers", ()
    )
    for multi, obscls, _obsargs, obskwargs in observers_cfg:
        obs_names = set(_class_hierarchy_names(obscls))
        obs_label = getattr(obscls, "__name__", obscls)
        if dynamic_enabled:
            if multi:
                raise UnsupportedAnalyzerError(
                    f"addobservermulti ({obs_label}) is not supported in Dynamic Data mode"
                )
            if obs_names & _UNSUPPORTED_DYNAMIC_OBSERVER_NAMES:
                raise UnsupportedAnalyzerError(
                    f"Observer {obs_label} only tracks fixed self.datas and is "
                    "rejected in Dynamic Data mode"
                )
        if "TradeLogger" in obs_names:
            max_bytes = obskwargs.get("max_file_bytes", 0) if isinstance(obskwargs, dict) else 0
            if not isinstance(max_bytes, int) or max_bytes <= 0:
                raise UnsupportedAnalyzerError(
                    "TradeLogger requires explicit max_file_bytes > 0 under bounded history policy"
                )
            if dynamic_enabled:
                log_bars = obskwargs.get("log_bars", True)
                log_positions = obskwargs.get("log_positions", True)
                if log_bars is not False or log_positions is not False:
                    raise UnsupportedAnalyzerError(
                        "TradeLogger in Dynamic Data mode requires "
                        "log_bars=False and log_positions=False"
                    )

    # 10. Analyzers
    if dynamic_enabled:
        for ancls, _anargs, _ankwargs in getattr(cerebro, "analyzers", ()):
            an_names = set(_class_hierarchy_names(ancls))
            if an_names & _UNSUPPORTED_DYNAMIC_ANALYZER_NAMES or any(
                "Factor" in name or "Alpha101" in name for name in an_names
            ):
                raise UnsupportedAnalyzerError(
                    f"Wide-table / fixed-datas Analyzer {getattr(ancls, '__name__', ancls)} "
                    "is not supported in Dynamic Data mode"
                )
