"""D67-01 calendar gate shared by the 007_ctp live entries (Iteration 16 L0/L1 native)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

CALENDAR_ROOT_UNCONFIGURED = "calendar_root_unconfigured"
CALENDAR_PACKAGE_SEED_UNSUPPORTED = "calendar_package_seed_unsupported"
CALENDAR_CONFIG_INVALID = "calendar_config_invalid"
GATEWAY_CALENDAR_CONFIG_INVALID = "CALENDAR_CONFIG_INVALID"

_REASONS = {
    CALENDAR_ROOT_UNCONFIGURED: (
        "calendars.root is not configured; configure an explicit root (D67-01); "
        "the live start is refused"
    ),
    CALENDAR_PACKAGE_SEED_UNSUPPORTED: (
        "package_seed is not supported by this entry; configure an external "
        "directory instead (D67-01)"
    ),
    CALENDAR_CONFIG_INVALID: "the calendar configuration is invalid or unusable",
    GATEWAY_CALENDAR_CONFIG_INVALID: "the calendar configuration is invalid or unusable",
}


class CalendarGateRefusal(ValueError):
    """A finite gate refusal; ``code`` and ``reason`` never contain a path."""

    def __init__(self, code: str, reason: str | None = None) -> None:
        if code not in _REASONS:
            raise ValueError("unknown calendar gate code")
        super().__init__(code)
        self.code = code
        self.reason = reason or _REASONS[code]


@dataclass(frozen=True)
class CalendarGateResult:
    kind: str
    code: str | None = None
    reason: str | None = None


def _section(config: object) -> object:
    return config.get("calendars") if isinstance(config, Mapping) else None


def _parse_calendar_root_kind(
    section: object,
    *,
    config_file: Path,
    invalid_code: str,
    allow_package_seed: bool = True,
) -> str:
    if not isinstance(section, Mapping):
        raise CalendarGateRefusal(invalid_code)
    allowed_keys = {"root", "feed_scope"}
    if set(section) - allowed_keys:
        raise CalendarGateRefusal(invalid_code)
    raw_root = section.get("root")
    if raw_root is None:
        return "unconfigured"
    if not isinstance(raw_root, str) or not raw_root.strip() or raw_root != raw_root.strip():
        raise CalendarGateRefusal(invalid_code)
    if raw_root == "package_seed":
        if not allow_package_seed:
            raise CalendarGateRefusal(CALENDAR_PACKAGE_SEED_UNSUPPORTED)
        return "package_seed"
    # Relative paths resolve against config_file.parent; env expansion is forbidden
    if "$" in raw_root or "%" in raw_root:
        raise CalendarGateRefusal(invalid_code)
    _ = (config_file.parent / raw_root) if not Path(raw_root).is_absolute() else Path(raw_root)
    return "directory"


def check_direct_calendar(config, *, config_file, ctp_routes=(), configured_routes=()):
    del ctp_routes, configured_routes
    section = _section(config)
    if section is None:
        return CalendarGateResult(
            "unconfigured", CALENDAR_ROOT_UNCONFIGURED, _REASONS[CALENDAR_ROOT_UNCONFIGURED]
        )
    kind = _parse_calendar_root_kind(
        section,
        config_file=Path(config_file),
        invalid_code=CALENDAR_CONFIG_INVALID,
        allow_package_seed=True,
    )
    if kind == "unconfigured":
        raise CalendarGateRefusal(CALENDAR_ROOT_UNCONFIGURED)
    return CalendarGateResult(kind)


def check_gateway_calendar(config, *, config_file, dry_run):
    section = _section(config)
    if section is None:
        return CalendarGateResult(
            "unconfigured", CALENDAR_ROOT_UNCONFIGURED, _REASONS[CALENDAR_ROOT_UNCONFIGURED]
        )
    kind = _parse_calendar_root_kind(
        section,
        config_file=Path(config_file),
        invalid_code=GATEWAY_CALENDAR_CONFIG_INVALID,
        allow_package_seed=True,
    )
    if kind == "unconfigured":
        if not dry_run:
            raise CalendarGateRefusal(CALENDAR_ROOT_UNCONFIGURED)
        return CalendarGateResult(
            "unconfigured", CALENDAR_ROOT_UNCONFIGURED, _REASONS[CALENDAR_ROOT_UNCONFIGURED]
        )
    return CalendarGateResult(kind if dry_run else "declared")
