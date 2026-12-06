"""Neutral market quote cohort validation contracts."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any


class MarketCohortReason(StrEnum):
    OK = "OK"
    STALE_QUOTE = "STALE_QUOTE"
    MISSING_LEG = "MISSING_LEG"
    CROSSED_BOOK = "CROSSED_BOOK"


@dataclass(frozen=True, slots=True)
class MarketCohortNow:
    observed_at_utc: datetime
    monotonic_ns: int


@dataclass(frozen=True, slots=True)
class MarketCohortPolicy:
    max_age_ms: int = 5000


@dataclass(frozen=True, slots=True)
class MarketCohortLeg:
    symbol: str
    route: str


@dataclass(frozen=True, slots=True)
class MarketQuoteEvidence:
    symbol: str
    bid: Decimal
    ask: Decimal
    observed_at_utc: datetime


@dataclass(frozen=True, slots=True)
class MarketQuoteValidation:
    valid: bool
    reason: MarketCohortReason
    evidence: MarketQuoteEvidence | None = None


@dataclass(frozen=True, slots=True)
class MarketQuoteCohort:
    legs: tuple[MarketQuoteEvidence, ...]


@dataclass(frozen=True, slots=True)
class MarketCohortResult:
    valid: bool
    reason: MarketCohortReason
    cohort: MarketQuoteCohort | None = None


def validate_market_quote(
    evidence: MarketQuoteEvidence, *, now: MarketCohortNow, policy: MarketCohortPolicy
) -> MarketQuoteValidation:
    if evidence.bid <= 0 or evidence.ask <= 0 or evidence.bid > evidence.ask:
        return MarketQuoteValidation(False, MarketCohortReason.CROSSED_BOOK, evidence)
    age_ms = (now.observed_at_utc - evidence.observed_at_utc).total_seconds() * 1000.0
    if age_ms > policy.max_age_ms or age_ms < -1000.0:
        return MarketQuoteValidation(False, MarketCohortReason.STALE_QUOTE, evidence)
    return MarketQuoteValidation(True, MarketCohortReason.OK, evidence)


class MarketQuoteCohortValidator:
    def __init__(self, legs: tuple[MarketCohortLeg, ...], policy: MarketCohortPolicy) -> None:
        self.legs = legs
        self.policy = policy

    def validate(
        self, quotes: dict[str, MarketQuoteEvidence], *, now: MarketCohortNow
    ) -> MarketCohortResult:
        items: list[MarketQuoteEvidence] = []
        for leg in self.legs:
            ev = quotes.get(leg.symbol)
            if ev is None:
                return MarketCohortResult(False, MarketCohortReason.MISSING_LEG)
            res = validate_market_quote(ev, now=now, policy=self.policy)
            if not res.valid:
                return MarketCohortResult(False, res.reason)
            items.append(ev)
        return MarketCohortResult(True, MarketCohortReason.OK, MarketQuoteCohort(tuple(items)))


__all__ = [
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
]
