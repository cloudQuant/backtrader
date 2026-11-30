"""Shared Broker diagnostics without an additional health-state owner."""

import collections

from ...utils.log_message import get_logger
from ...utils.redaction import redact_diagnostic as _redact_diagnostic

logger = get_logger("backtrader.brokers.btapibroker._broker_projection")
_LOGGING_HEALTH = collections.Counter()


def _safe_log(level, message, *args):
    """Keep a logging-sink failure outside order/position control flow."""
    try:
        getattr(logger, level)(_redact_diagnostic(message), *map(_redact_diagnostic, args))
    except Exception:
        _LOGGING_HEALTH["logging_errors"] += 1
