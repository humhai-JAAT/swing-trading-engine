"""One regression check per finding of the 2026-12-25 audit (numbers match its bug list)."""

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pandas as pd
import pytest
import pytz

from common.metrics import expectancy
from engine import (broker, broker_accounts, config, db, live_feed, metrics, scheduler, stage1_ranking,
                    stage2_candles, variant_engine)
from engine.candles import last_closed_candle_start, resample_complete

IST = pytz.timezone("Asia/Kolkata")
EMA, ATR, EMA30 = config.all_variant_ids()
S = config.DEFAULTS


def _ts(value):
    return pd.Timestamp(value, tz=IST)


def _bars(starts, price=100.0, **cols):
    df = pd.DataFrame({c: price for c in ("Open", "High", "Low", "Close")},
                      index=pd.DatetimeIndex([_ts(s) for s in starts]))
    return df.assign(**cols)


@pytest.fixture
def clock(tmp_path, monkeypatch):
    """Empty SQLite DB plus one clock for every module, at Wed 23 Dec 2026 14:16:30 IST."""
    class Clock(datetime):
        at = _ts("2026-12-23 14:16:30")

        @classmethod
        def now(cls, tz=None):
            return cls.at.to_pydatetime()

    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(db, "_engine", None)
    monkeypatch.setattr(db, "_sqlite_path", lambda: tmp_path / "test.db")
    monkeypatch.setattr(variant_engine, "datetime", Clock)
    monkeypatch.setattr(live_feed, "datetime", Clock)
    monkeypatch.setattr(scheduler, "_now_ist", Clock.now)
    monkeypatch.setattr(db, "_now", Clock.now)
    db.init_db()
    yield Clock
    db.get_engine().dispose()


class Account:
    account_id = "fake"

    def __init__(self, hourly=None, five_min=None):
        self.data = {"1h": hourly, "5m": five_min}
        self.calls = []

    def fetch_candles(self, symbol, interval, period_days):
        self.calls.append(interval)
        return self.data.get(interval)

    def _load_symbol_to_token(self):
        return {"X": "7"}


def _enter(variant_id=EMA):
    return db.open_trade(variant_id, "X", 100.0, 10, 1000.0, 1.0, "arm")


def _manage(variant_id, bars, account, now):
    return variant_engine.manage_open_position(
        variant_id, config.VARIANTS_BY_KEY[variant_id.split("/")[1]], db.get_open_trade(variant_id), S,
        now, (account, bars, []))


def _tick(account, price, when):
    feed = Mock()
    feed.get_all_feed.return_value = {"ltp": {"NSE": {"CASH": {
        "7": {"ltp": price, "tsInMillis": _ts(when).timestamp() * 1000}}}}}
    live_feed._poll_once(account, feed)


@pytest.mark.parametrize("now, minutes, expected", [
    ("2026-12-23 14:14:59", 60, "2026-12-23 12:15"),
    ("2026-12-23 14:16", 60, "2026-12-23 13:15"),
    ("2026-12-23 15:29", 60, "2026-12-23 14:15"),
    ("2026-12-23 15:30", 60, "2026-12-23 15:15"),
    ("2026-12-23 09:16", 60, "2026-12-22 15:15"),
    ("2026-12-28 09:16", 60, "2026-12-24 15:15"),  # over a weekend and Christmas
    ("2026-12-23 09:25", 10, "2026-12-23 09:15"),
    ("2026-12-23 18:00", 10, "2026-12-23 15:25"),
])
def test_last_closed_candle(now, minutes, expected):
    assert last_closed_candle_start(_ts(now), minutes) == _ts(expected)


@pytest.mark.parametrize("last, entered", [("2026-12-23 11:15", 0), ("2026-12-23 13:15", 3)])
def test_01_only_the_newest_closed_candle_can_enter(clock, monkeypatch, last, entered):
    days = [d for d in pd.bdate_range(end="2026-12-23", periods=90)]
    starts = [f"{d.date()} {h:02d}:15" for d in days for h in range(9, 16)]
    df = _bars([s for s in starts if _ts(s) <= _ts(last)])
    df.iloc[-1] = 105.0
    _stub_scan(monkeypatch, Account(hourly=df))
    result = scheduler.run_full_scan_cycle(S)
    assert len(result["entered_variants"]) == entered
    assert any("missing the 23 Dec 13:15 candle" in w for w in result["warnings"]) == (entered == 0)


