"""Run a 011_ib_gateway strategy against the L3 Gateway + Risk + Execution + Monitor stack (Iteration 22).

Supports:
- Interactive Brokers US Equities & ETFs (`IB_WEB___STK`, `environment="demo"`);
- Interactive Brokers CME Globex Micro Futures (`IB_WEB___FUT`, `environment="demo"`);
- Interactive Brokers IDEALPRO Spot FX (`IB_WEB___CASH`, `environment="demo"`);
- Multi-route ETF-vs-Futures index basis arbitrage & lead-lag (`IB_WEB___STK` + `IB_WEB___FUT`);
- Tick (`ticks`), 1-minute (`minutes/1`), and 5-minute (`minutes/5`) bar + intrabar `notify_tick` feeds;
- Dedicated workspace isolation (`workspace.id: ib-demo-workspace`).
"""

from __future__ import annotations

import argparse
import contextlib
import copy
import datetime
import json
import math
import os
import re
import sys
import threading
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from importlib.metadata import entry_points
from pathlib import Path
from typing import Any

import yaml

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

_RESOURCE_GROUP = "bt_api_py.gateway_example_resources"
_REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_VALID_UNITS = frozenset({"contracts", "lots", "native", "base"})
_VALID_TIF = frozenset({"GTC", "IOC", "FOK", "GFD", "DAY"})
_VALID_IB_EXCHANGES = frozenset(
    {
        "IB_WEB",
        "SMART",
        "NASDAQ",
        "NYSE",
        "ARCA",
        "CME",
        "COMEX",
        "NYMEX",
        "IDEALPRO",
        "IB_STK",
        "IB_FUT",
        "IB_CASH",
        "IB_OPT",
    }
)


class GatewayExecutionConfigUnsupported(ValueError):
    """A top-level Execution selection cannot be used by this Gateway runner."""


@dataclass(frozen=True, slots=True)
class ParsedInstrumentKey:
    provider: str
    venue: str
    environment: str
    product_type: str
    instrument_id: str
    native_symbol: str


@dataclass(frozen=True, slots=True)
class ParsedSubscription:
    instrument: ParsedInstrumentKey
    channel: str
    require_source_descriptor: bool


@dataclass(frozen=True, slots=True)
class ParsedSecondaryRoute:
    route: str
    account_scope: str
    alias_prefix: str
    symbols: tuple[str, ...]
    contracts: dict[str, dict[str, Any]]


@dataclass(frozen=True, slots=True)
class ParsedGatewayStrategyConfig:
    exchange_name: str
    account_scope: str
    strategy_scope: str
    workspace_id: str
    workspace_name: str
    gateway_rpc_endpoint: str
    gateway_market_endpoint: str | None
    risk_rpc_endpoint: str | None
    execution_rpc_endpoint: str | None
    instruments_by_ref: dict[str, ParsedInstrumentKey]
    subscriptions: dict[str, ParsedSubscription]
    security_profile_refs: tuple[str, ...]
    secondary_routes: tuple[ParsedSecondaryRoute, ...]


def run_id_from_cli(value: str) -> str:
    try:
        return str(uuid.UUID(value))
    except (AttributeError, TypeError, ValueError):
        raise argparse.ArgumentTypeError("run-id must be a UUID") from None


