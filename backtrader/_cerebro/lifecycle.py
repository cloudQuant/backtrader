"""Cerebro run-scope lifecycle mixin (iteration 28 split).

Moved verbatim from ``backtrader/cerebro.py``: run scope begin/end,
external channel scope retention and runstop publication.
"""

# pylint: disable=no-member
# Mixin state (``_run_scope_token`` etc.) is created by ``Cerebro.__init__``
# on the assembled class; it cannot be seen from this partial class alone.
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Callable

from ..utils.log_message import get_logger

logger = get_logger(__name__)

_STARTUP_OBSERVER_STOP_CAPTURE = ContextVar(
    "backtrader_startup_observer_stop_capture", default=None
)


@contextmanager
def _capture_startup_observer_stop_errors(strategy):
    """Capture suppressed observer-stop exceptions for one startup cleanup call.

    The capture is scoped to a single Strategy identity so a nested Cerebro run
    cannot add its observer diagnostics to the outer startup failure.
    """
    state = {"strategy": strategy, "errors": []}
    token = _STARTUP_OBSERVER_STOP_CAPTURE.set(state)
    try:
        yield state["errors"]
    finally:
        _STARTUP_OBSERVER_STOP_CAPTURE.reset(token)


def _startup_observer_stop_capture_active(strategy):
    """Return whether ``strategy`` owns the active observer-stop capture."""
    state = _STARTUP_OBSERVER_STOP_CAPTURE.get()
    return state is not None and state["strategy"] is strategy


def _startup_observer_stop_capture_context_active():
    """Return whether any startup observer-stop capture is active in context."""
    return _STARTUP_OBSERVER_STOP_CAPTURE.get() is not None


def _record_startup_observer_stop_error(strategy, observer_index, observer, exc):
    """Report an observer stop error only to its active startup-cleanup caller."""
    state = _STARTUP_OBSERVER_STOP_CAPTURE.get()
    if state is None or state["strategy"] is not strategy:
        return
    try:
        state["errors"].append((observer_index, observer, exc))
    except BaseException:
        # Diagnostics must not change Strategy._stop's historical suppression.
        pass


