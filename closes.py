"""Today's 4 pm New York closes, the same way for every step of the robot.

The robot runs at about 20:10 New York. At that hour Yahoo's daily download often has no row for
the day yet (3, 4 and 7 Dec 2026), and each step that relied on it failed on its own: the prices,
then the options pages (7 assets on 7 Dec), then the heatmap. Every step now asks here:

- `session_close(bars, t)`: the regular-session close on day t from intraday bars that are already
  downloaded (the last bar that starts at or after 9:30 and before 16:00 New York).
- `fetch_session_close(symbols, t)`: the same, downloading 5-minute bars first.
- `last_two_closes(sym, t)`: previous close and close on day t for one symbol, using the daily
  history when it has the day and the 5-minute bars when it doesn't.

`tests/test_closes.py` runs every step against data with the day's daily row missing.
"""
from __future__ import annotations

import sys
from datetime import datetime
from zoneinfo import ZoneInfo

import pandas as pd

NY = ZoneInfo("America/New_York")
OPEN, CLOSE = pd.Timedelta(hours=9, minutes=30), pd.Timedelta(hours=16)


def log(msg: str) -> None:
    print(f"[closes] {msg}", file=sys.stderr, flush=True)


def ny_now() -> datetime:
    return datetime.now(NY)


def to_ny_naive(index) -> pd.DatetimeIndex:
    """Any timestamp index (UTC-naive, or with a time zone) as New York wall-clock time."""
    idx = pd.DatetimeIndex(index)
    return (idx.tz_localize("UTC") if idx.tz is None else idx).tz_convert(NY).tz_localize(None)


def session_close(bars, t: pd.Timestamp):
    """Regular-session close on day t from intraday bars with a New York wall-clock index.
    `bars` is a Series (one symbol: returns a float or None) or a DataFrame of closes, one
    column per symbol (returns a Series, NaN where a symbol has no bar)."""
    t = pd.Timestamp(t).normalize()
    reg = bars[(bars.index >= t + OPEN) & (bars.index < t + CLOSE)]
    if isinstance(bars, pd.Series):
        reg = reg.dropna()
        return float(reg.iloc[-1]) if len(reg) else None
    return reg.ffill().iloc[-1] if len(reg) else pd.Series(float("nan"), index=bars.columns)


def fetch_session_close(symbols: list[str], t: pd.Timestamp) -> pd.Series:
    """Download 5-minute bars for day t and return each symbol's regular-session close."""
    import yfinance as yf
    t = pd.Timestamp(t).normalize()
    syms = [s for s in symbols if not s.startswith("fred:")]
    if not syms:
        return pd.Series(dtype=float)
    try:
        raw = yf.download(syms, start=t.date(), end=(t + pd.Timedelta(days=1)).date(), interval="5m",
                          prepost=False, auto_adjust=True, progress=False, threads=True, timeout=30)
    except Exception as e:
        log(f"5-minute prices failed: {e}")
        return pd.Series(dtype=float)
    if raw is None or raw.empty:
        return pd.Series(dtype=float)
    c = raw["Close"] if isinstance(raw.columns, pd.MultiIndex) else raw[["Close"]].set_axis(syms[:1], axis=1)
    c.index = to_ny_naive(c.index)
    return session_close(c, t)


def last_two_closes(sym: str, t: pd.Timestamp, daily: pd.Series | None = None):
    """(previous close, close) on session t. `daily` is the symbol's daily closes (any index); it
    is downloaded when not given. When the daily history has no row for t yet, the close comes
    from 5-minute bars and the previous close is the last daily row before t."""
    t = pd.Timestamp(t).normalize()
    if daily is None:
        import yfinance as yf
        try:
            h = yf.Ticker(sym).history(period="15d", interval="1d", auto_adjust=False, timeout=20)
            daily = h["Close"]
        except Exception as e:
            log(f"{sym}: daily closes unavailable ({e})")
            return None, None
    c = daily.copy()
    idx = pd.DatetimeIndex(c.index)
    c.index = (idx.tz_convert(NY).tz_localize(None) if idx.tz is not None else idx).normalize()
    c = c.groupby(level=0).last().dropna()
    if t in c.index:
        pos = c.index.get_loc(t)
        return (float(c.iloc[pos - 1]) if pos >= 1 else None), float(c.iloc[pos])
    prev = c[c.index < t]
    last = fetch_session_close([sym], t).get(sym)
    if prev.empty or last is None or pd.isna(last):
        return None, None
    log(f"{sym}: no daily row for {t.date()} yet; close taken from 5-minute bars")
    return float(prev.iloc[-1]), float(last)