def load_config(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8-sig") as stream:
        value = yaml.safe_load(stream)
    if not isinstance(value, dict):
        raise ValueError("CONFIG_INVALID")
    return value


def _extract_profile_endpoint(
    section: Mapping[str, Any], key_name: str = "rpc_connect"
) -> tuple[str | None, str | None]:
    comm = section.get("client_config", {}).get("communication", {})
    profiles = comm.get("profiles", {}) if isinstance(comm, Mapping) else {}
    if not isinstance(profiles, Mapping):
        return None, None
    for prof in profiles.values():
        if not isinstance(prof, Mapping):
            continue
        endpoints = prof.get("endpoints", {})
        if isinstance(endpoints, Mapping) and isinstance(endpoints.get(key_name), str):
            sec_ref = prof.get("security_profile_ref")
            return str(endpoints[key_name]), (str(sec_ref) if isinstance(sec_ref, str) else None)
    return None, None


def _default_secondary_alias_prefix(primary_route: str, sec_route: str) -> str:
    p_venue = primary_route.split("___", 1)[0].upper()
    s_parts = sec_route.split("___", 1)
    s_venue = s_parts[0].upper()
    s_mkt = s_parts[1].upper() if len(s_parts) > 1 else "SEC"
    return s_venue if s_venue != p_venue else s_mkt


def _parse_secondary_routes(
    raw_sec: Any, *, primary_route: str
) -> tuple[ParsedSecondaryRoute, ...]:
    if raw_sec is None:
        return ()
    if not isinstance(raw_sec, list):
        raise ValueError("SECONDARY_ROUTES_INVALID")
    out: list[ParsedSecondaryRoute] = []
    for item in raw_sec:
        if not isinstance(item, Mapping):
            raise ValueError("SECONDARY_ROUTES_INVALID")
        route = str(item.get("route") or "").strip()
        if "___" not in route:
            raise ValueError("SECONDARY_ROUTE_NAME_INVALID")
        acct = str(item.get("account_scope") or "ib-fut-demo").strip()
        alias_prefix = str(
            item.get("alias_prefix") or _default_secondary_alias_prefix(primary_route, route)
        ).strip().upper()
        if not alias_prefix:
            raise ValueError("SECONDARY_ALIAS_PREFIX_INVALID")
        syms = item.get("symbols")
        contracts = item.get("contracts")
        if (
            not isinstance(syms, list)
            or not syms
            or not isinstance(contracts, Mapping)
            or any(s not in contracts for s in syms)
        ):
            raise ValueError("SECONDARY_ROUTE_CONTRACTS_INVALID")
        parsed_contracts: dict[str, dict[str, Any]] = {}
        for s in syms:
            row = contracts[s]
            if (
                not isinstance(row, Mapping)
                or row.get("quantity_unit") not in _VALID_UNITS
                or row.get("time_in_force") not in _VALID_TIF
                or type(row.get("price_tick")) not in (int, float)
                or float(row["price_tick"]) <= 0
            ):
                raise ValueError("SECONDARY_CONTRACT_RULES_INVALID")
            parsed_contracts[str(s)] = dict(row)
        out.append(
            ParsedSecondaryRoute(
                route=route,
                account_scope=acct,
                alias_prefix=alias_prefix,
                symbols=tuple(str(s) for s in syms),
                contracts=parsed_contracts,
            )
        )
    return tuple(out)


def parse_gateway_strategy_section(
    raw_gs: Any,
    *,
    workspace_cfg: Any,
    raw_secondary_routes: Any,
) -> ParsedGatewayStrategyConfig:
    if not isinstance(raw_gs, Mapping):
        raise ValueError("GATEWAY_STRATEGY_REQUIRED")
    exchange_name = str(raw_gs.get("exchange_name") or "").strip()
    if exchange_name not in {"IB_WEB___STK", "IB_WEB___FUT", "IB_WEB___CASH", "IB_WEB___OPT"}:
        raise ValueError("EXCHANGE_NAME_INVALID")

    if not isinstance(workspace_cfg, Mapping):
        raise ValueError("WORKSPACE_DECLARATION_REQUIRED")
    ws_id = str(workspace_cfg.get("id") or "").strip()
    ws_name = str(workspace_cfg.get("name") or ws_id).strip()
    if not ws_id or ws_id in {
        "runtime-default",
        "okx-demo-workspace",
        "binance-demo-workspace",
        "mt5-demo-workspace",
    }:
        raise ValueError("IB_WORKSPACE_ISOLATION_REQUIRED")

    binding = raw_gs.get("binding")
    if not isinstance(binding, Mapping):
        raise ValueError("BINDING_INVALID")
    account_scope = str(binding.get("account_scope") or "ib-stk-demo").strip()
    strategy_scope = str(binding.get("strategy_scope") or "").strip()

    gw_rpc, gw_sec = _extract_profile_endpoint(raw_gs, "rpc_connect")
    gw_mkt, _ = _extract_profile_endpoint(raw_gs, "market_connect")
    if not gw_rpc:
        raise ValueError("GATEWAY_ENDPOINT_REQUIRED")

    sec_refs: list[str] = []
    if gw_sec:
        sec_refs.append(gw_sec)

    risk_rpc: str | None = None
    if "risk" in raw_gs and raw_gs["risk"] is not None:
        if not isinstance(raw_gs["risk"], Mapping):
            raise ValueError("RISK_CONFIG_INVALID")
        risk_rpc, risk_sec = _extract_profile_endpoint(raw_gs["risk"], "rpc_connect")
        if risk_sec and risk_sec not in sec_refs:
            sec_refs.append(risk_sec)

    exec_rpc: str | None = None
    if "execution" in raw_gs and raw_gs["execution"] is not None:
        if risk_rpc is None:
            raise ValueError("EXECUTION_REQUIRES_RISK")
        if not isinstance(raw_gs["execution"], Mapping):
            raise ValueError("EXECUTION_CONFIG_INVALID")
        exec_comm = raw_gs["execution"].get("client_config", {}).get("communication", {})
        exec_profiles = exec_comm.get("profiles", {}) if isinstance(exec_comm, Mapping) else {}
        if isinstance(exec_profiles, Mapping):
            for pname, prof in exec_profiles.items():
                if not isinstance(prof, Mapping):
                    continue
                sec_r = prof.get("security_profile_ref")
                if isinstance(sec_r, str) and sec_r not in sec_refs:
                    sec_refs.append(sec_r)
                if "execution" in str(pname) or sec_r == "execution-security":
                    ep = prof.get("endpoints", {}).get("rpc_connect")
                    if isinstance(ep, str):
                        exec_rpc = ep

    raw_ibr = raw_gs.get("instruments_by_ref")
    if not isinstance(raw_ibr, Mapping) or not raw_ibr:
        raise ValueError("INSTRUMENTS_INVALID")
    instruments_by_ref: dict[str, ParsedInstrumentKey] = {}
    for ref, item in raw_ibr.items():
        if not isinstance(item, Mapping):
            raise ValueError("INSTRUMENTS_INVALID")
        env_val = str(item.get("environment") or "").strip().lower()
        if env_val != "demo":
            raise ValueError("DEMO_ENVIRONMENT_REQUIRED")
        instruments_by_ref[str(ref)] = ParsedInstrumentKey(
            provider=str(item.get("provider") or ""),
            venue=str(item.get("venue") or ""),
            environment=env_val,
            product_type=str(item.get("product_type") or ""),
            instrument_id=str(item.get("instrument_id") or ""),
            native_symbol=str(item.get("native_symbol") or ""),
        )

    raw_ms = raw_gs.get("market_settings")
    if not isinstance(raw_ms, Mapping) or not isinstance(raw_ms.get("subscriptions"), Mapping):
        raise ValueError("MARKET_SETTINGS_REQUIRED")
    subscriptions: dict[str, ParsedSubscription] = {}
    for sub_ref, sub_item in raw_ms["subscriptions"].items():
        if not isinstance(sub_item, Mapping) or not isinstance(sub_item.get("key"), Mapping):
            raise ValueError("MARKET_BINDING_INVALID")
        k_obj = sub_item["key"]
        inst_raw = k_obj.get("instrument")
        if not isinstance(inst_raw, Mapping):
            raise ValueError("MARKET_BINDING_INVALID")
        inst_key = ParsedInstrumentKey(
            provider=str(inst_raw.get("provider") or ""),
            venue=str(inst_raw.get("venue") or ""),
            environment=str(inst_raw.get("environment") or "").strip().lower(),
            product_type=str(inst_raw.get("product_type") or ""),
            instrument_id=str(inst_raw.get("instrument_id") or ""),
            native_symbol=str(inst_raw.get("native_symbol") or ""),
        )
        subscriptions[str(sub_ref)] = ParsedSubscription(
            instrument=inst_key,
            channel=str(k_obj.get("channel") or ""),
            require_source_descriptor=bool(sub_item.get("require_source_descriptor", False)),
        )

    secondary_routes = _parse_secondary_routes(
        raw_secondary_routes, primary_route=exchange_name
    )
    return ParsedGatewayStrategyConfig(
        exchange_name=exchange_name,
        account_scope=account_scope,
        strategy_scope=strategy_scope,
        workspace_id=ws_id,
        workspace_name=ws_name,
        gateway_rpc_endpoint=gw_rpc,
        gateway_market_endpoint=gw_mkt,
        risk_rpc_endpoint=risk_rpc,
        execution_rpc_endpoint=exec_rpc,
        instruments_by_ref=instruments_by_ref,
        subscriptions=subscriptions,
        security_profile_refs=tuple(sec_refs),
        secondary_routes=secondary_routes,
    )


def validate_config(config: dict[str, Any]) -> ParsedGatewayStrategyConfig:
    if any(name in config for name in ("gateway", "ctp", "direct")):
        raise ValueError("LEGACY_CONFIG_UNSUPPORTED")
    if "risk" in config:
        raise ValueError("RISK_SELECTION_INVALID")
    if "execution" in config:
        raise GatewayExecutionConfigUnsupported("GATEWAY_TOP_LEVEL_EXECUTION_UNSUPPORTED")
    if config.get("mode") != "gateway":
        raise ValueError("GATEWAY_MODE_REQUIRED")

    provider = config.get("gateway_resource_provider")
    if not isinstance(provider, str) or not _REF.fullmatch(provider):
        raise ValueError("RESOURCE_PROVIDER_REQUIRED")

    symbols = config.get("symbols")
    contracts = config.get("contracts")
    if (
        not isinstance(symbols, list)
        or not symbols
        or len(set(symbols)) != len(symbols)
        or any(not isinstance(symbol, str) or not symbol for symbol in symbols)
        or not isinstance(contracts, dict)
        or any(symbol not in contracts for symbol in symbols)
    ):
        raise ValueError("CONTRACTS_INVALID")

    parsed = parse_gateway_strategy_section(
        config.get("gateway_strategy"),
        workspace_cfg=config.get("workspace"),
        raw_secondary_routes=config.get("secondary_routes"),
    )
    instruments = list(parsed.instruments_by_ref.values())
    if sorted(symbols) != sorted(key.instrument_id for key in instruments):
        raise ValueError("INSTRUMENT_SCOPE_INVALID")

    for symbol in symbols:
        row = contracts[symbol]
        matches = [key for key in instruments if key.instrument_id == symbol]
        if (
            not isinstance(row, dict)
            or len(matches) != 1
            or str(row.get("exchange") or "") not in _VALID_IB_EXCHANGES
            or row.get("quantity_unit") not in _VALID_UNITS
            or row.get("time_in_force") not in _VALID_TIF
            or type(row.get("price_tick")) not in (int, float)
            or not math.isfinite(row["price_tick"])
            or row["price_tick"] <= 0
        ):
            raise ValueError("CONTRACT_RULES_INVALID")
        sub_matches = [
            item
            for item in parsed.subscriptions.values()
            if item.instrument == matches[0]
            and item.channel == "tick"
            and item.require_source_descriptor
        ]
        if len(sub_matches) != 1:
            raise ValueError("MARKET_BINDING_INVALID")

    for name in ("feed", "broker", "strategy_params", "logging", "trade_logger"):
        if not isinstance(config.get(name, {}), dict):
            raise ValueError("CONFIG_SECTION_INVALID")

    feed = config.get("feed", {})
    if feed.get("timeframe", "ticks") not in {"ticks", "seconds", "minutes", "days"}:
        raise ValueError("FEED_CONFIG_INVALID")
    if type(feed.get("compression", 1)) is not int or feed.get("compression", 1) <= 0:
        raise ValueError("FEED_CONFIG_INVALID")
    if type(feed.get("backfill_start", False)) is not bool:
        raise ValueError("FEED_CONFIG_INVALID")

    timeout = config.get("run_timeout_seconds", 0)
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout < 0:
        raise ValueError("TIMEOUT_INVALID")
    return parsed


def configure_run_logging(config: dict[str, Any], run_dir: Path) -> None:
    import logging
    from logging.handlers import RotatingFileHandler

    from backtrader.utils.redaction import redact_diagnostic

    class RedactingFormatter(logging.Formatter):
        def format(self, record: logging.LogRecord) -> str:
            return redact_diagnostic(super().format(record))

    settings = config.get("logging") or {}
    allowed_keys = {"level", "other_level", "file", "max_bytes", "backup_count"}
    if not isinstance(settings, dict) or set(settings) - allowed_keys:
        raise ValueError("LOGGING_CONFIG_INVALID")
    levels = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
    level = settings.get("level", "INFO")
    other = settings.get("other_level", "WARNING")
    max_bytes = settings.get("max_bytes", 4 * 1024 * 1024)
    backup_count = settings.get("backup_count", 1)
    if (
        not isinstance(level, str)
        or level.upper() not in levels
        or not isinstance(other, str)
        or other.upper() not in levels
        or type(max_bytes) is not int
        or max_bytes < 0
        or type(backup_count) is not int
        or backup_count < 0
    ):
        raise ValueError("LOGGING_CONFIG_INVALID")
    filename = settings.get("file")
    if filename is None:
        handler: logging.Handler = logging.StreamHandler(sys.stderr)
    elif isinstance(filename, str) and filename.strip():
        p = Path(filename).expanduser()
        p = p if p.is_absolute() else run_dir / p
        p.parent.mkdir(parents=True, exist_ok=True)
        if max_bytes > 0:
            handler = RotatingFileHandler(
                p, maxBytes=max_bytes, backupCount=backup_count, encoding="utf-8"
            )
        else:
            handler = logging.FileHandler(p, encoding="utf-8")
    else:
        raise ValueError("LOGGING_CONFIG_INVALID")
    handler.setFormatter(RedactingFormatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    logging.getLogger().addHandler(handler)
    logging.getLogger().setLevel(other.upper())
    logging.getLogger("bt_api_ib_web").setLevel(level.upper())
    bt_logger = logging.getLogger("backtrader")
    bt_logger.addHandler(handler)
    bt_logger.setLevel(other.upper())


def resolve_resources(
    name: str,
    *,
    config: ParsedGatewayStrategyConfig,
    run_dir: Path,
    first_init: bool,
    upgrade_state: bool,
    security_files: Any,
    auto_init: bool = False,
):
    if name == "local_files":
        from gateway_local_resources import load_local_resources

        return load_local_resources(
            config,
            strategy_dir=run_dir,
            first_init=first_init,
            upgrade_state=upgrade_state,
            security_files=security_files,
            auto_init=auto_init,
        )
    if upgrade_state:
        raise RuntimeError("EXTERNAL_PROVIDER_UPGRADE_UNSUPPORTED")
    discovered = entry_points()
    matches = (
        list(discovered.select(group=_RESOURCE_GROUP, name=name))
        if hasattr(discovered, "select")
        else [item for item in discovered.get(_RESOURCE_GROUP, ()) if item.name == name]
    )
    if len(matches) != 1:
        raise RuntimeError("RESOURCE_PROVIDER_UNAVAILABLE")
    provider = matches[0].load()
    if not callable(provider):
        raise RuntimeError("RESOURCE_PROVIDER_INVALID")
    result = provider(config=config, strategy_dir=run_dir, first_init=first_init)
    if not isinstance(result, tuple) or len(result) != 2:
        raise RuntimeError("RESOURCE_PROVIDER_INVALID")
    return result


def _run_facts_for_brokers(brokers: list[Any]) -> dict[str, Any]:
    reasons: list[str] = []
    unknown_cnt = 0
    active_cnt = 0
    last_err = None
    for b in brokers:
        store = getattr(b, "store", None)
        if getattr(store, "order_entry_frozen", False) and "stream_frozen" not in reasons:
            reasons.append("stream_frozen")
        unknown_cnt += int(getattr(b, "unknown_order_count", lambda: 0)())
        active_cnt += int(getattr(b, "active_order_count", lambda: 0)())
        if last_err is None:
            last_err = getattr(b, "_last_error_code", None)
    return {
        "write_block_reasons": reasons,
        "unknown_unresolved_count": unknown_cnt,
        "active_order_count": active_cnt,
        "last_error_code": last_err,
    }


def _run_data_state_for_feeds(feeds: list[Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for idx, f in enumerate(feeds):
        is_live = bool(getattr(f, "_live_notified", False))
        out.append({"index": idx, "state": "LIVE" if is_live else "WARMUP"})
    return out


def _normalize_q_unit(raw_unit: str) -> str:
    if raw_unit == "base":
        return "base"
    if raw_unit == "lots":
        return "lots"
    return "contracts"


def main(
    strategy: Any,
    title: str,
    run_dir: str | Path,
    argv: list[str] | None = None,
    *,
    _retained_wait=None,
) -> int:
    parser = argparse.ArgumentParser(description=f"Run {title} via IB Multi-Asset Simulated Gateway")
    parser.add_argument("--config", default="config.yaml")
    parser.add_argument("--dry-run", action="store_true", help="validate public config offline")
    parser.add_argument("--first-init", action="store_true", help="initialize local identity only, then stop")
    parser.add_argument("--upgrade-state", action="store_true", help="explicitly upgrade local state, then stop")
    parser.add_argument("--auto-init", action="store_true", help="initialize local state identity if missing")
    parser.add_argument("--run-seconds", type=float, default=None)
    parser.add_argument("--run-id", type=run_id_from_cli, default=None)
    parser.add_argument("--heartbeat-interval", type=float, default=None)
    parser.add_argument("--stop-request-file", default=None)
    parser.add_argument("--gateway-endpoint", default=None)
    parser.add_argument("--risk-endpoint", default=None)
    parser.add_argument("--execution-endpoint", default=None)
    parser.add_argument("--monitor-endpoint", default=None)
    parser.add_argument("--write-enabled", dest="write_enabled", action="store_true", default=True)
    parser.add_argument("--read-only", dest="write_enabled", action="store_false")
    args = parser.parse_args(argv)

    run_dir = Path(run_dir).resolve()
    path = Path(args.config).expanduser()
    path = path if path.is_absolute() else run_dir / path
    try:
        config = copy.deepcopy(load_config(path))
        parsed = validate_config(config)
        if config["gateway_resource_provider"] == "local_files":
            from gateway_local_resources import validate_security_file_config

            validate_security_file_config(parsed, config.get("gateway_resource_files"), run_dir)
    except GatewayExecutionConfigUnsupported:
        print(
            json.dumps(
                {
                    "status": "BLOCKED",
                    "error_code": "GATEWAY_TOP_LEVEL_EXECUTION_UNSUPPORTED",
                    "message": "Top-level execution configuration is unsupported by this Gateway runner.",
                }
            )
        )
        return 2
    except Exception as exc:
        print(
            json.dumps(
                {
                    "status": "BLOCKED",
                    "error_code": "GATEWAY_CONFIG_INVALID",
                    "detail": str(exc)[:120],
                }
            )
        )
        return 2

    from calendar_gate import CalendarGateRefusal, check_gateway_calendar

    try:
        gate = check_gateway_calendar(config, config_file=path, dry_run=args.dry_run)
    except CalendarGateRefusal as exc:
        print(json.dumps({"status": "BLOCKED", "error_code": exc.code}))
        return 2
    if args.dry_run:
        calendar_status = (
            "calendar_root_unconfigured"
            if gate.kind == "unconfigured"
            else (
                "package_seed_declared_not_bound"
                if gate.kind == "package_seed"
                else "external_directory_configured_not_bound"
            )
        )
        print(
            json.dumps(
                {
                    "status": "PASS",
                    "mode": "offline_config_validation",
                    "strategy": strategy.__name__,
                    "route": parsed.exchange_name,
                    "secondary_routes": [r.route for r in parsed.secondary_routes],
                    "workspace": parsed.workspace_id,
                    "timeframe": config.get("feed", {}).get("timeframe", "ticks"),
                    "compression": config.get("feed", {}).get("compression", 1),
                    "symbols": config["symbols"],
                    "calendar": calendar_status,
                }
            )
        )
        return 0
    if gate.code is not None:
        print(json.dumps({"status": "BLOCKED", "error_code": gate.code}))
        return 2

    if parsed.execution_rpc_endpoint is not None and args.stop_request_file is not None and args.run_id is None:
        print(json.dumps({"status": "BLOCKED", "error_code": "stop_request_requires_run_id"}))
        return 2
    run_id = args.run_id or str(uuid.uuid4())

    try:
        configure_run_logging(config, run_dir)
    except Exception:
        print(json.dumps({"status": "BLOCKED", "error_code": "LOGGING_CONFIG_INVALID"}))
        return 2

    from gateway_runner_lifecycle import RunnerLifecycle

    try:
        host_res, profiles = resolve_resources(
            config["gateway_resource_provider"],
            config=parsed,
            run_dir=run_dir,
            first_init=args.first_init,
            upgrade_state=args.upgrade_state,
            security_files=config.get("gateway_resource_files"),
            auto_init=args.auto_init,
        )
    except Exception as exc:
        from gateway_local_resources import ResourceSetupRequired

        if isinstance(exc, ResourceSetupRequired):
            print(json.dumps({"status": "SETUP_REQUIRED", "error_code": exc.code}))
            return 2
        print(json.dumps({"status": "BLOCKED", "error_code": "GATEWAY_RESOURCES_UNAVAILABLE"}))
        return 2

    lifecycle = RunnerLifecycle(host_res, profiles)
    stage = "setup"
    failure: BaseException | None = None
    error_code = "GATEWAY_RUN_FAILED"
    conclusion = None
    cleanup_confirmed = False

    def diagnostic(payload: dict[str, Any]) -> None:
        with contextlib.suppress(BaseException):
            print(json.dumps(payload), flush=True)

    try:
        try:
            import backtrader as bt
            from backtrader.brokers.btapi_state import load_identity
            from backtrader.stores.gateway_btapi_store import GatewayBtApiStore
            from bt_api_base.wire import RpcRequestFrame
            from bt_api_gateway import GatewayTradingSession
            from bt_api_runtime.composition_root import RemoteRiskAdmissionClient
            from bt_api_runtime.run_control import (
                DEFAULT_HEARTBEAT_INTERVAL_S,
                RunStatusWriter,
                compute_stop_budget,
                stop_on_terminate,
            )
            from bt_api_transport_zmq.rpc_transport import ZmqRpcClientRuntime

            strategy_uuid = getattr(host_res, "strategy_uuid", None) or load_identity(run_dir).strategy_uuid
            gw_ep = args.gateway_endpoint or os.environ.get("BT_GATEWAY_ENDPOINT") or parsed.gateway_rpc_endpoint
            risk_ep = args.risk_endpoint or os.environ.get("BT_RISK_ENDPOINT") or parsed.risk_rpc_endpoint
            exec_ep = args.execution_endpoint or os.environ.get("BT_EXECUTION_ENDPOINT") or parsed.execution_rpc_endpoint
            mon_ep = args.monitor_endpoint or os.environ.get("BT_MONITOR_ENDPOINT")

            stage = "session"
            gw_session = GatewayTradingSession.connect(
                gw_ep,
                strategy_id=strategy_uuid,
                caller_identity=f"011-{run_dir.name}",
                timeout_ms=10000,
            )
            lifecycle.extra_closables.append(gw_session)

            risk_client: RemoteRiskAdmissionClient | None = None
            if risk_ep:
                risk_client = RemoteRiskAdmissionClient(risk_ep, caller_identity=f"011-{run_dir.name}")
                lifecycle.extra_closables.append(risk_client)

            exec_client: Any = None
            lazy_exec = os.environ.get("BT_LAZY_EXEC_CLIENT", "0").strip().lower() in {"1", "true", "yes"}
            if exec_ep and (not lazy_exec or bool(config.get("execution_required"))):
                from bt_api_execution import ExecutionServiceClient

                exec_client = ExecutionServiceClient.from_endpoint(
                    exec_ep, caller_identity=f"011-{run_dir.name}"
                )
                lifecycle.extra_closables.append(exec_client)
                exec_client.health()

            mon_client: ZmqRpcClientRuntime | None = None
            if mon_ep:
                mon_client = ZmqRpcClientRuntime(mon_ep)
                lifecycle.extra_closables.append(mon_client)
                with contextlib.suppress(Exception):
                    mon_client.call(
                        RpcRequestFrame(
                            request_id=f"mon-start-{uuid.uuid4().hex[:8]}",
                            operation="monitor.ingest_telemetry",
                            caller_identity=run_dir.name,
                            scope="monitor.write",
                            payload={
                                "metric": "bt_strategy_started",
                                "value": 1.0,
                                "route": parsed.exchange_name,
                                "component": run_dir.name,
                            },
                            timeout_ms=2000,
                        )
                    )

            instruments = {key.instrument_id: key for key in parsed.instruments_by_ref.values()}
            contracts = config["contracts"]
            first_unit = _normalize_q_unit(str(contracts[config["symbols"][0]]["quantity_unit"]))
            metadata = {
                symbol: {
                    "instrument_key": instruments[symbol],
                    "exchange": contracts[symbol]["exchange"],
                    "exchange_name": parsed.exchange_name,
                    "quantity_unit": _normalize_q_unit(str(contracts[symbol]["quantity_unit"])),
                    "time_in_force": contracts[symbol]["time_in_force"],
                    "price_tick": contracts[symbol]["price_tick"],
                    "multiplier": contracts[symbol].get("multiplier", 1),
                }
                for symbol in config["symbols"]
            }

            stage = "store"
            store = GatewayBtApiStore(
                session=gw_session,
                runtime_mode="paper",
                route=parsed.exchange_name,
                account_id=parsed.account_scope,
                strategy_id=strategy_uuid,
                write_enabled=bool(args.write_enabled),
                default_quantity_unit=first_unit,
                state_dir=str(run_dir),
                contract_metadata=metadata,
            )
            lifecycle.store = store

            stage = "broker"
            broker = store.getbroker(risk_port=risk_client, **config.get("broker", {}))
            if exec_client is not None:
                broker.attach_service_execution_session(exec_client)
            lifecycle.broker = broker
            all_brokers: list[Any] = [broker]
            secondary_brokers_map: dict[str, Any] = {}

            for symbol, row in contracts.items():
                if symbol in instruments:
                    broker.setcommission(
                        commission=0.0,
                        margin=1.0,
                        mult=float(row.get("multiplier", 1)),
                        name=symbol,
                    )

            cerebro = bt.Cerebro(stdstats=False, quicknotify=True)
            lifecycle.cerebro = cerebro
            cerebro.setbroker(broker)

            feed_defaults = dict(config.get("feed", {}))
            timeframe_map = {
                "ticks": bt.TimeFrame.Ticks,
                "seconds": bt.TimeFrame.Seconds,
                "minutes": bt.TimeFrame.Minutes,
                "days": bt.TimeFrame.Days,
            }
            feeds: list[Any] = []
            stage = "feed"
            for symbol in config["symbols"]:
                options = dict(feed_defaults)
                for key in (
                    "event_time_max_age",
                    "receive_time_max_age",
                    "incomplete_volume_bars",
                    "allow_stale_market_feed",
                ):
                    if key in contracts[symbol]:
                        options[key] = contracts[symbol][key]
                tf_str = str(options.pop("timeframe", "ticks"))
                frame = timeframe_map[tf_str]
                compression = int(options.pop("compression", 1))
                if tf_str == "minutes":
                    options.setdefault("backfill_start", True)
                    options.setdefault("backfill_limit", 90)
                    options.setdefault("timeframe_label", f"{compression}m")
                    options.setdefault("prime_live_ticker", False)
                else:
                    options.setdefault("backfill_start", False)
                    options.setdefault("prime_live_ticker", True)
                options.setdefault("price_tick", contracts[symbol]["price_tick"])
                data = store.getdata(
                    dataname=symbol,
                    symbol=symbol,
                    timeframe=frame,
                    compression=compression,
                    **options,
                )
                cerebro.adddata(data, name=symbol)
                feeds.append(data)

            for sec_cfg in parsed.secondary_routes:
                alias_prefix = sec_cfg.alias_prefix
                sec_state_dir = run_dir / f"state_{alias_prefix.lower()}"
                sec_state_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
                sec_first_unit = _normalize_q_unit(
                    str(sec_cfg.contracts[sec_cfg.symbols[0]]["quantity_unit"])
                )
                sec_meta: dict[str, dict[str, Any]] = {}
                for s in sec_cfg.symbols:
                    row = sec_cfg.contracts[s]
                    feed_alias = f"{alias_prefix}:{s}"
                    entry = {
                        "exchange": row["exchange"],
                        "exchange_name": sec_cfg.route,
                        "quantity_unit": _normalize_q_unit(str(row["quantity_unit"])),
                        "time_in_force": row["time_in_force"],
                        "price_tick": row["price_tick"],
                        "multiplier": row.get("multiplier", 1),
                    }
                    sec_meta[s] = entry
                    sec_meta[feed_alias] = entry

                sec_strategy_uuid = str(
                    uuid.uuid5(uuid.UUID(str(strategy_uuid)), sec_cfg.route)
                )
                sec_gw_session = GatewayTradingSession.connect(
                    gw_ep,
                    strategy_id=sec_strategy_uuid,
                    caller_identity=f"011-{run_dir.name}-{alias_prefix.lower()}",
                    timeout_ms=10000,
                )
                lifecycle.extra_closables.append(sec_gw_session)

                sec_store = GatewayBtApiStore(
                    session=sec_gw_session,
                    runtime_mode="paper",
                    route=sec_cfg.route,
                    account_id=sec_cfg.account_scope,
                    strategy_id=sec_strategy_uuid,
                    write_enabled=bool(args.write_enabled),
                    default_quantity_unit=sec_first_unit,
                    state_dir=str(sec_state_dir),
                    contract_metadata=sec_meta,
                )
                lifecycle.secondary_stores.append(sec_store)
                sec_broker = sec_store.getbroker(
                    risk_port=risk_client, **config.get("broker", {})
                )
                for s in sec_cfg.symbols:
                    mult_val = float(sec_cfg.contracts[s].get("multiplier", 1))
                    sec_broker.setcommission(
                        commission=0.0, margin=1.0, mult=mult_val, name=s
                    )
                    sec_broker.setcommission(
                        commission=0.0,
                        margin=1.0,
                        mult=mult_val,
                        name=f"{alias_prefix}:{s}",
                    )
                sec_broker.start()
                lifecycle.secondary_brokers.append(sec_broker)
                all_brokers.append(sec_broker)
                secondary_brokers_map[sec_cfg.route] = sec_broker

                for s in sec_cfg.symbols:
                    options = dict(feed_defaults)
                    tf_str = str(options.pop("timeframe", "ticks"))
                    frame = timeframe_map[tf_str]
                    compression = int(options.pop("compression", 1))
                    if tf_str == "minutes":
                        options.setdefault("backfill_start", True)
                        options.setdefault("backfill_limit", 90)
                        options.setdefault("timeframe_label", f"{compression}m")
                        options.setdefault("prime_live_ticker", False)
                    else:
                        options.setdefault("backfill_start", False)
                        options.setdefault("prime_live_ticker", True)
                    options.setdefault("price_tick", sec_cfg.contracts[s]["price_tick"])
                    feed_alias = f"{alias_prefix}:{s}"
                    sec_data = sec_store.getdata(
                        dataname=s,
                        symbol=s,
                        timeframe=frame,
                        compression=compression,
                        **options,
                    )
                    cerebro.adddata(sec_data, name=feed_alias)
                    feeds.append(sec_data)

            broker.secondary_brokers = secondary_brokers_map

            cerebro.addstrategy(strategy, **config.get("strategy_params", {}))
            logger_config = dict(config.get("trade_logger") or {})
            if logger_config.pop("enabled", True):
                stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
                log_dir = (path.parent / "logs" / path.stem / stamp).resolve()
                for key in (
                    "log_orders",
                    "log_trades",
                    "log_positions",
                    "log_signals",
                    "log_errors",
                    "log_value",
                    "log_system",
                    "log_monitoring",
                    "log_bars",
                    "log_position_snapshot",
                ):
                    logger_config.setdefault(key, True)
                logger_config.setdefault("log_indicators", False)
                logger_config.setdefault("log_ticks", False)
                logger_config.setdefault("position_log_on_change_only", True)
                logger_config.setdefault("position_heartbeat_seconds", 60.0)
                logger_config.setdefault("value_log_interval_seconds", 60.0)
                logger_config.setdefault("bar_log_min_interval_seconds", 30.0)
                logger_config.setdefault("snapshot_on_change_only", True)
                logger_config.setdefault("snapshot_interval", 120)
                logger_config.setdefault("max_file_bytes", 2 * 1024 * 1024)
                logger_config.setdefault("backup_count", 1)
                logger_config.setdefault("log_format", "json")
                logger_config.setdefault("log_to_console", False)
                cerebro.addobserver(bt.observers.TradeLogger, log_dir=str(log_dir), **logger_config)

            seconds = (
                args.run_seconds
                if args.run_seconds is not None
                else float(config.get("run_timeout_seconds", 0))
            )
            if not math.isfinite(seconds) or seconds < 0:
                raise ValueError("TIMEOUT_INVALID")

            stage = "termination"
            stop_request_file = args.stop_request_file
            if stop_request_file is not None:
                if args.run_id is None:
                    error_code = "stop_request_requires_run_id"
                    raise ValueError(error_code)
                stop_request_strategy_uuid: str | None = strategy_uuid
            else:
                stop_request_strategy_uuid = None

            termination = stop_on_terminate(
                cerebro,
                stop_request_file=stop_request_file,
                stop_request_strategy_uuid=stop_request_strategy_uuid,
                stop_request_run_id=args.run_id,
            )
            lifecycle.termination = termination

            stage = "status_writer"
            contract = RunStatusWriter(
                run_dir,
                run_id=run_id,
                strategy_uuid=strategy_uuid,
                heartbeat_interval_s=(
                    DEFAULT_HEARTBEAT_INTERVAL_S
                    if args.heartbeat_interval is None
                    else args.heartbeat_interval
                ),
                facts_provider=lambda: _run_facts_for_brokers(all_brokers),
                data_state_provider=lambda: _run_data_state_for_feeds(feeds),
                stop_budget=compute_stop_budget(),
                stop_request_provider=termination.request_state,
            )
            lifecycle.contract = contract
            contract.start()

            import time as _mon_time

            _telemetry_interval_s = max(
                1.0, float(os.environ.get("BT_TELEMETRY_INTERVAL_S", "10.0") or "10.0")
            )

            class RunProgress(bt.Analyzer):
                params = (
                    ("contract", None),
                    ("mon_client", None),
                    ("unit_name", ""),
                    ("route", ""),
                    ("sec_brokers", ()),
                )

                def start(self):
                    self._pending_bars = 0
                    self._last_mon_flush = _mon_time.monotonic()
                    self.p.contract.set_phase("LIVE")

                def _flush_telemetry(self, *, force: bool = False) -> None:
                    mc = self.p.mon_client
                    if mc is None or self._pending_bars <= 0:
                        return
                    now_m = _mon_time.monotonic()
                    if not force and (now_m - self._last_mon_flush) < _telemetry_interval_s:
                        return
                    val = float(self._pending_bars)
                    self._pending_bars = 0
                    self._last_mon_flush = now_m
                    with contextlib.suppress(Exception):
                        mc.call(
                            RpcRequestFrame(
                                request_id=f"mon-hb-{uuid.uuid4().hex[:8]}",
                                operation="monitor.ingest_telemetry",
                                caller_identity=self.p.unit_name,
                                scope="monitor.write",
                                payload={
                                    "metric": "bt_strategy_bar_progress",
                                    "value": val,
                                    "route": self.p.route,
                                    "component": self.p.unit_name,
                                },
                                timeout_ms=500,
                            )
                        )

                def next(self):
                    self.p.contract.loop_progress()
                    self._pending_bars += 1
                    self._flush_telemetry(force=False)

                def stop(self):
                    self._flush_telemetry(force=True)

            stage = "analyzer"
            cerebro.addanalyzer(
                RunProgress,
                contract=contract,
                mon_client=mon_client,
                unit_name=run_dir.name,
                route=parsed.exchange_name,
                sec_brokers=tuple(lifecycle.secondary_brokers),
            )

            runstrategies = getattr(cerebro, "runstrategies", None)
            if callable(runstrategies):

                def tracked_runstrategies(*r_args, **r_kwargs):
                    lifecycle.runstrategies_entered = True
                    return runstrategies(*r_args, **r_kwargs)

                cerebro.runstrategies = tracked_runstrategies

            stage = "run"
            lifecycle.install_signal_guard()
            with termination:
                lifecycle.deliver_guarded_stop()
                if seconds:
                    lifecycle.timer = threading.Timer(seconds, cerebro.create_stop_request())
                    lifecycle.timer.daemon = True
                    lifecycle.timer.start()
                cerebro.run()
        except BaseException as exc:
            failure = exc
            with contextlib.suppress(BaseException):
                import logging

                logging.getLogger("bt_api_ib_web").warning(
                    "011_ib_gateway runner failed: stage=%s exc=%s",
                    stage,
                    type(exc).__name__,
                )
            diagnostic(
                {
                    "status": "CRASHED" if stage == "run" else "BLOCKED",
                    "stage": stage,
                    "error_code": error_code,
                }
            )
        finally:
            cleanup_confirmed = lifecycle.prepare_cleanup()
            if not cleanup_confirmed:
                lifecycle.arm_retention(_retained_wait)
            else:
                lifecycle.restore_signal_guard()

        if lifecycle.contract is not None:
            summary = None
            if not cleanup_confirmed:
                failure = failure or RuntimeError("GATEWAY_CLEANUP_UNCERTAIN")
            try:
                if cleanup_confirmed and lifecycle.broker is not None:
                    summary = lifecycle.broker.get_shutdown_summary()
            except BaseException as exc:
                if isinstance(exc, (KeyboardInterrupt, SystemExit)) and not isinstance(
                    failure, (KeyboardInterrupt, SystemExit)
                ):
                    failure = exc
                else:
                    failure = failure or RuntimeError("GATEWAY_SUMMARY_FAILED")
                diagnostic({"status": "CRASHED", "stage": "summary", "error_code": "GATEWAY_SUMMARY_FAILED"})
            try:
                conclusion = lifecycle.contract.finish(
                    broker_summary=summary,
                    exception=RuntimeError("GATEWAY_RUN_FAILED") if failure is not None else None,
                )
            except BaseException as exc:
                if isinstance(exc, (KeyboardInterrupt, SystemExit)) and not isinstance(
                    failure, (KeyboardInterrupt, SystemExit)
                ):
                    failure = exc
                else:
                    failure = failure or RuntimeError("GATEWAY_FINISH_FAILED")
                diagnostic({"status": "CRASHED", "stage": "finish", "error_code": "GATEWAY_FINISH_FAILED"})
            finally:
                with contextlib.suppress(BaseException):
                    lifecycle.contract.stop_heartbeat()

        if isinstance(failure, KeyboardInterrupt):
            raise KeyboardInterrupt() from None
        if isinstance(failure, SystemExit):
            code = failure.code
            raise SystemExit(code if code is None or isinstance(code, int) else 1) from None
        if failure is not None:
            return 1 if stage == "run" else 2
        if conclusion is None:
            return 2
        print(
            json.dumps(
                {"status": conclusion.outcome, "mode": "gateway", "exit_code": conclusion.exit_code}
            ),
            flush=True,
        )
        return conclusion.exit_code
    finally:
        if not cleanup_confirmed:
            lifecycle.retain(_retained_wait)
