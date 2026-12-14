#!/usr/bin/env python3
"""
Daily data feed for the market-move-explainer skill.

Run after the US close (GitHub Actions does this every weekday). It writes
  data/latest.json          the most recent US session
  data/<YYYY-MM-DD>.json    an archive copy for that session
  data/index.json           the list of sessions available

For every asset in watchlist.csv it records the close, the move, how unusual
the move was (sigma), the market/sector/specific split (or NA with the
reason), peer moves and, for stocks, recent headlines and earnings dates.

Free sources only
  prices     Yahoo Finance via yfinance (no key)
  rates      US Treasury yield curves and New York Fed (no key), FRED as fallback
  headlines  Finnhub (free key in the FINNHUB_API_KEY environment variable;
             skipped if it is missing)

Usage
  python daily_data.py                       # latest US session
  python daily_data.py --date 2026-10-30     # one past session
  python daily_data.py --backfill 20         # the last 20 sessions
  python daily_data.py --prices-csv test.csv --no-network   # offline test
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import math
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from attribution import SIGMA_WINDOW, attribute, _naive

HERE = Path(__file__).resolve().parent
MARKET_CALENDAR = "SPY"          # a US session = a day SPY traded
RATE_SYMBOLS = {"^TNX", "^FVX", "^TYX", "^IRX", "2YY=F"}   # quoted as a yield in %

BACKDROP = [("S&P 500 (SPY)", "SPY"), ("Nasdaq 100 (QQQ)", "QQQ"), ("VIX", "^VIX"),
            ("US 10Y yield", "^TNX"), ("US Dollar Index", "DX-Y.NYB"),
            ("Brent", "BZ=F"), ("WTI", "CL=F"), ("Gold", "GC=F"), ("Bitcoin", "BTC-USD")]
SECTOR_ETFS = {"XLK": "Technology", "XLC": "Communication services",
               "XLY": "Consumer discretionary", "XLP": "Consumer staples",
               "XLF": "Financials", "XLV": "Health care", "XLI": "Industrials",
               "XLE": "Energy", "XLB": "Materials", "XLRE": "Real estate",
               "XLU": "Utilities"}
FRED_SERIES = {"DGS2": "US 2Y Treasury yield, %", "DGS10": "US 10Y Treasury yield, %",
               "DFII10": "US 10Y real (TIPS) yield, %",
               "DFEDTARU": "Fed funds target, upper bound, %",
               "DFEDTARL": "Fed funds target, lower bound, %"}
# Futures checked against a fund that holds the same thing without contract rolls. When Yahoo's
# continuous front-month series switches contract, the "move" compares two different contracts
# (on 1 Dec 2026 Brent showed -0.9% while US crude rose +4.9%). Both are priced at 16:00 New York.
ROLL_FUNDS = {"GC=F": "GLD", "SI=F": "SLV", "HG=F": "CPER", "BZ=F": "BNO", "CL=F": "USO", "NG=F": "UNG"}
# Official yields that may not be published when the robot runs, and the fund used to estimate the
# day's change until they are (SHY: 1-3 year Treasuries, whose price falls when the 2-year yield rises).
RATE_FUNDS = {"DGS2": ("SHY", "SHY, the 1-3 year Treasury fund", 1.9)}     # fund, label, rough duration
# Assets that trade outside US hours: priced at 16:00 New York from hourly bars, like the US benchmarks.
US_CLOSE_SUFFIXES = ("=F", "=X", "-USD")
US_CLOSE_EXTRA = {"DX-Y.NYB"}
# Names a headline must mention to count as news about the company (ticker and watchlist name are added).
NEWS_ALIASES = {"GOOG": ["Google", "Alphabet", "YouTube", "Waymo"], "META": ["Meta", "Facebook", "Instagram", "WhatsApp"],
                "MSFT": ["Microsoft", "Azure"], "V": ["Visa"], "NBIS": ["Nebius"], "CRWV": ["CoreWeave"],
                "NVDA": ["Nvidia"], "CHA": ["Chagee"], "GRAB": ["Grab", "GrabPay", "GrabFood", "GXS"]}
# Second news source: Google News RSS (free, no key). Used for ETFs, which Finnhub's company feed
# doesn't cover (ES3, SCHD, VEA, BUG had no headlines at all), and to top up a stock when Finnhub
# has fewer than NEWS_MIN stories that name it (CHA had 0-1 a day).
GNEWS_URL = "https://news.google.com/rss/search?q={q}&hl=en-US&gl=US&ceid=US:en"
NEWS_MIN = 3
# What to search for, per asset. ETFs: the market or theme they hold (news about the fund itself is
# rare). Stocks not listed here search for their name.
NEWS_QUERIES = {
    "ES3": '"Straits Times Index" OR "Singapore stocks" OR "Singapore shares" OR "SGX stocks"',
    "SCHD": '"Schwab U.S. Dividend Equity" OR "SCHD" OR "dividend stocks"',
    "VEA": '"Vanguard FTSE Developed" OR "developed-market stocks" OR "international stocks" OR "European stocks"',
    "BUG": '"cybersecurity stocks" OR "Global X Cybersecurity" OR "cybersecurity ETF"',
    "CHA": '"Chagee"',
    "GRAB": '"Grab Holdings" OR "Grab shares" OR "Grab stock"',
    "SPY": '"stock market" OR "Wall Street" OR "S&P 500"',
    "GOLD": '"gold prices" OR "gold price" OR bullion',
    "COPPER": '"copper prices" OR "copper price" OR "LME copper" OR "Comex copper"',
    "OIL": '"oil prices" OR "Brent crude" OR "crude oil" OR OPEC',
    "US10Y": '"Treasury yields" OR "10-year Treasury" OR "bond market"',
    "US2Y": '"Treasury yields" OR "2-year Treasury" OR "two-year yield"',
    "FEDFUNDS": '"Federal Reserve" OR "Fed rate" OR FOMC OR Powell',
    "DXY": '"US dollar" OR "dollar index" OR greenback',
    "USDSGD": '"Singapore dollar" OR "Monetary Authority of Singapore" OR "MAS policy"',
    "BTC": 'bitcoin OR "crypto market"',
}
# A Google News story only counts if its headline has one of these words (the search can match
# words deep in the article), so "Gold" headlines are about gold. Stocks use their names instead.
NEWS_KEYWORDS = {
    "ES3": ["STI", "Straits Times Index", "Singapore shares", "Singapore stocks", "SGX", "Singapore market"],
    "SCHD": ["SCHD", "dividend"],
    "VEA": ["developed market", "developed-market", "international stocks", "Europe", "European", "Japan",
            "Nikkei", "Stoxx", "FTSE", "DAX"],
    "BUG": ["cyber", "security", "hack", "ransomware"],
    "SPY": ["stock", "stocks", "Wall Street", "S&P", "Dow", "Nasdaq", "equities", "market"],
    "GOLD": ["gold", "bullion"],
    "COPPER": ["copper"],
    "OIL": ["oil", "crude", "Brent", "OPEC", "WTI"],
    "US10Y": ["Treasury", "Treasuries", "yield", "yields", "bond", "bonds"],
    "US2Y": ["Treasury", "Treasuries", "yield", "yields", "bond", "bonds"],
    "FEDFUNDS": ["Fed", "Federal Reserve", "FOMC", "Powell", "rate cut", "rate cuts", "rate hike", "interest rate"],
    "DXY": ["dollar", "greenback", "FX", "currency", "currencies"],
    "USDSGD": ["Singapore dollar", "SGD", "MAS", "Monetary Authority"],
    "BTC": ["bitcoin", "BTC", "crypto"],
}
# Reliable publishers. Google News stories from anyone else are left out; Finnhub stories from the
# opinion and promotion sites in NEWS_UNRELIABLE are left out too (names match case-insensitively,
# as a substring of the publisher Google or Finnhub gives).
NEWS_TRUSTED = [
    "Reuters", "Bloomberg", "Associated Press", "AP News", "CNBC", "Wall Street Journal", "WSJ",
    "Financial Times", "FT.com", "MarketWatch", "Barron's", "Yahoo Finance", "The Economist", "BBC",
    "Nikkei Asia", "Fortune", "Axios", "New York Times", "Washington Post", "Morningstar",
    "Business Times", "Straits Times", "CNA", "Channel NewsAsia", "The Edge Singapore", "South China Morning Post",
    "Caixin", "Federal Reserve", "U.S. Department of the Treasury", "Kitco", "S&P Global", "Argus",
    "Fastmarkets", "Mining.com", "Mining Weekly", "CoinDesk", "The Block", "TechCrunch",
    "The Verge", "Wired", "Ars Technica", "The Information",
]
NEWS_UNRELIABLE = ["SeekingAlpha", "Seeking Alpha", "Motley Fool", "InvestorPlace", "24/7 Wall St",
                   "Zacks", "Simply Wall St", "GuruFocus", "Benzinga Insights", "MarketBeat", "Insider Monkey",
                   "Stocktwits", "Finbold", "Cointelegraph", "OilPrice", "Oilprice.com"]


def _pub(name: str) -> str:
    """Publisher name for matching: lower case, no leading "the", no ".com" ("Bloomberg.com" ->
    "bloomberg", "The Business Times" -> "business times")."""
    n = " ".join((name or "").lower().replace(".com", "").split())
    return n[4:] if n.startswith("the ") else n


def source_ok(item: dict) -> bool:
    """A Google News story must come from a publisher in NEWS_TRUSTED (the name itself or the name
    followed by more words, e.g. "Kitco NEWS"; "The Blockchain Herald" is not "The Block"); a Finnhub
    story must not come from one in NEWS_UNRELIABLE."""
    src = _pub(item.get("source"))
    if any(_pub(u) in src for u in NEWS_UNRELIABLE):
        return False
    if item.get("via") == "Google News":
        return any(src == _pub(t) or src.startswith(_pub(t) + " ") for t in NEWS_TRUSTED)
    return True
FINNHUB = "https://finnhub.io/api/v1"
FINNHUB_MIN_GAP = 1.1        # seconds between calls: stays under 60 calls/minute
FINNHUB_BUDGET = 300         # stop asking Finnhub after 5 minutes in total
T0 = time.time()


def log(msg: str) -> None:
    """Print with elapsed time, flushed at once so GitHub shows progress live."""
    print(f"[{time.time() - T0:6.0f}s] {msg}", flush=True)


# ------------------------------------------------------------- helpers ---
def clean(x):
    """Make a value JSON-safe: NaN/inf -> None, numpy -> python, round floats."""
    if isinstance(x, dict):
        return {k: clean(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [clean(v) for v in x]
    if isinstance(x, (np.floating, float)):
        return None if (math.isnan(x) or math.isinf(x)) else round(float(x), 4)
    if isinstance(x, np.integer):
        return int(x)
    if isinstance(x, (np.bool_,)):
        return bool(x)
    return x


def load_watchlist(path: Path) -> list[dict]:
    with open(path, newline="") as f:
        rows = [r for r in csv.DictReader(f)
                if r.get("ticker", "").strip() and not r["ticker"].startswith("#")]
    for r in rows:
        r["peers"] = (r.get("peers") or "").split()
        for k in ("symbol", "market", "sector", "class", "news"):
            r[k] = (r.get(k) or "").strip()
    return rows


def all_symbols(watch: list[dict]) -> list[str]:
    syms = [MARKET_CALENDAR, "^FVX"] + [s for _, s in BACKDROP] + list(SECTOR_ETFS)
    syms += list(ROLL_FUNDS.values()) + [f for f, _, _ in RATE_FUNDS.values()]
    for r in watch:
        syms += [r["symbol"], r["market"], r["sector"], *r["peers"]]
    return list(dict.fromkeys(s for s in syms if s and not s.startswith("fred:")))


def download(symbols: list[str], end: pd.Timestamp | None, attempts: int = 3) -> pd.DataFrame:
    import yfinance as yf
    start = (end or pd.Timestamp.today()) - pd.Timedelta(days=640)
    stop = end + pd.Timedelta(days=1) if end is not None else None
    last_err = None
    for i in range(attempts):
        try:
            log(f"Downloading {len(symbols)} symbols from Yahoo (try {i + 1})")
            raw = yf.download(symbols, start=start, end=stop, auto_adjust=True,
                              progress=False, threads=True, timeout=30)
            closes = raw["Close"] if isinstance(raw.columns, pd.MultiIndex) else raw[["Close"]]
            closes.index = _naive(closes.index)
            if closes.dropna(how="all").empty:
                raise RuntimeError("Yahoo returned no data")
            return to_daily(closes)
        except Exception as e:  # network hiccups, rate limits
            last_err = e
            log(f"Yahoo download problem: {e}")
            time.sleep(15 * (i + 1))
    raise RuntimeError(f"price download failed after {attempts} tries: {last_err}")


def to_daily(closes: pd.DataFrame) -> pd.DataFrame:
    """One row per calendar date. Yahoo can stamp 24/7 assets (crypto) at a
    different time of day from US stocks; without this, BTC's row and SPY's row
    for the same date would not line up."""
    closes = closes.copy()
    closes.index = pd.DatetimeIndex(closes.index).normalize()
    return closes.sort_index().groupby(level=0).last()


def refetch_stale(prices: pd.DataFrame, end: pd.Timestamp | None) -> pd.DataFrame:
    """Yahoo's batch download sometimes returns an out-of-date history for a few
    symbols (on 6 Nov 2026: GOOG, META, NBIS, CRWV, CHA, BUG and BTC stopped at
    the day before). Re-download any symbol whose last price is older than
    SPY's, one at a time, and keep the fresher series."""
    import yfinance as yf
    cal = prices[MARKET_CALENDAR].dropna()
    if cal.empty:
        return prices
    last = cal.index[-1]
    stale = [s for s in prices.columns
             if prices[s].dropna().empty or prices[s].dropna().index[-1] < last]
    if not stale:
        return prices
    log(f"Re-downloading {len(stale)} out-of-date symbol(s) one by one: {', '.join(stale)}")
    start = (end or pd.Timestamp.today()) - pd.Timedelta(days=640)
    stop = end + pd.Timedelta(days=1) if end is not None else None
    for s in stale:
        for attempt in range(2):
            try:
                h = yf.Ticker(s).history(start=start, end=stop, auto_adjust=True, timeout=30)
                if h.empty:
                    raise RuntimeError("empty")
                fresh = h["Close"].copy()
                fresh.index = _naive(fresh.index).normalize()
                fresh = fresh.groupby(level=0).last()
                if fresh.index[-1] > (prices[s].dropna().index[-1]
                                      if not prices[s].dropna().empty else pd.Timestamp.min):
                    prices = prices.reindex(prices.index.union(fresh.index))
                    prices[s] = fresh.reindex(prices.index).combine_first(prices[s])
                break
            except Exception as e:
                if attempt:
                    log(f"  {s}: re-download failed ({e})")
                time.sleep(2)
        time.sleep(1)
    return prices