class RunLifecycleMixin:
    """Run-scope lifecycle half of Cerebro (see module docstring)."""

    def _begin_run(self):
        """Start one synchronized run-stop scope for this Cerebro instance."""
        with self._runstop_lock:
            if self._run_active:
                raise RuntimeError("Cerebro is already running")
            self._event_stop.clear()
            self._public_stop_requested = self._pending_stop
            self._pending_stop = False
            if self._public_stop_requested:
                self._event_stop.set()
            if self._live_bar_cohort_winddown_timeout_seconds > 0:
                self._live_bar_cohort_winddown_status = "NOT_REACHED"
                self._live_bar_cohort_winddown_reason = "final_batch_not_reached"
            else:
                self._live_bar_cohort_winddown_status = "DISABLED"
                self._live_bar_cohort_winddown_reason = "disabled"
            self._run_scope_token += 1
            self._run_scope_owner = threading.get_ident()
            self._run_active = True
            return self._run_scope_token

    def _record_live_bar_cohort_winddown(self, status, reason):
        """Publish one legal live-cohort winddown transition under the run lock."""
        allowed_previous = {
            "ARMED": {"NOT_REACHED"},
            "WAITING": {"ARMED", "WAITING"},
            "STOPPED": {"ARMED", "WAITING"},
            "TIMED_OUT": {"ARMED", "WAITING"},
            "FAILED": {"ARMED", "WAITING", "STOPPED"},
        }
        with self._runstop_lock:
            if self._live_bar_cohort_winddown_timeout_seconds <= 0:
                return False
            if status not in allowed_previous:
                raise ValueError("unsupported live cohort winddown status")
            if self._live_bar_cohort_winddown_status not in allowed_previous[status]:
                return False
            if status == "TIMED_OUT" and self._event_stop:
                return False
            self._live_bar_cohort_winddown_status = status
            self._live_bar_cohort_winddown_reason = reason
            return True

    def _open_run_scope(self):
        """Open a run scope and roll it back if an overridden start hook fails."""
        with self._runstop_lock:
            previous_token = self._run_scope_token

        try:
            self._begin_run()
            with self._runstop_lock:
                if not self._run_active or self._run_scope_owner != threading.get_ident():
                    raise RuntimeError("Cerebro run scope was not published by the calling thread")
                return self._run_scope_token
        except BaseException:
            # A subclass can call ``super()._begin_run()`` and then fail. Only
            # retire a scope created by this thread after the snapshot; never
            # clear another thread's active run after a rejected re-entry.
            logger.error("lifecycle:41 exception before re-raise (BaseException)", exc_info=True)
            self._end_run_if_started_by_current_thread(previous_token)
            raise

    def _end_run_if_started_by_current_thread(self, previous_token):
        """Undo a partially opened scope without touching a different active run."""
        with self._runstop_lock:
            if (
                self._run_active
                and self._run_scope_owner == threading.get_ident()
                and self._run_scope_token != previous_token
            ):
                self._retire_run_scope_locked()

    def _retire_run_scope_locked(self):
        """Clear one active run scope while ``_runstop_lock`` is held."""
        self._run_active = False
        self._run_scope_owner = None
        self._event_stop.clear()
        self._public_stop_requested = False

    def _end_run(self, token):
        """Retire only this caller's run-stop scope.

        A timer that fires after another run has already opened remains an
        ordinary stop request for that later active scope; callers must cancel
        or generation-bind such timers before reusing the instance.
        """
        with self._runstop_lock:
            if (
                not self._run_active
                or self._run_scope_owner != threading.get_ident()
                or self._run_scope_token != token
            ):
                return
            self._retire_run_scope_locked()

    def wake_live_bar_cohort(self):
        """Wake an active cohort run without requesting that it stop.

        A runner may call this after publishing work that the Strategy consumes
        from ``notify_idle``. Unlike ``runstop()``, this only interrupts the
        current cohort wait; it leaves the run and feed state unchanged.

        Returns:
            ``True`` when an active cohort wait was signaled, otherwise
            ``False``.
        """
        with self._runstop_lock:
            if not self._run_active or getattr(self, "_live_bar_cohort", None) is None:
                return False
            cohort_waker = getattr(self, "_live_bar_cohort_waker", None)
        if cohort_waker is None:
            return False
        cohort_waker.notify()
        return True

    # When called from within a strategy or elsewhere, stops execution quickly
    def runstop(self):
        """Request prompt termination of the currently active run.

        Calls from a strategy or another thread are safe.  Calls made while
        no ``run`` / optimization worker is active are ignored so a delayed
        ``threading.Timer`` cannot stop a later, unrelated run.
        """
        with self._runstop_lock:
            if self._run_active:
                self._publish_active_stop_locked()

    def _publish_active_stop_locked(self, *, public=False):
        """Publish a stop for the active scope while the run lock is held."""
        if public:
            self._public_stop_requested = True
        self._event_stop.set()
        self._record_live_bar_cohort_winddown("STOPPED", "runstop_requested")
        cohort_waker = getattr(self, "_live_bar_cohort_waker", None)
        if cohort_waker is not None:
            cohort_waker.notify()

    def _request_stop_locked(self):
        """Request the current or next scope while the run lock is held."""
        if self._run_active:
            self._publish_active_stop_locked(public=True)
        else:
            self._pending_stop = True

    def request_stop(self) -> None:
        """Request an active stop, or latch one for the next run scope.

        Repeated requests for the same active or pending run are idempotent.
        A pending request is consumed when the next scope opens, even if that
        run has no data or later fails. A request after that scope retires
        applies to the next run. Unlike ``runstop()``, idle calls are latched.
        This method is thread-safe; callers handling OS signals should delegate
        the call to a normal thread rather than acquire this lock in a handler.
        Stop is cooperative in this process. It is not propagated to parallel
        optimization workers and does not cancel already submitted Pool tasks.
        """
        with self._runstop_lock:
            self._request_stop_locked()

    def create_stop_request(self) -> Callable[[], bool]:
        """Return a stop callback bound to the current or next run scope.

        When idle, the callback targets the next scope, including a no-data
        or failed scope. When running, it targets only the active scope.
        The callback returns ``True`` when the request is accepted for its
        scope, and ``False`` when that scope has ended or been superseded.
        Repeated accepted calls are idempotent. It never retargets a later run.
        As with ``request_stop()``, parallel optimization workers and already
        submitted Pool tasks are not stopped by this callback.
        """
        with self._runstop_lock:
            token = self._run_scope_token + (0 if self._run_active else 1)

        def request_bound_stop() -> bool:
            with self._runstop_lock:
                if self._run_active:
                    if self._run_scope_token != token:
                        return False
                elif self._run_scope_token + 1 != token:
                    return False
                self._request_stop_locked()
                return True

        return request_bound_stop

    def is_running(self) -> bool:
        """Return a synchronized snapshot of whether a run scope is active."""
        with self._runstop_lock:
            return self._run_active
