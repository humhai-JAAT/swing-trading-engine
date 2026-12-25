"""Per-variant exit logic — 3 variants (1 universe-bot x 3 exit styles), each
run against the SHARED data Stage 1/Stage 2 fetched once per cycle. No subh30
checkpoints, no intraday square-off — CNC carry-forward.

'ema' / 'atr': stop-loss and target are fixed %. Touching the target records
when it happened (target_hit_at); from then on the target level is a hard floor
(a 1-minute low at or below it exits there), and the trailing MECHANISM runs on
1H candles that closed after the touch:
  'ema' — exits when a 1H candle closes below its own EMA9.
  'atr' — exits when a 1H candle closes more than atr_multiplier*ATR below the
          peak reached between entry and that candle's close.
'ema30_15m' (2026-11-15; timeframe 15m->10m on 2026-12-09, key/table kept):
fixed stop-loss for the WHOLE trade, no target, no floor; exits when a 10-minute
candle that closed after entry closes below its EMA30. Trailing/EMA exits fill
at the current price, not at the candle close.
"""

from datetime import datetime, timedelta

import pandas as pd
import pytz

from common import indicators
from common.helpers import get_logger
from engine import broker, config, db, strategy
from engine.broker_accounts import BrokerAccount, get_configured_accounts
from engine.candles import candle_closes_at, last_closed_candle_start, resample_complete
from engine.stage2_candles import CALENDAR_FETCH_DAYS

logger = get_logger(__name__)
IST = pytz.timezone("Asia/Kolkata")

_TRAIL_EXIT_REASON = {"ema": "EMA_TRAIL_EXIT", "atr": "ATR_TRAIL_EXIT"}

SLIPPAGE_PCT = 0.05
NO_PRICE_GRACE = timedelta(minutes=5)  # how long 1-minute bars may lag before that counts as missing prices


def discard_incomplete_candle(df: pd.DataFrame, minutes: int = 60) -> pd.DataFrame:
    """Drop the last row if that candle has not closed yet."""
    if df is None or df.empty:
        return df
    if datetime.now(IST) < candle_closes_at(df.index[-1], minutes):
        return df.iloc[:-1]
    return df


def drop_bad_ticks(df: pd.DataFrame, max_wick_pct: float = 1.5) -> pd.DataFrame:
    """Clip a single bar's wick to its body when it extends more than
    max_wick_pct beyond the body. A phantom 1m tick (a one-minute spike that
    immediately recovers) once logged a false 2.7% low on BHARTIARTL and nearly
    fired a bogus STOP_LOSS. A real directional move carries the body (Open/Close)
    with it, so its wick-vs-body stays small and is left untouched.
    ponytail: fixed 1.5% single-bar wick cap; tune per universe volatility if it
    ever clips a genuine move."""
    if df is None or df.empty:
        return df
    df = df.copy()
    body_low = df[["Open", "Close"]].min(axis=1)
    body_high = df[["Open", "Close"]].max(axis=1)
    df["Low"] = df["Low"].clip(lower=body_low * (1 - max_wick_pct / 100))
    df["High"] = df["High"].clip(upper=body_high * (1 + max_wick_pct / 100))
    return df


def _timestamp_ist(time_str: str) -> pd.Timestamp:
    ts = pd.Timestamp(time_str)
    return IST.localize(ts) if ts.tzinfo is None else ts.tz_convert(IST)


def check_ema9_trail_exit(candle_df: pd.DataFrame) -> float | None:
    if candle_df is None or candle_df.empty or len(candle_df) < 10:
        return None
    ema9 = indicators.ema(candle_df["Close"], 9)
    last_close = float(candle_df["Close"].iloc[-1])
    if last_close < float(ema9.iloc[-1]):
        return last_close
    return None


def check_atr_trail_exit(candle_df: pd.DataFrame, peak_price: float, atr_period: int,
                          atr_multiplier: float) -> float | None:
    """`peak_price` is the peak as of the last candle's close, not the live one: a
    later high must not turn an already-judged close into an exit."""
    if candle_df is None or candle_df.empty or len(candle_df) < atr_period + 1:
        return None
    atr_series = indicators.atr(candle_df, atr_period)
    last_close = float(candle_df["Close"].iloc[-1])
    last_atr = float(atr_series.iloc[-1])
    if (peak_price - last_close) >= atr_multiplier * last_atr:
        return last_close
    return None