def fill_todays_closes(prices: pd.DataFrame, symbols: list[str]) -> pd.DataFrame:
    """On a weekday evening in New York, today's session must be in the data. On 3 and 4 Dec 2026
    the 20:10 New York runs got no row for today from Yahoo's daily download for any symbol (crypto
    included), while the same download the next morning was fine. When that happens, ask again
    in two other ways and fill only the missing values for today:
    1. the daily prices asked for by range (period="5d") instead of by start date;
    2. the regular-session close from 5-minute prices: the last bar that starts before 16:00 New York.
    """
    import yfinance as yf
    ny = datetime.now(ZoneInfo("America/New_York"))
    today = pd.Timestamp(ny.date())
    if ny.weekday() >= 5 or (ny.hour, ny.minute) < (16, 30):
        return prices
    cal = prices[MARKET_CALENDAR].dropna()
    if not cal.empty and cal.index[-1] >= today:
        return prices
    log(f"No {today.date()} close for {MARKET_CALENDAR} in Yahoo's daily download "
        f"(its last dates: {', '.join(str(d.date()) for d in prices.index[-3:])}); asking again")

    def merge(src: pd.Series, how: str) -> pd.DataFrame:
        nonlocal prices
        if today not in prices.index:
            prices = pd.concat([prices, pd.DataFrame(index=[today], columns=prices.columns, dtype=float)]).sort_index()
        src = src.reindex(prices.columns)
        gap = prices.loc[today].isna() & src.notna()
        prices.loc[today, gap] = src[gap]
        log(f"Filled {int(gap.sum())} of today's closes from {how}")
        return prices

    try:
        raw = yf.download(symbols, period="5d", interval="1d", auto_adjust=True, progress=False,
                          threads=True, timeout=30)
        c = raw["Close"] if isinstance(raw.columns, pd.MultiIndex) else raw[["Close"]]
        c.index = _naive(c.index)
        c = to_daily(c)
        log(f"Daily prices by range end on {', '.join(str(d.date()) for d in c.index[-2:])}")
        if today in c.index and pd.notna(c.loc[today].get(MARKET_CALENDAR)):
            merge(c.loc[today], "daily prices asked for by range")
    except Exception as e:
        log(f"Daily prices by range failed: {e}")
    if today in prices.index and pd.notna(prices.loc[today, MARKET_CALENDAR]):
        return prices.dropna(how="all")
    from closes import fetch_session_close           # the same rule as every other step
    last = fetch_session_close(symbols, today)
    if pd.notna(last.get(MARKET_CALENDAR)):
        merge(last, "5-minute prices (last bar before 16:00 New York)")
    else:
        log("5-minute prices have no regular session today either")
    return prices.dropna(how="all")