def _stub_scan(monkeypatch, account):
    quotes = pd.DataFrame({"symbol": ["X"], "last_price": [111.0], "pct_change": [5.0]})
    monkeypatch.setattr(scheduler.nse_universe, "get_universe_symbols", lambda *a, **k: {"X"})
    monkeypatch.setattr(stage1_ranking, "fetch_ranking_data", lambda *a, **k: stage1_ranking.Stage1Result(quotes))
    monkeypatch.setattr(stage2_candles, "get_configured_accounts", lambda: {"groww": [account], "angelone": []})


def test_02_price_from_before_entry_cannot_stop_out(clock):
    _enter()
    r = _manage(EMA, _bars(["2026-12-23 14:15"], 90.0), Account(), clock.now())
    assert r["action"] == "hold" and "reason" not in r
    assert db.get_open_trade(EMA)["trough_price"] == 100.0
    later = _ts("2026-12-23 14:30").to_pydatetime()
    assert "no_price_since_entry" in _manage(EMA, _bars(["2026-12-23 14:15"], 90.0), Account(), later)["reason"]


@pytest.mark.parametrize("variant_id, reason", [(EMA, "EMA_TRAIL_EXIT"), (ATR, "ATR_TRAIL_EXIT"),
                                                (EMA30, "EMA30_15M_EXIT")])
def test_trailing_exit_waits_for_todays_price(clock, variant_id, reason):
    trade_id = _enter(variant_id)
    if variant_id != EMA30:
        db.mark_target_hit(variant_id, trade_id, "2026-12-23T14:17:00+05:30")
    db.update_price_extremes(variant_id, trade_id, 130.0, 100.0)
    hours = [f"2026-12-{d} {h:02d}:15" for d in (21, 22, 23) for h in range(9, 16)]
    hourly = _bars(hours, 120.0)
    hourly.iloc[-2:] = [[130.0] * 4, [104.0] * 4]
    five = _bars(pd.date_range("2026-12-23 09:15", "2026-12-23 15:25", freq="5min"), 120.0)
    five.iloc[-1] = 104.0
    account = Account(hourly=hourly, five_min=five)
    clock.at = _ts("2026-12-24 09:15:40")
    held = _manage(variant_id, _bars(["2026-12-23 15:29"], 104.0), account, clock.now())
    assert held["action"] == "hold" and held["reason"].startswith(f"{reason} waiting for a current price")
    r = _manage(variant_id, _bars(["2026-12-23 15:29", "2026-12-24 09:15"], [104.0, 107.0]), account, clock.now())
    assert (r["reason"], r["price"]) == (reason, pytest.approx(107.0 * (1 - variant_engine.SLIPPAGE_PCT / 100)))


@pytest.mark.parametrize("now, tick_at, exits", [
    ("2026-12-23 18:00", "2026-12-23 17:59:59", False),   # market closed
    ("2026-12-24 09:20", "2026-12-23 15:29", False),      # yesterday's last tick
    ("2026-12-23 14:17", "2026-12-23 14:16:20", False),   # recent, but before the entry
    ("2026-12-23 14:17", "2026-12-23 14:16:59", True),
])
def test_03_only_a_live_tick_can_exit(clock, now, tick_at, exits):
    _enter()
    clock.at = _ts(now)
    _tick(Account(), 90.0, tick_at)
    assert (db.get_open_trade(EMA) is None) == exits


def test_04_second_close_is_rejected(clock):
    trade_id = _enter()
    db.close_trade(EMA, trade_id, 98.0, "STOP_LOSS", 1.0)
    with pytest.raises(ValueError, match="already closed"):
        db.close_trade(EMA, trade_id, 105.0, "MANUAL_EXIT", 1.0)
    row = db.get_closed_trades(EMA).iloc[0]
    assert (row["exit_reason"], row["net_pnl"]) == ("STOP_LOSS", -22.0)


