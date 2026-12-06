"""Shared-gateway live broker specialization (I16-S08)."""

from __future__ import annotations

from typing import Any

from ..stores.btapistore.btapi_composition import SessionTransport
from .btapibroker.btapi_broker import BtApiBroker


class GatewayBtApiBroker(BtApiBroker):
    def __init__(self, store: Any, **kwargs: Any) -> None:
        if store.config.session_transport != SessionTransport.GATEWAY:
            raise ValueError("GatewayBtApiBroker requires a GatewayBtApiStore")
        super().__init__(store=store, **kwargs)


__all__ = ["GatewayBtApiBroker"]
