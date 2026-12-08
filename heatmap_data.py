#!/usr/bin/env python3
"""
S&P 500 heatmap data for the dashboard (replaces the daily heatmap video).

Writes heatmap/heatmap-<date>.json for one completed US session:
  * every S&P 500 stock's move versus the previous close at 18 moments of the
    day: the previous close, pre-market 5:00 to 9:00, the 9:30 open, every hour
    10:30 to 15:30, the 16:00 close and after-hours 17:00 to 20:00 (New York time),
  * the cap-weighted S&P 500 move at the same moments,
  * 5-minute SPY bars from 4:00 to 20:00 for the candle chart, plus the same bars
    for the 11 sector funds (XLC, XLY ... XLU) so a sector can be charted on its own.

Tiles are sized by market value (shares outstanding x previous close, in $bn) and
grouped by GICS sector. Times are minutes after 4:00 am New York; -1 is the
previous close.

Free sources only
  constituents  github.com/datasets/s-and-p-500-companies (CSV, refreshed weekly)
  shares        Yahoo Finance via yfinance (cached in data/sp500_meta.csv for 7 days)
  prices        Yahoo Finance via yfinance (daily closes and 5-minute bars incl. pre/after-hours)

Usage
  python heatmap_data.py                       # latest completed session
  python heatmap_data.py --date 2026-11-16
  python heatmap_data.py --demo --date 2026-11-16 --out-dir /tmp/heatmap   # simulated prices
"""
from __future__ import annotations

import argparse
import io
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
NY = ZoneInfo("America/New_York")
CONSTITUENTS_URL = ("https://raw.githubusercontent.com/datasets/"
                    "s-and-p-500-companies/main/data/constituents.csv")
META_CACHE = HERE / "data" / "sp500_meta.csv"
META_MAX_AGE_DAYS = 7
INDEX = "SPY"
BAR_MIN = 5
OPEN_MIN, CLOSE_MIN = 330.0, 720.0          # 9:30 and 16:00, in minutes after 4:00
DAY_END = 960.0                             # 20:00
SECTOR_ETF = {"Communication Services": "XLC", "Consumer Discretionary": "XLY", "Consumer Staples": "XLP",
              "Energy": "XLE", "Financials": "XLF", "Health Care": "XLV", "Industrials": "XLI",
              "Information Technology": "XLK", "Materials": "XLB", "Real Estate": "XLRE", "Utilities": "XLU"}
# the 18 moments the map steps through (minutes after 4:00 New York; -1 = previous close)
STATES = ([("PREVIOUS CLOSE", -1.0)]
          + [(f"PRE-MARKET {h}:00", (h - 4) * 60.0) for h in range(5, 10)]
          + [("OPEN 9:30", OPEN_MIN)]
          + [(f"{h}:30", (h - 4) * 60.0 + 30) for h in range(10, 16)]
          + [("CLOSE 16:00", CLOSE_MIN)]
          + [(f"AFTER-HOURS {h}:00", (h - 4) * 60.0) for h in range(17, 21)])
CLOSE_STATE = [l for l, _ in STATES].index("CLOSE 16:00")


def log(msg: str) -> None:
    print(f"[heatmap] {msg}", flush=True)


def yahoo_symbol(s: str) -> str:
    return s.replace(".", "-")          # BRK.B -> BRK-B


# =========================================================== constituents ===
def load_constituents() -> pd.DataFrame:
    import requests
    r = requests.get(CONSTITUENTS_URL, timeout=30)
    r.raise_for_status()
    df = pd.read_csv(io.StringIO(r.text))
    df = df.rename(columns={"Symbol": "symbol", "Security": "name", "GICS Sector": "sector"})
    df["symbol"] = df["symbol"].map(yahoo_symbol)
    return df[["symbol", "name", "sector"]]


def _shares_one(sym: str):
    import yfinance as yf
    for attempt in range(3):
        try:
            fi = yf.Ticker(sym).fast_info
            sh = fi.get("shares")
            if not sh:
                mc, lp = fi.get("marketCap"), fi.get("lastPrice")
                sh = mc / lp if mc and lp else None
            return float(sh) if sh else None
        except Exception:
            time.sleep(2 * (attempt + 1))
    return None


