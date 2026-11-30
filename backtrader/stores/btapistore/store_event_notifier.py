"""Own Store-to-Cerebro event wakeup state and SDK notifier bindings.

This bridge owns only the condition, waiter registry, event generation, and
the optional SDK wake callback binding. It never polls or closes the SDK API;
the host Store supplies the active API and retains transport lifecycle.
"""

from __future__ import annotations

import threading
from typing import Any, Callable, Dict


class StoreEventNotifier:
    """Single owner for engine waiters and one SDK event-waker binding."""

    def __init__(self) -> None:
        # SDK lifecycle transitions take the SDK lock before the condition.
        # Signal callbacks need only the condition and can finish while an
        # SDK unregister waits for in-flight callbacks to return.
        self._sdk_lock = threading.RLock()
        self._condition = threading.Condition(threading.RLock())
        self._generation = 0
        self._wakers: Dict[object, Callable[[], Any]] = {}
        self._sdk_api: Any = None
        self._sdk_token: Any = None
        self._setter_api: Any = None
        self._closing_bindings: list[tuple[Any, Any, Any]] = []
        self._unconfirmed_bindings: list[tuple[Any, Any, Any]] = []

    @property
    def has_wakers(self) -> bool:
        with self._condition:
            return bool(self._wakers)

    @property
    def has_sdk_binding(self) -> bool:
        with self._sdk_lock:
            return (
                self._sdk_api is not None
                or self._setter_api is not None
                or bool(self._closing_bindings)
                or bool(self._unconfirmed_bindings)
            )

    def snapshot(self) -> int:
        """Return the current generation for an engine waiter."""

        with self._condition:
            return self._generation

    def wait(self, generation: int, timeout: Any) -> bool:
        """Wait only while the generation still matches the caller snapshot."""

        with self._condition:
            if self._generation != generation:
                return True
            return self._condition.wait_for(
                lambda: self._generation != generation,
                timeout=max(float(timeout), 0.0),
            )

    def register(
        self,
        callback: Callable[[], Any],
        *,
        api: Any,
        signal_callback: Callable[[], Any],
    ) -> object:
        """Register an engine waiter and bind the active API if available."""

        if not callable(callback):
            raise TypeError("live-bar event waker must be callable")
        token = object()
        with self._sdk_lock, self._condition:
            self._wakers[token] = callback
        try:
            if api is not None:
                self.bind_api_notifier(api, signal_callback)
        except Exception:
            abandoned = None
            with self._sdk_lock:
                with self._condition:
                    self._wakers.pop(token, None)
                    if not self._wakers:
                        abandoned = self._take_binding()
                if abandoned and abandoned[2] is not None:
                    try:
                        self._dispose_binding(abandoned)
                    except Exception:
                        pass
                    abandoned = None
            if abandoned:
                try:
                    self._dispose_binding(abandoned)
                except Exception:
                    pass
            raise
        return token

    def unregister(self, token: object) -> None:
        """Remove a waiter; atomically retire the last SDK binding."""
        with self._sdk_lock:
            with self._condition:
                self._wakers.pop(token, None)
                binding = self._take_binding() if not self._wakers else None
            # Setter-only APIs have no per-registration token, so serialize
            # their removal with subsequent setter registrations.
            if binding and binding[2] is not None:
                self._dispose_binding(binding)
                return
        # Token APIs support concurrent replacement: never hold our locks while
        # the SDK waits for an in-flight signal callback to finish.
        if binding:
            self._dispose_binding(binding)

    def signal(self) -> None:
        """Publish a Store transition and notify current engine waiters."""

        with self._condition:
            callbacks = tuple(self._wakers.values())
            if not callbacks:
                return
            self._generation += 1
            self._condition.notify_all()
        for callback in callbacks:
            callback()

    def bind_api_notifier(self, api: Any, callback: Callable[[], Any]) -> None:
        """Bind the engine wake callback to the active public SDK event source."""

        old_binding = None
        with self._sdk_lock:
            with self._condition:
                if not self._wakers:
                    return
            if self._sdk_api is api or self._setter_api is api:
                return
            new_api = None
            new_token = None
            new_setter_api = None
            register = getattr(api, "register_event_waker", None)
            if callable(register):
                sdk_token = register(callback)
                if sdk_token is None:
                    raise RuntimeError("SDK event-waker registration returned no token")
                new_api, new_token = api, sdk_token
            else:
                setter = getattr(api, "set_live_bar_event_notifier", None)
                if callable(setter):
                    try:
                        setter(callback)
                    except Exception:
                        try:
                            setter(None)
                        except Exception:
                            pass
                        raise
                    new_setter_api = api
            old_binding = self._take_binding()
            self._sdk_api, self._sdk_token, self._setter_api = (new_api, new_token, new_setter_api)
            if old_binding and old_binding[2] is not None:
                self._dispose_binding(old_binding)
                old_binding = None
        if old_binding:
            self._dispose_binding(old_binding)

    def _take_binding(self):
        binding = (self._sdk_api, self._sdk_token, self._setter_api)
        self._sdk_api = self._sdk_token = self._setter_api = None
        if binding[0] is None and binding[2] is None:
            return None
        self._closing_bindings.append(binding)
        return binding

    def _dispose_binding(self, binding) -> None:
        api, token, setter_api = binding
        try:
            if api is not None and token is not None:
                unregister = getattr(api, "unregister_event_waker", None)
                if callable(unregister):
                    unregister(token)
            if setter_api is not None:
                setter = getattr(setter_api, "set_live_bar_event_notifier", None)
                if callable(setter):
                    setter(None)
        except BaseException:
            # Preserve uncertain binding identity even if a replacement exists.
            # Callers must not treat the failed release as proven cleanup.
            with self._sdk_lock:
                self._closing_bindings = [
                    item for item in self._closing_bindings if item is not binding
                ]
                self._unconfirmed_bindings.append(binding)
            raise
        else:
            with self._sdk_lock:
                self._closing_bindings = [
                    item for item in self._closing_bindings if item is not binding
                ]

    def unbind_api_notifier(self) -> None:
        """Unbind the current SDK callback without racing token replacement."""
        with self._sdk_lock:
            binding = self._take_binding()
            if binding and binding[2] is not None:
                self._dispose_binding(binding)
                binding = None
        if binding:
            self._dispose_binding(binding)
        with self._sdk_lock:
            if self._closing_bindings or self._unconfirmed_bindings:
                raise RuntimeError("SDK event-waker release remains unconfirmed")


__all__ = ("StoreEventNotifier",)
