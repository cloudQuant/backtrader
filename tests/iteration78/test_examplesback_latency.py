"""The 003 example must explicitly choose the BBO latency simulation policy."""

import csv
import importlib.util
import json
import sys
from pathlib import Path
from zipfile import ZipFile

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[2]
PATH = ROOT / "examples/backtest/003_hft_notebook_examples/prepare_data.py"


def load_prepare():
    spec = importlib.util.spec_from_file_location("i78_003_prepare_latency", PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def sources(tmp_path, symbol):
    date = "2024-01-01"
    base = 1704067200000
    book = tmp_path / f"{symbol}-bookTicker-{date}.zip"
    trade = tmp_path / f"{symbol}-trades-{date}.zip"
    spot = tmp_path / f"{symbol}-spot-trades-{date}.zip"
    with ZipFile(book, "w") as z:
        z.writestr(
            "book.csv",
            "transaction_time,event_time,best_bid_price,best_bid_qty,best_ask_price,best_ask_qty\n"
            f"{base+2000},{base+2100},100,2,101,3\n{base+3000},{base+3100},101,2,102,3\n",
        )
    with ZipFile(trade, "w") as z:
        z.writestr(
            "trades.csv",
            "id,price,qty,time,is_buyer_maker\n"
            f"1,100,1,{base+1000},false\n2,101,1,{base+4000},false\n",
        )
    with ZipFile(spot, "w") as z:
        z.writestr(
            "spot.csv",
            "id,price,qty,quote_qty,time,is_buyer_maker\n"
            f"1,100,1,100,{base+1000},false\n2,101,1,101,{base+4000},false\n",
        )
    return book, trade, spot


@pytest.mark.parametrize("name,symbol", [("btc", "BTCUSDT"), ("glft", "ETHUSDT")])
def test_example_preparation_requires_opt_in_to_unknown_latency(
    tmp_path, monkeypatch, name, symbol
):
    mod = load_prepare()
    book, trade, spot = sources(tmp_path, symbol)
    monkeypatch.setattr(
        mod,
        "_ensure_local_futures_daily",
        lambda root, project, symbol, kind, date, skip: book if kind == "bookTicker" else trade,
    )
    monkeypatch.setattr(mod, "_resolve_local_spot_source", lambda *args: spot)
    monkeypatch.setattr(mod, "_ROLLING_WINDOW", 1)
    monkeypatch.setattr(mod, "_SHIFT", 1)
    prepare = mod._prepare_btc_alpha_dataset if name == "btc" else mod._prepare_glft_dataset
    args = (tmp_path / "out", tmp_path, tmp_path, "2024-01-01", True)
    with pytest.raises(ValueError, match="simulation_zero_before_first"):
        prepare(*args)
    result = prepare(*args, latency_policy="simulation_zero_before_first")
    assert result["latency_policy"] == "simulation_zero_before_first"
    with open(result["ticks"], newline="") as f:
        rows = list(csv.DictReader(f))
    assert [r["latency_provenance"] for r in rows] == [
        "unknown_zero_simulation",
        "causal_historical_estimate",
    ]
    with np.load(result["market_data"]) as archive:
        assert archive["trade_latency_provenance"].tolist() == [
            "unknown_zero_simulation",
            "causal_historical_estimate",
        ]
    if name == "btc":
        for path in (result["basis_precompute"], result["apt_precompute"]):
            with np.load(path) as archive:
                assert archive["availability_contract"].item() == "bucket_end_v1"


def test_cli_policy_and_date_forwarding(monkeypatch, tmp_path, capsys):
    mod = load_prepare()
    assert mod._build_parser().parse_args([]).latency_policy == "require_causal_sample"
    with pytest.raises(SystemExit):
        mod._build_parser().parse_args(["--latency-policy", "zero"])
    calls = []
    monkeypatch.setattr(
        mod, "_prepare_btc_alpha_dataset", lambda *args: calls.append(("btc", args)) or {}
    )
    monkeypatch.setattr(
        mod, "_prepare_glft_dataset", lambda *args: calls.append(("glft", args)) or {}
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "prepare_data.py",
            "--data-root",
            str(tmp_path),
            "--btc-date",
            "2024-03-04",
            "--eth-date",
            "2024-03-05",
            "--latency-policy",
            "simulation_zero_before_first",
        ],
    )
    assert mod.main() == 0
    assert [(name, args[3], args[-1]) for name, args in calls] == [
        ("btc", "2024-03-04", "simulation_zero_before_first"),
        ("glft", "2024-03-05", "simulation_zero_before_first"),
    ]
    assert json.loads(capsys.readouterr().out) == {"btc_alpha": {}, "glft": {}}


def test_example_keeps_converter_symbol_date_validation(tmp_path, monkeypatch):
    mod = load_prepare()
    book, trade, _ = sources(tmp_path, "ETHUSDT")
    wrong = tmp_path / "ETHUSDT-trades-2024-01-02.zip"
    wrong.write_bytes(trade.read_bytes())
    monkeypatch.setattr(
        mod,
        "_ensure_local_futures_daily",
        lambda root, project, symbol, kind, date, skip: book if kind == "bookTicker" else wrong,
    )
    with pytest.raises(ValueError, match="same symbol and date"):
        mod._prepare_glft_dataset(
            tmp_path / "out", tmp_path, tmp_path, "2024-01-01", True, "simulation_zero_before_first"
        )
