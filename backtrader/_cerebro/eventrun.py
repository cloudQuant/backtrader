"""Normal-run event feed loop for iteration 75 (P0).

Historical event feeds expose a small pull protocol deliberately kept separate
from ``AbstractDataBase.load``: peeking an event never allocates a line slot,
never touches the broker and never invokes user code.  Only bars the engine
explicitly commits occupy ``lines`` and drive one strategy clock step.

The loop runs inside the standard ``Cerebro.run`` lifecycle, after all
strategies have started.  It never calls ``run(channel=...)`` and never
re-creates strategies.

Feed pull protocol
------------------
``_iter75_event_feed``
    Class/instance marker opting into this loop.
``_iter75_start()``
    Open per-run cursors; idempotent per run.
``_iter75_peek() -> (state, item)``
    ``state`` is ``"event"``, ``"bar"``, ``"idle"``, ``"error"``, ``"EOF"``.
    For ``event`` the item is ``(sortkey, ("event", data, channel_type))``.
    For ``bar`` it is ``(sortkey, ("bar", dtnum, barevent))``.  Peeking must
    not mutate visible state.
``_iter75_pop() -> (state, item)``
    Consume the peeked head.
``_iter75_commit_bar(dtnum, bar)``
    Write a completed bar into native lines.
``_iter75_stop()``
    Release per-run cursors.
"""

from datetime import timezone

from .. import errors
from ..channel import Event
from ..utils.log_message import get_logger

UTC = timezone.utc

logger = get_logger("backtrader.cerebro")

EVENT = "event"
BAR = "bar"
IDLE = "idle"
EOF = "EOF"


