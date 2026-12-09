"""Frozen types, contracts, option calibration ledger, and benchmark budgets (Iteration 52)."""

from __future__ import annotations

import datetime
import enum
import math
from dataclasses import dataclass
from typing import Callable, Optional, Sequence, Tuple, Union

from ..utils import date2num

TimestampInput = Union[datetime.datetime, datetime.date, float, int]


def coerce_timestamp_num(value: TimestampInput, field_name: str = "timestamp") -> float:
    """Convert a datetime/date or positive matplotlib float ordinal into a finite float."""
    if isinstance(value, bool):
        raise TypeError(f"{field_name} cannot be bool")
    if isinstance(value, datetime.datetime):
        if value.tzinfo is not None and value.utcoffset() is not None:
            value = value.astimezone(datetime.timezone.utc).replace(tzinfo=None)
        result = float(date2num(value))
    elif isinstance(value, datetime.date):
        dt = datetime.datetime.combine(value, datetime.time.min)
        result = float(date2num(dt))
    elif isinstance(value, (int, float)):
        result = float(value)
    else:
        raise TypeError(f"{field_name} must be datetime, date, or numeric ordinal")
    if not math.isfinite(result) or result <= 0.0:
        raise ValueError(f"{field_name} must be a positive finite ordinal, got {result!r}")
    return result


def coerce_optional_timestamp_num(
    value: Optional[TimestampInput], field_name: str = "timestamp"
) -> Optional[float]:
    """Convert an optional timestamp input to float ordinal or None."""
    if value is None:
        return None
    return coerce_timestamp_num(value, field_name=field_name)


class InstrumentStatus(str, enum.Enum):
    """Lifecycle states of a managed dynamic instrument."""

    UNKNOWN = "UNKNOWN"
    REGISTERED = "REGISTERED"
    WARMING = "WARMING"
    ACTIVE = "ACTIVE"
    DRAINING = "DRAINING"
    ARCHIVED = "ARCHIVED"
    FAILED = "FAILED"


class AssetClass(str, enum.Enum):
    """Supported instrument asset classes."""

    STOCK = "stock"
    FUTURES = "futures"
    OPTION = "option"
    INDEX = "index"
    OTHER = "other"


class OptionType(str, enum.Enum):
    """Option payoff direction."""

    CALL = "C"
    PUT = "P"


class SourceLayout(str, enum.Enum):
    """Storage layout of a dynamic instrument's market data source."""

    SINGLE_FILE = "single_file"
    SHARD_BYTE_RANGE = "shard_byte_range"
    CUSTOM = "custom"


@dataclass(frozen=True, slots=True)
class SourceLocator:
    """Compact descriptor locating raw bars without opening files or loading arrays."""

    layout: SourceLayout
    path: str
    byte_start: int = 0
    byte_end: int = -1
    has_header: bool = True
    version_sha256: str = ""

    def __post_init__(self) -> None:
        layout = SourceLayout(self.layout)
        object.__setattr__(self, "layout", layout)
        if not isinstance(self.path, str) or not self.path.strip():
            raise ValueError("SourceLocator.path must be a non-empty string")
        if (
            isinstance(self.byte_start, bool)
            or not isinstance(self.byte_start, int)
            or self.byte_start < 0
        ):
            raise ValueError("SourceLocator.byte_start must be a non-negative int")
        if isinstance(self.byte_end, bool) or not isinstance(self.byte_end, int):
            raise ValueError("SourceLocator.byte_end must be an int")
        if layout == SourceLayout.SHARD_BYTE_RANGE and self.byte_end < self.byte_start:
            raise ValueError("SHARD_BYTE_RANGE requires byte_end >= byte_start")


