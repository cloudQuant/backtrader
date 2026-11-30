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
``_is_event_feed``
    Class/instance marker opting into this loop.
``_start_event_source()``
    Open per-run cursors; idempotent per run.
``_peek_event() -> (state, item)``
    ``state`` is ``"event"``, ``"bar"``, ``"idle"``, ``"error"``, ``"EOF"``.
    For ``event`` the item is ``(sortkey, ("event", data, channel_type))``.
    For ``bar`` it is ``(sortkey, ("bar", dtnum, barevent))``.  Peeking must
    not mutate visible state.
``_pop_event() -> (state, item)``
    Consume the peeked head.
``_commit_bar(dtnum, bar)``
    Write a completed bar into native lines.
``_stop_event_source()``
    Release per-run cursors.
"""

from datetime import timezone

from .. import errors
from ..utils.log_message import get_logger

UTC = timezone.utc

logger = get_logger("backtrader.cerebro")

EVENT = "event"
BAR = "bar"
IDLE = "idle"
EOF = "EOF"


class EventRunMixin:
    """Event feed execution half of Cerebro (iteration 75)."""

    def _event_feeds(self):
        return [d for d in self.datas if getattr(d, "_is_event_feed", False)]

    def _has_event_feeds(self):
        feeds = self._event_feeds()
        return bool(feeds) and len(feeds) == len(self.datas)

    def _deliver_broker_notifications(self):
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
    def _subscription_bit(channel_type):
        from ..events import DataSubscription

        return {
            "tick": DataSubscription.TICK,
            "orderbook": DataSubscription.ORDERBOOK,
            "funding": DataSubscription.FUNDING,
            "bar": DataSubscription.BAR,
        }.get(channel_type)

    @staticmethod
    def _subscription_mask(strat):
        from ..events import DataSubscription

        declared = getattr(strat, "subscribe", None)
        if declared is None:
            return DataSubscription.ALL
        try:
            mask = int(declared)
        except (TypeError, ValueError) as exc:
            raise errors.BacktraderError(
                "invalid subscribe mask on strategy %s: %r" % (type(strat).__name__, declared)
            ) from exc
        known = int(DataSubscription.ALL)
        if mask == 0 or mask & ~known:
            raise errors.BacktraderError(
                "invalid subscribe mask on strategy %s: %r" % (type(strat).__name__, declared)
            )
        return mask

    def _dispatch_feed_event(self, data, channel_type, feed):
        """Broker processing and strategy notification for one observation."""
        processor = getattr(self._broker, "process_" + channel_type, None)
        if processor is not None:
            processor(data, data=feed)
        self._deliver_broker_notifications()

        for strat in self.runningstrats:
            bit = self._subscription_bit(channel_type)
            if bit is not None and not (self._subscription_mask(strat) & bit):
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

    def _commit_bar_batch(self, dtnum, entries):
        """Commit one strategy minute: lines, notify_bar, then one step."""
        for feed, bar in entries:
            feed._commit_bar(dtnum, bar)
        if self._timerscheat:
            self._check_timers(self.runningstrats, dtnum, cheat=True)
            if self._event_stop:
                return
        if self.p.cheat_on_open:
            for strat in self.runningstrats:
                strat._next_open()
                if self._event_stop:
                    return
        for feed, bar in entries:
            processor = getattr(self._broker, "process_bar", None)
            if processor is not None:
                processor(bar, data=feed)
        self._deliver_broker_notifications()
        if self._timers:
            self._check_timers(self.runningstrats, dtnum, cheat=False)
            if self._event_stop:
                return

        barbit = self._subscription_bit("bar")
        for feed, bar in entries:
            for strat in self.runningstrats:
                if not (self._subscription_mask(strat) & barbit):
                    continue
                strat._event_count += 1
                if hasattr(strat, "_register_hft_data"):
                    strat._register_hft_data(feed)
                strat.notify_bar(bar)
                strat._notify_bar_to_observers(bar)

        for strat in self.runningstrats:
            if self._subscription_mask(strat) & barbit:
                strat._next()
                if self._event_stop:
                    return

    def _run_event_feeds(self, runstrats):
        """Run the standard entry with event feeds until finite sources end."""
        feeds = self._event_feeds()
        for feed in feeds:
            start = getattr(feed, "_start_event_source", None)
            if start is not None:
                start()

        previous_quicknotify = self.p.quicknotify
        previous_strategy_quicknotify = [
            getattr(strat, "_quicknotify", None) for strat in runstrats
        ]
        self.p.quicknotify = True
        for strat in runstrats:
            strat._quicknotify = True
        committed: dict[tuple, tuple] = {}
        last_bar_time = None
        try:
            while not self._event_stop:
                heads = []
                for feed in feeds:
                    state, item = feed._peek_event()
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
                    popped_state, payload = feed._pop_event()
                    if popped_state != EVENT:
                        raise RuntimeError("iter75 pop changed event state")
                    self._dispatch_feed_event(payload[1][0], payload[1][1], feed)
                else:
                    # Bars at the same close time form one strategy minute even
                    # when their feed registration order differs.  Only feeds
                    # whose head is this exact close time participate.
                    target = chosen[0][2][1][0]
                    if last_bar_time is not None and target < last_bar_time:
                        raise ValueError("event bar time moved backwards")
                    if last_bar_time is not None and target > last_bar_time:
                        committed.clear()
                    available_at = minkey[0]
                    batch = [
                        h
                        for h in heads
                        if h[1] == BAR and h[2][1][0] == target and h[2][0][0] == available_at
                    ]
                    entries = []
                    for feed, state, item in batch:
                        # Drain consecutive same-time rows before any visible
                        # delivery so a conflicting duplicate fails first.
                        while state == BAR and item[1][0] == target:
                            popped_state, payload = feed._pop_event()
                            if popped_state != BAR:
                                raise RuntimeError("iter75 pop changed bar state")
                            bar = payload[1][1]
                            identity = (id(feed), getattr(bar, "symbol", ""), target)
                            values = tuple(
                                getattr(bar, field, 0.0)
                                for field in (
                                    "open",
                                    "high",
                                    "low",
                                    "close",
                                    "volume",
                                    "openinterest",
                                )
                            )
                            previous = committed.get(identity)
                            if previous is not None:
                                if previous != values:
                                    raise ValueError(
                                        "conflicting duplicate bar for %s at %s"
                                        % (getattr(bar, "symbol", ""), target)
                                    )
                            else:
                                if last_bar_time is not None and target < last_bar_time:
                                    raise ValueError("event bar time moved backwards")
                                if last_bar_time == target:
                                    raise ValueError(
                                        "late bar arrived after its strategy clock advanced"
                                    )
                                committed[identity] = values
                                entries.append((feed, bar))
                            state, item = feed._peek_event()
                    if entries:
                        last_bar_time = target
                        self._commit_bar_batch(target, entries)
        finally:
            self.p.quicknotify = previous_quicknotify
            for strat, previous in zip(runstrats, previous_strategy_quicknotify, strict=False):
                if previous is None:
                    if hasattr(strat, "_quicknotify"):
                        del strat._quicknotify
                else:
                    strat._quicknotify = previous

        self._deliver_broker_notifications()