def drop_unfinished_session(prices: pd.DataFrame) -> pd.DataFrame:
    """If New York's session is still open (before 4:30 pm New York time), drop
    rows dated today: Yahoo's 'close' for today would be a live mid-session price."""
    ny = datetime.now(ZoneInfo("America/New_York"))
    today = pd.Timestamp(ny.date())
    finished = (ny.hour, ny.minute) >= (16, 30)
    ahead = prices.loc[prices.index > today]
    if len(ahead):                              # Yahoo sometimes stamps a bar with tomorrow's date
        if finished:
            # After today's close, a value dated tomorrow for a symbol that has none today is today's
            # session with the wrong date (on 3 Dec at 20:10 New York, Yahoo's SPY bar for 3 Dec came
            # back dated 4 Dec and the run rebuilt 2 Dec). Nothing trades for tomorrow yet, so move
            # it to today. Crypto, which already has a row today, keeps today's own value.
            if today not in prices.index:
                prices = pd.concat([prices, pd.DataFrame(index=[today], columns=prices.columns, dtype=float)])
            nxt = ahead.bfill().iloc[0]
            gap = prices.loc[today].isna() & nxt.notna()
            gap &= ~gap.index.str.endswith("-USD")   # crypto days run on UTC: tomorrow's row is a new day
            if gap.any():
                prices.loc[today, gap] = nxt[gap]
                log(f"Yahoo dated today's close {ahead.index[0].date()} for {int(gap.sum())} symbol(s) "
                    f"(e.g. {', '.join(list(gap[gap].index)[:5])}); moved to {today.date()}")
            prices = prices.dropna(how="all").sort_index()
        log(f"{len(ahead)} row(s) dated after today ({today.date()}) are ignored")
        prices = prices.loc[prices.index <= today]
    if finished:
        return prices
    n = int((prices.index >= today).sum())
    if n:
        log(f"New York time is {ny:%H:%M}: today's session is not finished, "
            f"so {n} row(s) dated {today.date()} are ignored")
    return prices.loc[prices.index < today]


def report_stale(prices: pd.DataFrame) -> None:
    """Log any symbol whose latest price is older than the US calendar's latest day."""
    cal = prices[MARKET_CALENDAR].dropna()
    if cal.empty:
        return
    last = cal.index[-1]
    stale = {s: prices[s].dropna().index[-1].date() for s in prices.columns
             if not prices[s].dropna().empty and prices[s].dropna().index[-1] < last}
    if stale:
        log(f"Latest price older than {MARKET_CALENDAR}'s ({last.date()}): " +
            ", ".join(f"{s} {d}" for s, d in sorted(stale.items())))


def fix_rate_scale(prices: pd.DataFrame) -> None:
    """Some feeds quote ^TNX etc. as yield x 10; convert to plain % if so."""
    for s in RATE_SYMBOLS & set(prices.columns):
        col = prices[s].dropna()
        if len(col) and col.median() > 20:
            prices[s] = prices[s] / 10


# ------------------------------------------------- accuracy corrections ---
ALIGNED: set = set()          # symbols priced at 16:00 New York
ROLLS: dict = {}              # symbol -> {date: (front-month move %, fund move %)} for adjusted roll days
EARN_SKIP: dict = {}          # symbol -> set of session dates (earnings reactions) left out of sigma
GNEWS: dict = {}              # symbol -> Google News items (or an error string)


def needs_us_close(sym: str) -> bool:
    return sym.endswith(US_CLOSE_SUFFIXES) or sym in US_CLOSE_EXTRA


def align_to_us_close(prices: pd.DataFrame, end: pd.Timestamp | None) -> pd.DataFrame:
    """Price crypto, futures and currencies at 16:00 New York on each US session, from hourly bars.
    Yahoo's daily bar for bitcoin ends at midnight UTC (19:00/20:00 New York) and futures and
    currencies close at other times again, so their moves did not cover the same hours as SPY's or
    QQQ's: on 4 Dec 2026 bitcoin showed -14.0% on its UTC day while IBIT, the bitcoin fund that
    closes at 16:00, fell 7.1%. The value used is the close of the last hourly bar that starts
    before 16:00 (that bar ends at 16:00). A symbol keeps its daily closes if the hourly history is
    patchy (under 90% of sessions)."""
    import yfinance as yf
    syms = [s for s in prices.columns if needs_us_close(s)]
    cal = prices[MARKET_CALENDAR].dropna().index
    if not syms or cal.empty:
        return prices
    today = pd.Timestamp.today().normalize()
    start = max((end or today) - pd.Timedelta(days=640), today - pd.Timedelta(days=725))   # Yahoo keeps 730 days
    if (end or today) - start < pd.Timedelta(days=200):
        log("16:00 pricing skipped: the date is too far back for Yahoo's hourly prices")
        return prices
    raw = None
    for i in range(3):
        try:
            log(f"Downloading hourly prices for {len(syms)} symbols that trade outside US hours (try {i + 1})")
            raw = yf.download(syms, start=start.date(), end=((end or today) + pd.Timedelta(days=1)).date(),
                              interval="60m", prepost=True, auto_adjust=True, progress=False, threads=True, timeout=30)
            if raw is not None and not raw.empty:
                break
        except Exception as e:
            log(f"Hourly prices problem: {e}")
        time.sleep(20 * (i + 1))
    if raw is None or raw.empty:
        log("Hourly prices unavailable: daily closes kept for crypto, futures and currencies")
        return prices
    c = raw["Close"] if isinstance(raw.columns, pd.MultiIndex) else raw[["Close"]].set_axis(syms[:1], axis=1)
    idx = pd.DatetimeIndex(c.index)
    c.index = (idx.tz_localize("UTC") if idx.tz is None else idx).tz_convert("America/New_York").tz_localize(None)
    mins = c.index.hour * 60 + c.index.minute
    c = c[(mins >= 10 * 60) & (mins < 16 * 60)]            # bars starting 10:00-15:59 on the day
    at16 = c.groupby(c.index.normalize()).last()           # last value per column, NaNs skipped
    sess = cal[cal >= at16.index.min()] if len(at16) else cal[:0]
    for s in syms:
        if s not in at16:
            continue
        v = at16[s].reindex(sess)
        recent = v.tail(300)
        if recent.notna().mean() < 0.9:
            log(f"  {s}: hourly prices cover only {recent.notna().mean():.0%} of sessions; daily closes kept")
            continue
        # sessions before the hourly history starts keep no value (mixing clocks would distort returns)
        new = pd.Series(np.nan, index=prices.index)
        new.loc[v.index] = v
        last = cal[-1]
        if pd.isna(new.get(last)) and pd.notna(prices.at[last, s]):
            new.loc[last] = prices.at[last, s]                 # today's 16:00 bar missing: daily close, noted
            log(f"  {s}: no 16:00 price for {last.date()}; Yahoo's daily close used for that day")
        prices[s] = new
        ALIGNED.add(s)
    log(f"Priced at 16:00 New York: {', '.join(sorted(ALIGNED)) or 'none'}")
    return prices.dropna(how="all")


def fix_rolls(prices: pd.DataFrame) -> pd.DataFrame:
    """Find contract-roll days in Yahoo's continuous front-month futures and use the fund's move
    for those days. A roll day is one where the futures and the fund (both at 16:00) differ by
    more than max(1 point, 6x their usual gap, a quarter of the fund's move); funds that hold
    later months drift a little from the front month on big days, hence the last term. The price
    history before the roll is rescaled so today's close stays the real price and the moves,
    sigma and split all use clean returns."""
    for fut, fund in ROLL_FUNDS.items():
        if fut not in prices or fund not in prices:
            continue
        px = prices[[fut, fund]].dropna()
        if len(px) < 60:
            continue
        r = px.pct_change().iloc[1:] * 100
        gap = r[fut] - r[fund]
        med = gap.rolling(120, min_periods=40).median().shift(1)
        mad = (gap - med).abs().rolling(120, min_periods=40).median().shift(1) * 1.4826
        thr = np.maximum(np.maximum(1.0, 6 * mad.fillna(0.5)), 0.25 * r[fund].abs())
        flag = ((gap - med).abs() > thr) & mad.notna()        # needs 40 days of history to judge
        if not flag.any():
            continue
        ROLLS[fut] = {d: (float(r.at[d, fut]), float(r.at[d, fund])) for d in flag[flag].index}
        adj = r[fut].where(~flag, r[fund]) / 100
        level = np.empty(len(px))
        level[-1] = float(px[fut].iloc[-1])
        for i in range(len(px) - 1, 0, -1):
            level[i - 1] = level[i] / (1 + adj.iloc[i - 1])
        new = pd.Series(np.nan, index=prices.index)
        new.loc[px.index] = level
        prices[fut] = new
        log(f"  {fut}: contract roll(s) adjusted using {fund}: "
            + ", ".join(f"{d.date()} ({a:+.2f}% vs {b:+.2f}%)" for d, (a, b) in list(ROLLS[fut].items())[-4:]))
    return prices