@dataclass(frozen=True, slots=True)
class InstrumentMetadata:
    """Validated metadata row for one instrument registration."""

    instrument_id: str
    symbol: str
    venue: str
    asset_class: Union[AssetClass, str]
    known_at: TimestampInput
    effective_at: TimestampInput
    activation_at: TimestampInput
    order_cutoff_at: Optional[TimestampInput] = None
    last_trade_at: Optional[TimestampInput] = None
    expiry_at: Optional[TimestampInput] = None
    underlying_id: str = ""
    expiry_ym: str = ""
    option_type: Optional[Union[OptionType, str]] = None
    strike: float = 0.0
    multiplier: float = 1.0
    settlement_rule: str = "none"
    timezone: str = "UTC"
    calendar_id: str = ""
    warmup_start_at: Optional[TimestampInput] = None
    commission_template_key: str = ""
    source: Optional[SourceLocator] = None
    input_version_sha256: str = ""

    def __post_init__(self) -> None:  # pylint: disable=too-many-branches
        if not isinstance(self.instrument_id, str) or not self.instrument_id.strip():
            raise ValueError("instrument_id must be a non-empty string")
        if self.instrument_id != self.instrument_id.strip():
            raise ValueError("instrument_id must not contain leading/trailing whitespace")
        try:
            self.instrument_id.encode("ascii")
        except UnicodeEncodeError as exc:
            raise ValueError("instrument_id must be non-empty ASCII") from exc
        if not isinstance(self.symbol, str) or not self.symbol.strip():
            raise ValueError("symbol must be a non-empty string")
        if not isinstance(self.venue, str) or not self.venue.strip():
            raise ValueError("venue must be a non-empty string")

        asset_cls = AssetClass(self.asset_class)
        object.__setattr__(self, "asset_class", asset_cls)

        known_num = coerce_timestamp_num(self.known_at, "known_at")
        effective_num = coerce_timestamp_num(self.effective_at, "effective_at")
        activation_num = coerce_timestamp_num(self.activation_at, "activation_at")
        cutoff_num = coerce_optional_timestamp_num(self.order_cutoff_at, "order_cutoff_at")
        last_trade_num = coerce_optional_timestamp_num(self.last_trade_at, "last_trade_at")
        expiry_num = coerce_optional_timestamp_num(self.expiry_at, "expiry_at")
        warmup_num = coerce_optional_timestamp_num(self.warmup_start_at, "warmup_start_at")

        if known_num > activation_num:
            raise ValueError("known_at cannot exceed activation_at")
        if effective_num > activation_num:
            raise ValueError("effective_at cannot exceed activation_at")
        if warmup_num is not None and warmup_num > activation_num:
            raise ValueError("warmup_start_at cannot exceed activation_at")
        if cutoff_num is not None and cutoff_num < activation_num:
            raise ValueError("order_cutoff_at cannot precede activation_at")
        if last_trade_num is not None:
            if cutoff_num is not None and last_trade_num < cutoff_num:
                raise ValueError("last_trade_at cannot precede order_cutoff_at")
            if last_trade_num < activation_num:
                raise ValueError("last_trade_at cannot precede activation_at")
        if expiry_num is not None and last_trade_num is not None and expiry_num < last_trade_num:
            raise ValueError("expiry_at cannot precede last_trade_at")

        mult = float(self.multiplier)
        if not math.isfinite(mult) or mult <= 0.0:
            raise ValueError("multiplier must be finite and positive")
        strike_val = float(self.strike)
        if not math.isfinite(strike_val) or strike_val < 0.0:
            raise ValueError("strike must be finite and non-negative")

        opt_type: Optional[OptionType]
        if self.option_type is None or self.option_type == "":
            opt_type = None
        else:
            opt_type = OptionType(self.option_type)

        if asset_cls == AssetClass.OPTION:
            if opt_type is None:
                raise ValueError("option instrument requires option_type ('C' or 'P')")
            if not self.underlying_id:
                raise ValueError("option instrument requires underlying_id")
            if not self.expiry_ym:
                raise ValueError("option instrument requires expiry_ym")
            if strike_val <= 0.0:
                raise ValueError("option instrument requires positive strike")

        object.__setattr__(self, "known_at", known_num)
        object.__setattr__(self, "effective_at", effective_num)
        object.__setattr__(self, "activation_at", activation_num)
        object.__setattr__(self, "order_cutoff_at", cutoff_num)
        object.__setattr__(self, "last_trade_at", last_trade_num)
        object.__setattr__(self, "expiry_at", expiry_num)
        object.__setattr__(self, "warmup_start_at", warmup_num)
        object.__setattr__(self, "multiplier", mult)
        object.__setattr__(self, "strike", strike_val)
        object.__setattr__(self, "option_type", opt_type)


