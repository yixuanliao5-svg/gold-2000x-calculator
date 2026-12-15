"""Three complementary, rule-based strategies shared by the backtester and the live bot.

Conventions
- Signals are evaluated on a CLOSED bar i; orders execute at the open of bar i+1.
- All times are UTC. Weekend bars (spot gold closed) are removed before indicators.
- Parameters are textbook defaults chosen BEFORE looking at results; they are not optimised.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
import pandas as pd


# ---------------- indicators ----------------
def ema(s: pd.Series, n: int) -> pd.Series:
    return s.ewm(span=n, adjust=False).mean()


def wilder(s: pd.Series, n: int) -> pd.Series:
    return s.ewm(alpha=1 / n, adjust=False).mean()


def add_indicators(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    h, l, c = df["high"], df["low"], df["close"]
    pc = c.shift(1)
    tr = pd.concat([h - l, (h - pc).abs(), (l - pc).abs()], axis=1).max(axis=1)
    df["atr"] = wilder(tr, 14)
    up, dn = h.diff(), -l.diff()
    pdm = np.where((up > dn) & (up > 0), up, 0.0)
    mdm = np.where((dn > up) & (dn > 0), dn, 0.0)
    atr_w = wilder(tr, 14)
    pdi = 100 * wilder(pd.Series(pdm, index=df.index), 14) / atr_w
    mdi = 100 * wilder(pd.Series(mdm, index=df.index), 14) / atr_w
    dx = 100 * (pdi - mdi).abs() / (pdi + mdi).replace(0, np.nan)
    df["adx"] = wilder(dx.fillna(0), 14)
    df["ema20"], df["ema50"] = ema(c, 20), ema(c, 50)
    mid = c.rolling(20).mean()
    sd = c.rolling(20).std(ddof=0)
    df["bb_mid"], df["bb_up"], df["bb_lo"] = mid, mid + 2 * sd, mid - 2 * sd
    df["hour"] = df["ts"].dt.hour
    df["date"] = df["ts"].dt.date
    # Asia range = 00:00-06:59 UTC of the same day, known only after 07:00
    asia = df[df["hour"] < 7].groupby("date").agg(asia_hi=("high", "max"), asia_lo=("low", "min"))
    df = df.join(asia, on="date")
    df.loc[df["hour"] < 7, ["asia_hi", "asia_lo"]] = np.nan
    return df


def market_open(ts: pd.Timestamp) -> bool:
    """Spot-gold hours approximation: closed Fri 21:00 UTC -> Sun 22:00 UTC."""
    d, h = ts.dayofweek, ts.hour
    if d == 5:
        return False
    if d == 4 and h >= 21:
        return False
    if d == 6 and h < 22:
        return False
    return True


def drop_weekends(df: pd.DataFrame) -> pd.DataFrame:
    return df[df["ts"].map(market_open)].reset_index(drop=True)


def must_flatten(ts: pd.Timestamp) -> bool:
    """Close everything on the last bars before the weekend."""
    return ts.dayofweek == 4 and ts.hour >= 20


# ---------------- strategy objects ----------------
@dataclass
class Signal:
    side: int            # +1 long, -1 short
    stop: float          # protective stop price (computed from signal bar close)
    target: float | None = None


@dataclass
class Position:
    strat: str
    side: int
    entry: float
    stop: float
    target: float | None
    size: int                    # contracts
    entry_i: int
    entry_ts: pd.Timestamp
    risk_usd: float
    extreme: float = 0.0         # best close since entry (for trailing)
    meta: dict = field(default_factory=dict)


class Strategy:
    name = "base"
    label = ""

    def entry(self, r: pd.Series, prev: pd.Series, state: dict) -> Signal | None:
        raise NotImplementedError

    def exit(self, r: pd.Series, pos: Position, bars_held: int) -> bool:
        raise NotImplementedError


class TrendADX(Strategy):
    """Trend following: EMA20/50 direction + ADX>25, enter when close re-crosses EMA20
    after a pullback. Initial stop 2 ATR, chandelier trail 3 ATR, exit on EMA cross back."""
    name, label = "trend_adx", "ADX 趨勢"

    def entry(self, r, prev, state):
        if r.adx < 25 or r.adx < prev.adx:
            return None
        if r.ema20 > r.ema50 and r.close > r.ema20 and prev.close <= prev.ema20:
            return Signal(+1, r.close - 2 * r.atr)
        if r.ema20 < r.ema50 and r.close < r.ema20 and prev.close >= prev.ema20:
            return Signal(-1, r.close + 2 * r.atr)
        return None

    def exit(self, r, pos, bars_held):
        if pos.side > 0:
            pos.extreme = max(pos.extreme, r.close)
            pos.stop = max(pos.stop, pos.extreme - 3 * r.atr)   # ratchet only
            return r.ema20 < r.ema50
        pos.extreme = min(pos.extreme, r.close)
        pos.stop = min(pos.stop, pos.extreme + 3 * r.atr)
        return r.ema20 > r.ema50


class SessionBreakout(Strategy):
    """Asia range (00-07 UTC) breakout during London/NY open (07-12 UTC).
    Stop at range midpoint, target 2R, time exit 20:00 UTC, max one trade per day."""
    name, label = "session_bo", "時段突破"

    def entry(self, r, prev, state):
        if not (7 <= r.hour < 12) or np.isnan(r.asia_hi):
            return None
        if state.get("bo_day") == r.date:
            return None
        width = r.asia_hi - r.asia_lo
        if not (2 * r.atr <= width <= 12 * r.atr):     # skip dead or already-exploded days
            return None
        mid = (r.asia_hi + r.asia_lo) / 2
        buf = 0.1 * r.atr
        if r.close > r.asia_hi + buf and prev.close <= r.asia_hi + buf:
            state["bo_day"] = r.date
            return Signal(+1, mid, r.close + 2 * (r.close - mid))
        if r.close < r.asia_lo - buf and prev.close >= r.asia_lo - buf:
            state["bo_day"] = r.date
            return Signal(-1, mid, r.close - 2 * (mid - r.close))
        return None

    def exit(self, r, pos, bars_held):
        return r.hour >= 20 or r.date != pos.entry_ts.date()


class BollingerMR(Strategy):
    """Mean reversion only in a non-trending regime (ADX<20): fade a close outside
    the 20/2 Bollinger band, exit at the middle band, 1.5 ATR stop, 16-bar time stop."""
    name, label = "bb_mr", "布林回歸"

    def entry(self, r, prev, state):
        if r.adx >= 20 or np.isnan(r.bb_lo):
            return None
        if r.close < r.bb_lo:
            return Signal(+1, r.close - 1.5 * r.atr)
        if r.close > r.bb_up:
            return Signal(-1, r.close + 1.5 * r.atr)
        return None

    def exit(self, r, pos, bars_held):
        if bars_held >= 16:
            return True
        return r.close >= r.bb_mid if pos.side > 0 else r.close <= r.bb_mid


ALL = [TrendADX(), SessionBreakout(), BollingerMR()]
BY_NAME = {s.name: s for s in ALL}