def load_earnings_days(watch: list[dict], cal: pd.DatetimeIndex, news: dict) -> None:
    """Past earnings dates for each stock (Yahoo, plus Finnhub's calendar where it has them), turned
    into the sessions that reacted: the report day and the session after it (a report after the
    close moves the next day). Those sessions are left out of the stock's sigma window."""
    import yfinance as yf
    for r in watch:
        if r["class"] != "stock":
            continue
        sym, days = r["symbol"], set()
        try:
            ed = yf.Ticker(sym).get_earnings_dates(limit=12)
            for d in (ed.index if ed is not None else []):
                ts = pd.Timestamp(d)
                if ts.tzinfo is not None:
                    ts = ts.tz_convert("America/New_York").tz_localize(None)
                days.add(ts.normalize())
        except Exception as e:
            log(f"  {sym}: Yahoo earnings dates unavailable ({e})")
        fe = (news.get(sym) or {}).get("earnings")
        for e in fe if isinstance(fe, list) else []:
            try:
                days.add(pd.Timestamp(e.get("date")))
            except Exception:
                pass
        skip = set()
        for d in days:
            pos = cal.searchsorted(d)                          # the report day, or the next session if closed
            for j in (pos, pos + 1):
                if 0 <= j < len(cal):
                    skip.add(cal[j])
        if skip:
            EARN_SKIP[sym] = skip
        time.sleep(0.5)
    log(f"Earnings days left out of sigma: " + ", ".join(f"{k} {len(v)}" for k, v in EARN_SKIP.items()))


def rate_estimate(sid: str, prices: pd.DataFrame, cache: dict | None, t: pd.Timestamp) -> dict | None:
    """The day's change in an official yield, estimated from a Treasury fund, for when the official
    figure isn't out yet (the 2-year was missing on 1, 2 and 4 Dec 2026). The fund's % move is turned
    into basis points with the slope fitted on the past year of official changes (or the fund's
    duration if there is no history)."""
    fund, label, dur = RATE_FUNDS[sid]
    if fund not in prices:
        return None
    f = prices[fund].dropna().loc[:t]
    if len(f) < 2 or f.index[-1] != t:
        return None
    fr = f.pct_change() * 100
    ret = float(fr.iloc[-1])
    slope, r2, err, base = -100 / dur, None, None, None
    got = (cache or {}).get(sid)
    off = None
    if got and not isinstance(got, Exception):
        off = got[0].dropna()
        d = (off.diff() * 100).loc[:t - pd.Timedelta(days=1)]
        both = pd.concat([fr.rename("f"), d.rename("y")], axis=1).dropna().tail(252)
        if len(both) >= 120:
            coef, fit = np.polyfit(both["f"], both["y"], 1), None
            pred = np.polyval(coef, both["f"])
            ss = float(((both["y"] - both["y"].mean()) ** 2).sum())
            fit = 1 - float(((both["y"] - pred) ** 2).sum()) / ss if ss else 0
            if fit >= 0.5:
                slope, r2 = float(coef[0]), fit
                err = float(np.std(both["y"] - pred, ddof=1))
        prev = off.loc[:t - pd.Timedelta(days=1)]
        base = float(prev.iloc[-1]) if len(prev) else None
    move = slope * ret
    sig = None
    if off is not None:
        hist = (off.diff() * 100).loc[:t - pd.Timedelta(days=1)].dropna().tail(SIGMA_WINDOW)
        sd = hist.std(ddof=1)
        if len(hist) >= 20 and sd:
            sig = float(move / sd)
    return {"move_bp": move, "sigma": sig, "close": (base + move / 100) if base is not None else None,
            "fund": fund, "fund_move_pct": ret, "r2": r2, "err_bp": err, "label": label}


def change(series: pd.Series, t: pd.Timestamp, kind: str, skip=None):
    """Move on t vs the previous price in the asset's own series.
    kind 'pct' -> % change; 'bp' -> basis-point change of a yield.
    Dates in `skip` (a stock's earnings reactions) are left out of the sigma window: one earnings
    jump would otherwise make ordinary days look small for the next 60 sessions."""
    s = series.dropna().loc[:t]
    if len(s) < 2 or s.index[-1] != t:
        return None
    if kind == "bp":
        diffs = s.diff() * 100
    else:
        diffs = s.pct_change() * 100
    move = float(diffs.iloc[-1])
    hist = diffs.iloc[1:-1]
    if skip:
        hist = hist[~hist.index.isin(list(skip))]
    hist = hist.tail(SIGMA_WINDOW)
    sd = hist.std(ddof=1)
    sigma = move / sd if len(hist) >= 20 and sd and not np.isnan(sd) else None
    return {"close": float(s.iloc[-1]), "prev_date": str(s.index[-2].date()),
            "move": move, "sigma": sigma}


def rate_sigma(cache: dict | None, sid: str, t: pd.Timestamp):
    """Sigma for an official rate series: today's bp change divided by the
    standard deviation of its previous SIGMA_WINDOW daily bp changes."""
    got = (cache or {}).get(sid)
    if not got or isinstance(got, Exception):
        return None
    s = got[0].dropna().loc[:t]
    diffs = s.diff() * 100
    hist = diffs.iloc[1:-1].tail(SIGMA_WINDOW)
    sd = hist.std(ddof=1)
    if len(hist) < 20 or not sd or np.isnan(sd):
        return None
    return float(diffs.iloc[-1] / sd)


def unit_for(row_class: str, symbol: str) -> str:
    return "bp" if row_class == "rate" or symbol in RATE_SYMBOLS else "pct"


# ------------------------------------------------------- free web data ---
BROWSER_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
TREASURY_CSV = ("https://home.treasury.gov/resource-center/data-chart-center/"
                "interest-rates/daily-treasury-rates.csv/{year}/all")


def _get(url: str, params: dict | None = None, timeout: int = 20):
    import requests
    r = requests.get(url, params=params, timeout=timeout,
                     headers={"User-Agent": BROWSER_UA, "Accept": "*/*"})
    r.raise_for_status()
    return r


def treasury_curve(kind: str, since: pd.Timestamp) -> pd.DataFrame:
    """US Treasury daily yield curve (kind: 'daily_treasury_yield_curve' or
    'daily_treasury_real_yield_curve'), all years from `since` to today."""
    frames = []
    for year in range(since.year, pd.Timestamp.today().year + 1):
        r = _get(TREASURY_CSV.format(year=year),
                 {"type": kind, "field_tdr_date_value": year, "page": "", "_format": "csv"})
        df = pd.read_csv(io.StringIO(r.text))
        df.columns = [c.strip().lower() for c in df.columns]
        df["date"] = pd.to_datetime(df["date"], format="%m/%d/%Y")
        frames.append(df.set_index("date"))
    out = pd.concat(frames).sort_index()
    return out[~out.index.duplicated()]


def nyfed_target(since: pd.Timestamp) -> pd.DataFrame:
    """Fed funds target range and effective rate from the New York Fed."""
    r = _get("https://markets.newyorkfed.org/api/rates/unsecured/effr/search.json",
             {"startDate": since.strftime("%Y-%m-%d"),
              "endDate": pd.Timestamp.today().strftime("%Y-%m-%d")})
    rows = r.json().get("refRates", [])
    df = pd.DataFrame(rows)
    df["effectiveDate"] = pd.to_datetime(df["effectiveDate"])
    return df.set_index("effectiveDate").sort_index()


def fetch_fred(series_id: str, since: pd.Timestamp) -> pd.Series:
    r = _get("https://fred.stlouisfed.org/graph/fredgraph.csv",
             {"id": series_id, "cosd": since.strftime("%Y-%m-%d")}, timeout=15)
    df = pd.read_csv(io.StringIO(r.text))
    df.columns = ["date", "value"]
    df["value"] = pd.to_numeric(df["value"], errors="coerce")
    df = df.dropna()
    return pd.Series(df["value"].to_numpy(), index=pd.to_datetime(df["date"]))


def _col(df: pd.DataFrame, name: str) -> pd.Series:
    s = pd.to_numeric(df[name], errors="coerce").dropna()
    if s.empty:
        raise RuntimeError(f"column {name} is empty")
    return s


def load_rates(since: pd.Timestamp) -> dict:
    """Official sources first (Treasury, New York Fed), FRED as the fallback.
    Returns {series_id: (Series, source) or Exception}."""
    cache: dict = {}
    try:
        nom = treasury_curve("daily_treasury_yield_curve", since)
        cache["DGS2"] = (_col(nom, "2 yr"), "US Treasury daily yield curve")
        cache["DGS10"] = (_col(nom, "10 yr"), "US Treasury daily yield curve")
    except Exception as e:
        log(f"Treasury yield curve unavailable: {e}")
    try:
        real = treasury_curve("daily_treasury_real_yield_curve", since)
        cache["DFII10"] = (_col(real, "10 yr"), "US Treasury daily real yield curve")
    except Exception as e:
        log(f"Treasury real yield curve unavailable: {e}")
    try:
        ny = nyfed_target(since)
        cache["DFEDTARU"] = (_col(ny, "targetRateTo"), "Federal Reserve Bank of New York")
        cache["DFEDTARL"] = (_col(ny, "targetRateFrom"), "Federal Reserve Bank of New York")
    except Exception as e:
        log(f"New York Fed rates unavailable: {e}")
    for sid in FRED_SERIES:
        if sid not in cache:
            try:
                cache[sid] = (fetch_fred(sid, since), "FRED, St. Louis Fed")
            except Exception as e:
                cache[sid] = e
    return cache