EMA30_15M_PERIOD = 30
# 2026-12-09 (user): timeframe changed 15m -> 10m. Variant key / DB table stay
# `ema30_15m` (user: keep names, change only the calculation). Neither broker
# serves 10m candles natively, so fetch 5m and resample to 10m aligned to the
# 09:15 session open (edges at 09:15, 09:25, ...).
EMA30_SRC_MINUTES = 5
EMA30_15M_MINUTES = 10
EMA30_FETCH_DAYS = 25  # ~640 10m candles: far past EMA30 warm-up, and one Groww request (5m limit is 30 days)


def check_ema30_15m_exit(candle_df: pd.DataFrame) -> float | None:
    """ema30_15m variant: the last CLOSED 10m candle closed below its EMA30."""
    if candle_df is None or candle_df.empty or len(candle_df) < EMA30_15M_PERIOD + 1:
        return None
    ema30 = indicators.ema(candle_df["Close"], EMA30_15M_PERIOD)
    last_close = float(candle_df["Close"].iloc[-1])
    if last_close < float(ema30.iloc[-1]):
        return last_close
    return None


def _position_data_accounts() -> list[BrokerAccount]:
    accounts = get_configured_accounts()
    return accounts["groww"] + accounts["angelone"]


CANDLE_SETTLE_SECONDS = 15   # let the broker finish publishing a candle before asking for it
HISTORY_RETRY_SECONDS = 30   # wait between attempts while the newest candle is still missing
_history_cache: dict[tuple[str, int], tuple["pd.DataFrame | None", datetime]] = {}


def _closed_candles(first: BrokerAccount, symbol: str, minutes: int,
                    min_bars: int) -> "tuple[pd.DataFrame | None, str | None]":
    """Closed 60m or 10m candles, plus a description of what is wrong with them (None
    when current). Asks `first` (the account that served the price), then every other
    account until one has the newest closed candle. Cached until the next candle closes,
    so the 2-second feed poll does not refetch history on every tick."""
    now = datetime.now(IST)
    expected = last_closed_candle_start(now - timedelta(seconds=CANDLE_SETTLE_SECONDS), minutes)
    df, tried_at = _history_cache.get((symbol, minutes), (None, None))
    is_current = df is not None and df.index[-1] >= expected
    if not is_current and (tried_at is None or (now - tried_at).total_seconds() >= HISTORY_RETRY_SECONDS):
        interval, period_days = ("1h", CALENDAR_FETCH_DAYS) if minutes == 60 else ("5m", EMA30_FETCH_DAYS)
        for account in [first] + [a for a in _position_data_accounts() if a is not first]:
            try:
                fetched = account.fetch_candles(symbol, interval=interval, period_days=period_days)
            except Exception as e:
                logger.warning(f"[{getattr(account, 'account_id', '?')}] {interval} candles failed for {symbol}: {e}")
                continue
            if fetched is None or fetched.empty:
                continue
            if minutes != 60:  # no broker serves 10m aligned to 09:15
                fetched = resample_complete(fetched, minutes, EMA30_SRC_MINUTES, now, symbol)
            fetched = fetched[fetched.index <= expected]
            if not fetched.empty and (df is None or fetched.index[-1] > df.index[-1]):
                df = fetched
            if df is not None and df.index[-1] >= expected:
                break
        _history_cache[(symbol, minutes)] = (df, now)

    if df is None:
        return None, f"no_{minutes}m_history"
    if df.index[-1] < expected:
        return df, f"stale_{minutes}m_history: last candle {df.index[-1]:%d %b %H:%M}, expected {expected:%d %b %H:%M}"
    if len(df) < min_bars:
        return df, f"short_{minutes}m_history: {len(df)} of {min_bars} candles"
    return df, None


def _ema30_15m_exit(since_entry: pd.DataFrame, stop_price: float, account: BrokerAccount, symbol: str,
                    entry_time: pd.Timestamp, price: float) -> "tuple[str | None, float, str | None]":
    """Fixed stop for the whole trade (no target, no floor); otherwise exit when a 10m candle
    that closed after entry closes below its EMA30. Returns (reason, exit_price, data_problem)."""
    for _, row in since_entry.iterrows():
        if row["Low"] <= stop_price:
            return "STOP_LOSS", min(stop_price, float(row["Open"])), None
    df_10m, problem = _closed_candles(account, symbol, EMA30_15M_MINUTES, EMA30_15M_PERIOD + 1)
    if df_10m is None or candle_closes_at(df_10m.index[-1], EMA30_15M_MINUTES) <= entry_time:
        return None, price, problem  # no 10m candle has closed since entry yet
    if check_ema30_15m_exit(df_10m) is not None:
        return "EMA30_15M_EXIT", price, None  # fills at the current price, not the candle close
    return None, price, problem


