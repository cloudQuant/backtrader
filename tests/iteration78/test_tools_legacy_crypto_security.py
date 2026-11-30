"""Offline checks for the disabled historical crypto order example."""

import ast
import builtins
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "tools/crypto_tests/test_buy_sell_order_strategy.py"


def test_legacy_example_fails_before_imports_or_config_access(capsys):
    source = SCRIPT.read_text(encoding="utf-8")
    seen = []

    def prohibited(*args, **kwargs):
        seen.append(args)
        raise AssertionError("disabled example attempted an import or file access")

    safe_builtins = vars(builtins).copy()
    safe_builtins["__import__"] = prohibited
    safe_builtins["open"] = prohibited
    with pytest.raises(RuntimeError, match="interfaces were retired"):
        exec(
            compile(source, str(SCRIPT), "exec"),
            {"__name__": "__main__", "__builtins__": safe_builtins},
        )
    assert seen == []
    captured = capsys.readouterr()
    assert captured.out == captured.err == ""


def test_example_has_no_direct_configuration_or_store_kwargs_print():
    tree = ast.parse(SCRIPT.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "print"
        ):
            continue
        for argument in node.args:
            assert not (isinstance(argument, ast.Name) and argument.id == "exchange_params")
            assert not (
                isinstance(argument, ast.Attribute)
                and isinstance(argument.value, ast.Name)
                and argument.value.id == "crypto_store"
                and argument.attr == "kwargs"
            )