def fred_block(t: pd.Timestamp, cache: dict, errors: list) -> dict:
    out = {}
    for sid, label in FRED_SERIES.items():
        try:
            got = cache.get(sid)
            if isinstance(got, Exception) or got is None:
                raise RuntimeError(got)
            s, source = got
            s = s.loc[:t]
            if len(s) < 2:
                raise RuntimeError("not enough observations")
            out[sid] = {"label": label, "date": str(s.index[-1].date()),
                        "value": float(s.iloc[-1]),
                        "change_bp": float((s.iloc[-1] - s.iloc[-2]) * 100),
                        "source": source,
                        "note": "official end-of-day data; may lag the session by a day"}
        except Exception as e:
            errors.append(f"Rates {sid}: {e}")
    return out


_last_call = [0.0]
_finnhub_time = [0.0]


def finnhub(path: str, params: dict, key: str):
    import requests
    if _finnhub_time[0] > FINNHUB_BUDGET:
        raise RuntimeError("Finnhub time budget used up; skipped")
    started = time.time()
    try:
        for i in range(3):
            wait = FINNHUB_MIN_GAP - (time.time() - _last_call[0])
            if wait > 0:
                time.sleep(wait)
            _last_call[0] = time.time()
            r = requests.get(f"{FINNHUB}/{path}", params={**params, "token": key}, timeout=20)
            if r.status_code == 429:          # free tier: 60 calls/minute
                time.sleep(10)
                continue
            r.raise_for_status()
            return r.json()
        raise RuntimeError("Finnhub rate limit")
    finally:
        _finnhub_time[0] += time.time() - started


def load_company_news(symbol: str, first: pd.Timestamp, last: pd.Timestamp, key: str) -> list:
    """One call per stock for the whole run; sessions are filtered later."""
    return finnhub("company-news", {"symbol": symbol,
                                    "from": (first - pd.Timedelta(days=3)).strftime("%Y-%m-%d"),
                                    "to": (last + pd.Timedelta(days=1)).strftime("%Y-%m-%d")}, key) or []


def news_query(r: dict) -> str | None:
    """The Google News search for a watchlist row (None: no second source for it)."""
    if r["ticker"] in NEWS_QUERIES:                 # every watchlist item has headlines
        return NEWS_QUERIES[r["ticker"]]
    if r["class"] == "stock":
        import re
        base = re.sub(r"\(.*?\)", "", r.get("name") or "").strip()
        return f'"{base}"' if base else None
    return None


def parse_gnews(xml_text: str) -> list:
    """Google News RSS items as Finnhub-like dicts (datetime, headline, source, url, summary)."""
    import xml.etree.ElementTree as ET
    from email.utils import parsedate_to_datetime
    out = []
    for it in ET.fromstring(xml_text).iter("item"):
        title = (it.findtext("title") or "").strip()
        src = (it.findtext("source") or "").strip()
        if src and title.endswith(" - " + src):
            title = title[: -len(src) - 3].strip()
        try:
            ts = parsedate_to_datetime(it.findtext("pubDate") or "").timestamp()
        except Exception:
            continue
        if title:
            out.append({"datetime": int(ts), "headline": title, "source": src or "Google News",
                        "url": (it.findtext("link") or "").strip(), "summary": None, "via": "Google News"})
    return out


def load_google_news(query: str, first: pd.Timestamp, last: pd.Timestamp) -> list:
    import requests
    from urllib.parse import quote_plus
    q = f"{query} after:{(first - pd.Timedelta(days=3)).date()} before:{(last + pd.Timedelta(days=2)).date()}"
    r = requests.get(GNEWS_URL.format(q=quote_plus(q)), timeout=20,
                     headers={"User-Agent": "Mozilla/5.0 (project-ticker news check)"})
    r.raise_for_status()
    return parse_gnews(r.text)


def merge_headlines(a: list, b: list, limit: int = 10) -> list:
    """Finnhub's stories first, then the second source's, without repeats (same headline)."""
    seen, out = set(), []
    for h in a + b:
        k = " ".join((h.get("headline") or "").lower().split())
        if k and k not in seen:
            seen.add(k)
            out.append(h)
    out.sort(key=lambda x: WHEN_ORDER.get(x.get("when"), 9))
    return out[:limit]


def load_earnings(symbol: str, first: pd.Timestamp, last: pd.Timestamp, key: str) -> list:
    data = finnhub("calendar/earnings", {"symbol": symbol,
                                         # 100 days back: past report dates are also left out of sigma
                                         "from": (first - pd.Timedelta(days=100)).strftime("%Y-%m-%d"),
                                         "to": (last + pd.Timedelta(days=30)).strftime("%Y-%m-%d")}, key)
    return (data or {}).get("earningsCalendar", [])


def news_names(r: dict) -> list[str]:
    """Words that mark a story as being about this company: the ticker (3+ letters), the watchlist
    name without its legal suffixes, and known brand names."""
    import re
    base = re.sub(r"\(.*?\)", "", r.get("name") or "")
    base = re.sub(r"\b(Holdings|Holding|Group|Platforms|Inc\.?|Corp\.?|Corporation|Limited|Ltd\.?|plc|Co\.?)\b", "", base)
    names = [base.strip()] + NEWS_ALIASES.get(r["ticker"], [])
    if len(r["ticker"]) >= 3:
        names.append(r["ticker"])
    return [n for n in dict.fromkeys(names) if n]


def news_when(ts: float, t: pd.Timestamp, prev: pd.Timestamp | None) -> str:
    """When a story came out relative to the move: the move runs from the previous session's 16:00
    close to this session's 16:00 close (New York)."""
    ny = datetime.fromtimestamp(ts, timezone.utc).astimezone(ZoneInfo("America/New_York")).replace(tzinfo=None)
    ny = pd.Timestamp(ny)
    if ny >= t + pd.Timedelta(hours=16):
        return "after the close"
    if ny >= t + pd.Timedelta(hours=9.5):
        return "during the session"
    if prev is None or ny >= prev + pd.Timedelta(hours=16):
        return "before the open"
    return "earlier"


WHEN_ORDER = {"during the session": 0, "before the open": 1, "after the close": 2, "earlier": 3}


def headlines(items: list, t: pd.Timestamp, prev: pd.Timestamp | None = None,
              names: list[str] | None = None, keywords: list[str] | None = None) -> tuple[list[dict], int]:
    """The stories about this company from 3 days before to the next morning, each tagged with
    when it came out (only stories before or during the session can have caused the move), those
    that never mention the company dropped (Finnhub's company feed includes market and other
    companies' stories: on 4 Dec 2026 Chagee's list carried a Keurig article). Returns the list and
    how many were dropped."""
    import re
    lo = (t - pd.Timedelta(days=3)).timestamp()
    hi = (t + pd.Timedelta(days=1, hours=12)).timestamp()
    items = [i for i in items if lo <= i.get("datetime", 0) <= hi and i.get("headline")]
    n0 = len(items)
    items = [i for i in items if source_ok(i)]                 # reliable publishers only
    dropped = n0 - len(items)
    if keywords:                                               # the headline itself must be on topic
        keep = [i for i in items if any(
            re.search(r"(?<![A-Za-z])" + re.escape(k) + r"(?![A-Za-z])", i.get("headline", ""),
                      0 if (k.isupper() and len(k) <= 4) else re.I) for k in keywords)]
        dropped += len(items) - len(keep)
        items = keep
    if names:
        # case-sensitive (each name also in capitals): "Grab" the company, not "grab" the verb
        forms = list(dict.fromkeys(names + [n.upper() for n in names]))
        pat = re.compile(r"(?<![A-Za-z])(" + "|".join(re.escape(n) for n in forms) + r")(?![a-z])")
        keep = [i for i in items if pat.search(f"{i.get('headline', '')} {i.get('summary', '')}")]
        dropped += len(items) - len(keep)
        items = keep
    rows = [{"time_utc": datetime.fromtimestamp(i["datetime"], timezone.utc).strftime("%Y-%m-%d %H:%M"),
             "when": news_when(i["datetime"], t, prev),
             "source": i.get("source"), "headline": i.get("headline"), "url": i.get("url"),
             **({"via": i["via"]} if i.get("via") else {}),
             "summary": blurb(i.get("summary")), "_ts": i["datetime"]} for i in items]
    rows.sort(key=lambda x: (WHEN_ORDER[x["when"]], -x["_ts"]))
    for x in rows:
        x.pop("_ts")
    return rows[:10], dropped


def blurb(text: str | None, limit: int = 320) -> str | None:
    """The news feed's own summary, cut at a sentence (or word) near `limit` characters, so the
    dashboard can show the gist of a story in place."""
    t = " ".join((text or "").split())
    if len(t) < 20:
        return None
    if len(t) <= limit:
        return t
    cut = t[:limit]
    end = max(cut.rfind(". "), cut.rfind("? "), cut.rfind("! "))
    return cut[:end + 1] if end > limit * 0.5 else cut[:cut.rfind(" ")].rstrip(",;:") + "\u2026"


