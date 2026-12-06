"""Direct in-process live feed specialization (I16-S08)."""

from __future__ import annotations

from typing import Any

from ..stores.btapistore.btapi_composition import SessionTransport
from .btapifeed.base_btapi_feed import BtApiFeed


class DirectBtApiFeed(BtApiFeed):
    def __init__(self, store: Any, **kwargs: Any) -> None:
        if store.config.session_transport != SessionTransport.DIRECT:
            raise ValueError("DirectBtApiFeed requires a DirectBtApiStore")
        super().__init__(store=store, **kwargs)


__all__ = ["DirectBtApiFeed"]