def fetch_minute_candles(symbol: str) -> "tuple[BrokerAccount | None, pd.DataFrame | None, list[str]]":
    failed_accounts = []
    for account in _position_data_accounts():
        try:
            df = account.fetch_candles(symbol, interval="1m", period_days=1)
        except Exception as e:
            failed_accounts.append(f"{account.account_id}: {e}")
            continue
        if df is not None and not df.empty:
            return account, df, failed_accounts
        failed_accounts.append(f"{account.account_id}: empty response")
    return None, None, failed_accounts


def manage_open_position(variant_id: str, variant_cfg: dict, trade: dict, settings: dict,
                          now: datetime, minute_data: tuple | None = None) -> dict:
    symbol = trade["symbol"]
    account, df_1m, failed_accounts = minute_data or fetch_minute_candles(symbol)
    if account is None:
        reason = "no_price_data" if failed_accounts else "no_broker_account_configured"
        return {"action": "hold", "reason": reason, "symbol": symbol, "failed_accounts": failed_accounts}

    return locked_decide_and_exit(variant_id, variant_cfg, trade, settings, now, account, symbol, df_1m)


def locked_decide_and_exit(variant_id: str, variant_cfg: dict, trade: dict, settings: dict, now: datetime,
                            account: BrokerAccount, symbol: str, df_1m: pd.DataFrame) -> dict:
    with db.acquire_trade_lock(variant_id):
        fresh_trade = db.get_open_trade(variant_id)
        if fresh_trade is None or fresh_trade["id"] != trade["id"]:
            return {"action": "hold", "reason": "already_closed", "symbol": symbol}

        return _decide_and_exit(variant_id, variant_cfg, fresh_trade, settings, now, account, symbol, df_1m)


def _decide_and_exit(variant_id: str, variant_cfg: dict, trade: dict, settings: dict, now: datetime,
                      account: BrokerAccount, symbol: str, df_1m: pd.DataFrame) -> dict:
    df_1m = drop_bad_ticks(df_1m)  # phantom-tick guard: both SL loops below read df_1m lows
    entry_time = _timestamp_ist(trade["entry_time"])
    quantity = trade["quantity"]
    capital_used = trade["capital_used"]
    target_price = trade["entry_price"] + (capital_used * settings["profit_target_pct"] / 100) / quantity
    stop_price = trade["entry_price"] - (capital_used * settings["stop_loss_pct"] / 100) / quantity

    since_entry = df_1m[df_1m.index >= entry_time]
    if since_entry.empty:  # never judge a trade on a price from before it existed
        result = {"action": "hold", "symbol": symbol}
        if now - entry_time > NO_PRICE_GRACE:
            result["reason"] = f"no_price_since_entry: last bar {df_1m.index[-1]:%d %b %H:%M}"
        return result
    price = float(since_entry["Close"].iloc[-1])
    recent_high = float(since_entry["High"].max())
    recent_low = float(since_entry["Low"].min())
    peak, trough = broker.update_extremes(variant_id, trade["id"], trade["peak_price"], trade["trough_price"],
                                           recent_high, recent_low)

    hit_at = trade.get("target_hit_at")
    reason = data_problem = None
    exit_price = price

    if variant_cfg["exit_style"] == "ema30_15m":
        reason, exit_price, data_problem = _ema30_15m_exit(since_entry, stop_price, account, symbol, entry_time, price)
    else:
        if not hit_at:
            for ts, row in since_entry.iterrows():
                if row["Low"] <= stop_price:  # also when target and stop share a bar: assume the stop came first
                    reason, exit_price = "STOP_LOSS", min(stop_price, row["Open"])
                    break
                if row["High"] >= target_price:
                    hit_at = ts.isoformat()
                    db.mark_target_hit(variant_id, trade["id"], hit_at)
                    break

        if reason is None and hit_at:
            hit_ts = _timestamp_ist(hit_at)
            after_hit = since_entry[since_entry.index > hit_ts]
            below = after_hit[after_hit["Low"] <= target_price]
            if not below.empty:
                reason, exit_price = "TARGET_FLOOR", min(target_price, float(below["Open"].iloc[0]))
            else:
                exit_style = variant_cfg["exit_style"]
                df_1h, data_problem = _closed_candles(account, symbol, 60,
                                                      10 if exit_style == "ema" else settings["atr_period"] + 1)
                # only candles that closed after the touch count as trailing signals
                if df_1h is not None and candle_closes_at(df_1h.index[-1]) > hit_ts:
                    if exit_style == "ema":
                        triggered = check_ema9_trail_exit(df_1h)
                    else:
                        # min(): the entry candle's high may predate the entry, the live peak may postdate the close
                        since = df_1h[df_1h.index > entry_time - timedelta(hours=1)]
                        peak_at_close = min(peak, max(trade["entry_price"], float(since["High"].max())))
                        triggered = check_atr_trail_exit(df_1h, peak_at_close, settings["atr_period"],
                                                         settings["atr_multiplier"])
                    if triggered is not None:
                        reason = _TRAIL_EXIT_REASON[exit_style]  # fills at the current price, not the candle close

    # Trailing/EMA exits fill at the current price, so there must be one: just after 09:15 the
    # newest bar can still be yesterday's. Stop and floor exits fill at their own level.
    if reason in (*_TRAIL_EXIT_REASON.values(), "EMA30_15M_EXIT") and now - since_entry.index[-1] > NO_PRICE_GRACE:
        data_problem = f"{reason} waiting for a current price: last bar {since_entry.index[-1]:%d %b %H:%M}"
        reason = None

    # No square-off — CNC carry-forward, positions hold until SL/target floor/trailing exit
    if reason:
        exit_price -= exit_price * SLIPPAGE_PCT / 100
    pnl_pct = (exit_price - trade["entry_price"]) * quantity / capital_used * 100

    if reason:
        result = broker.exit_position(variant_id, trade["id"], trade["quantity"], exit_price, reason)
        return {"action": "exit", "symbol": symbol, "price": exit_price, "pnl_pct": pnl_pct,
                "reason": reason, "target_hit": bool(hit_at), **result}

    held = {"action": "hold", "symbol": symbol, "price": price, "pnl_pct": pnl_pct,
            "peak": peak, "trough": trough, "target_hit": bool(hit_at)}
    if data_problem:  # the stop was checked, the trailing exit could not be
        held["reason"] = data_problem
    return held