def earnings(cal: list, t: pd.Timestamp) -> list[dict]:
    hour = {"bmo": "before market open", "amc": "after market close", "dmh": "during market hours"}
    lo, hi = t - pd.Timedelta(days=4), t + pd.Timedelta(days=30)
    out = []
    for e in cal:
        try:
            d = pd.Timestamp(e.get("date"))
        except Exception:
            continue
        if lo <= d <= hi:
            out.append({"date": e.get("date"), "time": hour.get(e.get("hour"), e.get("hour") or "unknown"),
                        "eps_estimate": e.get("epsEstimate"), "eps_actual": e.get("epsActual")})
    return out


def market_news(t: pd.Timestamp, key: str) -> list[dict]:
    items = finnhub("news", {"category": "general"}, key) or []
    cutoff = (t - pd.Timedelta(days=1)).timestamp()
    items = [i for i in items if i.get("datetime", 0) >= cutoff][:15]
    return [{"time_utc": datetime.fromtimestamp(i["datetime"], timezone.utc).strftime("%Y-%m-%d %H:%M"),
             "source": i.get("source"), "headline": i.get("headline"), "url": i.get("url")}
            for i in items]


# ------------------------------------------------- the 23-hour day path ---
# US trading runs nearly round the clock: an overnight session (21:00 the evening before
# to 4:00 New York), pre-market (4:00-9:30), the regular session (9:30-16:00) and
# after-hours (16:00-20:00). The dashboard draws 4:00-20:00, with the overnight part in
# front of it when there was real trading then.
SPARK_POINTS = 33                 # 4:00 to 20:00 every 30 minutes
SPARK_ON_POINTS = 15              # 21:00 to 4:00 every 30 minutes
OVERNIGHT_MIN_BARS = 4            # fewer 30-minute bars overnight than this: no overnight session shown
OVERNIGHT_FULL_BARS = 14          # a full 7-hour overnight session has 14; fewer is "thin trading"


def intraday_bars(symbols: list[str], t: pd.Timestamp) -> dict:
    """30-minute bars (pre- and after-hours included) from 21:00 the evening before to 20:00, New York time."""
    import yfinance as yf
    syms = [s for s in symbols if not s.startswith("fred:")]
    if not syms:
        return {}
    try:
        raw = yf.download(syms, start=(t - pd.Timedelta(days=1)).date(), end=(t + pd.Timedelta(days=1)).date(),
                          interval="30m", prepost=True, progress=False, threads=True, auto_adjust=False,
                          timeout=30)
    except Exception as e:
        log(f"Intraday bars skipped: {e}")
        return {}
    if raw is None or raw.empty:
        return {}
    idx = pd.DatetimeIndex(raw.index)
    idx = (idx.tz_localize("UTC") if idx.tz is None else idx).tz_convert("America/New_York").tz_localize(None)
    raw.index = idx
    raw = raw[(raw.index >= t - pd.Timedelta(hours=16)) & (raw.index < t + pd.Timedelta(hours=20))]
    out = {}
    for s in syms:
        try:
            d = raw.xs(s, axis=1, level=1) if isinstance(raw.columns, pd.MultiIndex) else raw
            d = d[["Open", "High", "Low", "Close"]].dropna(how="any")
            if local_session(s) is None:                   # US hours: 21:00 the evening before onwards
                d = d[d.index >= t - pd.Timedelta(hours=3)]
            if not d.empty:
                out[s] = d
        except KeyError:
            continue
    return out


def clean_wicks(day: pd.DataFrame) -> tuple[pd.Series, pd.Series]:
    """High and low per bar with lone spikes replaced by the bar's body; used only to flag a day's
    extreme as a lone spike (see session_path), never to change it."""
    body_hi = day[["Open", "Close"]].max(axis=1)
    body_lo = day[["Open", "Close"]].min(axis=1)
    typical = float((day["High"] - day["Low"]).median() or 0.0)
    tol = max(5 * typical, 0.015 * float(day["Close"].median()))
    def fix(ext: pd.Series, body: pd.Series, sign: int) -> pd.Series:
        out = ext.copy()
        capped = 0
        for i, ts in enumerate(ext.index):
            if sign * (ext.iloc[i] - body.iloc[i]) <= tol:
                continue
            near = [ext.iloc[j] for j in (i - 1, i + 1) if 0 <= j < len(ext)]
            if any(abs(v - ext.iloc[i]) <= tol / 2 for v in near):
                continue                       # a neighbour reached it too: a real move
            out.iloc[i] = body.iloc[i]
            capped += 1
        out.attrs["capped"] = capped
        return out
    return fix(day["High"], body_hi, 1), fix(day["Low"], body_lo, -1)


# Markets outside the US: (suffix, time zone, label, open, close). Their day is their own session in
# local time; on the US date t that is the session that ended before the US opened.
LOCAL_SESSIONS = [(".SI", "Asia/Singapore", "Singapore time", "09:00", "17:00")]


def local_session(sym: str):
    for suf, tz, label, o, c in LOCAL_SESSIONS:
        if sym.endswith(suf):
            return tz, label, o, c
    return None


def local_path(bars: pd.DataFrame | None, t: pd.Timestamp, prev_close: float | None,
               close: float | None, sess) -> dict:
    """The day's path for a non-US market, in its own session and local time (ES3 on SGX: 9:00-17:00
    Singapore time). The 4:00-20:00 New York window misses it entirely."""
    if bars is None or bars.empty or not prev_close:
        return {}
    tz, label, o, c = sess
    pct = lambda v: None if v is None or not np.isfinite(v) else round((v / prev_close - 1) * 100, 3)
    loc = bars.copy()
    loc.index = loc.index.tz_localize("America/New_York").tz_convert(tz).tz_localize(None)
    op, cl = t + pd.Timedelta(o + ":00"), t + pd.Timedelta(c + ":00")
    day = loc[(loc.index >= op) & (loc.index < cl)]
    if day.empty:
        return {}
    out: dict = {"local_session": {"label": label, "open": o, "close": c}}
    open_ = float(day["Open"].iloc[0])
    end = close if close else float(day["Close"].iloc[-1])
    out["open_gap_pct"] = pct(open_)
    out["regular_move_from_open_pct"] = round((end / open_ - 1) * 100, 3)
    hi, lo = day["High"].idxmax(), day["Low"].idxmin()
    out["high_vs_prev_close_pct"], out["high_et"] = pct(float(day["High"].max())), f"{hi:%H:%M}"
    out["low_vs_prev_close_pct"], out["low_et"] = pct(float(day["Low"].min())), f"{lo:%H:%M}"
    n = int((cl - op) / pd.Timedelta(minutes=30)) + 1
    spark, last = [], None
    for i in range(n):
        at = op + pd.Timedelta(minutes=30 * i)
        done = day[day.index + pd.Timedelta(minutes=30) <= at]
        if not done.empty:
            last = float(done["Close"].iloc[-1])
        elif last is None:
            last = open_
        spark.append(pct(last))
    out["spark"] = spark
    return out


def session_path(bars: pd.DataFrame | None, t: pd.Timestamp, prev_close: float | None,
                 close: float | None) -> dict:
    """Where the day's moves happened, in % vs the previous close."""
    if bars is None or bars.empty or not prev_close:
        return {}
    pct = lambda v: None if v is None or not np.isfinite(v) else round((v / prev_close - 1) * 100, 3)
    t4, t930, t16, t20 = (t + pd.Timedelta(hours=h) for h in (4, 9.5, 16, 20))
    day = bars[(bars.index >= t4) & (bars.index < t20)]
    on = bars[bars.index < t4]
    out: dict = {}
    if not day.empty:
        pre = day[day.index < t930]
        reg = day[(day.index >= t930) & (day.index < t16)]
        aft = day[day.index >= t16]
        open_ = float(reg["Open"].iloc[0]) if not reg.empty else None
        reg_close = close if close else (float(reg["Close"].iloc[-1]) if not reg.empty else None)
        if not pre.empty:
            out["premarket_move_pct"] = pct(float(pre["Close"].iloc[-1]))
        if open_:
            out["open_gap_pct"] = pct(open_)
            if reg_close:
                out["regular_move_from_open_pct"] = round((reg_close / open_ - 1) * 100, 3)
        if not aft.empty and reg_close:
            out["afterhours_move_pct"] = round((float(aft["Close"].iloc[-1]) / reg_close - 1) * 100, 3)
        # Day high and low from the 30-minute bars, ignoring one-off bad prints. On 4 Dec 2026 Yahoo's
        # The day's high and low are reported as traded. A wick that sticks out far beyond its bar's
        # open and close (more than 5 typical bar ranges and at least 1.5% of the price) with no
        # neighbouring bar near it may be a flash move or a bad print; it is kept and flagged
        # (high_spike / low_spike) so the digest confirms it before quoting it. On 4 Dec 2026 BTC's
        # 18:00 low near $41,700 looked like a bad print but was a real flash crash (reported by
        # Bitcoin.com and Bloomberg), so these are no longer removed.
        hi_s, lo_s = clean_wicks(day)
        hi, lo = day["High"].idxmax(), day["Low"].idxmin()
        out["high_vs_prev_close_pct"], out["high_et"] = pct(float(day["High"].max())), f"{hi:%H:%M}"
        out["low_vs_prev_close_pct"], out["low_et"] = pct(float(day["Low"].min())), f"{lo:%H:%M}"
        if float(hi_s.loc[hi]) < float(day.at[hi, "High"]):
            out["high_spike"] = True
        if float(lo_s.loc[lo]) > float(day.at[lo, "Low"]):
            out["low_spike"] = True
        spark, last = [], None
        for i in range(SPARK_POINTS):
            at = t4 + pd.Timedelta(minutes=30 * i)
            done = day[day.index + pd.Timedelta(minutes=30) <= at]
            if not done.empty:
                last = float(done["Close"].iloc[-1])
            elif last is None:
                last = float(day["Open"].iloc[0])
            spark.append(pct(last))
        out["spark"] = spark
    if len(on) >= OVERNIGHT_MIN_BARS:
        last = float(on["Close"].iloc[-1])
        out.update({"overnight_last": round(last, 4), "overnight_high": round(float(on["High"].max()), 4),
                    "overnight_low": round(float(on["Low"].min()), 4), "bars_overnight": int(len(on)),
                    "overnight_thin": len(on) < OVERNIGHT_FULL_BARS, "overnight_move_pct": pct(last)})
        sp, px, lp = [], [], None
        t21 = t - pd.Timedelta(hours=3)
        for i in range(SPARK_ON_POINTS):
            at = t21 + pd.Timedelta(minutes=30 * i)
            done = on[on.index + pd.Timedelta(minutes=30) <= at]
            if not done.empty:
                lp = float(done["Close"].iloc[-1])
            elif lp is None:
                lp = float(on["Open"].iloc[0])
            sp.append(pct(lp))
            px.append(round(lp, 4))
        out["spark_on"], out["spark_on_px"] = sp, px
    return out


