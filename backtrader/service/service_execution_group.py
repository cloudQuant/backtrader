"""Compatibility exports for the Store-owned service-group adapter."""

from ..stores.btapistore.service_execution_group import (  # noqa: F401
    ServiceExecutionGroupAdapter,
    _group_error,
    require_service_execution_group_adapter,
)

__all__ = [
    "ServiceExecutionGroupAdapter",
    "require_service_execution_group_adapter",
]
