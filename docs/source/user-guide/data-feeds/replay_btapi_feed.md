# ReplayBtApiFeed

`ReplayBtApiFeed` reads a `ReplayMarketTickPort` in a local, read-only replay.
It defaults to `TimeFrame.Ticks` with compression `1` and emits one line row
per replay tick. Passing a different timeframe or compression to the feed is
an error: use Cerebro's `resampledata` explicitly when a strategy needs bars.
The replay port must supply delta-volume ticks. Cumulative or unknown volume
semantics are rejected because those values cannot be interpreted as the
volume traded on each tick without an additional source contract. The source's
EOF watermark is validated by the replay adapter; no live market or account
authority is inferred from a replay.

```python
feed = bt.feeds.ReplayBtApiFeed(
    dataname="SA701", replay_market_tick_port=replay_port
)
cerebro.resampledata(feed, timeframe=bt.TimeFrame.Minutes, compression=1)
```

The generic Backtrader resampler's end-of-input flush does not establish that
a partial final bucket was covered by the replay watermark. Consumers that
require a fully observed final bar must check the watermark against that
bucket's end rather than treating the flush as source evidence.