# --------------------------------------------------------- one session ---
def build_session(prices: pd.DataFrame, watch: list[dict], t: pd.Timestamp,
                  fred_cache: dict | None, news: dict, is_latest: bool,
                  general_news: list, bars: dict | None = None) -> dict:
    errors: list[str] = []
    out = {
        "schema": 2,
        "session_date": str(t.date()),
        "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M"),
        "sources": {"prices": "Yahoo Finance via yfinance (adjusted closes)",
                    "rates": "US Treasury and New York Fed (FRED as fallback); see each series' source",
                    "headlines": "Finnhub" if news else "not fetched"},
        "method": {"move": "close on session_date vs the asset's previous close; crypto, futures and currencies "
                           "priced at 16:00 New York; futures roll days use the matching fund's move",
                   "sigma_window_days": SIGMA_WINDOW,
                   "attribution": "two-factor OLS on the 252 common trading days before the "
                                  "session; NA if < 120 days or R^2 < 0.10",
                   "units": "move_pct in %, move_bp in basis points, components in "
                            "percentage points (pp)"},
        "backdrop": [], "sectors": [], "assets": [], "fred": {}, "market_news": [],
        "errors": errors,
    }

    for label, sym in BACKDROP:
        if sym not in prices:
            continue
        c = change(prices[sym], t, unit_for("", sym))
        if c:
            key = "move_bp" if unit_for("", sym) == "bp" else "move_pct"
            out["backdrop"].append({"name": label, "symbol": sym, "close": c["close"],
                                    key: c["move"]})

    for etf, name in SECTOR_ETFS.items():
        if etf in prices:
            c = change(prices[etf], t, "pct")
            if c:
                out["sectors"].append({"etf": etf, "sector": name, "move_pct": c["move"]})
    out["sectors"].sort(key=lambda r: r["move_pct"], reverse=True)

    if fred_cache is not None:
        out["fred"] = fred_block(t, fred_cache, errors)

    for r in watch:
        a = {"ticker": r["ticker"], "name": r["name"], "class": r["class"],
             "symbol": r["symbol"], "notes": []}
        sym, cls = r["symbol"], r["class"]
        if sym.startswith("fred:"):
            sid = sym.split(":", 1)[1]
            f = out["fred"].get(sid)
            a["attribution"] = {"na_reason": "no split for rates, FX, policy or the market itself"}
            est = rate_estimate(sid, prices, fred_cache, t) if sid in RATE_FUNDS and cls != "policy" else None
            stale = False
            if f and est and f["date"] == str(t.date()) and f["change_bp"] == 0 and "^FVX" in prices:
                # an exact zero while the fund and the 5-year both moved: the curve wasn't updated yet
                # (on 3 Dec 2026 the 2-year showed 0.0 bp)
                c5 = change(prices["^FVX"], t, "bp")
                stale = abs(est["move_bp"]) >= 3 and c5 is not None and abs(c5["move"]) >= 3
            if est and (not f or f["date"] != str(t.date()) or stale):
                why = ("showed no change from the day before while the 5-year yield and the fund both moved, "
                       "so it was probably not updated yet" if stale else
                       f"had not published {t.date()} when the robot ran" if f else "could not be downloaded in this run")
                fit = (f"slope fitted on the past year, R\u00b2 {est['r2']:.2f}, typical error \u00b1{est['err_bp']:.1f} bp"
                       if est["r2"] is not None else "rough rule from the fund's duration")
                a.update({"close": est["close"], "as_of": str(t.date()), "move_bp": est["move_bp"],
                          "sigma": est["sigma"], "estimated": True, "source": f"Estimate from {est['fund']}",
                          "above_2_sigma": (abs(est["sigma"]) >= 2) if est["sigma"] is not None else None})
                a["notes"].append(f"Estimated: the official {sid} yield {why}. The move is worked out from "
                                  f"{est['label']} ({est['fund_move_pct']:+.2f}%; {fit}). Say 'about' and "
                                  "check the official close on the web if it matters.")
                out["assets"].append(a)
                continue
            if not f:
                a["notes"].append(f"Official rate data ({sid}) unavailable in this run.")
            elif cls == "policy":
                a.update({"close": f["value"], "as_of": f["date"], "move_bp": f["change_bp"],
                          "sigma": None, "source": f["source"]})
                a["notes"].append(f"Policy rate from {f['source']}; changes only at FOMC decisions.")
            elif f["date"] != str(t.date()):
                # Official curve not published for this session yet: never show
                # an older day's change as if it were this session's move.
                a.update({"close": f["value"], "as_of": f["date"], "move_bp": None,
                          "sigma": None, "source": f["source"]})
                a["notes"].append(f"{f['source']} has not published {t.date()} yet; the latest "
                                  f"value is from {f['date']}, so no move is computed.")
            else:
                sig = rate_sigma(fred_cache, sid, t)
                a.update({"close": f["value"], "as_of": f["date"], "move_bp": f["change_bp"],
                          "sigma": sig, "source": f["source"],
                          "above_2_sigma": (abs(sig) >= 2) if sig is not None else None})
                a["notes"].append(f"Official end-of-day yield from {f['source']}.")
            out["assets"].append(a)
            continue
        if sym not in prices or prices[sym].dropna().empty:
            a["notes"].append("No price data from Yahoo for this symbol.")
            errors.append(f"{r['ticker']}: no data for {sym}")
            out["assets"].append(a)
            continue

        unit = unit_for(cls, sym)
        skip = EARN_SKIP.get(sym)
        c = change(prices[sym], t, unit, skip)
        if c is None:
            a["notes"].append(f"No price on {t.date()} (holiday or not yet updated).")
            if r["class"] in ("stock", "etf") and "." not in sym:      # ES3.SI etc. have their own holidays
                # a US-listed asset with no price on a US session is a data failure,
                # not a holiday: flag it so the digest falls back to the web for it
                errors.append(f"{r['ticker']}: Yahoo has no {t.date()} price ({sym}); use web data")
            out["assets"].append(a)
            continue
        a.update({"close": c["close"], "prev_date": c["prev_date"],
                  ("move_bp" if unit == "bp" else "move_pct"): c["move"],
                  "sigma": c["sigma"],
                  "above_2_sigma": (abs(c["sigma"]) >= 2) if c["sigma"] is not None else None})
        # when in the 23-hour day the move happened (moves in % even for yields: the path is a shape)
        if bars:
            prev = prices[sym].dropna().loc[:t]
            pc = float(prev.iloc[-2]) if len(prev) > 1 else None
            sess = local_session(sym)
            sp = (local_path(bars.get(sym), t, pc, c["close"], sess) if sess
                  else session_path(bars.get(sym), t, pc, c["close"]))
            if sp:
                a["session_path"] = sp

        # market / sector / specific split
        if cls in ("stock", "etf", "commodity", "crypto") and r["market"]:
            if any(x not in prices for x in (r["market"], r["sector"]) if x):
                a["attribution"] = {"na_reason": "benchmark data missing"}
            else:
                at = attribute(prices, sym, r["market"], r["sector"] or None, t, skip)
                a["attribution"] = {k: getattr(at, k) for k in (
                    "market", "sector", "move_pct", "interval_start", "market_pp",
                    "sector_pp", "specific_pp", "specific_sigma", "beta_market", "beta_sector", "r2",
                    "observations", "na_reason", "notes", "sector_fit_poor")}
                if at.move_pct is not None and abs(at.move_pct - c["move"]) > 0.05:
                    a["notes"].append(
                        f"Split measured from {at.interval_start} (last day all benchmarks "
                        f"traded), so its move ({at.move_pct:+.2f}%) differs from the headline move.")
        elif cls in ("stock", "etf", "commodity", "crypto"):
            # e.g. ES3, which is the Singapore market (STI) itself
            a["attribution"] = {"na_reason": "it tracks a whole market itself, so there is no market to split it against"}
        else:
            a["attribution"] = {"na_reason": "no split for rates, FX, policy or the market itself"}

        # peers
        peers = {}
        for p in r["peers"]:
            if p in prices:
                pc = change(prices[p], t, unit_for("", p))
                if pc:
                    peers[p] = {("move_bp" if unit_for("", p) == "bp" else "move_pct"): pc["move"]}
        a["peers"] = peers

        if skip:
            n_skip = sum(1 for d in skip if t - pd.Timedelta(days=100) <= d < t)
            if n_skip:
                a["sigma_excludes"] = f"{n_skip} earnings-reaction session(s) left out of the 60-day range"
        if sym in ALIGNED:
            a["priced_at"] = "16:00 New York"
            if cls == "crypto":
                a["notes"].append("Crypto trades 24/7; the move runs from the previous US close (16:00 New York) "
                                  "to this one, so it covers the same hours as the US benchmarks.")
        elif cls == "crypto":
            a["notes"].append("Crypto trades 24/7; hourly prices were unavailable, so the move is Yahoo's UTC "
                              "day, which ends 3-4 hours after the US close.")
        if sym in ROLL_FUNDS:
            hit = ROLLS.get(sym, {}).get(t)
            if hit:
                a["roll_adjusted"] = True
                a["notes"].append(f"Contract roll check on {t.date()}: the front-month series moved {hit[0]:+.2f}%"
                                  f", out of line with {ROLL_FUNDS[sym]} ({hit[1]:+.2f}%): most likely Yahoo switched "
                                  "contracts or had a bad price, so the fund's move is used.")
            else:
                a["notes"].append(f"Front-month futures, checked against {ROLL_FUNDS[sym]} for contract rolls "
                                  "(none today).")
        elif cls == "commodity":
            a["notes"].append("Continuous front-month futures: check for a contract roll if "
                              "the move looks out of line with news.")
        if sym.endswith(".SI"):
            a["notes"].append("Singapore close: it trades before the US session opens, so it reacts to the "
                              "previous US session's news.")

        prev = pd.Timestamp(c["prev_date"]) if c.get("prev_date") else None
        if r["news"] == "yes" and sym in news:
            n = news[sym]
            if isinstance(n.get("news"), list):
                a["headlines"], dropped = headlines(n["news"], t, prev, news_names(r))
                if dropped:
                    a["headlines_dropped"] = dropped
            else:
                errors.append(f"Finnhub news {sym}: {n.get('news')}")
        g = GNEWS.get(sym)
        if isinstance(g, list) and len(a.get("headlines") or []) < NEWS_MIN:
            # stocks: the story must name the company; ETFs: the search itself is the theme
            extra, _ = headlines(g, t, prev, news_names(r) if r["class"] == "stock" else None,
                                 None if r["class"] == "stock" else NEWS_KEYWORDS.get(r["ticker"]))
            if extra:
                a["headlines"] = merge_headlines(a.get("headlines") or [], extra)
                a["news_sources"] = sorted({"Finnhub" if r["news"] == "yes" else None, "Google News"} - {None})
        elif isinstance(g, str):
            errors.append(f"Google News {sym}: {g}")
        if r["news"] == "yes" and sym in news:
            n = news[sym]
            if isinstance(n.get("earnings"), list):
                a["earnings"] = earnings(n["earnings"], t)
            else:
                errors.append(f"Finnhub earnings {sym}: {n.get('earnings')}")
        out["assets"].append(a)

    if is_latest:
        out["market_news"] = general_news
    return clean(out)


