"""exit_all_variants(): exits open trades at live price, reports those with no quote."""
import contextlib
import sys
import types

# dashboard_view imports streamlit/plotly at module level, but exit_all_variants()
# itself uses neither. Stub them so the helper can be tested without the UI deps.
for _name in ("streamlit", "plotly", "plotly.graph_objects"):
    sys.modules.setdefault(_name, types.ModuleType(_name))
sys.modules["plotly"].graph_objects = sys.modules["plotly.graph_objects"]

import engine.broker as broker
import engine.dashboard_view as dv


class _Quote:
    def __init__(self, last_price):
        self.last_price = last_price


class _Acct:
    def __init__(self, prices):
        self._prices = prices  # symbol -> price, or raise if missing

    def fetch_quotes_batch(self, symbols):
        sym = symbols[0]
        if sym not in self._prices:
            raise RuntimeError("no quote")
        return [_Quote(self._prices[sym])]


def _setup(monkeypatch, open_trades, prices):
    monkeypatch.setattr(dv.config, "all_variant_ids", lambda: list(open_trades.keys()))
    monkeypatch.setattr(dv.db, "get_open_trade", lambda vid: open_trades.get(vid))
    monkeypatch.setattr(dv.db, "acquire_trade_lock", lambda vid: contextlib.nullcontext())
    monkeypatch.setattr(dv, "get_configured_accounts",
                        lambda: {"groww": [_Acct(prices)], "angelone": []})
    calls = []
    monkeypatch.setattr(broker, "exit_position",
                        lambda vid, tid, qty, price, reason: calls.append((vid, tid, price, reason)))
    return calls


def test_exits_open_trades_with_quote(monkeypatch):
    trades = {
        "bot_500/trailing_ema": {"id": 1, "symbol": "AAA", "quantity": 10},
        "bot_500/trailing_atr": {"id": 2, "symbol": "BBB", "quantity": 5},
    }
    calls = _setup(monkeypatch, trades, {"AAA": 100.0, "BBB": 50.0})
    result = dv.exit_all_variants()
    assert result == {"exited": ["AAA", "BBB"], "no_quote": []}
    assert calls == [("bot_500/trailing_ema", 1, 100.0, "MANUAL_EXIT"),
                     ("bot_500/trailing_atr", 2, 50.0, "MANUAL_EXIT")]


def test_no_quote_is_skipped_not_exited(monkeypatch):
    trades = {"bot_500/ema30_15m": {"id": 3, "symbol": "CCC", "quantity": 7}}
    calls = _setup(monkeypatch, trades, {})  # no price for CCC -> fetch raises
    result = dv.exit_all_variants()
    assert result == {"exited": [], "no_quote": ["CCC"]}
    assert calls == []


def test_variant_without_open_trade_is_ignored(monkeypatch):
    trades = {
        "bot_500/trailing_ema": None,
        "bot_500/trailing_atr": {"id": 9, "symbol": "DDD", "quantity": 1},
    }
    calls = _setup(monkeypatch, trades, {"DDD": 10.0})
    result = dv.exit_all_variants()
    assert result == {"exited": ["DDD"], "no_quote": []}
    assert len(calls) == 1