class EventRunMixin:
    """Event feed execution half of Cerebro (iteration 75)."""

    def _iter75_feeds(self):
        return [d for d in self.datas if getattr(d, "_iter75_event_feed", False)]

    def _iter75_has_event_feeds(self):
        feeds = self._iter75_feeds()
        return bool(feeds) and len(feeds) == len(self.datas)

    def _iter75_broker_deliver(self):
        """Deliver broker notifications produced by one processed event."""
        broker = self._broker
        get_notification = getattr(broker, "get_notification", None)
        if get_notification is None:
            return
        while True:
            try:
                order = get_notification()
            except Exception:
                return
            if order is None:
                return
            owner = getattr(order, "owner", None)
            if owner is None and self.runningstrats:
                owner = self.runningstrats[0]
            if owner is not None:
                add = getattr(owner, "_addnotification", None)
                if add is not None:
                    add(order, quicknotify=True)
                else:
                    notify = getattr(owner, "notify_order", None)
                    if notify is not None:
                        notify(order)

    @staticmethod
    def _iter75_subscription_bit(channel_type):
        from ..events import DataSubscription

        return {
            "tick": DataSubscription.TICK,
            "orderbook": DataSubscription.ORDERBOOK,
            "funding": DataSubscription.FUNDING,
            "bar": DataSubscription.BAR,
        }.get(channel_type)

    @staticmethod
    def _iter75_subscription(strat):
        from ..events import DataSubscription

        declared = getattr(strat, "subscribe", None)
        if declared is None:
            return DataSubscription.ALL
        try:
            mask = int(declared)
        except (TypeError, ValueError):
            raise errors.BacktraderError(
                "invalid subscribe mask on strategy %s: %r" % (type(strat).__name__, declared)
            )
        known = int(DataSubscription.ALL)
        if mask == 0 or mask & ~known:
            raise errors.BacktraderError(
                "invalid subscribe mask on strategy %s: %r" % (type(strat).__name__, declared)
            )
        return mask

    def _iter75_dispatch_event(self, data, channel_type, feed):
        """Broker processing and strategy notification for one observation."""
        processor = getattr(self._broker, "process_" + channel_type, None)
        if processor is not None:
            processor(data, data=feed)
        self._iter75_broker_deliver()

        for strat in self.runningstrats:
            bit = self._iter75_subscription_bit(channel_type)
            if bit is not None and not (self._iter75_subscription(strat) & bit):
                continue
            strat._event_count += 1
            if hasattr(strat, "_register_hft_data"):
                strat._register_hft_data(feed)
            if channel_type == "tick":
                strat._tick_count += 1
                strat._last_tick[getattr(data, "symbol", "")] = data
                strat.notify_tick(data)
                strat._notify_tick_to_observers(data)
            elif channel_type == "orderbook":
                strat._last_ob[getattr(data, "symbol", "")] = data
                strat.notify_orderbook(data)
            elif channel_type == "funding":
                strat._last_funding[getattr(data, "symbol", "")] = data
                strat.notify_funding(data)

    def _iter75_commit_batch(self, dtnum, entries):
        """Commit one strategy minute: lines, notify_bar, then one step."""
        for feed, bar in entries:
            processor = getattr(self._broker, "process_bar", None)
            if processor is not None:
                processor(bar, data=feed)
        self._iter75_broker_deliver()

        barbit = self._iter75_subscription_bit("bar")
        for feed, bar in entries:
            feed._iter75_commit_bar(dtnum, bar)
            for strat in self.runningstrats:
                if not (self._iter75_subscription(strat) & barbit):
                    continue
                strat._event_count += 1
                if hasattr(strat, "_register_hft_data"):
                    strat._register_hft_data(feed)
                strat.notify_bar(bar)
                strat._notify_bar_to_observers(bar)

        for strat in self.runningstrats:
            if self._iter75_subscription(strat) & barbit:
                strat._next()
                if self._event_stop:
                    return

    def _run_iter75_events(self, runstrats):
        """Run the standard entry with event feeds until finite sources end."""
        feeds = self._iter75_feeds()
        context_getter = getattr(self._broker, "get_context", None)
        if callable(context_getter):
            context = context_getter()
            for strat in runstrats:
                strat.context = context
        for feed in feeds:
            start = getattr(feed, "_iter75_start", None)
            if start is not None:
                start()

        previous_quicknotify = self.p.quicknotify
        previous_strategy_quicknotify = [
            getattr(strat, "_quicknotify", None) for strat in runstrats
        ]
        self.p.quicknotify = True
        for strat in runstrats:
            strat._quicknotify = True
        try:
            while not self._event_stop:
                heads = []
                for feed in feeds:
                    state, item = feed._iter75_peek()
                    if state in (EOF, None):
                        continue
                    if state == "error":
                        raise item if isinstance(item, BaseException) else RuntimeError(str(item))
                    if state == IDLE:
                        continue
                    if state not in (EVENT, BAR):
                        raise RuntimeError("unknown iter75 state: %r" % (state,))
                    heads.append((feed, state, item))

                if not heads:
                    break

                minkey = min(h[2][0] for h in heads)
                chosen = [h for h in heads if h[2][0] == minkey]
                first_state = chosen[0][1]

                if first_state == EVENT:
                    feed, state, item = chosen[0]
                    popped_state, payload = feed._iter75_pop()
                    if popped_state != EVENT:
                        raise RuntimeError("iter75 pop changed event state")
                    self._iter75_dispatch_event(payload[1][0], payload[1][1], feed)
                else:
                    # Bars at the same close time form one strategy minute even
                    # when their feed registration order differs.  Only feeds
                    # whose head is this exact close time participate.
                    target = chosen[0][2][1][0]
                    batch = [h for h in heads if h[1] == BAR and h[2][1][0] == target]
                    entries = []
                    for feed, state, item in batch:
                        popped_state, payload = feed._iter75_pop()
                        if popped_state != BAR:
                            raise RuntimeError("iter75 pop changed bar state")
                        entries.append((feed, payload[1][1]))
                    self._iter75_commit_batch(target, entries)
        finally:
            self.p.quicknotify = previous_quicknotify
            for strat, previous in zip(runstrats, previous_strategy_quicknotify):
                if previous is None:
                    if hasattr(strat, "_quicknotify"):
                        del strat._quicknotify
                else:
                    strat._quicknotify = previous

        self._iter75_broker_deliver()