@dataclass(frozen=True, slots=True)
class TermsAmendment:
    """Versioned contract terms amendment announced at known_at and active at effective_at."""

    instrument_id: str
    known_at: TimestampInput
    effective_at: TimestampInput
    multiplier: Optional[float] = None
    strike: Optional[float] = None
    order_cutoff_at: Optional[TimestampInput] = None
    last_trade_at: Optional[TimestampInput] = None
    settlement_rule: Optional[str] = None

    def __post_init__(self) -> None:
        if not isinstance(self.instrument_id, str) or not self.instrument_id.strip():
            raise ValueError("instrument_id must be non-empty")
        known_num = coerce_timestamp_num(self.known_at, "known_at")
        effective_num = coerce_timestamp_num(self.effective_at, "effective_at")
        if effective_num < known_num:
            raise ValueError("effective_at cannot precede known_at")
        object.__setattr__(self, "known_at", known_num)
        object.__setattr__(self, "effective_at", effective_num)
        object.__setattr__(
            self,
            "order_cutoff_at",
            coerce_optional_timestamp_num(self.order_cutoff_at, "order_cutoff_at"),
        )
        object.__setattr__(
            self,
            "last_trade_at",
            coerce_optional_timestamp_num(self.last_trade_at, "last_trade_at"),
        )


@dataclass(frozen=True, slots=True)
class SettlementEvent:
    """Explicit expiry cash-settlement event processed at Stage 4c."""

    instrument_id: str
    at: TimestampInput
    underlying_settlement_price: float
    strike: Optional[float] = None
    option_type: Optional[Union[OptionType, str]] = None
    multiplier: Optional[float] = None
    settle_commission_per_contract: float = 0.0
    settlement_id: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.instrument_id, str) or not self.instrument_id.strip():
            raise ValueError("SettlementEvent.instrument_id must be non-empty")
        at_num = coerce_timestamp_num(self.at, "at")
        object.__setattr__(self, "at", at_num)
        comm = float(self.settle_commission_per_contract)
        if not math.isfinite(comm) or comm < 0.0:
            raise ValueError("settle_commission_per_contract must be finite and non-negative")
        object.__setattr__(self, "settle_commission_per_contract", comm)
        if self.option_type is not None and self.option_type != "":
            object.__setattr__(self, "option_type", OptionType(self.option_type))
        if not self.settlement_id:
            object.__setattr__(self, "settlement_id", f"{self.instrument_id}@{at_num:.8f}")


@dataclass(frozen=True, slots=True)
class SettlementOutcome:
    """Immutable accounting summary produced by one Stage 4c SettlementEvent."""

    instrument_id: str
    at: float
    settled_long_size: float
    settled_short_size: float
    payoff_per_unit: float
    gross_cash_delta: float
    settle_commission: float
    net_cash_delta: float
    released_margin: float
    closed_trade_refs: Tuple[int, ...] = ()


@dataclass(frozen=True, slots=True)
class DataLifecycleEvent:
    """Immutable lifecycle transition delivered to Strategy.notify_data_state."""

    run_id: str
    event_seq: int
    instrument_id: str
    from_state: InstrumentStatus
    to_state: InstrumentStatus
    at: float
    reason: str
    settlement: Optional[SettlementOutcome] = None
    never_activated: bool = False


@dataclass(frozen=True, slots=True)
class RetirementPolicy:
    """Governs DRAINING order admission, cutoff cleanup, and pending-drain bounds."""

    allow_reduce_only_in_draining: bool = False
    cutoff_open_order_terminal_status: str = "Expired"
    max_pending_drain: int = 128
    require_zero_position_without_settlement: bool = True
    stale_mark_policy: str = "last_close"

    def __post_init__(self) -> None:
        if self.cutoff_open_order_terminal_status not in ("Expired", "Canceled"):
            raise ValueError("cutoff_open_order_terminal_status must be 'Expired' or 'Canceled'")
        if (
            isinstance(self.max_pending_drain, bool)
            or not isinstance(self.max_pending_drain, int)
            or self.max_pending_drain < 1
        ):
            raise ValueError("max_pending_drain must be a positive integer")
        if self.stale_mark_policy not in ("last_close",):
            raise ValueError("stale_mark_policy must be 'last_close'")


@dataclass(frozen=True, slots=True)
class OptionCalibrationSnapshot:
    """Reference snapshot for the 4-stage backtest cash-settled option calibration."""

    stage: str
    cash: float
    reserved_margin: float
    available_cash: float
    position_size: float
    mark_value: float
    equity: float
    closed_trade_net_pnl: Optional[float] = None