def load_meta() -> pd.DataFrame:
    """Constituents + sector + shares outstanding, cached for a week."""
    cached = None
    if META_CACHE.exists():
        cached = pd.read_csv(META_CACHE)
        age = (pd.Timestamp.now(tz="UTC") - pd.Timestamp(cached["updated_utc"].iloc[0])).days
        if age < META_MAX_AGE_DAYS and cached["shares"].notna().mean() > 0.9:
            log(f"Using cached constituents and shares ({age} days old)")
            return cached
    try:
        cons = load_constituents()
    except Exception as e:
        if cached is not None:
            log(f"Constituents download failed ({e}); using the older cache")
            return cached
        raise
    log(f"Fetching shares outstanding for {len(cons)} stocks (weekly refresh)")
    with ThreadPoolExecutor(max_workers=4) as ex:
        cons["shares"] = list(ex.map(_shares_one, cons["symbol"]))
    if cons["shares"].isna().any() and cached is not None:   # keep last week's number rather than drop a tile
        old = cached.set_index("symbol")["shares"]
        cons["shares"] = cons["shares"].fillna(cons["symbol"].map(old))
    log(f"Shares fetched; {int(cons['shares'].isna().sum())} still missing")
    cons["updated_utc"] = pd.Timestamp.now(tz="UTC").isoformat()
    META_CACHE.parent.mkdir(parents=True, exist_ok=True)
    cons.to_csv(META_CACHE, index=False)
    return cons


# ================================================================= prices ===
def _ny_naive(idx) -> pd.DatetimeIndex:
    idx = pd.DatetimeIndex(idx)
    if idx.tz is None:
        idx = idx.tz_localize("UTC")
    return idx.tz_convert(NY).tz_localize(None)


def _download(symbols, **kw) -> pd.DataFrame:
    import yfinance as yf
    last = None
    for i in range(3):
        try:
            raw = yf.download(symbols, progress=False, threads=True, timeout=30, auto_adjust=False, **kw)
            if raw is not None and not raw.dropna(how="all").empty:
                return raw
            last = "empty result"
        except Exception as e:
            last = e
        log(f"Yahoo download problem ({kw.get('interval')}): {last}")
        time.sleep(15 * (i + 1))
    raise RuntimeError(f"Yahoo download failed: {last}")


def completed_session(daily_close: pd.Series, want: pd.Timestamp | None) -> pd.Timestamp:
    """The latest session whose whole day (to 20:00 New York) is over. Rows dated after today
    (Yahoo sometimes stamps a half-built bar) are never used."""
    s = daily_close.dropna()
    ny = datetime.now(NY)
    today = pd.Timestamp(ny.date())
    s = s[s.index <= today]
    if (ny.hour, ny.minute) < (20, 5):                 # today's after-hours not finished
        s = s[s.index < today]
    if want is not None:
        if want not in s.index:
            # At ~20:10 New York Yahoo's daily download often has no row for the day yet (7 Dec 2026:
            # the heatmap failed three times). The caller fills that day's closes from 5-minute bars.
            if want == today and (ny.hour, ny.minute) >= (20, 5) and want.dayofweek < 5:
                return want
            sys.exit(f"{want.date()} is not a completed US session in the data")
        return want
    return s.index[-1]


def minutes_after_4(ix: pd.DatetimeIndex, day: pd.Timestamp) -> np.ndarray:
    return ((ix - (day + pd.Timedelta(hours=4))).total_seconds() / 60).to_numpy(float)


def state_prices(bars: pd.DataFrame, day: pd.Timestamp, close: float | None) -> list:
    """Price of one symbol at each of the 18 moments, from its 5-minute bars (None if no trade yet)."""
    out = []
    if bars is None or bars.empty:
        return [None] * len(STATES)
    m = minutes_after_4(bars.index, day)
    for label, t in STATES:
        if t < 0:
            out.append(None)
        elif t == OPEN_MIN:
            at = np.where(m == OPEN_MIN)[0]
            out.append(float(bars["Open"].iloc[at[0]]) if len(at) else None)
        elif t == CLOSE_MIN and close is not None and np.isfinite(close):
            out.append(float(close))
        else:
            done = np.where(m + BAR_MIN <= t)[0]        # bars that have finished by this moment
            out.append(float(bars["Close"].iloc[done[-1]]) if len(done) else None)
    return out


def ohlc(bars: pd.DataFrame, day: pd.Timestamp) -> list:
    if bars is None or bars.empty:
        return []
    m = minutes_after_4(bars.index, day)
    keep = (m >= 0) & (m < DAY_END)
    b = bars[keep]
    return [[float(mm), round(float(o), 3), round(float(h), 3), round(float(l), 3), round(float(c), 3)]
            for mm, o, h, l, c in zip(m[keep], b["Open"], b["High"], b["Low"], b["Close"])
            if np.isfinite([o, h, l, c]).all()]