def scan_for_entry(universe_bot_key: str, variant_cfg: dict, settings: dict, now: datetime,
                    top_n_df: pd.DataFrame, candles_by_symbol: dict[str, pd.DataFrame],
                    was_flat: bool, indicator_cache: dict[str, pd.DataFrame] | None = None,
                    session_opens: dict[str, float] | None = None) -> dict:
    variant_id = f"{universe_bot_key}/{variant_cfg['key']}"

    if not was_flat:
        return {"action": "skip_scan", "reason": "already_in_position"}

    expected_candle = last_closed_candle_start(now)
    candidates_checked = []
    for symbol in top_n_df["symbol"].tolist() if not top_n_df.empty else []:
        candle_df = candles_by_symbol.get(symbol)
        if candle_df is None or candle_df.empty:
            candidates_checked.append({"symbol": symbol, "signal": False, "reason": "no_candle_data"})
            continue
        if candle_df.index[-1] < expected_candle:
            candidates_checked.append({"symbol": symbol, "signal": False, "reason": "stale_candle"})
            continue

        try:
            used_arm_cycles = db.get_arm_cycles_used(variant_id, symbol)
            if indicator_cache is not None:
                enriched = indicator_cache.get(symbol)
                check = (strategy.decide_entry(enriched, used_arm_cycles=used_arm_cycles)
                         if enriched is not None
                         else strategy.EntryCheck(False, None, float(candle_df["Close"].iloc[-1]),
                                                   "insufficient_history"))
            else:
                check = strategy.check_entry(candle_df, used_arm_cycles=used_arm_cycles)
        except Exception as e:
            logger.error(f"check_entry crashed for {variant_id}/{symbol}: {type(e).__name__}: {e}")
            candidates_checked.append({"symbol": symbol, "signal": False,
                                        "reason": f"error: {type(e).__name__}: {e}"})
            continue
        reason, entry_price = check.reason, check.close
        if check.signal and candle_df.index[-1].date() < now.date():
            # the previous session's last candle signalled: the rules fill it at today's open
            entry_price = (session_opens or {}).get(symbol)
            if entry_price is None:
                reason = "no_session_open"
        trade = None
        if check.signal and entry_price is not None:
            try:
                trade = broker.enter_position(variant_id, symbol, entry_price,
                                               config.variant_capital(variant_cfg, settings),
                                               check.arm_cycle_id, settings.get("leverage_multiplier", 1.0))
            except ValueError as e:  # capital can't buy a single share: try the next candidate
                reason = f"unaffordable: {e}"
        candidates_checked.append({"symbol": symbol, "signal": bool(check.signal), "reason": reason})
        if trade:
            return {"action": "enter", "candidates": candidates_checked, "entered": trade}

    return {"action": "no_signal", "candidates": candidates_checked}
