"""Store workflow functions extracted from the retired monolith."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Dict, Iterable, Optional

from ._store_helpers import (
    _masked_copy_impl,
    _runtime_credential_values,
    _runtime_is_sensitive_key,
    _runtime_redact_value,
    _runtime_replace_secrets,
    _runtime_sanitize_exception,
    _safe_log,
)


def _is_sensitive_key(store, key: Any) -> bool:
    """Return whether ``key`` conventionally names a credential value."""
    return _runtime_is_sensitive_key(key)


def _masked_copy(store, value: Any, _active: Optional[set[int]] = None) -> Any:
    """Build a cycle-safe diagnostic copy without invoking arbitrary repr methods."""
    return _masked_copy_impl(value, _active)


def _credential_values(
    cls,
    value: Any,
    sensitive_parent: bool = False,
    _active: Optional[set[int]] = None,
) -> set[str]:
    """Collect configured credential values for exact substring redaction."""
    return _runtime_credential_values(value, sensitive_parent, _active)


def _replace_secret_values(value: Any, secret_values: Iterable[str]) -> Any:
    """Replace configured secret strings inside an already copied value."""
    return _runtime_replace_secrets(value, secret_values)


def redact_runtime_value(store, value: Any) -> Any:
    """Return a recursive, credential-safe copy for events and order diagnostics."""
    projected = _runtime_redact_value(
        value,
        secret_sources=(store._config, store._api_kwargs, store._sdk_exchanges),
    )
    assembly = store._sdk_direct_api_assembly
    if assembly is not None:
        try:
            return assembly.redact_runtime_value(projected)
        except Exception:
            return {"redaction_error": "DIRECT_API_REDACTION_FAILED"}
    return projected


def sanitize_exception(store, exc: BaseException) -> BaseException:
    """Redact exception args and attached diagnostic fields in place."""
    projected = _runtime_sanitize_exception(
        exc,
        secret_sources=(store._config, store._api_kwargs, store._sdk_exchanges),
        warning_sink=lambda phase_code: _safe_log(
            "warning",
            "btapistore: runtime exception redaction projection failed (%s)",
            phase_code,
        ),
    )
    assembly = store._sdk_direct_api_assembly
    if assembly is not None:
        try:
            return assembly.sanitize_exception(projected)
        except Exception:
            try:
                projected.args = ("DIRECT_API_EXCEPTION_REDACTION_FAILED",)
            except Exception:
                pass
    return projected


def _mask_sensitive(store, mapping: Optional[Mapping[Any, Any]]) -> Dict[Any, Any]:
    """Return a recursive copy with sensitive credential values masked.

    Use this whenever store kwargs/config need to be logged or surfaced for
    debugging so that secrets inside nested provider configuration are
    never written out in cleartext. Mappings, lists, and tuples are copied;
    the input object is not modified.
    """
    return _masked_copy(mapping or {})


def _safe_exception_code(exc: Exception, default: str) -> str:
    """Return a bounded error identifier without copying vendor text or URLs."""
    value = getattr(exc, "code", None)
    if value in (None, ""):
        return default
    text = str(value).strip()
    if not text or len(text) > 128:
        return default
    if not all(character.isalnum() or character in "._:-" for character in text):
        return default
    return text


def _force_sdk_market_data_only(
    store,
    reason: str,
    *,
    clear_authorization: bool = False,
) -> None:
    """Ask the SDK execution owner to revoke its lease and freeze openings."""
    store._update_sdk_execution_config({"market_data_only": True})
    store._command_runtime.set_accept_openings(False)
    if clear_authorization:
        store._execution_authorization = None
    api = store._api
    disarm = getattr(api, "disarm_execution", None) if api is not None else None
    if callable(disarm):
        try:
            disarm(str(reason or "store_market_data_only"))
        except Exception as exc:
            _safe_log("warning", "btapistore:3882 fallback on Exception")
            store.sanitize_exception(exc)
            store._command_runtime.set_last_error(
                store._safe_exception_code(exc, "execution_disarm_failed")
            )
