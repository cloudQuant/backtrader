"""Offline CLI integration checks for BBO latency policy."""

import csv
import sys
import zipfile

import pytest

from tools import convert_binance_bbo as cli


def _archives(tmp_path):
    book = tmp_path / "BTCUSDT-bookTicker-2024-01-01.zip"
    trades = tmp_path / "BTCUSDT-trades-2024-01-01.zip"
    with zipfile.ZipFile(book, "w") as archive:
        archive.writestr(
            "book.csv",
            "transaction_time,event_time,best_bid_price,best_bid_qty,best_ask_price,best_ask_qty\n2000,2010,99,2,101,3\n",
        )
    with zipfile.ZipFile(trades, "w") as archive:
        archive.writestr("trades.csv", "id,price,qty,time,is_buyer_maker\n1,100,1,1000,false\n")
    return book, trades


def test_default_rejects_trade_before_first_book(tmp_path, monkeypatch):
    book, trades = _archives(tmp_path)
    out = tmp_path / "out"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "convert_binance_bbo.py",
            "--book-ticker-zip",
            str(book),
            "--trades-zip",
            str(trades),
            "--output-dir",
            str(out),
        ],
    )
    with pytest.raises(ValueError, match="No causally available"):
        cli.main()
    assert list(out.iterdir()) == []


def test_explicit_zero_delay_is_marked_as_simulation(tmp_path, monkeypatch):
    book, trades = _archives(tmp_path)
    out = tmp_path / "out"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "convert_binance_bbo.py",
            "--book-ticker-zip",
            str(book),
            "--trades-zip",
            str(trades),
            "--output-dir",
            str(out),
            "--latency-policy",
            "simulation_zero_before_first",
        ],
    )
    assert cli.main() == 0
    with (out / "tick_BTCUSDT_20240101.csv").open(newline="") as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == 1
    assert rows[0]["latency_provenance"] == "unknown_zero_simulation"
    assert rows[0]["latency_reference_timestamp"] == ""
    assert rows[0]["bid_price"] == rows[0]["ask_price"] == ""


def test_cli_documents_and_restricts_policy():
    parser = cli._build_parser()
    help_text = parser.format_help()
    assert "simulation_zero_before_first" in help_text
    assert "not actual receive times" in " ".join(help_text.split())
    assert (
        parser.parse_args(
            ["--book-ticker-zip", "a", "--trades-zip", "b", "--output-dir", "c"]
        ).latency_policy
        == "require_causal_sample"
    )
    with pytest.raises(SystemExit):
        parser.parse_args(
            [
                "--book-ticker-zip",
                "a",
                "--trades-zip",
                "b",
                "--output-dir",
                "c",
                "--latency-policy",
                "future",
            ]
        )
