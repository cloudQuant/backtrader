"""Retain the 009_binance_gateway runner's resources until Store cleanup is proven (Iteration 21)."""

from __future__ import annotations

import json
import signal
import threading

RETAINED: list[RunnerLifecycle] = []


class RunnerLifecycle:
    def __init__(self, host=None, profiles=None):
        self.host = host
        self.profiles = profiles
        self.store = None
        self.secondary_stores: list[object] = []
        self.broker = None
        self.secondary_brokers: list[object] = []
        self.cerebro = None
        self.contract = None
        self.termination = None
        self.timer = None
        self.extra_closables: list[object] = []
        self.runstrategies_entered = False
        self.retained = False
        self._signal_previous = {}
        self._guard_pending = None

    def install_signal_guard(self):
        if threading.current_thread() is not threading.main_thread():
            return
        for name in ("SIGTERM", "SIGBREAK"):
            signum = getattr(signal, name, None)
            if signum is not None:
                self._signal_previous[signum] = signal.signal(signum, self._guard_signal)

    def _guard_signal(self, signum, _frame):
        self._guard_pending = signum

    def deliver_guarded_stop(self):
        pending, self._guard_pending = self._guard_pending, None
        if pending is not None and self.termination is not None:
            self.termination.request(signal.Signals(pending).name, signal=True)

    def restore_signal_guard(self):
        if threading.current_thread() is not threading.main_thread():
            return
        for signum, previous in self._signal_previous.items():
            signal.signal(signum, previous)
        self._signal_previous.clear()

    def cleanup_confirmed(self):
        stores = [s for s in [self.store, *self.secondary_stores] if s is not None]
        return all(not bool(getattr(s, "is_connected", False)) for s in stores)

    def prepare_cleanup(self):
        if self.timer is not None:
            try:
                self.timer.cancel()
            except BaseException:
                pass
        for b in reversed(self.secondary_brokers):
            stopper = getattr(b, "stop", None)
            if callable(stopper):
                try:
                    stopper()
                except BaseException:
                    pass
        for s in reversed(self.secondary_stores):
            if getattr(s, "_started", False):
                try:
                    s.stop()
                except BaseException:
                    pass
        if self.store is not None and getattr(self.store, "_started", False):
            try:
                self.store.stop()
            except BaseException:
                pass
        for resource in reversed(self.extra_closables):
            closer = getattr(resource, "close", None)
            if callable(closer):
                try:
                    closer()
                except BaseException:
                    pass
        self.extra_closables.clear()
        return self.cleanup_confirmed()

    def arm_retention(self, wait_hook=None):
        if not self.retained:
            RETAINED.append(self)
            self.retained = True
        if wait_hook is None and threading.current_thread() is not threading.main_thread():
            return
        if wait_hook is None:
            for name in ("SIGTERM", "SIGINT", "SIGBREAK"):
                sig = getattr(signal, name, None)
                if sig is not None:
                    try:
                        signal.signal(sig, signal.SIG_IGN)
                    except BaseException:
                        pass

    def retain(self, wait_hook=None):
        self.arm_retention(wait_hook)
        try:
            print(
                json.dumps({"status": "RETAINED", "error_code": "GATEWAY_CLEANUP_UNCERTAIN"}),
                flush=True,
            )
        except BaseException:
            pass
        if wait_hook is not None:
            wait_hook(self)
        event = threading.Event()
        while True:
            try:
                event.wait(60)
            except BaseException:
                continue
