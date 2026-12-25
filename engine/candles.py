"""Candle clock: when candles close, which one must be the newest, and resampling
that never passes a half-received candle off as a complete one. Candles are
stamped with their START time; NSE candles are counted from the 09:15 open.
"""

from datetime import datetime, time as dtime, timedelta

import pandas as pd

from common.helpers import get_logger
from engine.holidays import is_nse_holiday

logger = get_logger(__name__)

SESSION_START = dtime(9, 15)
SESSION_END = dtime(15, 30)
SESSION_MINUTES = 375

_AGG = {"Open": "first", "High": "max", "Low": "min", "Close": "last", "Volume": "sum"}


def candle_closes_at(start: pd.Timestamp, minutes: int = 60) -> pd.Timestamp:
    """A candle stamped T closes at T + its interval — except the final one of
    the day, which the session cuts short at 15:30 (e.g. the 1H 15:15 candle).
    (Comparing hours instead misjudges a forming candle between X:00 and X:15.)"""
    return min(start + timedelta(minutes=minutes),
               start.replace(hour=SESSION_END.hour, minute=SESSION_END.minute))


def last_closed_candle_start(now: datetime, minutes: int = 60) -> pd.Timestamp:
    """Start time of the newest candle that has closed by `now`, looking back over
    nights, weekends and NSE holidays. Data whose last closed candle is older is stale."""
    now = pd.Timestamp(now)
    day = now.normalize()
    while True:
        if day.weekday() < 5 and not is_nse_holiday(day.date()):
            session_open = day + timedelta(hours=SESSION_START.hour, minutes=SESSION_START.minute)
            elapsed = (now - session_open).total_seconds() / 60
            closed = -(-SESSION_MINUTES // minutes) if elapsed >= SESSION_MINUTES else int(elapsed // minutes)
            if closed > 0:
                return session_open + timedelta(minutes=(closed - 1) * minutes)
        day -= timedelta(days=1)


def resample_complete(df: pd.DataFrame, minutes: int, source_minutes: int, now: datetime,
                      symbol: str) -> pd.DataFrame:
    """Resample to `minutes` candles aligned on the 09:15 open, dropping any CLOSED
    candle that is missing source bars. The still-forming candle is kept: the 09:16
    scan reads today's open from it."""
    offset = (SESSION_START.hour * 60 + SESSION_START.minute) % minutes
    grouped = df.resample(f"{minutes}min", offset=f"{offset}min")
    out = grouped.agg({c: how for c, how in _AGG.items() if c in df.columns}).dropna(subset=["Open"])
    received = grouped["Open"].count()
    incomplete = []
    for start in out.index:
        closes = candle_closes_at(start, minutes)
        if closes <= now and received[start] * source_minutes < (closes - start).total_seconds() / 60:
            incomplete.append(start)
    if incomplete:
        logger.warning(f"{symbol}: dropped {len(incomplete)} incomplete {minutes}m candle(s), latest {incomplete[-1]}")
    return out.drop(incomplete)
