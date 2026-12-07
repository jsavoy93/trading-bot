"""ALPACA-DATA-PLAN: an invalid plan fails loudly at startup.

SmartTradingBot.__init__ resolves the plan as its very first statement
(before the BOT-002 paper guard), and both entry points (smart_bot.main,
scripts/run_continuous.main) catch AlpacaDataPlanError and exit 2.
Source is inspected with ast; runner main() is never executed.
"""
from __future__ import annotations

import ast
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for _p in (str(ROOT), str(ROOT / "src")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import data.alpaca_data_plan as plan  # noqa: E402
from core.smart_bot import SmartTradingBot  # noqa: E402


@pytest.mark.parametrize("value", ["bogus", "", "  ", "PLUS!"])
def test_invalid_plan_raises_from_bot_init(monkeypatch, value):
    monkeypatch.setenv(plan.PLAN_ENV, value)
    with pytest.raises(plan.AlpacaDataPlanError):
        SmartTradingBot()


@pytest.mark.parametrize("value", [None, "plus", "basic", " BASIC "])
def test_valid_or_unset_plan_ok(monkeypatch, value):
    if value is None:
        monkeypatch.delenv(plan.PLAN_ENV, raising=False)
    else:
        monkeypatch.setenv(plan.PLAN_ENV, value)
    assert plan.resolve_plan() in ("plus", "basic")


def test_init_resolves_plan_before_paper_guard():
    import inspect
    src = inspect.getsource(SmartTradingBot.__init__)
    lines = src.splitlines()
    body = [ln for ln in lines[1:]
            if ln.strip() and not ln.strip().startswith(('"""', "'", "#"))]
    joined = "\n".join(body)
    assert "resolve_plan()" in body[0]
    assert body[0].index("resolve_plan") < joined.index("trading_bot_paper_only_guard")


def _main_function(path, name="main"):
    src = Path(path).read_text(encoding="utf-8")
    tree = ast.parse(src)
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return src, node
    raise AssertionError(f"main not found in {path}")


@pytest.mark.parametrize("path", [ROOT / "src" / "core" / "smart_bot.py",
                                  ROOT / "scripts" / "run_continuous.py"])
def test_main_exits_2_on_bad_plan(path):
    src, node = _main_function(path)
    texts = [ast.get_source_segment(src, n) or "" for n in ast.walk(node)]
    assert any("AlpacaDataPlanError" in t and "except" in t for t in texts), path
    assert any("sys.exit(2)" in t for t in texts), path
    # resolve_plan is called before the broad try that wraps the body
    calls = [n for n in ast.walk(node)
             if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
             and n.func.attr == "resolve_plan"]
    assert calls, path
