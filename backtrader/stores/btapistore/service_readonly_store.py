"""Standalone non-live read-only Store encapsulating ServiceReadProxy (D62S-08a).

This class intentionally inherits :class:`LiveStoreBase` directly and does NOT
inherit :class:`BaseBtApiStore`, :class:`DirectBtApiStore`, or
:class:`GatewayBtApiStore`. It exposes read-only observation (bars, history,
order book, balances, positions) and fails closed on every write or live-broker
entrypoint.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from ...store import Store
from ...errors import BtApiStoreError, LiveCompositionError
from ...utils.bar_projection import normalize_bar
from ._bar_history_cache import StoreBarHistoryCache
from .btapi_composition import _is_service_read_proxy_instance
from ..livestore import LiveStoreBase

__all__ = ["ServiceReadOnlyStore"]


class ServiceReadOnlyStore(LiveStoreBase):
    """Non-live read-only Store wrapper around :class:`ServiceReadProxy`."""

    read_only = True
    service_read_only = True
    _service_read_only = True

    def __init__(
        self,
        read_proxy: Any,
        *,
        provider: str = "btapi",
        preserve_raw_bars: bool = False,
        contract_metadata: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> None:
        super().__init__()
        if not _is_service_read_proxy_instance(read_proxy):
            raise LiveCompositionError(
                "NON_LIVE_TOOL_CONFLICT", detail="service_read_proxy_required"
            )
        self._read_proxy = read_proxy
        self.provider = provider
        self._preserve_raw_bars = bool(preserve_raw_bars)
        self._history_cache = StoreBarHistoryCache(
            preserve_raw_bars=self._preserve_raw_bars, normalize_bar=normalize_bar
        )
        self._contract_metadata = dict(contract_metadata or {})
        self._connected = False
        self._stopped = False

    @property
    def read_proxy(self) -> Any:
        return self._read_proxy

    @property
    def is_connected(self) -> bool:
        return self._connected and not self._stopped

    def start(self, data: Any = None, broker: Any = None) -> None:
        if broker is not None:
            raise LiveCompositionError(
                "NON_LIVE_TOOL_CONFLICT", detail="readonly_store_forbids_broker"
            )
        Store.start(self, data=data, broker=None)
        self._read_proxy.connect()
        self._connected = True
        self._stopped = False

    def stop(self) -> Dict[str, str]:
        if self._stopped:
            return {"shutdown_state": "PASS"}
        self._connected = False
        self._read_proxy.disconnect()
        self._stopped = True
        return {"shutdown_state": "PASS"}

    def getbroker(self, *args: Any, **kwargs: Any) -> Any:
        raise LiveCompositionError("NON_LIVE_TOOL_CONFLICT", detail="readonly_store_forbids_broker")

    def getdata(self, *args: Any, **kwargs: Any) -> Any:
        from ...feeds.btapifeed.base_btapi_feed import BtApiFeed

        data_cls = kwargs.pop("data_cls", BtApiFeed)
        kwargs.setdefault("store", self)
        kwargs.setdefault("provider", self.provider)
        data = data_cls(*args, **kwargs)
        data._store = self
        return data

    def get_cash(self) -> float:
        return float(self._read_proxy.get_balance()["cash"])

    def get_value(self) -> float:
        return float(self._read_proxy.get_balance()["value"])

    def get_balance(self) -> Any:
        return self._read_proxy.get_balance()

    def get_positions(self) -> List[Dict[str, Any]]:
        return list(self._read_proxy.get_positions())

    def fetch_history(
        self,
        dataname: str,
        timeframe: Any = None,
        compression: int = 1,
        since: Any = None,
        limit: Optional[int] = None,
    ) -> Any:
        bars = self._read_proxy.fetch_bars(
            dataname,
            timeframe=timeframe,
            compression=compression,
            since=since,
            limit=limit,
        )
        if type(bars) is not list:
            raise BtApiStoreError("read-only service history is incomplete")
        return [self._history_cache.copy_or_normalize_bar(bar) for bar in bars]

    def subscribe(self, dataname: str, *, channels: Any = None, orderbook_depth: Any = None) -> Any:
        return self._read_proxy.subscribe(dataname)

    def poll_live(self, dataname: str) -> Any:
        bar = self._read_proxy.poll_bar(dataname)
        return None if bar is None else self._history_cache.copy_or_normalize_bar(bar)

    def poll_orderbook(self, dataname: str, *, depth: Any = None) -> Any:
        return self._read_proxy.poll_orderbook(dataname)

    # Explicitly refuse all write entrypoints
    def make_order(self, *args: Any, **kwargs: Any) -> Any:
        raise LiveCompositionError("NON_LIVE_TOOL_CONFLICT", detail="readonly_store_forbids_write")

    def cancel_order(self, *args: Any, **kwargs: Any) -> Any:
        raise LiveCompositionError("NON_LIVE_TOOL_CONFLICT", detail="readonly_store_forbids_write")

    def place_order(self, *args: Any, **kwargs: Any) -> Any:
        raise LiveCompositionError("NON_LIVE_TOOL_CONFLICT", detail="readonly_store_forbids_write")

    def submit_order(self, *args: Any, **kwargs: Any) -> Any:
        raise LiveCompositionError("NON_LIVE_TOOL_CONFLICT", detail="readonly_store_forbids_write")