def compute_option_calibration_reference(
    *,
    initial_cash: float = 1000.0,
    short_contracts: int = 1,
    open_premium: float = 3.0,
    mark_premium: float = 3.0,
    multiplier: float = 10.0,
    margin_per_contract: float = 100.0,
    open_commission_per_contract: float = 2.0,
    expiry_intrinsic_per_unit: float = 5.0,
    settle_commission_per_contract: float = 1.0,
) -> Tuple[OptionCalibrationSnapshot, ...]:
    """Compute the frozen 4-stage accounting reference for a short call option.

    Matches Iteration 52 §6.2 canonical calibration:
    initial 1000 -> open short 1 @3 (mult=10, margin=100, comm=2):
      cash=1028, margin=100, available=928, mark=-30, equity=998
    -> expiry intrinsic=5, settle_comm=1:
      payout=51, cash=977, margin=0, available=977, pos=0, net_pnl=-23, equity=977.
    """
    qty = float(abs(short_contracts))
    s0 = OptionCalibrationSnapshot(
        stage="initial",
        cash=float(initial_cash),
        reserved_margin=0.0,
        available_cash=float(initial_cash),
        position_size=0.0,
        mark_value=0.0,
        equity=float(initial_cash),
    )

    open_comm = qty * open_commission_per_contract
    cash_after_open = initial_cash + qty * open_premium * multiplier - open_comm
    reserved = qty * margin_per_contract
    avail_after_open = cash_after_open - reserved
    mark_val_open = -qty * open_premium * multiplier
    s1 = OptionCalibrationSnapshot(
        stage="after_open",
        cash=cash_after_open,
        reserved_margin=reserved,
        available_cash=avail_after_open,
        position_size=-qty,
        mark_value=mark_val_open,
        equity=cash_after_open + mark_val_open,
    )

    mark_val_mtm = -qty * mark_premium * multiplier
    s2 = OptionCalibrationSnapshot(
        stage="mark_to_market",
        cash=cash_after_open,
        reserved_margin=reserved,
        available_cash=avail_after_open,
        position_size=-qty,
        mark_value=mark_val_mtm,
        equity=cash_after_open + mark_val_mtm,
    )

    settle_comm = qty * settle_commission_per_contract
    gross_payout = qty * expiry_intrinsic_per_unit * multiplier
    final_cash = cash_after_open - gross_payout - settle_comm
    gross_pnl = qty * (open_premium - expiry_intrinsic_per_unit) * multiplier
    net_pnl = gross_pnl - open_comm - settle_comm
    s3 = OptionCalibrationSnapshot(
        stage="after_settlement",
        cash=final_cash,
        reserved_margin=0.0,
        available_cash=final_cash,
        position_size=0.0,
        mark_value=0.0,
        equity=final_cash,
        closed_trade_net_pnl=net_pnl,
    )
    return (s0, s1, s2, s3)


@dataclass(frozen=True, slots=True)
class BenchmarkProfileBudget:
    """Frozen timeout, disk, and process-tree RSS budgets for B0-B6 scale runs."""

    profile: str
    timeout_seconds: int
    max_temp_disk_bytes: int
    max_rss_bytes: int = 2 * 1024 * 1024 * 1024


BENCHMARK_PROFILE_BUDGETS: dict[str, BenchmarkProfileBudget] = {
    "B0": BenchmarkProfileBudget(
        profile="B0",
        timeout_seconds=120,
        max_temp_disk_bytes=128 * 1024 * 1024,
    ),
    "B1": BenchmarkProfileBudget(
        profile="B1",
        timeout_seconds=600,
        max_temp_disk_bytes=1024 * 1024 * 1024,
    ),
    "B2": BenchmarkProfileBudget(
        profile="B2",
        timeout_seconds=1800,
        max_temp_disk_bytes=2 * 1024 * 1024 * 1024,
    ),
    "B3": BenchmarkProfileBudget(
        profile="B3",
        timeout_seconds=1800,
        max_temp_disk_bytes=2 * 1024 * 1024 * 1024,
    ),
    "B4": BenchmarkProfileBudget(
        profile="B4",
        timeout_seconds=1800,
        max_temp_disk_bytes=3 * 1024 * 1024 * 1024,
    ),
    "B5": BenchmarkProfileBudget(
        profile="B5",
        timeout_seconds=900,
        max_temp_disk_bytes=1024 * 1024 * 1024,
    ),
    "B6": BenchmarkProfileBudget(
        profile="B6",
        timeout_seconds=600,
        max_temp_disk_bytes=1024 * 1024 * 1024,
    ),
}

FeedFactoryCallable = Callable[[InstrumentMetadata], object]
SettlementEventSequence = Sequence[SettlementEvent]