@pytest.mark.parametrize("status, extra, shown", [
    ("OK", {}, "success"), ("OK", {"warnings": "w"}, "warning"),
    ("ERROR", {"error": "boom"}, "error"), ("SKIPPED", {"message": "full"}, "info"),
])
def test_05_banner_is_green_only_for_a_clean_scan(clock, monkeypatch, status, extra, shown):
    from engine import dashboard_view
    st = Mock()
    monkeypatch.setattr(dashboard_view, "st", st)
    db.log_cycle(status, stage="entry_scan", **extra)
    dashboard_view.render_warning_banner()
    assert [name for name, _, _ in st.method_calls] == [shown]


def test_06_atr_verdict_on_a_candle_does_not_change_later(clock):
    trade_id = _enter(ATR)
    db.mark_target_hit(ATR, trade_id, "2026-12-23T14:17:00+05:30")
    starts = [f"2026-12-{d} {h:02d}:15" for d in (17, 18, 21, 22, 23) for h in range(9, 16)][:-1]
    account = Account(hourly=_bars(starts, 105.0, High=106.0, Low=104.0))  # ATR 2: exit needs a 3 pt pullback
    for now, price in (("15:16", 105.0), ("15:18", 110.0)):
        clock.at = _ts(f"2026-12-23 {now}")
        assert _manage(ATR, _bars([f"2026-12-23 {now}"], price), account, clock.now())["action"] == "hold"
    assert db.get_open_trade(ATR)["peak_price"] == 110.0


def test_07_incomplete_closed_candle_is_dropped_but_forming_and_short_ones_stay():
    quarters = ["2026-12-22 15:15", "2026-12-23 09:15", "2026-12-23 09:30", "2026-12-23 09:45", "2026-12-23 10:00",
                "2026-12-23 10:15", "2026-12-23 11:15"]
    out = resample_complete(_bars(quarters), 60, 15, _ts("2026-12-23 11:20"), "X")
    assert list(out.index) == [_ts("2026-12-22 15:15"), _ts("2026-12-23 09:15"), _ts("2026-12-23 11:15")]


def _groww(monkeypatch, respond):
    account = broker_accounts.GrowwAccount("groww_test", "key", "secret")
    client = SimpleNamespace(get_historical_candles=respond)
    monkeypatch.setattr(account, "_get_client", lambda: client)
    return account


@pytest.mark.parametrize("interval, limit", [("1h", 90), ("5m", 30)])
def test_08_groww_history_is_paged_within_its_limit(monkeypatch, interval, limit):
    windows = []

    def respond(**kw):
        start, end = pd.Timestamp(kw["start_time"]), pd.Timestamp(kw["end_time"])
        assert (end - start).days < limit and kw["timeout"]
        windows.append((start, end))
        return {"candles": [[str(t), 1, 1, 1, 1, 1, None] for t in (start.ceil("15min"), end.floor("15min"))]}

    df = _groww(monkeypatch, respond).fetch_candles("X", interval, 150)
    assert (windows[-1][1] - windows[0][0]).days == 150
    assert all(a[1] == b[0] for a, b in zip(windows, windows[1:]))
    assert df.index.is_unique and df.index.is_monotonic_increasing


def test_08_a_failed_page_fails_the_fetch(monkeypatch):
    respond = Mock(side_effect=[{"candles": [["2026-10-01T09:15:00", 1, 1, 1, 1, 1, None]]}, RuntimeError("429")])
    assert _groww(monkeypatch, respond).fetch_candles("X", "1h", 150) is None


def test_08_stale_primary_history_is_replaced_and_reported():
    old, new = Account(hourly=_bars(["2026-12-23 12:15"])), Account(hourly=_bars(["2026-12-23 13:15"]))
    r = stage2_candles.fetch_candle_history(["X"], primary_accounts=[old], fallback_accounts=[new],
                                            expected_candle=_ts("2026-12-23 13:15"))
    assert r.candles_by_symbol["X"].index[-1] == _ts("2026-12-23 13:15")
    assert "1/1 symbols needed fallback" in r.warnings[0]