# ---------------------------------------------------------------- main ---
def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--date", help="session date YYYY-MM-DD (default: latest)")
    ap.add_argument("--backfill", type=int, default=0, help="also build the N sessions before")
    ap.add_argument("--watchlist", default=str(HERE / "watchlist.csv"))
    ap.add_argument("--out-dir", default=str(HERE / "data"))
    ap.add_argument("--prices-csv", help="offline test: read prices from a CSV instead of Yahoo")
    ap.add_argument("--no-network", action="store_true", help="skip FRED and Finnhub")
    args = ap.parse_args()

    watch = load_watchlist(Path(args.watchlist))
    syms = all_symbols(watch)
    end = pd.Timestamp(args.date) if args.date else None
    if args.prices_csv:
        prices = pd.read_csv(args.prices_csv, parse_dates=["date"]).set_index("date").sort_index()
    else:
        prices = download(syms, end)
        prices = refetch_stale(prices, end)
        prices = drop_unfinished_session(prices)
        if end is None:
            prices = fill_todays_closes(prices, syms)
        try:
            prices = align_to_us_close(prices.copy(), end)
        except Exception as e:                  # never lose the day over a correction step
            ALIGNED.clear()
            log(f"16:00 pricing failed ({e}); daily closes kept")
    log("Price download finished")
    fix_rate_scale(prices)
    try:
        prices = fix_rolls(prices.copy())
    except Exception as e:
        ROLLS.clear()
        log(f"Futures roll check failed ({e}); skipped")
    report_stale(prices)
    if os.environ.get("DUMP_PRICES"):                    # preview runs: keep the prices used, for checking
        prices.tail(int(os.environ["DUMP_PRICES"])).to_csv(Path(args.out_dir) / "prices-used.csv")

    cal = prices[MARKET_CALENDAR].dropna()
    if end is not None:
        if end not in cal.index:
            sys.exit(f"{end.date()} was not a completed US trading session (no {MARKET_CALENDAR} close; "
                     "a session still trading in New York is ignored until 4:30 pm New York time).")
        sessions = cal.loc[:end].index
    else:
        sessions = cal.index
    targets = list(sessions[-(args.backfill + 1):])
    latest = cal.index[-1]

    log(f"Prices ready: {prices.shape[1]} symbols, sessions {targets[0].date()} to {targets[-1].date()}")

    network = not args.no_network
    fred_cache = None
    if network:
        # 130 calendar days gives 60+ daily changes for the rate sigma
        fred_cache = load_rates(targets[0] - pd.Timedelta(days=130))
        log("Interest rates downloaded")

    key = os.environ.get("FINNHUB_API_KEY") or None
    news: dict = {}
    general_news: list = []
    if network and key:
        for r in watch:
            if r["news"] != "yes":
                continue
            entry = {}
            for name, fn in (("news", load_company_news), ("earnings", load_earnings)):
                try:
                    entry[name] = fn(r["symbol"], targets[0], targets[-1], key)
                except Exception as e:
                    entry[name] = str(e)
            news[r["symbol"]] = entry
        if not args.date:
            try:
                general_news = market_news(latest, key)
            except Exception as e:
                log(f"Finnhub market news skipped: {e}")
        log("Finnhub headlines and earnings downloaded")
    elif network:
        log("No FINNHUB_API_KEY set: headlines skipped")
    if network:
        for r in watch:
            q = news_query(r)
            if not q:
                continue
            try:
                GNEWS[r["symbol"]] = load_google_news(q, targets[0], targets[-1])
            except Exception as e:
                GNEWS[r["symbol"]] = str(e)
            time.sleep(0.5)
        log("Google News: " + ", ".join(f"{k} {len(v) if isinstance(v, list) else 'failed'}" for k, v in GNEWS.items()))
    if network and not args.prices_csv:
        try:
            load_earnings_days(watch, cal.index, news)
        except Exception as e:
            log(f"Earnings days unavailable ({e}); sigma uses all days")

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    for t in targets:
        is_latest = (t == latest) and not args.date
        # 30-minute bars for the day's path: Yahoo keeps them for about 60 days
        bars = intraday_bars([r["symbol"] for r in watch], t) if network and not args.prices_csv else {}
        data = build_session(prices, watch, t, fred_cache, news, is_latest,
                             general_news if is_latest else [], bars)
        text = json.dumps(data, indent=1, ensure_ascii=False)
        (out_dir / f"{t.date()}.json").write_text(text)
        if t == latest and not args.date:      # a past --date never overwrites latest
            (out_dir / "latest.json").write_text(text)
        n_err = len(data["errors"])
        log(f"{t.date()}: {len(data['assets'])} assets written, {n_err} warnings")
        for e in data["errors"]:
            log(f"  warning: {e}")

    dates = sorted(p.stem for p in out_dir.glob("20??-??-??.json"))
    (out_dir / "index.json").write_text(json.dumps(
        {"latest": dates[-1] if dates else None, "sessions": dates}, indent=1))


if __name__ == "__main__":
    main()
