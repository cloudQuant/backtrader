# 003 — HFT notebook examples

`prepare_data.py` uses local Binance public-data ZIP files by default and never
requests the network unless `--download` is explicitly supplied. `--skip-download`
remains an explicit local-only option. Set `BINANCE_PUBLIC_DATA_DIR` or pass
`--binance-project-root`; its `data/` directory is the default source, while
`--binance-source-root` overrides it. Relative external paths are relative to
the current working directory. `--data-root` selects the prepared output directory
(default: this example's `data/` directory).

```console
python examples/backtest/003_hft_notebook_examples/prepare_data.py --binance-source-root /path/to/data --prepare-glft
python examples/backtest/003_hft_notebook_examples/run_backtrader.py --strategy glft_market_making --data-root /path/to/prepared
```

Missing source or prepared data exits 2 with a BLOCKED message. The comparison
and hftbacktest entrypoints also require a compatible optional `hftbacktest`
installation. Downloads and provider behavior are not exercised by local tests.

## Timing provenance and latency policy

The default `--latency-policy require_causal_sample` requires each trade to
have a previously available book delay sample; preparation fails if a trade
has no such sample. To retain those trades only for a zero-delay **simulation**,
explicitly pass `--latency-policy simulation_zero_before_first` when preparing
the data. This is an assumption, not an observed local receive time.

The source archives do not provide measured local trade receive timestamps.
CSV and NPZ output preserve per-trade timing provenance; book `event_time` is
an exchange timestamp proxy, not a measured local receive time. The generated
latency archive is synthetic too. Results derived from these inputs must be
interpreted as simulations.

BTC preparation and runners both default to `2024-01-02`; use the same
`--btc-date YYYY-MM-DD` at preparation and at each BTC runner when choosing
another date. Basis and APT precomputations carry the `bucket_end_v1`
availability contract: regenerate older precomputed NPZ files before use.