def one(raw: pd.DataFrame, sym: str) -> pd.DataFrame | None:
    try:
        if isinstance(raw.columns, pd.MultiIndex):
            d = raw.xs(sym, axis=1, level=1)
        else:
            d = raw
        d = d[["Open", "High", "Low", "Close"]].dropna(how="all")
        return d if not d.empty else None
    except KeyError:
        return None


def build_real(date: str | None) -> dict:
    meta = load_meta().dropna(subset=["shares"]).reset_index(drop=True)
    syms = list(meta["symbol"])
    etfs = sorted(set(SECTOR_ETF.values()))
    want = pd.Timestamp(date) if date else None

    log("Downloading daily closes")
    d = _download(syms + [INDEX] + etfs, period="15d", interval="1d")["Close"]
    d.index = pd.DatetimeIndex(d.index).normalize()
    d = d.groupby(level=0).last()
    t = completed_session(d[INDEX], want)
    missing_row = t not in d.index
    if missing_row:
        d.loc[t] = np.nan
        d = d.sort_index()
    pos = d.index.get_loc(t)
    if pos < 1:
        sys.exit("not enough daily history")
    y = d.index[pos - 1]
    close_t, close_y = d.loc[t].copy(), d.loc[y]

    # 5-minute bars from 21:00 the evening before (t - 3h) to 20:00 (t + 20h), pre/after-hours included
    log("Downloading 5-minute bars (4:00-20:00 New York)")
    raw = _download(syms + [INDEX] + etfs, start=(t - pd.Timedelta(hours=3)).date(),
                    end=(t + pd.Timedelta(days=1)).date(), interval="5m", prepost=True)
    raw.index = _ny_naive(raw.index)
    raw = raw[(raw.index >= t - pd.Timedelta(hours=3)) & (raw.index < t + pd.Timedelta(hours=20))]
    if missing_row:
        # the day's 16:00 close = the last regular-session 5-minute bar (starting before 16:00)
        reg = raw[(raw.index >= t + pd.Timedelta(hours=9.5)) & (raw.index < t + pd.Timedelta(hours=16))]
        rc = reg["Close"] if isinstance(raw.columns, pd.MultiIndex) else None
        if rc is None or rc[INDEX].dropna().empty:
            sys.exit(f"{t.date()}: no daily row and no 5-minute bars yet")
        close_t = rc.ffill().iloc[-1].reindex(d.columns)
        log(f"No daily row for {t.date()} yet: closes taken from 5-minute bars ({int(close_t.notna().sum())} symbols)")

    keep, rows = [], []
    for i, s in enumerate(syms):
        py = close_y.get(s, np.nan)
        if not np.isfinite(py):
            continue
        ps = state_prices(one(raw, s), t, close_t.get(s, np.nan))
        last, pct = py, []
        for v in ps:                                      # no trade yet: the price it last had
            last = v if v is not None and np.isfinite(v) else last
            pct.append(round((last / py - 1) * 100, 2))
        pct[0] = 0.0
        keep.append(i)
        rows.append(pct)
    left = len(syms) - len(keep)
    if left:
        log(f"No previous close for {left} stock(s); left out")
    m = meta.loc[keep].reset_index(drop=True)
    cap = (m["shares"].to_numpy(float) * close_y[m["symbol"]].to_numpy(float)) / 1e9
    P = np.array(rows)
    idx = (P * cap[:, None]).sum(0) / cap.sum()

    spy = one(raw, INDEX)
    sb = {}
    for k, sec in enumerate(sorted(SECTOR_ETF)):
        e = SECTOR_ETF[sec]
        sb[str(k)] = {"etf": e, "ref": round(float(close_y.get(e, np.nan)), 3), "bars": ohlc(one(raw, e), t)}
    return pack(t, m, cap, P, idx, float(close_y[INDEX]), ohlc(spy, t), sb, demo=False)