def test_09_drawdown_is_chronological_and_starts_from_zero(clock):
    for minute, (exit_price, drawdown) in enumerate([(90.0, -100.0), (130.0, -100.0), (80.0, -200.0)]):
        clock.at = _ts(f"2026-12-23 14:{20 + minute}")
        db.close_trade(EMA, db.open_trade(EMA, "X", 100.0, 10, 1000.0, 0.0, None), exit_price, "T", 0.0)
        assert metrics.get_summary(EMA, 50000)["max_drawdown"] == pytest.approx(drawdown)


def test_10_expectancy_counts_break_even_trades_as_zero():
    assert expectancy(pd.Series([100.0, 0.0, -50.0])) == pytest.approx(50 / 3)


@pytest.mark.parametrize("variant_id, reason", [(EMA, "no_60m_history"), (EMA30, "no_10m_history")])
def test_11_missing_exit_history_reaches_the_cycle_log(clock, monkeypatch, variant_id, reason):
    trade_id = _enter(variant_id)
    if variant_id == EMA:
        db.mark_target_hit(variant_id, trade_id, "2026-12-23T14:17:00+05:30")
    clock.at = _ts("2026-12-23 14:30")
    monkeypatch.setattr(variant_engine, "fetch_minute_candles",
                        lambda symbol: (Account(), _bars(["2026-12-23 14:29"], 104.0), []))
    scheduler.run_position_management_cycle(S)
    assert reason in db.get_cycle_logs().iloc[0]["warnings"]


def test_11_hourly_trailing_falls_back_to_another_account(clock, monkeypatch):
    good = Account(hourly=_bars(["2026-12-23 13:15"]))
    monkeypatch.setattr(variant_engine, "_position_data_accounts", lambda: [good])
    df, problem = variant_engine._closed_candles(Account(), "X", 60, 1)
    assert len(df) == 1 and problem is None


def test_12_history_is_fetched_once_per_candle(clock, monkeypatch):
    for variant_id in (EMA, ATR):
        db.mark_target_hit(variant_id, _enter(variant_id), "2026-12-23T14:17:00+05:30")
    starts = [f"2026-12-{d} {h:02d}:15" for d in (21, 22, 23) for h in range(9, 16)][:-2]
    account = Account(hourly=_bars(starts, 104.0))
    decide = Mock(wraps=variant_engine.locked_decide_and_exit)
    monkeypatch.setattr(live_feed, "locked_decide_and_exit", decide)
    for second in (10, 12, 14):
        clock.at = _ts(f"2026-12-23 14:18:{second}")
        _tick(account, 104.0, "2026-12-23 14:18:09")
    assert decide.call_count == 2            # one new tick x two variants; the repeats are ignored
    _tick(account, 104.5, "2026-12-23 14:18:13")
    assert decide.call_count == 4
    assert account.calls == ["1h"]           # shared by both variants and both ticks
    clock.at = _ts("2026-12-23 15:15:20")
    _tick(account, 104.0, "2026-12-23 15:15:19")
    assert account.calls == ["1h", "1h"]     # next candle closed (still missing here): one attempt, then wait


def test_13_no_fetching_when_every_variant_is_in_a_position(clock, monkeypatch):
    for variant_id in (EMA, ATR, EMA30):
        _enter(variant_id)
    ranking = Mock()
    monkeypatch.setattr(stage1_ranking, "fetch_ranking_data", ranking)
    assert scheduler.run_full_scan_cycle(S)["reason"] == "all_positions_open"
    ranking.assert_not_called()
    assert db.get_cycle_logs().iloc[0]["status"] == "SKIPPED"


@pytest.mark.parametrize("capital, price", [(1000, 99.7), (50000, 99.7), (4000, 0.5)])
def test_14_order_plus_charges_fits_the_capital(clock, capital, price):
    t = broker.enter_position(EMA, "X", price, capital, None)
    assert t["quantity"] * price + t["entry_charges"] <= capital


def test_15_dashboard_keeps_refreshing_while_flat(clock):
    from engine import dashboard_view
    assert dashboard_view.get_refresh_interval() == dashboard_view.REFRESH_SECONDS