def pack(t, m, cap, P, idx, ref, bars, sector_bars, demo: bool) -> dict:
    sectors = sorted(SECTOR_ETF)
    return {"date": f"{t.date()}", "demo": demo,
            "labels": [l for l, _ in STATES], "minutes": [mm for _, mm in STATES],
            "close_state": CLOSE_STATE, "index_pct": [round(float(v), 3) for v in idx],
            "sectors": sectors, "t": list(m["symbol"]), "n": list(m["name"]),
            "s": [sectors.index(x) if x in sectors else 0 for x in m["sector"]],
            "cap": [round(float(c), 2) for c in cap], "p": [[round(float(v), 2) for v in r] for r in P],
            "ref": round(ref, 3), "open_min": OPEN_MIN, "close_min": CLOSE_MIN, "bar_min": BAR_MIN,
            "bars": bars, "sector_bars": sector_bars}


# ============================================================ demo-data path ===
def build_demo(date: str) -> dict:
    """Simulated prices on the real constituent list (data/sp500_meta.csv), for testing only."""
    t = pd.Timestamp(date)
    rng = np.random.default_rng(int(t.strftime("%Y%m%d")))
    meta = pd.read_csv(META_CACHE).dropna(subset=["shares"]).reset_index(drop=True)
    n = len(meta)
    beta_sector = {"Information Technology": 1.6, "Communication Services": 1.2, "Consumer Discretionary": 1.1,
                   "Financials": 0.9, "Industrials": 0.9, "Materials": 0.8, "Health Care": 0.6,
                   "Real Estate": 0.6, "Energy": 0.4, "Consumer Staples": 0.3, "Utilities": 0.3}
    beta = meta["sector"].map(beta_sector).fillna(1.0).to_numpy() * rng.uniform(0.6, 1.4, n)
    price_y = rng.uniform(20, 220, n)
    cap = meta["shares"].to_numpy(float) * price_y / 1e9
    # a quiet pre-market, a slide through the regular session, a flat evening
    mkt = np.array([0, .05, .2, .22, .23, .21, .15, -.6, -1.0, -1.6, -3.0, -3.9, -4.5, -4.75, -4.6, -4.5, -4.6, -4.55])
    idio = np.cumsum(rng.normal(0, 0.35, (len(STATES), n)), axis=0)
    idio[0] = 0
    P = np.round(mkt[:, None] * beta[None, :] / 1.6 + idio, 2).T
    P[:, 0] = 0.0
    idx = (P * cap[:, None]).sum(0) / cap.sum()

    def path(ref, end_pct, wobble, seed):
        r = np.random.default_rng(seed)
        mm = np.arange(0, DAY_END, BAR_MIN)
        lvl = ref * (1 + (np.interp(mm, [0, OPEN_MIN, CLOSE_MIN, DAY_END], [0, 0.15, end_pct, end_pct])
                          + np.cumsum(r.normal(0, wobble, len(mm)))) / 100)
        o = np.r_[ref, lvl[:-1]]
        hi = np.maximum(o, lvl) * (1 + r.uniform(0, 0.0012, len(mm)))
        lo = np.minimum(o, lvl) * (1 - r.uniform(0, 0.0012, len(mm)))
        return [[float(a), round(float(b), 3), round(float(c), 3), round(float(d_), 3), round(float(e), 3)]
                for a, b, c, d_, e in zip(mm, o, hi, lo, lvl)]

    ref = round(float(rng.uniform(600, 760)), 1)
    sb = {str(k): {"etf": SECTOR_ETF[sec], "ref": 100.0,
                   "bars": path(100.0, -4.5 * beta_sector[sec] / 1.6, 0.05, k + 1)}
          for k, sec in enumerate(sorted(SECTOR_ETF))}
    return pack(t, meta, cap, P, idx, ref, path(ref, float(idx[CLOSE_STATE]), 0.06, 0), sb, demo=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", help="session YYYY-MM-DD (default: the latest completed session)")
    ap.add_argument("--out-dir", default=str(HERE / "heatmap"))
    ap.add_argument("--demo", action="store_true", help="simulated prices (no network)")
    args = ap.parse_args()
    if args.demo:
        date = args.date or json.loads((HERE / "data" / "latest.json").read_text())["session_date"]
        out = build_demo(date)
    else:
        out = build_real(args.date)
    od = Path(args.out_dir)
    od.mkdir(parents=True, exist_ok=True)
    f = od / f"heatmap-{out['date']}.json"
    f.write_text(json.dumps(out, separators=(",", ":"), allow_nan=False))
    log(f"Wrote {f} ({len(out['t'])} stocks, {len(out['bars'])} SPY bars) "
        f"at {datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC")


if __name__ == "__main__":
    main()
