#!/usr/bin/env python3
"""
Options gamma exposure (GEX) snapshots for Project Ticker.

For every watchlist asset with an options symbol in watchlist.csv (stocks,
ETFs, and ETF stand-ins such as GLD for gold), this script:

  1. downloads the option chain (all expiries, open interest, implied vol),
  2. computes dealer gamma exposure by strike, by expiry and as a price profile,
     with the key levels (gamma flip, call wall, put wall),
  3. does it twice:
       * INTO the session   - spot = previous close, time measured from the open:
                              the positioning that was in place while the day's
                              move happened (use this to explain the move);
       * AFTER the close    - spot = today's close, time from 4 pm: the
                              positioning going into the next session,
  4. writes one interactive web page per asset (Plotly) into the site folder
     that GitHub Pages serves (the dashboard links to them), and
  5. adds a compact summary ("gex" block) to data/<date>.json and latest.json so
     the digest can quote the levels without opening the pages.

Free sources
  chains   Cboe delayed quotes (cdn.cboe.com, 15-minute delay); Yahoo option
           chains via yfinance as the fallback
  prices   Yahoo Finance via yfinance (5-minute bars, 4:00-20:00 New York)

Conventions (the usual "naive GEX")
  * GEX per contract = gamma x open interest x 100 x spot^2 x 1%  -> dollars of
    the underlying dealers must buy or sell for a 1% move.
  * Calls count +, puts count -: it assumes customers are net long puts and net
    short calls, so dealers are long call gamma and short put gamma. Real dealer
    positioning is not public; treat the levels as estimates.
  * Open interest is published once a day (previous close), so it describes the
    positions that were open during this session.

Usage
  python gex.py                              # session in data/latest.json
  python gex.py --date 2026-11-13 --site /path/to/pages
  python gex.py --demo --site /tmp/site      # simulated chains, no network
"""
from __future__ import annotations

import argparse
import html
import json
import subprocess
import math
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
NY = ZoneInfo("America/New_York")
T0 = time.time()
KEEP_DAYS = 30                  # dated folders kept on the pages site
PROFILE_RANGE = 0.20            # +-20% around spot for the gamma profile
PROFILE_POINTS = 161
PROXY_NOTE = {   # how each stand-in relates to the asset it represents
    "TLT": " (a long-dated Treasury bond fund: it rises when the 10-year yield falls, so read its levels upside down)",
    "SHY": " (a 1-3 year Treasury fund: it rises when the 2-year yield falls, so read its levels upside down)",
    "UUP": " (it tracks the dollar index futures, so it moves the same way as DXY)",
    "GLD": " (it holds physical gold, so it moves with the gold price)",
    "CPER": " (it holds copper futures; its options are thinly traded, so its levels are rough)",
    "USO": " (it holds WTI crude futures, so it follows oil but not Brent exactly)",
    "IBIT": " (it holds bitcoin, but trades only during US stock-market hours)",
    "EWS": " (a US-listed fund of Singapore shares: it trades in US hours, after ES3's Singapore session, so its options show how US traders are positioned on Singapore)",
}
BUCKETS = [("0-7d", 0, 7), ("8-30d", 8, 30), ("31-90d", 31, 90), (">90d", 91, 10_000)]
CBOE_URL = "https://cdn.cboe.com/api/global/delayed_quotes/options/{sym}.json"
NASDAQ_URL = ("https://api.nasdaq.com/api/quote/{sym}/option-chain?assetclass={cls}&limit=5000"
              "&fromdate=all&todate=undefined&excode=oprac&callput=callput&money=all&type=all")
UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36", "Accept": "*/*"}


def log(msg: str) -> None:
    print(f"[{time.time() - T0:6.0f}s] {msg}", flush=True)


def clean(x):
    if isinstance(x, dict):
        return {k: clean(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [clean(v) for v in x]
    if isinstance(x, (np.floating, float)):
        return None if (math.isnan(x) or math.isinf(x)) else float(round(float(x), 6))
    if isinstance(x, np.integer):
        return int(x)
    if isinstance(x, np.bool_):
        return bool(x)
    if isinstance(x, (pd.Timestamp, datetime)):
        return x.isoformat()
    return x


# ================================================================ chains ===
def _num(v):
    try:
        v = float(v.replace(",", "")) if isinstance(v, str) else float(v)   # Nasdaq: "1,234"
        return v if math.isfinite(v) else np.nan
    except (TypeError, ValueError):
        return np.nan


OCC = re.compile(r"^(?P<root>.+?)(?P<exp>\d{6})(?P<cp>[CP])(?P<k>\d{8})$")


def chain_cboe(sym: str) -> tuple[pd.DataFrame, float, str]:
    """All listed options from Cboe's free delayed-quotes JSON."""
    import requests
    r = requests.get(CBOE_URL.format(sym=sym), headers=UA, timeout=40)
    r.raise_for_status()
    js = r.json()
    data = js.get("data", js)
    opts = data.get("options") or []
    if not opts:
        raise RuntimeError(f"no 'options' in Cboe response (keys: {list(data)[:12]})")
    rows = []
    for o in opts:
        m = OCC.match(str(o.get("option", "")).replace(" ", ""))
        if not m:
            continue
        rows.append({
            "exp": pd.Timestamp(datetime.strptime(m["exp"], "%y%m%d").date()),
            "cp": m["cp"], "strike": int(m["k"]) / 1000,
            "oi": _num(o.get("open_interest")), "vol": _num(o.get("volume")),
            "iv": _num(o.get("iv")), "bid": _num(o.get("bid")), "ask": _num(o.get("ask")),
        })
    df = pd.DataFrame(rows)
    spot = _num(data.get("current_price") or data.get("close") or data.get("prev_day_close"))
    stamp = str(js.get("timestamp") or data.get("last_trade_time") or "")
    return df, spot, f"Cboe delayed quotes {stamp}".strip()


def chain_yahoo(sym: str, max_days: int = 400, max_exp: int = 40) -> tuple[pd.DataFrame, float, str]:
    """Fallback: Yahoo option chains (one request per expiry)."""
    import yfinance as yf
    t = yf.Ticker(sym)
    exps = list(t.options or [])
    if not exps:
        raise RuntimeError("Yahoo lists no expiries")
    today = pd.Timestamp(datetime.now(NY).date())
    exps = [e for e in exps if (pd.Timestamp(e) - today).days <= max_days][:max_exp]
    rows = []
    for e in exps:
        try:
            ch = t.option_chain(e)
        except Exception as ex:
            log(f"  {sym} {e}: {ex}")
            continue
        for df, cp in ((ch.calls, "C"), (ch.puts, "P")):
            for _, x in df.iterrows():
                rows.append({"exp": pd.Timestamp(e), "cp": cp, "strike": float(x["strike"]),
                             "oi": _num(x.get("openInterest")), "vol": _num(x.get("volume")),
                             "iv": _num(x.get("impliedVolatility")),
                             "bid": _num(x.get("bid")), "ask": _num(x.get("ask"))})
        time.sleep(0.25)
    try:
        spot = float(t.fast_info["last_price"])
    except Exception:
        spot = np.nan
    return pd.DataFrame(rows), spot, "Yahoo Finance option chains"


def implied_vol(price, S, K, T, is_call, r=0.04):
    """Black-Scholes implied volatility by bisection (NaN when the price is outside the no-arbitrage
    range). Nasdaq's chain has prices and open interest but no implied volatility."""
    from math import erf, exp, log, sqrt
    N = lambda x: 0.5 * (1 + erf(x / sqrt(2)))
    if not (price > 0 and S > 0 and K > 0 and T > 0):
        return np.nan
    def bs(v):
        d1 = (log(S / K) + (r + 0.5 * v * v) * T) / (v * sqrt(T))
        d2 = d1 - v * sqrt(T)
        return (S * N(d1) - K * exp(-r * T) * N(d2)) if is_call else (K * exp(-r * T) * N(-d2) - S * N(-d1))
    lo, hi = 0.005, 5.0
    if not (bs(lo) <= price <= bs(hi)):
        return np.nan
    for _ in range(60):
        mid = (lo + hi) / 2
        lo, hi = (mid, hi) if bs(mid) < price else (lo, mid)
    return (lo + hi) / 2


def parse_nasdaq(js: dict, today: pd.Timestamp) -> tuple[pd.DataFrame, float]:
    """Nasdaq's option-chain JSON: rows grouped under expiry headers ("December 18, 2026"), each
    row a strike with call (c_*) and put (p_*) columns."""
    data = js.get("data") or {}
    rows_in = ((data.get("table") or {}).get("rows")) or []
    m = re.search(r"\$?([\d,]+\.?\d*)", str(data.get("lastTrade") or ""))
    spot = float(m.group(1).replace(",", "")) if m else np.nan
    rows, exp = [], None
    for x in rows_in:
        if x.get("expirygroup"):
            try:
                exp = pd.Timestamp(datetime.strptime(x["expirygroup"].strip(), "%B %d, %Y").date())
            except ValueError:
                exp = None
            continue
        k = _num(x.get("strike"))
        if exp is None or not np.isfinite(k):
            continue
        T = max((exp - today).days, 0) / 365 + 0.5 / 365
        for cp, pre in (("C", "c_"), ("P", "p_")):
            bid, ask, last = _num(x.get(pre + "Bid")), _num(x.get(pre + "Ask")), _num(x.get(pre + "Last"))
            mid = (bid + ask) / 2 if np.isfinite(bid) and np.isfinite(ask) and ask > 0 else last
            rows.append({"exp": exp, "cp": cp, "strike": k, "oi": _num(x.get(pre + "Openinterest")),
                         "vol": _num(x.get(pre + "Volume")), "bid": bid, "ask": ask,
                         "iv": implied_vol(mid, spot, k, T, cp == "C") if np.isfinite(spot) else np.nan})
    return pd.DataFrame(rows), spot


def chain_nasdaq(sym: str) -> tuple[pd.DataFrame, float, str]:
    """Third source: Nasdaq's free option-chain data (delayed). Used when Cboe and Yahoo both fail."""
    import requests
    hdr = dict(UA, Accept="application/json, text/plain, */*", Origin="https://www.nasdaq.com",
               Referer="https://www.nasdaq.com/")
    today = pd.Timestamp(datetime.now(NY).date())
    last_err = None
    for cls in ("stocks", "etf"):
        try:
            r = requests.get(NASDAQ_URL.format(sym=sym, cls=cls), headers=hdr, timeout=40)
            r.raise_for_status()
            df, spot = parse_nasdaq(r.json(), today)
            if not df.empty:
                return df, spot, "Nasdaq option chain (delayed)"
            last_err = None
        except Exception as e:
            last_err = e
    raise RuntimeError("Nasdaq lists no expiries" if last_err is None else f"Nasdaq request failed: {last_err}")


def get_chain(sym: str) -> tuple[pd.DataFrame, float, str]:
    errs = []
    for fn in (chain_cboe, chain_yahoo, chain_nasdaq):
        for attempt in range(2):
            try:
                df, spot, src = fn(sym)
                df = df[(df["oi"] > 0) & (df["strike"] > 0)].copy()
                if df.empty:
                    raise RuntimeError("chain has no open interest")
                if df["iv"].median() > 3:          # quoted in percent
                    df["iv"] = df["iv"] / 100
                return df, spot, src
            except Exception as e:
                errs.append(f"{fn.__name__}: {e}")
                # Yahoo answers "Too Many Requests" when hit hard; a longer pause usually clears it
                time.sleep(45 if "Too Many Requests" in str(e) or "Rate limited" in str(e) else 3)
    # one line per source (each tried twice), so the page can say which sources were asked
    seen = list(dict.fromkeys(errs))
    raise RuntimeError("; ".join(seen))


# =========================================================== Black-Scholes ===
def bs_gamma(S, K, T, sigma, r=0.04):
    """Black-Scholes gamma; arrays broadcast. T in years."""
    S, K, T, sigma = (np.asarray(a, float) for a in (S, K, T, sigma))
    with np.errstate(divide="ignore", invalid="ignore"):
        sq = sigma * np.sqrt(T)
        d1 = (np.log(S / K) + (r + 0.5 * sigma ** 2) * T) / sq
        g = np.exp(-0.5 * d1 ** 2) / (np.sqrt(2 * np.pi) * S * sq)
    return np.where(np.isfinite(g), g, 0.0)


def years_to(exp: pd.Series, ref: datetime) -> np.ndarray:
    """Years from `ref` (New York time) to 4 pm New York on each expiry date."""
    out = []
    for e in exp:
        dt = datetime(e.year, e.month, e.day, 16, 0, tzinfo=NY)
        out.append((dt - ref).total_seconds() / (365.0 * 86400))
    return np.array(out)


# ============================================================== analysis ===
def analyse(ch: pd.DataFrame, spot: float, ref: datetime, session: pd.Timestamp,
            r: float, label: str) -> dict:
    """GEX by strike/bucket/expiry, price profile and key levels at one point in time."""
    c = ch.copy()
    c["T"] = years_to(c["exp"], ref)
    c = c[(c["T"] > 0) & c["iv"].between(0.01, 5)]
    if c.empty:
        raise RuntimeError("no live contracts with a usable implied volatility")
    sign = np.where(c["cp"] == "C", 1.0, -1.0)
    unit = c["oi"].to_numpy() * 100 * 0.01                    # contracts -> per 1% move
    g = bs_gamma(spot, c["strike"], c["T"], c["iv"], r)
    c["gex"] = sign * g * unit * spot ** 2
    c["dte"] = [(e - session).days for e in c["exp"]]

    # display window: strikes holding most of |GEX|, at most +-25% of spot
    lo, hi = spot * 0.75, spot * 1.25
    w = c[(c["strike"] >= lo) & (c["strike"] <= hi)]
    strikes = np.sort(w["strike"].unique())
    if len(strikes) > 1:
        tot = w.groupby("strike")["gex"].apply(lambda s: s.abs().sum()).reindex(strikes).fillna(0)
        cum = tot.cumsum() / max(tot.sum(), 1e-9)
        a = strikes[max(np.searchsorted(cum.to_numpy(), 0.01) - 2, 0)]
        b = strikes[min(np.searchsorted(cum.to_numpy(), 0.99) + 2, len(strikes) - 1)]
        a, b = min(a, spot * 0.95), max(b, spot * 1.05)
        strikes = strikes[(strikes >= a) & (strikes <= b)]

    def per_strike(sub: pd.DataFrame) -> dict:
        p = sub.pivot_table(index="strike", columns="cp", values="gex", aggfunc="sum").reindex(strikes).fillna(0)
        return {"call": (p["C"] if "C" in p else 0 * p.index).tolist(),
                "put": (p["P"] if "P" in p else 0 * p.index).tolist()}

    by_bucket = {"all": per_strike(c)}
    for name, d0, d1 in BUCKETS:
        by_bucket[name] = per_strike(c[(c["dte"] >= d0) & (c["dte"] <= d1)])

    oi = c.pivot_table(index="strike", columns="cp", values="oi", aggfunc="sum").reindex(strikes).fillna(0)
    vol = c.pivot_table(index="strike", columns="cp", values="vol", aggfunc="sum").reindex(strikes).fillna(0)

    # profile: total net GEX if the price were S' (same OI, IV and time)
    grid = spot * np.linspace(1 - PROFILE_RANGE, 1 + PROFILE_RANGE, PROFILE_POINTS)
    G = bs_gamma(grid[:, None], c["strike"].to_numpy()[None, :], c["T"].to_numpy()[None, :],
                 c["iv"].to_numpy()[None, :], r)
    prof = (G * (sign * unit)[None, :]).sum(axis=1) * grid ** 2
    flip = None
    s_ = np.sign(prof)
    cross = np.where(s_[:-1] * s_[1:] < 0)[0]
    if len(cross):
        xs = [grid[i] - prof[i] * (grid[i + 1] - grid[i]) / (prof[i + 1] - prof[i]) for i in cross]
        flip = float(min(xs, key=lambda x: abs(x - spot)))

    call_by_k = c[c["cp"] == "C"].groupby("strike")["gex"].sum()
    put_by_k = c[c["cp"] == "P"].groupby("strike")["gex"].sum()
    near = lambda s: s[(s.index >= spot * 0.7) & (s.index <= spot * 1.3)]
    cw, pw = near(call_by_k), near(put_by_k)
    net_k = c.groupby("strike")["gex"].sum()
    net_near = near(net_k)

    by_exp = (c.groupby("exp")["gex"].sum().sort_index())
    by_exp = by_exp[by_exp.index <= session + pd.Timedelta(days=400)]
    total = float(c["gex"].sum())
    share_0_7 = float(c.loc[c["dte"] <= 7, "gex"].abs().sum() / max(c["gex"].abs().sum(), 1e-9))
    share_0dte = float(c.loc[c["dte"] <= 0, "gex"].abs().sum() / max(c["gex"].abs().sum(), 1e-9))
    return {
        "label": label, "spot": spot, "time_ref": ref.isoformat(),
        "net_gex": total,
        "call_gex": float(c.loc[c["cp"] == "C", "gex"].sum()),
        "put_gex": float(c.loc[c["cp"] == "P", "gex"].sum()),
        "regime": "positive" if total >= 0 else "negative",
        "flip": flip,
        "call_wall": float(cw.idxmax()) if len(cw) and cw.max() > 0 else None,
        "put_wall": float(pw.idxmin()) if len(pw) and pw.min() < 0 else None,
        "largest_net_strike": float(net_near.abs().idxmax()) if len(net_near) else None,
        "share_0_7d": share_0_7, "share_expiring_today": share_0dte,
        "strikes": strikes.tolist(),
        "by_bucket": by_bucket,
        "oi": {"call": (oi["C"] if "C" in oi else 0 * oi.index).tolist(),
               "put": (oi["P"] if "P" in oi else 0 * oi.index).tolist()},
        "volume": {"call": (vol["C"] if "C" in vol else 0 * vol.index).tolist(),
                   "put": (vol["P"] if "P" in vol else 0 * vol.index).tolist()},
        "profile": {"price": grid.tolist(), "net": prof.tolist()},
        "by_expiry": {"exp": [str(d.date()) for d in by_exp.index], "net": by_exp.tolist()},
        "contracts": int(len(c)),
        "total_oi": float(c["oi"].sum()),
    }


# ============================================================= sentiment ===
def _ncdf(x):
    return 0.5 * (1 + np.vectorize(math.erf)(np.asarray(x, float) / math.sqrt(2)))


def bs_delta(S, K, T, sigma, is_call, r=0.04):
    S, K, T, sigma = (np.asarray(a, float) for a in (S, K, T, sigma))
    with np.errstate(divide="ignore", invalid="ignore"):
        d1 = (np.log(S / K) + (r + 0.5 * sigma ** 2) * T) / (sigma * np.sqrt(T))
    n = _ncdf(d1)
    return np.where(is_call, n, n - 1)


def sentiment(ch: pd.DataFrame, spot: float, ref: datetime, session: pd.Timestamp, r: float) -> dict:
    """What the option chain says about sentiment at `ref` (the close):
    put/call ratios, at-the-money implied volatility and its term structure,
    the one-day move options price in, 25-delta skew, and unusual activity."""
    c = ch.copy()
    c["T"] = years_to(c["exp"], ref)
    c["dte"] = [(e - session).days for e in c["exp"]]
    c = c[c["T"] > 0]
    out = {}
    calls, puts = c[c["cp"] == "C"], c[c["cp"] == "P"]
    div = lambda a, b: float(a / b) if b else None
    out["put_call_oi"] = div(puts["oi"].sum(), calls["oi"].sum())
    near = c[c["dte"] <= 30]
    out["put_call_oi_30d"] = div(near.loc[near["cp"] == "P", "oi"].sum(), near.loc[near["cp"] == "C", "oi"].sum())
    out["call_volume"] = float(calls["vol"].fillna(0).sum())
    out["put_volume"] = float(puts["vol"].fillna(0).sum())
    out["put_call_volume"] = div(out["put_volume"], out["call_volume"])
    out["volume_to_oi"] = div(out["call_volume"] + out["put_volume"], c["oi"].sum())

    iv_ok = c[c["iv"].between(0.01, 5)]
    exps = sorted(iv_ok["exp"].unique())
    dte_of = {e: (pd.Timestamp(e) - session).days for e in exps}

    def pick(target, min_dte):
        cand = [e for e in exps if dte_of[e] >= min_dte]
        return min(cand, key=lambda e: abs(dte_of[e] - target)) if cand else None

    def atm_iv(e):
        if e is None:
            return None
        sub = iv_ok[iv_ok["exp"] == e]
        ca = sub[(sub["cp"] == "C") & (sub["strike"] >= spot)].sort_values("strike").head(1)
        pb = sub[(sub["cp"] == "P") & (sub["strike"] <= spot)].sort_values("strike").tail(1)
        v = list(ca["iv"]) + list(pb["iv"])
        return float(np.mean(v)) if v else None

    e_front, e30, e90 = pick(1, 1), pick(30, 7), pick(90, 45)
    out["atm_iv_front"], out["atm_iv_30d"], out["atm_iv_90d"] = atm_iv(e_front), atm_iv(e30), atm_iv(e90)
    out["expiry_front"] = str(pd.Timestamp(e_front).date()) if e_front is not None else None
    out["expiry_30d"] = str(pd.Timestamp(e30).date()) if e30 is not None else None
    out["expiry_90d"] = str(pd.Timestamp(e90).date()) if e90 is not None else None
    if out["atm_iv_30d"]:
        out["expected_move_1d_pct"] = out["atm_iv_30d"] * math.sqrt(1 / 252) * 100
    if out["atm_iv_front"] and out["atm_iv_90d"]:
        out["term_slope_pts"] = (out["atm_iv_front"] - out["atm_iv_90d"]) * 100   # >0 = inverted (stress)

    # straddle-implied move to the front expiry (needs bid/ask)
    if e_front is not None:
        sub = c[c["exp"] == e_front].copy()
        sub["mid"] = (sub["bid"] + sub["ask"]) / 2
        if sub["mid"].notna().any() and len(sub):
            k = sub.iloc[(sub["strike"] - spot).abs().argsort()[:1]]["strike"].iloc[0]
            pair = sub[sub["strike"] == k]
            if set(pair["cp"]) == {"C", "P"} and pair["mid"].notna().all():
                out["straddle_move_to_front_pct"] = float(pair["mid"].sum() / spot * 100)

    # 25-delta skew and the smile, on the ~30-day expiry (out-of-the-money options)
    if e30 is not None:
        sub = iv_ok[iv_ok["exp"] == e30]
        otm = sub[((sub["cp"] == "C") & (sub["strike"] >= spot)) | ((sub["cp"] == "P") & (sub["strike"] < spot))]
        otm = otm[(otm["strike"] >= spot * 0.6) & (otm["strike"] <= spot * 1.4)].sort_values("strike")
        if len(otm) >= 4:
            d = bs_delta(spot, otm["strike"], otm["T"], otm["iv"], (otm["cp"] == "C").to_numpy(), r)
            otm = otm.assign(delta=d)
            pc, cc = otm[otm["cp"] == "P"].sort_values("delta"), otm[otm["cp"] == "C"].sort_values("delta")
            if len(pc) >= 2 and len(cc) >= 2 and pc["delta"].min() <= -0.25 <= pc["delta"].max() \
                    and cc["delta"].min() <= 0.25 <= cc["delta"].max():
                p25 = float(np.interp(-0.25, pc["delta"], pc["iv"]))
                c25 = float(np.interp(0.25, cc["delta"], cc["iv"]))
                out["iv_put_25d"], out["iv_call_25d"] = p25, c25
                out["skew_25d_pts"] = (p25 - c25) * 100          # >0 = puts dearer (downside fear)
            out["smile"] = {"strike": otm["strike"].tolist(), "iv": otm["iv"].tolist(),
                            "cp": otm["cp"].tolist(), "expiry": out["expiry_30d"]}
            # a small version for the dashboard's Options pricing card: IV (%) at 85-115% of spot, every 2.5%
            kk, vv = (otm["strike"] / spot * 100).to_numpy(), otm["iv"].to_numpy()
            grid = [float(m) for m in np.arange(85, 115.01, 2.5) if kk.min() <= m <= kk.max()]
            if len(grid) >= 5:
                out["smile_mini"] = {"m": grid, "iv": [round(float(np.interp(m, kk, vv)) * 100, 2) for m in grid]}

    # unusual activity: contracts that traded far more than their open interest
    tot_vol = out["call_volume"] + out["put_volume"]
    u = c[(c["vol"] >= 2 * c["oi"]) & (c["vol"] >= max(200, 0.005 * tot_vol))].copy()
    u["mid"] = (u["bid"] + u["ask"]) / 2
    u = u.sort_values("vol", ascending=False).head(6)
    out["unusual"] = [{
        "expiry": str(pd.Timestamp(x.exp).date()), "type": "call" if x.cp == "C" else "put",
        "strike": float(x.strike), "volume": float(x.vol), "open_interest": float(x.oi),
        "vol_oi": float(x.vol / x.oi) if x.oi else None,
        "premium_usd": float(x.vol * x.mid * 100) if pd.notna(x.mid) else None,
        "otm": bool((x.cp == "C" and x.strike > spot) or (x.cp == "P" and x.strike < spot)),
    } for x in u.itertuples()]
    return out


def pcv_band(vals: list) -> list | None:
    """The normal range of puts per call traded: the middle 60% (20th to 80th percentile) of stored
    sessions. Needs at least 10 sessions; fewer gives no band."""
    v = sorted(x for x in vals if x is not None)
    if len(v) < 10:
        return None
    q = lambda p: v[min(len(v) - 1, max(0, int(round(p * (len(v) - 1)))))]
    return [round(q(0.2), 3), round(q(0.8), 3)]


def sentiment_vs_history(sent: dict, history: list[dict], move_pct: float | None, prev: dict | None) -> dict:
    """Changes vs the previous snapshot and where today sits in the stored history."""
    x = {}
    if prev:
        for k in ("atm_iv_30d", "put_call_oi", "put_call_volume", "skew_25d_pts"):
            if sent.get(k) is not None and prev.get(k) is not None:
                mult = 100 if k == "atm_iv_30d" else 1
                x[f"{k}_change"] = (sent[k] - prev[k]) * mult
        if move_pct is not None and prev.get("expected_move_1d_pct"):
            x["expected_move_1d_pct_into_session"] = prev["expected_move_1d_pct"]
            x["move_vs_expected"] = abs(move_pct) / prev["expected_move_1d_pct"]
    if move_pct is not None and "move_vs_expected" not in x and sent.get("expected_move_1d_pct"):
        x["move_vs_expected_approx"] = abs(move_pct) / sent["expected_move_1d_pct"]
    for k in ("atm_iv_30d", "put_call_volume", "skew_25d_pts"):
        vals = [h[k] for h in history if h.get(k) is not None]
        if len(vals) >= 10 and sent.get(k) is not None:
            x[f"{k}_percentile"] = float(np.mean(np.array(vals) <= sent[k]) * 100)
            x["history_days"] = len(vals)
    return x



MOODS = [(-4, "Fearful"), (-2, "Cautious"), (1, "Neutral"), (3, "Optimistic"), (99, "Greedy")]


def mood(sent: dict, x: dict, move_pct: float | None, close: float, after: dict | None) -> dict:
    """A rule-of-thumb sentiment label from four signals, each scored -2..+2
    (negative = fear). Shown with its workings on the page."""
    parts = []

    def add(name, pts, why):
        parts.append({"signal": name, "points": int(pts), "why": why})

    pcv, pctl = sent.get("put_call_volume"), x.get("put_call_volume_percentile")
    if pctl is not None:
        pts = -2 if pctl > 80 else -1 if pctl > 60 else 0 if pctl >= 40 else 1 if pctl >= 20 else 2
        add("Put/call volume", pts, f"{pcv:.2f}, {pctl:.0f}th percentile of recent days")
    elif pcv is not None:
        pts = -2 if pcv > 1.5 else -1 if pcv > 1.15 else 0 if pcv >= 0.85 else 1 if pcv >= 0.6 else 2
        add("Put/call volume", pts, f"{pcv:.2f} puts per call traded today")
    sk, skc = sent.get("skew_25d_pts"), x.get("skew_25d_pts_change")
    if skc is not None:
        pts = -2 if skc > 5 else -1 if skc > 2 else 2 if skc < -5 else 1 if skc < -2 else 0
        add("Skew change", pts, f"downside protection {'dearer' if skc > 0 else 'cheaper'} by {abs(skc):.1f} pts")
    elif sk is not None:
        pts = 1 if sk < 0 else 0
        add("Skew", pts, f"{sk:+.1f} pts ({'calls dearer than puts' if sk < 0 else 'normal fear premium'})")
    ivc = x.get("atm_iv_30d_change")
    if ivc is not None and move_pct is not None:
        if ivc > 3:
            pts, why = (-2, "implied vol jumped as price fell") if move_pct < 0 else (1, "implied vol rose with the rally (chasing)")
        elif ivc < -3:
            pts, why = 1, "implied vol fell (relief / calm)"
        else:
            pts, why = 0, "implied vol little changed"
        add("Implied vol change", pts, f"{why}, {ivc:+.1f} pts")
    if after and after.get("flip"):
        above = close >= after["flip"]
        add("Price vs gamma flip", 1 if above else -1,
            f"close {'above' if above else 'below'} the flip {after['flip']:,.2f}: dealer hedging tends to "
            f"{'damp' if above else 'amplify'} moves")
    if not parts:
        return {}
    score = sum(p["points"] for p in parts)
    label = next(l for lim, l in MOODS if score <= lim)
    return {"label": label, "score": score, "max": 2 * len(parts) - (1 if any(p["signal"] == "Price vs gamma flip" for p in parts) else 0),
            "parts": parts,
            "note": "Rule of thumb, not a forecast: four option signals scored -2 (fear) to +2 (greed), summed. "
                    "≤-4 Fearful, -3/-2 Cautious, -1..1 Neutral, 2/3 Optimistic, ≥4 Greedy."}


def takeaway(m: dict, into: dict, after: dict | None, x: dict, move_pct: float | None) -> str:
    """One plain sentence for the simplified card."""
    bits = []
    mvx = x.get("move_vs_expected", x.get("move_vs_expected_approx"))
    if move_pct is not None and mvx is not None:
        size = ("a surprise — {:.1f}× the move options priced in" if mvx >= 1.5 else
                "about the size options priced in" if mvx > 0.6 else
                "smaller than options priced in").format(mvx)
        bits.append(f"Today's {move_pct:+.1f}% was {size}")
    if x.get("atm_iv_30d_change") is not None:
        c = x["atm_iv_30d_change"]
        if abs(c) >= 1:
            bits.append(f"protection got {'pricier' if c > 0 else 'cheaper'} (IV {c:+.1f} pts)")
    v = after or into
    if v.get("regime"):
        txt = "dealers are positioned to " + ("damp" if v["regime"] == "positive" else "amplify") + " moves"
        if v.get("flip"):
            txt += f" ({'above' if v['regime'] == 'positive' else 'below'} the flip at {v['flip']:,.2f})"
        bits.append(txt)
    s = "; ".join(bits)
    lab = m.get("label")
    return (f"{lab}. " if lab else "") + (s[:1].upper() + s[1:] + "." if s else "")


def options_role(into: dict, facts: dict, sent: dict, x: dict, move_pct: float | None,
                 session: pd.Timestamp) -> dict:
    """Whether options positioning plausibly helped drive the move, from facts only.
    Returns the signals found and a role: possible driver / amplifier / damper / context."""
    sig, drive = [], 0
    neg = into.get("regime") == "negative"
    mvx = x.get("move_vs_expected", x.get("move_vs_expected_approx"))
    if neg and facts.get("crossed_flip") and facts.get("share_of_move_after_flip_cross", 0) >= 0.5:
        sig.append(f"crossed the gamma flip ({facts.get('first_cross_flip_et', '?')} ET) in negative gamma; "
                   f"{facts['share_of_move_after_flip_cross'] * 100:.0f}% of the move came after the cross")
        drive += 1
    if neg and mvx is not None and mvx >= 1.5:
        sig.append(f"negative gamma and a move {mvx:.1f}× what options priced in")
        drive += 1
    if move_pct:
        want = "call" if move_pct > 0 else "put"
        hits = [u for u in sent.get("unusual") or [] if u["type"] == want and u.get("otm")
                and (pd.Timestamp(u["expiry"]) - session).days <= 7]
        if hits:
            prem = sum(u.get("premium_usd") or 0 for u in hits)
            amt = (f"${prem / 1e6:.1f}M" if prem >= 1e6 else f"${prem / 1e3:.0f}K") if prem else None
            sig.append(f"heavy new near-dated out-of-the-money {want} trading in the move's direction "
                       f"({len(hits)} strike{'s' if len(hits) > 1 else ''}{f', about {amt} premium' if amt else ''})")
            drive += 1
    if into.get("share_expiring_today", 0) >= 0.25:
        sig.append(f"{into['share_expiring_today'] * 100:.0f}% of gamma expired today (hedges unwinding)")
    if session.weekday() == 4 and 15 <= session.day <= 21:
        sig.append("monthly options expiration day")
    pin = facts.get("closed_pinned_near")
    if not neg and pin:
        sig.append(f"positive gamma and the close pinned within 0.5% of the {pin['level'].replace('_', ' ')} "
                   f"({pin['strike']:,.2f})")
    if drive >= 2:
        role = "possible driver"
    elif neg and (drive == 1 or (mvx or 0) >= 1):
        role = "amplifier"
    elif not neg and (pin or (mvx is not None and mvx <= 0.6)):
        role = "damper"
    else:
        role = "context"
    return {"role": role, "signals": sig, "driver_signals": drive,
            "rule": "possible driver = 2+ of: flip crossed in negative gamma with most of the move after it; "
                    "negative gamma and move >= 1.5x priced in; heavy new near-dated OTM options in the "
                    "move's direction. amplifier = negative gamma with one of them (or a move above priced in). "
                    "damper = positive gamma with a pin or a move <= 0.6x priced in."}


def path_stats(bars: pd.DataFrame, t: pd.Timestamp, prev_close: float) -> dict:
    """4:00-20:00 New York price path for the page and the digest."""
    if bars is None or bars.empty:
        return {}
    b = bars[(bars.index >= t + pd.Timedelta(hours=4)) & (bars.index < t + pd.Timedelta(hours=20))]
    if b.empty:
        return {}
    reg = b[(b.index >= t + pd.Timedelta(hours=9, minutes=30)) & (b.index < t + pd.Timedelta(hours=16))]
    pre = b[b.index < t + pd.Timedelta(hours=9, minutes=30)]
    aft = b[b.index >= t + pd.Timedelta(hours=16)]
    out = {
        "time": [ix.strftime("%H:%M") for ix in b.index],
        "open": b["Open"].round(4).tolist(), "high": b["High"].round(4).tolist(),
        "low": b["Low"].round(4).tolist(), "close": b["Close"].round(4).tolist(),
        "prev_close": prev_close,
        "high_all": float(b["High"].max()), "low_all": float(b["Low"].min()),
        "last": float(b["Close"].iloc[-1]),
    }
    if len(pre):
        out["pre_last"] = float(pre["Close"].iloc[-1])
    if len(reg):
        out["reg_open"] = float(reg["Open"].iloc[0])
        out["reg_close"] = float(reg["Close"].iloc[-1])
        out["reg_high"] = float(reg["High"].max())
        out["reg_low"] = float(reg["Low"].min())
    if len(aft):
        out["after_last"] = float(aft["Close"].iloc[-1])
    return out


def interpret(into: dict, path: dict, close: float, prev_close: float) -> dict:
    """Plain facts linking the session's price path to the into-session levels."""
    f = {}
    flip, cw, pw = into.get("flip"), into.get("call_wall"), into.get("put_wall")
    hi, lo = path.get("reg_high", path.get("high_all")), path.get("reg_low", path.get("low_all"))
    if flip:
        f["started_above_flip"] = prev_close >= flip
        f["closed_above_flip"] = close >= flip
        f["crossed_flip"] = (prev_close >= flip) != (close >= flip)
        if lo is not None and hi is not None:
            f["traded_through_flip"] = lo <= flip <= hi
    if flip and path.get("time"):
        above0 = prev_close >= flip
        for tm, lo_, hi_ in zip(path["time"], path["low"], path["high"]):
            if (above0 and lo_ < flip) or (not above0 and hi_ > flip):
                f["first_cross_flip_et"] = tm
                break
        for key, lvl, test in (("first_touch_call_wall_et", cw, lambda l_, h_: h_ >= cw),
                               ("first_touch_put_wall_et", pw, lambda l_, h_: l_ <= pw)):
            if lvl and ((key.endswith("call_wall_et") and cw > prev_close) or
                        (key.endswith("put_wall_et") and pw < prev_close)):
                for tm, lo_, hi_ in zip(path["time"], path["low"], path["high"]):
                    if test(lo_, hi_):
                        f[key] = tm
                        break
    if f.get("crossed_flip") and close != prev_close:
        share = (close - flip) / (close - prev_close)
        if 0 <= share <= 1:
            f["share_of_move_after_flip_cross"] = share
    for name, lvl in (("call_wall", cw), ("put_wall", pw), ("largest_net_strike", into.get("largest_net_strike"))):
        if lvl and abs(close / lvl - 1) <= 0.005:
            f["closed_pinned_near"] = {"level": name, "strike": lvl}
            break
    if cw and hi is not None:
        f["pct_to_call_wall_from_prev_close"] = (cw / prev_close - 1) * 100
        if cw > prev_close:
            f["reached_call_wall"] = hi >= cw
        else:
            f["call_wall_below_prev_close"] = True
    if pw and lo is not None:
        f["pct_to_put_wall_from_prev_close"] = (pw / prev_close - 1) * 100
        if pw < prev_close:
            f["reached_put_wall"] = lo <= pw
        else:
            f["put_wall_above_prev_close"] = True
    return f


def read_text(tk: str, opt: str, proxy: bool, into: dict, after: dict, facts: dict,
              move_pct, close, prev_close, date: pd.Timestamp) -> str:
    """Short, factual plain-English read for the page header."""
    def m(x):
        a = abs(x)
        return (f"${a / 1e9:.2f}B" if a >= 1e9 else f"${a / 1e6:.0f}M" if a >= 1e6 else f"${a / 1e3:.0f}K")
    parts = []
    reg = into["regime"]
    parts.append(f"Going into {date:%a %-d %b}, {opt} options left dealers in <b>{reg} gamma</b> "
                 f"({'+' if into['net_gex'] >= 0 else '−'}{m(into['net_gex'])} per 1% move at the "
                 f"previous close of {prev_close:,.2f}). "
                 + ("Positive gamma means dealer hedging leans against moves (buy dips, sell rallies), which tends to dampen volatility."
                    if reg == "positive" else
                    "Negative gamma means dealer hedging goes with moves (sell into falls, buy into rallies), which tends to amplify volatility."))
    lv = []
    if into.get("flip"):
        lv.append(f"gamma flip {into['flip']:,.2f}")
    if into.get("call_wall"):
        lv.append(f"call wall {into['call_wall']:,.2f}")
    if into.get("put_wall"):
        lv.append(f"put wall {into['put_wall']:,.2f}")
    if lv:
        parts.append("Key levels: " + ", ".join(lv) + ".")
    if move_pct is not None and close is not None:
        s = f"The session closed at {close:,.2f} ({move_pct:+.2f}%)"
        if facts.get("crossed_flip"):
            s += f", crossing the flip {'downward' if not facts['closed_above_flip'] else 'upward'}"
        if facts.get("reached_call_wall"):
            s += ", reaching the call wall"
        if facts.get("reached_put_wall"):
            s += ", reaching the put wall"
        parts.append(s + ".")
    if after:
        parts.append(f"After the close the regime is <b>{after['regime']}</b>"
                     + (f" with the flip at {after['flip']:,.2f}" if after.get("flip") else "") + ".")
    if proxy:
        parts.append(f"{tk} has no listed options of its own, so {opt} is used as a stand-in"
                     + PROXY_NOTE.get(opt, "") + ".")
    return " ".join(parts)


# ================================================================== pages ===
PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__</title>
<link rel="preload" as="script" href="https://cdn.jsdelivr.net/npm/plotly.js-dist-min@2.35.2/plotly.min.js">
<style>
:root{color-scheme:dark;--bg:#0b0d12;--panel:#12151d;--line:#232838;--text:#e8eaf0;--muted:#8a90a2;--up:#30cc5a;--down:#f63538;--gold:#d9b45a;--blue:#5aa2ff}
@media (prefers-color-scheme: light){:root:not([data-theme="dark"]){--bg:#f6f7f9;--panel:#ffffff;--line:#e3e6ec;--text:#14171f;--muted:#5b6274;--up:#178a3c;--down:#c62828;--gold:#a67c00;--blue:#1f6fd1;color-scheme:light}}
:root[data-theme="light"]{--bg:#f6f7f9;--panel:#ffffff;--line:#e3e6ec;--text:#14171f;--muted:#5b6274;--up:#178a3c;--down:#c62828;--gold:#a67c00;--blue:#1f6fd1;color-scheme:light}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif}
main{max-width:1100px;margin:0 auto;padding:16px}
/* shown inside the dashboard's stock panel (?embed): no back link, no page background */
html.embed,html.embed body{background:transparent}
/* inside the panel, sections wait hidden and rise into place like the dashboard's (see "entrance") */
html.rv main>*:not(#full):not(.rv-done),html.rv #full>*:not(.rv-done){opacity:0}
html.rv #moodword{opacity:0}
/* sections as an accordion inside the dashboard's panel: stacked rows when narrow, side-by-side strips when wide */
.acc{margin:12px 0;border:1px solid var(--line);border-radius:12px;background:var(--panel);overflow:hidden}
.acc .card{background:transparent;border:0;margin:0;padding:0;border-radius:0}
.acc .card>h2:first-child{display:none}
.acc-body.multi{flex-direction:column;gap:12px}.acc-body.multi>.card{background:var(--panel2);border:1px solid var(--line);border-radius:12px;padding:14px 16px}.acc-body.multi>.card>h2:first-child{display:block;margin:0 0 8px;font-size:14px}
.acc-item+.acc-item{border-top:1px solid var(--line)}
.acc-head{appearance:none;border:0;background:transparent;color:var(--text);font:600 15px/1.25 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;cursor:pointer;display:flex;align-items:center;gap:12px;width:100%;min-height:48px;padding:12px 16px;text-align:left}
.acc-head:focus-visible{outline:2px solid var(--blue);outline-offset:-2px}
.acc-t{flex:1}.acc-f{font-weight:400;font-size:13px;color:var(--muted);font-variant-numeric:tabular-nums;text-align:right}
.acc-c{color:var(--muted);flex-shrink:0;transition:transform .25s}.acc-item.open .acc-c{transform:rotate(180deg)}
.acc-item.open>.acc-head{background:rgba(127,127,127,.06)}
.acc-body{display:none;padding:10px 16px 16px}.acc-item.open>.acc-body{display:block}.acc-item.open>.acc-body.multi{display:flex}
@media (min-width:900px){
 .acc{display:flex;gap:8px;min-height:660px;border:0;background:transparent;overflow:visible}
 .acc-item{flex:0 0 52px;min-width:0;display:flex;flex-direction:column;border:1px solid var(--line);border-radius:12px;background:var(--panel);overflow:hidden;
  transition:flex-grow .45s cubic-bezier(.3,.9,.1,1),flex-basis .45s cubic-bezier(.3,.9,.1,1)}
 .acc-item+.acc-item{border-top:1px solid var(--line)}
 .acc-item.open{flex:1 1 0px}
 .acc-item:not(.open)>.acc-head{flex:1;flex-direction:column;justify-content:flex-start;align-items:center;padding:16px 0;gap:0}
 .acc-item:not(.open)>.acc-head:hover{background:rgba(127,127,127,.08)}
 .acc-item:not(.open) .acc-t{flex:0 0 auto;writing-mode:vertical-rl;white-space:nowrap;font-size:14px}
 .acc-item:not(.open) .acc-f,.acc-item .acc-c{display:none}
 .acc-item.open>.acc-head{cursor:default;background:transparent;padding:16px 18px 6px}
 .acc-item.open>.acc-head .acc-t{font-size:17px;white-space:nowrap}
 .acc-item.open>.acc-body{flex:1;min-height:0;overflow:visible;padding:6px 18px 18px}
}
.unus{margin-top:16px;padding:12px 14px 10px;border:1px solid color-mix(in srgb,var(--amber,#d9a21b) 55%,var(--line));border-left:4px solid var(--amber,#d9a21b);border-radius:10px;background:color-mix(in srgb,var(--amber,#d9a21b) 7%,transparent)}
.unus-h{display:flex;flex-wrap:wrap;align-items:center;gap:6px 10px;margin-bottom:8px}
.unus-badge{font-size:11px;font-weight:700;letter-spacing:.06em;text-transform:uppercase;padding:3px 9px;border-radius:999px;color:var(--bg);background:var(--amber,#d9a21b)}
.unus-sub{font-size:13px;color:var(--muted)}.unus-n{margin:8px 0 0;font-size:12.5px;color:var(--muted)}
.flow{display:flex;flex-direction:column;gap:14px;margin:12px 0}
.flow>.card{margin:0}
.step{padding:14px 16px 16px;display:flex;flex-direction:column;gap:12px;min-width:0;background:var(--panel)}
.step[hidden]{display:none}
.step>h2.q{margin:0;min-height:30px;padding-right:42px;display:flex;align-items:center;gap:9px;font-size:12px;font-weight:700;letter-spacing:.07em;text-transform:uppercase;color:var(--muted)}
.step>h2.q i{font-style:normal;flex:0 0 auto;width:20px;height:20px;border-radius:50%;display:grid;place-items:center;font-size:11px;border:1px solid var(--line);color:var(--text)}
.step>h2.q small{font-weight:400;text-transform:none;letter-spacing:0}
.step>h2.q .ex{font-size:10.5px;font-weight:400;text-transform:none;letter-spacing:0;border:1px solid var(--line);border-radius:999px;padding:1px 8px;margin-left:auto}
.step .sumtop{margin-top:0}
.verdict{border-color:color-mix(in srgb,var(--blue) 45%,var(--line));background:color-mix(in srgb,var(--blue) 6%,var(--panel))}
.vrow{display:flex;gap:16px;align-items:center;flex-wrap:wrap}
.vbig{font-size:32px;font-weight:750;letter-spacing:-.02em;line-height:1}.vlab{font-size:12px;color:var(--muted);margin-top:4px}
.scale{display:flex;gap:4px;font-size:12px;font-weight:600;flex-wrap:wrap}
.scale span{padding:4px 10px;border-radius:999px;border:1px solid var(--line);color:var(--muted)}.scale .cur{color:#fff;background:var(--blue);border-color:var(--blue)}
.vd{display:flex;flex-direction:column;gap:8px;margin-bottom:8px}
p.say{margin:0;font-size:14px;line-height:1.55}p.say b{font-weight:600}
.facts{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:8px}
.fact{background:var(--bg);border:1px solid var(--line);border-radius:10px;padding:9px 11px;min-width:0}
.fact small{display:block;font-size:11.5px;color:var(--muted)}.fact b{font-size:15px;font-variant-numeric:tabular-nums}.fact em{font-style:normal;font-size:12px;color:var(--muted);margin-left:4px}
.pr{display:flex;flex-direction:column;gap:12px}
.pr-chip{align-self:flex-start;font-size:12.5px;font-weight:600;padding:4px 11px;border-radius:999px;color:var(--c);border:1px solid color-mix(in srgb,var(--c) 45%,var(--line));background:color-mix(in srgb,var(--c) 12%,transparent)}
.pr-sub{font-size:12px;font-weight:600}
.pr-vb{display:grid;grid-template-columns:170px 1fr 56px;gap:10px;align-items:center;font-size:13px;color:var(--muted)}
.pr-vb i{height:10px;border-radius:5px;background:var(--bg);border:1px solid var(--line);position:relative;overflow:hidden;display:block}
@property --g{syntax:"<number>";inherits:true;initial-value:1}
.pr-vb i::after{content:"";position:absolute;inset:0 auto 0 0;width:calc(var(--w) * var(--g));background:var(--c);border-radius:5px}
.pr-vb span:last-child{text-align:right;color:var(--text);font-variant-numeric:tabular-nums}
.pr svg{display:block;width:100%;height:auto;max-width:440px}.pr-ax{fill:var(--muted);font:10px -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif}.pr-lb{fill:var(--text);font:600 10.5px -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif}
.split{display:flex;height:12px;border-radius:6px;overflow:hidden;border:1px solid var(--line)}.split .c{background:var(--up)}.split .p{background:var(--down)}
.splitlab{display:flex;justify-content:space-between;font-size:12.5px;color:var(--muted);margin-top:4px}
details.exp .how{max-height:none}.exp-b.how p,.exp-b.how li{color:var(--text)}.exp-b.how b,.exp-b.how strong{color:var(--text)}
.fold>h2.q{cursor:pointer;user-select:none}.fold>h2.q::after{content:"▾";margin-left:auto;color:var(--muted);transition:transform .2s}.fold.open>h2.q::after{transform:rotate(180deg)}
.fold>h2.q .ex{margin-left:8px}.fold>h2.q .sm{--c:var(--blue);font-style:normal;font-weight:650;text-transform:none;letter-spacing:0;font-size:12.5px;color:var(--c);margin-left:6px;padding:2px 10px;border-radius:999px;border:1px solid color-mix(in srgb,var(--c) 45%,var(--line));background:color-mix(in srgb,var(--c) 14%,transparent)}.fold>h2.q .sm:empty{display:none}
.fold{gap:0}.fb{display:grid;grid-template-rows:0fr;min-width:0;transition:grid-template-rows .35s cubic-bezier(.2,.7,.2,1)}.fold.open>.fb{grid-template-rows:1fr}
.fbi{display:flex;flex-direction:column;gap:12px;min-width:0;min-height:0;overflow:hidden;padding-top:0;visibility:hidden;transition:padding-top .35s cubic-bezier(.2,.7,.2,1),visibility 0s .35s}
.fold.open>.fb>.fbi{padding-top:12px;visibility:visible;transition:padding-top .35s cubic-bezier(.2,.7,.2,1)}.fold.open.settled>.fb>.fbi{overflow:visible}.fbi>*{flex-shrink:0}
@media (prefers-reduced-motion:reduce){.fb,.fbi{transition:none}}
details.more{border:1px solid var(--line);border-radius:12px;background:var(--bg)}
details.more>summary{cursor:pointer;list-style:none;padding:12px 14px;font-weight:600;font-size:14px;color:var(--text);display:flex;justify-content:space-between;gap:10px;flex-wrap:wrap}
details.more>summary::-webkit-details-marker{display:none}details.more>summary span{font-weight:400;color:var(--muted);font-size:12.5px}
details.more>summary::after{content:"▾";margin-left:auto;color:var(--muted)}details.more[open]>summary::after{transform:rotate(180deg)}
details.more>.in{padding:0 14px 14px}
.more .card{border:0;background:none;margin:0;padding:34px 0 0}.more .card>h2:first-child{display:none}.more .card+.note{margin-top:0}
@media (max-width:620px){.facts{grid-template-columns:repeat(2,minmax(0,1fr))}.pr-vb{grid-template-columns:110px 1fr 48px}.vbig{font-size:26px}}
details.exp{margin:0}details.exp[open]{margin:0 0 12px}
details.exp>summary{position:absolute;top:10px;right:10px;z-index:2;width:30px;height:30px;padding:0;border-radius:50%;cursor:pointer;list-style:none;display:grid;place-items:center;color:var(--muted);background:var(--panel);border:1px solid var(--line);transition:color .15s,border-color .15s,background .15s}
details.exp>summary::-webkit-details-marker{display:none}
details.exp>summary:hover,details.exp[open]>summary{color:#d9a21b;border-color:#d9a21b}
details.exp[open]>summary{background:rgba(217,162,27,.14)}
details.exp>summary:focus-visible{outline:2px solid var(--blue);outline-offset:2px}
html.embed details.exp[open]>.exp-b{margin-top:0}
details.exp[open]>.exp-b{border:1px solid var(--line);border-radius:10px;background:rgba(127,127,127,.06);padding-top:1px}
.exp-b{padding:0 14px 12px;font-size:14px;line-height:1.55}.exp-b h4{margin:12px 0 4px;font-size:11px;letter-spacing:.07em;text-transform:uppercase;color:var(--muted)}
.exp-b p{margin:0}.exp-b ul{margin:0;padding-left:18px}.exp-b li{margin:3px 0}
.exp-ai{border-left:3px solid var(--blue);padding:2px 0 2px 10px;margin-top:10px}
html.rv #gneedle{visibility:hidden}html.embed main{padding:2px 0 8px;max-width:none}html.embed main>.sub:first-child{display:none}
a{color:var(--blue)}h1{font-size:22px;margin:4px 0 2px}h2{font-size:16px;margin:0 0 6px}
.sub{color:var(--muted);font-size:13px}
.chips{display:flex;flex-wrap:wrap;gap:8px;margin:12px 0}
.chip{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:8px 12px;min-width:120px}
.chip b{display:block;font-size:17px}.chip span{color:var(--muted);font-size:12px}
.pos{color:var(--up)}.neg{color:var(--down)}
.card{position:relative;background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:14px;margin:12px 0}
.read{font-size:15px}
.bar{display:flex;flex-wrap:wrap;gap:6px;margin:6px 0 8px}
.bar button{background:transparent;color:var(--text);border:1px solid var(--line);border-radius:999px;padding:4px 11px;font-size:13px;cursor:pointer}
.bar button.on{background:var(--blue);border-color:var(--blue);color:#fff}
.plot{width:100%;height:380px}.plot.sm{height:280px}
h3{font-size:13.5px;margin:10px 0 4px;color:var(--muted);font-weight:600}
.two{display:grid;grid-template-columns:1fr 1fr;gap:12px}@media (max-width:720px){.two{grid-template-columns:1fr}}
table.u{width:100%;border-collapse:collapse;font-size:13px}table.u td,table.u th{padding:5px 6px;border-bottom:1px solid var(--line);text-align:right}
table.u th{color:var(--muted);font-weight:600}table.u td:first-child,table.u th:first-child{text-align:left}
.tw{overflow-x:auto}
.sum{padding:16px}.sumtop{display:flex;gap:18px;align-items:center;flex-wrap:wrap}
.gauge{width:190px;text-align:center;flex:0 0 auto;margin:0 auto}.gauge svg{width:190px;height:auto;display:block}
.mood{font-size:22px;font-weight:700;margin-top:-6px}.moodsub{color:var(--muted);font-size:12px}
.sumright{flex:1 1 300px;min-width:0}.kchips{display:flex;flex-wrap:wrap;gap:8px}
.kchip{background:var(--bg);border:1px solid var(--line);border-radius:10px;padding:7px 11px;flex:1 1 120px}
.kchip span{display:block;color:var(--muted);font-size:11.5px}.kchip b{font-size:15px}
.take{font-size:15px;margin:10px 0 0}
.lkey{display:flex;flex-wrap:wrap;gap:6px 14px;font-size:12px;color:var(--muted);margin-top:4px}
.lkey span{display:inline-flex;align-items:center;gap:5px}
.lkey .dot{width:9px;height:9px;border-radius:50%;display:inline-block}.lkey .dot.g{background:var(--muted)}.lkey .dot.k{background:var(--text)}
.lkey .arr{width:18px;height:2px;background:var(--text);display:inline-block;position:relative}
.lkey .arr:after{content:"";position:absolute;right:-1px;top:-3px;border-left:6px solid var(--text);border-top:4px solid transparent;border-bottom:4px solid transparent}
.lkey .sw{width:16px;height:9px;border-radius:2px;display:inline-block}.lkey .sw.r{background:var(--down);opacity:.3}.lkey .sw.gr{background:var(--up);opacity:.3}
.lcap{font-size:13.5px;margin:8px 0 0;color:var(--text)}#ladder{width:100%;height:auto;display:block}
.more{display:block;width:100%;margin-top:12px;padding:11px;border-radius:10px;border:1px solid var(--line);background:var(--bg);color:var(--blue);font-size:14.5px;font-weight:600;cursor:pointer}
.more:hover{border-color:var(--blue)}#full{animation:fade .25s ease}@keyframes fade{from{opacity:0;transform:translateY(-4px)}to{opacity:1}}
details summary{cursor:pointer;color:var(--muted)}
.note{color:var(--muted);font-size:12.5px}

/* squircle corners (see build_site.py) */
@supports (corner-shape: squircle){
 .step,details.more{border-radius:21px;corner-shape:squircle}
 .unus,details.exp[open]>.exp-b{border-radius:17.5px;corner-shape:squircle}}
/* loading (inside the dashboard's panel): a copy of the five closed cards with only their numbers
   showing, laid out exactly like the real ones, so nothing moves when the real cards take over */
/* inside the dashboard the panel scrolls, never the page itself (the panel resizes the frame to fit) */
html.embed{overflow:hidden}
#ld{display:none}html.ld #ld{display:flex;pointer-events:none}
#ld .card{background:transparent!important;border-color:transparent!important;box-shadow:none!important}
#ld h2.q>*:not(i){visibility:hidden}#ld h2.q::after{visibility:hidden}
#ld h2.q>i{position:relative}
.ldr{position:absolute;left:-6px;top:-6px;width:30px;height:30px;transform:rotate(-90deg);overflow:visible;pointer-events:none}
.ldr circle{fill:none;stroke-width:1.6}.ldr .t{stroke:var(--line)}.ldr .f{stroke:var(--blue);stroke-linecap:round;stroke-dasharray:100;stroke-dashoffset:100}
/* number 1 shows at once; 2 to 5 follow; the rings come in once the numbers are up */
#ld>.step+.step h2.q>i{animation:ld-in .32s cubic-bezier(.3,1.4,.5,1) backwards}
#ld>.step:nth-child(2) h2.q>i{animation-delay:.12s}#ld>.step:nth-child(3) h2.q>i{animation-delay:.24s}#ld>.step:nth-child(4) h2.q>i{animation-delay:.36s}#ld>.step:nth-child(5) h2.q>i{animation-delay:.48s}
.ldr{animation:ld-ring .4s .6s backwards}@keyframes ld-in{from{opacity:0;transform:scale(.5)}}@keyframes ld-ring{from{opacity:0}}
/* the title types itself */
.ty{opacity:0}.ty.on{opacity:1}.ty.cur{position:relative}.ty.cur::after{content:"";position:absolute;right:-3px;top:.12em;bottom:.1em;width:2px;border-radius:1px;background:var(--blue);animation:ty-blink .9s steps(1) infinite}
@keyframes ty-blink{50%{opacity:0}}#subtitle.ty-wait{opacity:0}
.step.unf{background:transparent!important;border-color:transparent!important;box-shadow:none!important;isolation:isolate}
.ld-shape{position:absolute;left:-1px;top:-1px;width:100%;height:100%;box-sizing:border-box;z-index:-1;background:var(--panel);border:1px solid var(--line);pointer-events:none}
.sum.shut>*:not(h2):not(.ld-shape):not(details.exp){visibility:hidden}
</style>
<script>{ const th=new URLSearchParams(location.search).get('theme'); if(th==='light'||th==='dark') document.documentElement.setAttribute('data-theme',th); }
if(new URLSearchParams(location.search).has('embed')){ const de=document.documentElement; de.classList.add('embed');
  if(!matchMedia('(prefers-reduced-motion: reduce)').matches && 'animate' in Element.prototype && 'IntersectionObserver' in window) de.classList.add('rv','ld'); }</script>
</head><body><main>
<div class="sub"><a href="index.html">← Day overview</a> · Project Ticker · options</div>
<h1 id="title" class="rv-done">__H1__</h1><div class="sub rv-done" id="subtitle">__SUB__</div>
<div id="ld" class="flow rv-done" aria-hidden="true"><section class="card sum step verdict" data-n="1"><h2 class="q"><i>1<svg class="ldr" viewBox="0 0 34 34"><circle class="t" cx="17" cy="17" r="15"/><circle class="f" cx="17" cy="17" r="15" pathLength="100"/></svg></i><span>Did options drive today’s move?</span></h2></section><section class="card step fold" data-n="2"><h2 class="q"><i>2<svg class="ldr" viewBox="0 0 34 34"><circle class="t" cx="17" cy="17" r="15"/><circle class="f" cx="17" cy="17" r="15" pathLength="100"/></svg></i><span>Where does price sit now?</span><em class="sm">__SM2__</em></h2></section><section class="card step fold" data-n="3"><h2 class="q"><i>3<svg class="ldr" viewBox="0 0 34 34"><circle class="t" cx="17" cy="17" r="15"/><circle class="f" cx="17" cy="17" r="15" pathLength="100"/></svg></i><span>Are options cheap or expensive?</span><em class="sm"></em></h2></section><section class="card step fold" data-n="4"><h2 class="q"><i>4<svg class="ldr" viewBox="0 0 34 34"><circle class="t" cx="17" cy="17" r="15"/><circle class="f" cx="17" cy="17" r="15" pathLength="100"/></svg></i><span>What are traders betting on?</span><em class="sm">__SM4__</em></h2></section><section class="card step fold" data-n="5"><h2 class="q"><i>5<svg class="ldr" viewBox="0 0 34 34"><circle class="t" cx="17" cy="17" r="15"/><circle class="f" cx="17" cy="17" r="15" pathLength="100"/></svg></i><span>The evidence <small>(optional)</small></span><em class="sm"></em></h2></section></div>
<script>(function(){ const de=document.documentElement; if(!de.classList.contains('ld')) return;
  // step 3's chip comes from the panel (in the page address), or step 3 is left out
  const q=new URLSearchParams(location.search), w=q.get('s3'), r3=document.querySelector('#ld>[data-n="3"]');
  if(w===null||w==='-') r3.remove(); else { r3.querySelector('.sm').textContent=w; if(q.has('ex3')){ const x=document.createElement('span'); x.className='ex'; x.textContent='Example data'; r3.querySelector('h2').append(x); } }
  // the title types itself, a letter at a time; the date line fades in after it
  const h=document.getElementById('title'), sb=document.getElementById('subtitle'), t=h.textContent; h.textContent=''; window.__ty=0;
  const L=Array.from(t).map(c=>{ const x=document.createElement('span'); x.className='ty'; x.textContent=c; h.append(x); return x; });
  sb.classList.add('ty-wait'); let i=0;
  const step=()=>{ if(i) L[i-1].classList.remove('cur');
    if(i<L.length){ L[i].classList.add('on','cur'); i++; setTimeout(step,L[i-1].textContent===' '?20:34+Math.random()*26); return; }
    const last=L[L.length-1]; last.classList.add('cur');
    setTimeout(()=>{ last.classList.remove('cur'); const st=sb.textContent; sb.textContent=''; sb.classList.remove('ty-wait');
      const M=Array.from(st).map(c=>{ const x=document.createElement('span'); x.className='ty'; x.textContent=c; sb.append(x); return x; }); let j=0;
      const fast=()=>{ for(let k=0;k<2&&j<M.length;k++) M[j++].classList.add('on'); if(j<M.length) setTimeout(fast,16); else window.__ty=1; }; fast(); },350); };
  setTimeout(step,80); })();</script>
<section class="card sum" id="sum">
 <div class="sumtop">
  <div class="gauge"><svg id="gauge" viewBox="0 0 200 118" role="img"></svg><div class="mood" id="moodword"></div><div class="moodsub">options mood</div></div>
  <div class="sumright"><div class="kchips" id="kchips"></div><p class="take" id="take"></p></div>
 </div>
 <h3>Where price closed against the options levels (as of the close)</h3>
 <svg id="ladder" role="img"></svg>
 <div class="lkey"><span><i class="dot g"></i>previous close</span><span><i class="arr"></i>today's move</span><span><i class="dot k"></i>close</span>
  <span><i class="sw r"></i>amplify zone (below the flip)</span><span><i class="sw gr"></i>damp zone (above the flip)</span></div>
 <p class="lcap" id="lcap"></p>
 <div class="unus" id="unuscard"><div class="unus-h"><span class="unus-badge">Unusual activity</span><span class="unus-sub">contracts that traded at least 2× their open interest today</span></div>
 <div id="unusual"></div><p class="unus-n">Heavy trading far above open interest usually means new positions were opened today. Calls and puts show which way; it is not a forecast.</p></div>
 <button class="more" id="morebtn" aria-expanded="false">Show full breakdown ▾</button>
</section>
<div id="full" hidden>
<div class="chips" id="chips"></div>
<div class="card read" id="read"></div>
<div class="card" id="sentcard" hidden><h2>Options sentiment at the close</h2>
<div class="chips" id="sentchips"></div><p class="read" id="sentread"></p>
<div class="two"><div><h3>Volatility smile (~30-day expiry)</h3><div id="p_smile" class="plot sm"></div></div>
<div><h3>Term structure</h3><div id="p_term" class="plot sm"></div></div></div>
<div class="note">Put/call ratio above 1 = more puts than calls (more hedging or bearish bets). Skew = 25-delta put IV minus 25-delta call IV: higher = more demand for crash protection. Implied volatility (IV) = the yearly move options price in; ÷ √252 gives the expected one-day move. Volume far above open interest = new positions opened today.</div></div>
<div class="card"><h2>Gamma exposure by strike</h2>
<div class="bar" id="viewbar"></div><div class="bar" id="bucketbar"></div>
<div id="p_strike" class="plot"></div>
<div class="note">Bars: dealer gamma in $ per 1% move at each strike (calls +, puts −). Dashed lines: previous close, close, gamma flip, call wall, put wall.</div></div>
<div class="card" hidden><h2>Gamma profile: total exposure if the price moved</h2><div id="p_profile" class="plot"></div>
<div class="note">Where the line is below zero, dealer hedging adds to moves; above zero, it leans against them. The crossing is the gamma flip.</div></div>
<div class="card" hidden><h2>The day's price path, 4:00–20:00 New York, against the levels</h2><div id="p_path" class="plot"></div>
<div class="note">Shaded: pre-market (4:00–9:30) and after-hours (16:00–20:00). Levels are from the into-session snapshot.</div></div>
<div class="card" hidden><h2>Open interest and today's volume by strike</h2><div id="p_oi" class="plot"></div>
<div class="note">Volume well above open interest at a strike means new positions were opened today; they show up in tomorrow's open interest.</div></div>
<div class="card"><h2>Exposure by expiry</h2><div id="p_exp" class="plot"></div></div>
<div class="card" id="chgcard" hidden><h2>Change in open interest since the previous snapshot</h2><div id="p_chg" class="plot"></div></div>
<div class="card"><details><summary>How to read this page, and its limits</summary>
<p><b>Gamma</b> is how fast an option's delta changes when the price moves. Market makers (dealers) hedge their delta, so their gamma decides whether their hedging pushes with or against a move.</p>
<p><b>Positive gamma</b>: dealers buy as the price falls and sell as it rises, which tends to pin the price and damp moves. <b>Negative gamma</b>: dealers sell into falls and buy into rallies, which tends to extend moves. The <b>gamma flip</b> is the price where the total switches sign. The <b>call wall</b> and <b>put wall</b> are the strikes with the largest call and put exposure; they often act as resistance and support.</p>
<p><b>Into the session</b> uses the previous close and the time left at the open: the positioning in place while today's move happened. <b>After the close</b> uses today's close: the set-up for the next session.</p>
<p>Limits: dealers' real positions are not public. This uses the common convention that customers are long puts and short calls. Open interest updates once a day, so trades made today are not in it yet. Chains are 15-minute delayed. ETF stand-ins (GLD, USO, TLT…) only approximate the asset they represent. Not investment advice.</p>
</details><p class="note" id="foot"></p></div>
<button class="more" id="lessbtn">Hide full breakdown ▴</button>
</div>
</main>
<script type="text/x-pt">
const D = __DATA__;
const css = n => getComputedStyle(document.documentElement).getPropertyValue(n).trim();
const C = {up:css('--up'),down:css('--down'),text:css('--text'),muted:css('--muted'),line:css('--line'),gold:css('--gold'),blue:css('--blue'),panel:css('--panel')};
const money = v => { if (v==null) return 'n/a'; const a=Math.abs(v), s=v<0?'−':'+';
  return a>=1e9? s+'$'+(a/1e9).toFixed(2)+'B' : a>=1e6? s+'$'+(a/1e6).toFixed(1)+'M' : s+'$'+(a/1e3).toFixed(0)+'K'; };
const px = v => v==null? 'n/a' : Number(v).toLocaleString(undefined,{maximumFractionDigits:2,minimumFractionDigits:2});
const layout = (extra={}) => Object.assign({paper_bgcolor:'rgba(0,0,0,0)',plot_bgcolor:'rgba(0,0,0,0)',
  font:{color:C.text,size:12},margin:{l:58,r:14,t:10,b:44},hovermode:'x unified',
  xaxis:{gridcolor:C.line,zerolinecolor:C.line},yaxis:{gridcolor:C.line,zerolinecolor:C.muted},
  legend:{orientation:'h',y:1.12,x:0},bargap:0.15}, extra);
const cfg = {displaylogo:false,responsive:true,modeBarButtonsToRemove:['lasso2d','select2d']};
const vline = (x,col,name,dash='dash') => x==null?null:{type:'line',x0:x,x1:x,yref:'paper',y0:0,y1:1,line:{color:col,width:1.3,dash}};
const vlab = (x,col,name) => x==null?null:{x:x,yref:'paper',y:1,text:name,showarrow:false,font:{color:col,size:10.5},xanchor:'left',yanchor:'top',textangle:-90};
const hline = (y,col,name) => y==null?null:{type:'line',xref:'paper',x0:0,x1:1,y0:y,y1:y,line:{color:col,width:1.2,dash:'dash'}};
const hlab = (y,col,name) => y==null?null:{xref:'paper',x:1,y:y,text:name+' '+px(y),showarrow:false,font:{color:col,size:10.5},xanchor:'right',yanchor:'bottom'};

document.title = D.ticker+' GEX · '+D.date;
{ const tt=D.ticker + (D.proxy? ' (options: '+D.options+')':'') + ' — gamma exposure', st=D.date_long + ' · chains: ' + D.source;
  const te=document.getElementById('title'), se=document.getElementById('subtitle'); if(te.textContent!==tt) te.textContent=tt; if(se.textContent!==st) se.textContent=st; }
const I = D.into, A = D.after;
const chip = (lab,val,cls='') => `<div class="chip"><span>${lab}</span><b class="${cls}">${val}</b></div>`;
document.getElementById('chips').innerHTML =
  chip((D.proxy? D.options+' move':'Move'), D.move_pct==null?'n/a':(D.move_pct>=0?'+':'')+D.move_pct.toFixed(2)+'%', D.move_pct>=0?'pos':'neg') +
  chip('Regime into session', I.regime, I.regime==='positive'?'pos':'neg') +
  chip('Net GEX into session', money(I.net_gex), I.net_gex>=0?'pos':'neg') +
  chip('Gamma flip', px(I.flip)) + chip('Call wall', px(I.call_wall)) + chip('Put wall', px(I.put_wall)) +
  (A? chip('Regime after close', A.regime, A.regime==='positive'?'pos':'neg'):'') +
  chip('≤7-day share of gamma', Math.round(I.share_0_7d*100)+'%');
document.getElementById('read').innerHTML = D.read;
document.getElementById('foot').textContent = 'Generated ' + D.generated + ' UTC by gex.py · ' + I.contracts + ' contracts, ' + Math.round(I.total_oi).toLocaleString() + ' open interest.';


// ---------- simplified card ----------
(function(){
  const M=D.mood||{}, X=D.sentiment_x||{}, S=D.sentiment||{}, V=A||I;
  const g=document.getElementById('gauge');
  const arc=(a0,a1,r)=>{const p=a=>[100+r*Math.cos(Math.PI*(1-a)),105-r*Math.sin(Math.PI*(1-a))];const [x0,y0]=p(a0),[x1,y1]=p(a1);return `M${x0},${y0} A${r},${r} 0 0 1 ${x1},${y1}`;};
  const cols=[C.down,'#e8833a',C.muted,'#7cc96b',C.up], names=['Fearful','Cautious','Neutral','Optimistic','Greedy'];
  const swing=document.documentElement.classList.contains('rv');   // the needle swings in later (see "entrance")
  let h=''; for(let k=0;k<5;k++) h+=`<path d="${arc(k/5+0.006,(k+1)/5-0.006,80)}" stroke="${cols[k]}" stroke-width="16" fill="none" opacity="${M.label===names[k]&&!swing?1:0.35}"${M.label===names[k]?' id="garc"':''}/>`;
  if(M.score!=null){ const mx=Math.max(M.max||6,4); const f=Math.max(0,Math.min(1,(M.score/mx+1)/2)); const a=Math.PI*(1-f);
    h+=`<g id="gneedle" data-turn="${(180-a*180/Math.PI).toFixed(1)}"><line x1="100" y1="105" x2="${100+64*Math.cos(a)}" y2="${105-64*Math.sin(a)}" stroke="${C.text}" stroke-width="3.5" stroke-linecap="round"/></g><circle cx="100" cy="105" r="6" fill="${C.text}"/>`; }
  g.innerHTML=h;
  const mw=document.getElementById('moodword'); mw.textContent=M.label||'n/a'; mw.style.color=M.label?cols[names.indexOf(M.label)]:C.muted;
  const mvx=X.move_vs_expected ?? X.move_vs_expected_approx;
  const k=(lab,val,cls='')=>`<div class="kchip"><span>${lab}</span><b class="${cls}">${val}</b></div>`;
  document.getElementById('kchips').innerHTML =
    k(D.proxy?D.options+' move':'Move', D.move_pct==null?'n/a':(D.move_pct>=0?'+':'')+D.move_pct.toFixed(2)+'%', D.move_pct>=0?'pos':'neg') +
    k('Dealer hedging', V.regime==='positive'?'Dampens moves':'Amplifies moves', V.regime==='positive'?'pos':'neg') +
    k('vs move priced in', mvx==null?'n/a':mvx.toFixed(1)+'×', mvx>=1.5?'neg':'') +
    k('Options’ role in the move', (D.role&&D.role.role)? D.role.role[0].toUpperCase()+D.role.role.slice(1):'n/a', D.role&&D.role.role==='possible driver'?'neg':'') +
    k('Protection cost (IV)', X.atm_iv_30d_change==null?(S.atm_iv_30d==null?'n/a':(S.atm_iv_30d*100).toFixed(0)+'%'):(X.atm_iv_30d_change>=0?'▲ ':'▼ ')+Math.abs(X.atm_iv_30d_change).toFixed(1)+' pts', X.atm_iv_30d_change>0?'neg':'pos');
  document.getElementById('take').textContent = D.takeaway || '';
  // ladder: put wall, flip, call wall vs previous close -> close
  const L=document.getElementById('ladder');
  function ladder(){ const W=Math.max(300,Math.round(L.parentElement.clientWidth-32)), H=104, pad=Math.min(40,W*0.06);
  L.setAttribute('viewBox',`0 0 ${W} ${H}`); L.style.height=H+'px';
  const pts=[D.prev_close,D.close,V.put_wall,V.flip,V.call_wall].filter(v=>v!=null);
  let lo=Math.min(...pts), hi=Math.max(...pts); const sp=(hi-lo)||hi*0.02; lo-=sp*0.12; hi+=sp*0.12;
  const xx=v=>pad+(v-lo)/(hi-lo)*(W-2*pad); let o='';
  if(V.flip!=null){ o+=`<rect x="${pad}" y="40" width="${Math.max(0,xx(V.flip)-pad)}" height="14" fill="${C.down}" opacity="0.18"/>`;
                    o+=`<rect x="${xx(V.flip)}" y="40" width="${Math.max(0,W-pad-xx(V.flip))}" height="14" fill="${C.up}" opacity="0.18"/>`;
                    o+=`<text x="${pad+2}" y="66" font-size="10" fill="${C.muted}">amplify zone</text><text x="${W-pad-2}" y="66" font-size="10" fill="${C.muted}" text-anchor="end">damp zone</text>`; }
  else o+=`<rect x="${pad}" y="40" width="${W-2*pad}" height="14" fill="${C.line}"/>`;
  const marks=[[V.put_wall,C.down,'Put wall'],[V.flip,C.gold,'Flip'],[V.call_wall,C.up,'Call wall']].filter(m=>m[0]!=null).sort((a,b)=>a[0]-b[0]);
  let lastX=-999, up=true;
  marks.forEach(([v,c,n])=>{ const x=xx(v); if(x-lastX<110) up=!up; else up=true; lastX=x;
    o+=`<line x1="${x}" y1="36" x2="${x}" y2="58" stroke="${c}" stroke-width="3"/>`;
    const tx=Math.max(44,Math.min(W-44,x));
    o+=`<text x="${tx}" y="${up?28:80}" font-size="11.5" fill="${c}" text-anchor="middle" font-weight="600">${n} ${px(v)}</text>`; });
  if(D.prev_close!=null && D.close!=null){ const a=xx(D.prev_close), b=xx(D.close), col=D.close>=D.prev_close?C.up:C.down;
    o+=`<defs><marker id="ah" markerWidth="8" markerHeight="8" refX="6" refY="4" orient="auto"><path d="M0,0 L8,4 L0,8 z" fill="${col}"/></marker></defs>`;
    o+=`<circle cx="${a}" cy="47" r="4" fill="${C.muted}"/>`;
    if(Math.abs(b-a)>8) o+=`<line class="lad-mv" x1="${a}" y1="47" x2="${b+(b>a?-5:5)}" y2="47" stroke="${col}" stroke-width="2.5" marker-end="url(#ah)"/>`;
    o+=`<circle class="lad-cl" cx="${b}" cy="47" r="6" fill="${C.text}" stroke="${C.panel}" stroke-width="2"/>`;
    const cx=Math.max(34,Math.min(W-34,b));
    o+=`<text x="${cx}" y="${marks.length? 100:30}" font-size="11.5" fill="${C.text}" text-anchor="middle" font-weight="600">close ${px(D.close)}</text>`; }
  L.innerHTML=o;
  const cap=[]; const pc=D.prev_close, cl=D.close;
  if(cl!=null&&pc!=null) cap.push(`Price ${cl>=pc?'rose':'fell'} from ${px(pc)} to ${px(cl)}.`);
  if(V.flip!=null&&cl!=null) cap.push(cl<V.flip? `It closed below the gamma flip (${px(V.flip)}), where dealer hedging tends to make moves bigger; getting back above ${px(V.flip)} would calm things.` : `It closed above the gamma flip (${px(V.flip)}), where dealer hedging tends to calm moves; a drop below ${px(V.flip)} would make swings bigger.`);
  if(V.put_wall!=null&&cl!=null) cap.push(V.put_wall<cl? `The put wall at ${px(V.put_wall)} is the likely floor below.` : `Price is at or below the put wall (${px(V.put_wall)}), the usual floor, so support has been tested.`);
  if(V.call_wall!=null&&cl!=null) cap.push(V.call_wall>cl*1.002? `The call wall at ${px(V.call_wall)} is the likely ceiling above.` : `Price is at or above the call wall (${px(V.call_wall)}), so that strike acts more like a magnet than a ceiling.`);
  document.getElementById('lcap').textContent=cap.join(' ')+' These are tendencies, not forecasts.'; }
  ladder(); let rt, lw=L.parentElement.clientWidth;
  window.addEventListener('resize',()=>{ clearTimeout(rt); rt=setTimeout(()=>{ const w=L.parentElement.clientWidth; if(w===lw) return; lw=w; ladder();
    if(L.dataset.played){ const m=L.querySelector('.lad-mv'); if(m) m.dataset.done='1'; } },150); });
  // expand in place
  let drawn=false; const full=document.getElementById('full'), mb=document.getElementById('morebtn');
  const open=(on)=>{ full.hidden=!on; mb.style.display=on?'none':'block'; mb.setAttribute('aria-expanded',on);
    if(on && !drawn){ drawn=true; drawFull(); } if(on) full.scrollIntoView({behavior:'smooth',block:'start'}); else document.getElementById('sum').scrollIntoView({behavior:'smooth'}); };
  mb.onclick=()=>open(true); document.getElementById('lessbtn').onclick=()=>open(false);
  // inside the dashboard's stock panel: everything shows straight away, no show/hide buttons
  if(document.documentElement.classList.contains('embed')){ full.hidden=false; mb.style.display='none';
    document.getElementById('lessbtn').style.display='none'; drawn=true; drawFull(); }
  document.getElementById('sum').addEventListener('click',e=>{ if(full.hidden && !e.target.closest('button')) open(true); });
})();

function drawFull(){
let view = 'into', bucket = 'all';
const views = A? [['into','Into the session'],['after','After the close']] : [['into','Into the session']];
const buckets = [['all','All expiries'],['0-7d','0–7 days'],['8-30d','8–30 days'],['31-90d','31–90 days'],['>90d','90+ days']];
function buttons(id, items, cur, set){ const el=document.getElementById(id); el.innerHTML='';
  items.forEach(([k,lab])=>{ const b=document.createElement('button'); b.textContent=lab; if(k===cur) b.className='on';
    b.onclick=()=>{set(k); buttons(id,items,k,set); drawStrike();}; el.appendChild(b); }); }
function levels(S){ const out=[], ann=[];
  [[D.prev_close,C.muted,'prev close'],[D.close,C.text,'close'],[S.flip,C.gold,'flip'],[S.call_wall,C.up,'call wall'],[S.put_wall,C.down,'put wall']]
   .forEach(([x,c,n])=>{ if(x!=null){ out.push(vline(x,c,n)); ann.push(vlab(x,c,n)); } });
  return [out, ann]; }
function drawStrike(){ const S = view==='into'? I : A; const b = S.by_bucket[bucket];
  const net = b.call.map((v,i)=>v+b.put[i]); const [sh,an]=levels(S);
  Plotly.react('p_strike',[
    {type:'bar',name:'Calls',x:S.strikes,y:b.call,marker:{color:C.up},hovertemplate:'%{y:$.3s}<extra>calls</extra>'},
    {type:'bar',name:'Puts',x:S.strikes,y:b.put,marker:{color:C.down},hovertemplate:'%{y:$.3s}<extra>puts</extra>'},
    {type:'scatter',mode:'markers',name:'Net',x:S.strikes,y:net,marker:{color:C.text,size:5},hovertemplate:'%{y:$.3s}<extra>net</extra>'}],
    layout({barmode:'relative',shapes:sh,annotations:an,xaxis:{title:'Strike',gridcolor:C.line},yaxis:{title:'$ per 1% move',tickformat:'$.2s',gridcolor:C.line}}),cfg); }
buttons('viewbar',views,view,k=>view=k); buttons('bucketbar',buckets,bucket,k=>bucket=k); drawStrike();

(function(){ const S=D.sentiment||{}, X=D.sentiment_x||{};
  if(!Object.keys(S).length){ document.getElementById('sentcard').innerHTML='<h2>Options sentiment at the close</h2><p class="note">Not available for this snapshot.</p>'; return; }
  const f2=v=>v==null?'n/a':v.toFixed(2), pct=v=>v==null?'n/a':(v*100).toFixed(1)+'%';
  const chg=(v,unit)=>v==null?'':`<span class="${v>=0?'pos':'neg'}" style="font-size:12px"> ${v>=0?'+':''}${v.toFixed(unit==='pts'?1:2)}${unit==='pts'?' pts':''}</span>`;
  const pctile=k=>X[k+'_percentile']!=null?`<span style="font-size:11px;color:var(--muted)"> · ${Math.round(X[k+'_percentile'])}th pct</span>`:'';
  const chipH=(lab,val)=>`<div class="chip"><span>${lab}</span><b>${val}</b></div>`;
  const mvx = X.move_vs_expected ?? X.move_vs_expected_approx;
  document.getElementById('sentchips').innerHTML =
    chipH('Put/call (open interest)', f2(S.put_call_oi)+chg(X.put_call_oi_change)) +
    chipH('Put/call (today’s volume)', f2(S.put_call_volume)+chg(X.put_call_volume_change)+pctile('put_call_volume')) +
    chipH('ATM implied vol, 30d', pct(S.atm_iv_30d)+chg(X.atm_iv_30d_change,'pts')+pctile('atm_iv_30d')) +
    chipH('Expected 1-day move', S.expected_move_1d_pct==null?'n/a':'±'+S.expected_move_1d_pct.toFixed(2)+'%') +
    chipH('Today vs expected', mvx==null?'n/a':mvx.toFixed(1)+'×'+(X.move_vs_expected==null?' (approx.)':'')) +
    chipH('25-delta skew', S.skew_25d_pts==null?'n/a':(S.skew_25d_pts>=0?'+':'')+S.skew_25d_pts.toFixed(1)+' pts'+chg(X.skew_25d_pts_change,'pts'));
  const bits=[];
  if(S.put_call_volume!=null) bits.push(S.put_call_volume>1.2?`Puts out-traded calls ${S.put_call_volume.toFixed(2)} to 1 today — traders leaned to protection or bearish bets.`:S.put_call_volume<0.7?`Calls out-traded puts (put/call ${S.put_call_volume.toFixed(2)}) — traders leaned to upside bets.`:`Put and call volume were fairly balanced (put/call ${S.put_call_volume.toFixed(2)}).`);
  if(mvx!=null) bits.push(mvx>=1.5?`Today’s move was ${mvx.toFixed(1)}× what options had priced in — a genuine surprise.`:mvx<=0.6?`Today’s move was smaller than options had priced in (${mvx.toFixed(1)}×).`:`Today’s move was roughly what options had priced in (${mvx.toFixed(1)}×).`);
  if(X.atm_iv_30d_change!=null) bits.push(`Implied volatility ${X.atm_iv_30d_change>=0?'rose':'fell'} ${Math.abs(X.atm_iv_30d_change).toFixed(1)} pts${X.atm_iv_30d_change>=0?', so traders are paying more for protection after the move':', so traders expect calmer days ahead'}.`);
  if(S.skew_25d_pts!=null) bits.push(S.skew_25d_pts>0?`Downside puts cost more than upside calls (skew +${S.skew_25d_pts.toFixed(1)} pts): the usual fear premium${S.skew_25d_pts>8?', and a large one':''}.`:`Upside calls cost more than downside puts (skew ${S.skew_25d_pts.toFixed(1)} pts): unusual, a sign of chasing or squeeze demand.`);
  if(S.term_slope_pts!=null && S.term_slope_pts>1) bits.push(`Short-dated options are dearer than long-dated ones (inverted term structure, +${S.term_slope_pts.toFixed(1)} pts): near-term stress.`);
  if(D.options==='TLT'||D.options==='SHY') bits.push(`For ${D.options}, calls are bets on lower yields and puts on higher yields.`);
  if(X.history_days) bits.push(`Percentiles compare with the last ${X.history_days} snapshots.`);
  document.getElementById('sentread').textContent = bits.join(' ');
  if(S.smile){ const sm=S.smile; const pc=sm.cp.map((c,i)=>c==='P'?i:-1).filter(i=>i>=0), cc=sm.cp.map((c,i)=>c==='C'?i:-1).filter(i=>i>=0);
    Plotly.newPlot('p_smile',[{type:'scatter',mode:'lines+markers',name:'Puts (below price)',x:pc.map(i=>sm.strike[i]),y:pc.map(i=>sm.iv[i]*100),line:{color:C.down},marker:{size:4}},
      {type:'scatter',mode:'lines+markers',name:'Calls (above price)',x:cc.map(i=>sm.strike[i]),y:cc.map(i=>sm.iv[i]*100),line:{color:C.up},marker:{size:4}}],
      layout({shapes:[vline(D.close,C.text,'close')],xaxis:{title:'Strike ('+sm.expiry+')',gridcolor:C.line},yaxis:{title:'Implied vol (%)',gridcolor:C.line},margin:{l:48,r:10,t:10,b:42}}),cfg); }
  else document.getElementById('p_smile').innerHTML='<p class="note">Not enough quotes.</p>';
  const tx=[],ty=[]; [['Front',S.atm_iv_front,S.expiry_front],['~30 days',S.atm_iv_30d,S.expiry_30d],['~90 days',S.atm_iv_90d,S.expiry_90d]].forEach(([l,v,e])=>{ if(v!=null){ tx.push(l+'<br>'+e); ty.push(v*100);} });
  Plotly.newPlot('p_term',[{type:'scatter',mode:'lines+markers',x:tx,y:ty,line:{color:C.blue,width:2},marker:{size:8},hovertemplate:'%{y:.1f}%<extra></extra>'}],
    layout({showlegend:false,xaxis:{type:'category',gridcolor:C.line},yaxis:{title:'ATM implied vol (%)',gridcolor:C.line},margin:{l:48,r:10,t:10,b:52}}),cfg);
  const U=S.unusual||[]; document.getElementById('unusual').innerHTML = U.length? '<div class="tw"><table class="u"><tr><th>Contract</th><th>Volume</th><th>Open int.</th><th>Vol/OI</th><th>Premium</th></tr>'+
    U.map(u=>`<tr><td>${u.expiry} ${px(u.strike)} ${u.type}${u.otm?' (OTM)':''}</td><td>${Math.round(u.volume).toLocaleString()}</td><td>${Math.round(u.open_interest).toLocaleString()}</td><td>${u.vol_oi==null?'new':u.vol_oi.toFixed(1)+'×'}</td><td>${u.premium_usd==null?'n/a':money(u.premium_usd).replace('+','')}</td></tr>`).join('')+'</table></div>' : '<p class="note">None today.</p>';
})();

(function(){ const tr=[{type:'scatter',mode:'lines',name:'Into session',x:I.profile.price,y:I.profile.net,line:{color:C.blue,width:2.2},hovertemplate:'%{y:$.3s}<extra>into</extra>'}];
  if(A) tr.push({type:'scatter',mode:'lines',name:'After close',x:A.profile.price,y:A.profile.net,line:{color:C.gold,width:1.6,dash:'dot'},hovertemplate:'%{y:$.3s}<extra>after</extra>'});
  const [sh,an]=levels(I); sh.push({type:'line',xref:'paper',x0:0,x1:1,y0:0,y1:0,line:{color:C.muted,width:1}});
  Plotly.newPlot('p_profile',tr,layout({shapes:sh,annotations:an,xaxis:{title:'Price',gridcolor:C.line},yaxis:{title:'Total $ per 1% move',tickformat:'$.2s',gridcolor:C.line}}),cfg); })();

(function(){ const P=D.path; if(!P||!P.time){ document.getElementById('p_path').innerHTML='<p class="note">No intraday bars available.</p>'; return; }
  const sh=[], an=[];
  const first=P.time[0], last=P.time[P.time.length-1];
  const shade=(a,b)=>({type:'rect',xref:'x',yref:'paper',x0:a,x1:b,y0:0,y1:1,fillcolor:C.muted,opacity:0.09,line:{width:0}});
  const reg0=P.time.find(t=>t>='09:30'), reg1=P.time.find(t=>t>='16:00');
  if(reg0 && reg0!==first) sh.push(shade(first,reg0)); if(reg1) sh.push(shade(reg1,last));
  [[P.prev_close,C.muted,'prev close'],[I.flip,C.gold,'flip'],[I.call_wall,C.up,'call wall'],[I.put_wall,C.down,'put wall']]
   .forEach(([y,c,n])=>{ if(y!=null){ sh.push(hline(y,c,n)); an.push(hlab(y,c,n)); } });
  const ys=[...P.low,...P.high,P.prev_close].filter(v=>v!=null); let lo=Math.min(...ys), hi=Math.max(...ys);
  [I.flip,I.call_wall,I.put_wall].forEach(v=>{ if(v!=null && v>lo-(hi-lo)*0.6 && v<hi+(hi-lo)*0.6){ lo=Math.min(lo,v); hi=Math.max(hi,v);} });
  const pad=(hi-lo)*0.08||1;
  Plotly.newPlot('p_path',[{type:'candlestick',x:P.time,open:P.open,high:P.high,low:P.low,close:P.close,
     increasing:{line:{color:C.up}},decreasing:{line:{color:C.down}},name:D.options}],
   layout({shapes:sh,annotations:an,showlegend:false,hovermode:'x',
     xaxis:{type:'category',rangeslider:{visible:false},nticks:9,gridcolor:C.line,title:'New York time'},
     yaxis:{range:[lo-pad,hi+pad],gridcolor:C.line}}),cfg); })();

(function(){ const S=I; Plotly.newPlot('p_oi',[
  {type:'bar',name:'Call OI',x:S.strikes,y:S.oi.call,marker:{color:C.up,opacity:0.75}},
  {type:'bar',name:'Put OI',x:S.strikes,y:S.oi.put.map(v=>-v),marker:{color:C.down,opacity:0.75},customdata:S.oi.put,hovertemplate:'%{customdata:,}<extra>put OI</extra>'},
  {type:'scatter',mode:'markers',name:'Call volume today',x:S.strikes,y:S.volume.call,marker:{color:C.up,symbol:'diamond-open',size:7}},
  {type:'scatter',mode:'markers',name:'Put volume today',x:S.strikes,y:S.volume.put.map(v=>-v),customdata:S.volume.put,hovertemplate:'%{customdata:,}<extra>put vol</extra>',marker:{color:C.down,symbol:'diamond-open',size:7}}],
  layout({barmode:'relative',shapes:levels(S)[0],xaxis:{title:'Strike',gridcolor:C.line},yaxis:{title:'Contracts (puts shown below zero)',gridcolor:C.line}}),cfg); })();

(function(){ const E=I.by_expiry; Plotly.newPlot('p_exp',[{type:'bar',x:E.exp,y:E.net,marker:{color:E.net.map(v=>v>=0?C.up:C.down)},hovertemplate:'%{x}: %{y:$.3s}<extra></extra>'}],
  layout({xaxis:{type:'category',title:'Expiry',gridcolor:C.line,nticks:12},yaxis:{title:'Net $ per 1% move',tickformat:'$.2s',gridcolor:C.line},showlegend:false}),cfg); })();

(function(){ const P=D.prev; if(!P){ document.getElementById('chgcard').innerHTML='<h2>Change in open interest since the previous snapshot</h2><p class="note">No earlier snapshot yet — this chart starts from the second day.</p>'; return; }
  const k=I.strikes; const m=(arr,ks)=>{const o={}; ks.forEach((x,i)=>o[x]=arr[i]); return o;};
  const pc=m(P.oi.call,P.strikes), pp=m(P.oi.put,P.strikes);
  const dc=k.map((x,i)=>x in pc? I.oi.call[i]-pc[x] : null), dp=k.map((x,i)=>x in pp? I.oi.put[i]-pp[x] : null);
  Plotly.newPlot('p_chg',[{type:'bar',name:'Call OI change',x:k,y:dc,marker:{color:C.up}},{type:'bar',name:'Put OI change',x:k,y:dp,marker:{color:C.down}}],
    layout({barmode:'group',shapes:levels(I)[0],xaxis:{title:'Strike',gridcolor:C.line},yaxis:{title:'Contracts vs '+P.date,gridcolor:C.line}}),cfg); })();

(function(){ const R=D.role; if(!R) return; document.getElementById('read').insertAdjacentHTML('beforeend',
  `<p style="margin:8px 0 0"><b>Options’ role in the move: ${R.role}.</b> ${R.signals.length? 'Signals: '+R.signals.join('; ')+'.':'No options signal stood out.'}</p><p class="note">${R.rule}</p>`); })();
(function(){ const M=D.mood; if(!M||!M.parts) return; const el=document.getElementById('sentread');
  el.insertAdjacentHTML('afterend', `<details style="margin:6px 0 4px"><summary>How the mood label is worked out (score ${M.score>0?'+':''}${M.score})</summary><table class="u" style="margin-top:6px"><tr><th>Signal</th><th>Reading</th><th>Points</th></tr>${M.parts.map(p=>`<tr><td>${p.signal}</td><td style="text-align:left">${p.why}</td><td>${p.points>0?'+':''}${p.points}</td></tr>`).join('')}</table><p class="note">${M.note}</p></details>`); })();

}
// ---------- what each chart says (inside the dashboard's panel only) ----------
// A dropdown at the foot of every section: how to read it (fixed), what today's numbers say
// and why they matter (filled in from this page's data). When the daily digest has written its
// one combined note for this asset, it appears in the section it names, marked as Claude's read.
(function(){ if(!document.documentElement.classList.contains('embed')) return;
  const S=D.sentiment||{}, X=D.sentiment_x||{}, P=D.path, cl=D.close, pc=D.prev_close, AF=A||I;
  const pct=(v,d=1)=>v==null||isNaN(v)?'n/a':(v>0?'+':v<0?'−':'')+Math.abs(v).toFixed(d)+'%';
  const pts=(v,d=1)=>v==null||isNaN(v)?'n/a':(v>0?'+':v<0?'−':'')+Math.abs(v).toFixed(d)+' pts';
  const amt=v=>v==null?'n/a':money(v).replace(/^[+]/,'');
  const n0=v=>v==null?'n/a':Math.round(v).toLocaleString();
  const rel=(lv,ref)=>lv==null||ref==null?'':` (${pct((lv/ref-1)*100)} from ${px(ref)})`;
  const side=(p,lv)=>p>=lv?'above':'below';
  const argmax=(arr,f=v=>v)=>{ let b=-1,bv=-Infinity; (arr||[]).forEach((v,i)=>{ if(v!=null&&f(v)>bv){bv=f(v);b=i;} }); return b; };
  const regimeWord=r=>r==='positive'?'positive gamma (dealer hedging tends to damp moves)':'negative gamma (dealer hedging tends to extend moves)';
  const box=(key,how,today,watch)=>({key,how,today:today.filter(Boolean),watch:watch.filter(Boolean)});
  const out=[];

  // 1. mood and levels
  out.push(box('levels',
    'The gauge scores four option signals (put/call ratios, implied volatility, skew and how big the move was against what options priced) into a mood from Fearful to Greedy. The ladder below it places the previous close, the close and the options levels on one line: left of the gamma flip dealer hedging adds to moves, right of it hedging leans against them. The call wall and put wall are the strikes with the most call and put gamma, which often act as ceilings and floors.',
    [cl!=null&&pc!=null?`Price went from ${px(pc)} to ${px(cl)} (${pct(D.move_pct,2)}).`:'',
     I.flip!=null&&pc!=null?`Going in, the flip was ${px(I.flip)} and price started ${side(pc,I.flip)} it, so dealers were in ${regimeWord(I.regime)}.`:'',
     I.call_wall!=null&&I.put_wall!=null?`Into the session the call wall was ${px(I.call_wall)} and the put wall ${px(I.put_wall)}.`:'',
     D.mood&&D.mood.label?`The mood reads ${D.mood.label} (score ${D.mood.score} on a scale of ±${D.mood.max}).`:''],
    [A&&cl!=null?`After the close the flip is ${px(A.flip)}${rel(A.flip,cl)}, with the call wall at ${px(A.call_wall)} and the put wall at ${px(A.put_wall)}.`:'',
     A&&cl!=null&&A.flip!=null?`The close is ${side(cl,A.flip)} the new flip, so the next session starts in ${regimeWord(cl>=A.flip?'positive':'negative')}.`:'',
     'These are tendencies of dealer hedging, not forecasts.']));

  // 2. sentiment, smile, term, unusual
  const U=S.unusual||[], u0=U.slice().sort((a,b)=>(b.premium_usd||0)-(a.premium_usd||0))[0];
  const slope=S.atm_iv_front!=null&&S.atm_iv_90d!=null?(S.atm_iv_90d-S.atm_iv_front)*100:null;
  out.push(box('sentiment',
    'Put/call ratios compare puts with calls (above 1 = more puts, i.e. more hedging or bearish bets). Implied volatility (IV) is the yearly move options price in. Skew is how much more traders pay for downside puts than upside calls. The smile plots IV by strike for the ~30-day expiry: puts on the left, calls on the right. The term structure plots at-the-money IV by expiry: rising to the right is normal, falling to the right means near-term stress. Unusual activity lists contracts that traded at least twice their open interest.',
    [S.put_call_oi!=null?`Put/call by open interest is ${S.put_call_oi.toFixed(2)} (${X.put_call_oi_change==null?'no change data':(X.put_call_oi_change>=0?'+':'−')+Math.abs(X.put_call_oi_change).toFixed(2)+' vs the previous session'}); by today's volume it is ${S.put_call_volume==null?'n/a':S.put_call_volume.toFixed(2)}, so ${S.put_call_volume>1?'more puts than calls traded':'more calls than puts traded'}.`:'',
     S.atm_iv_30d!=null?`30-day implied volatility is ${(S.atm_iv_30d*100).toFixed(1)}% (${pts(X.atm_iv_30d_change)}).`:'',
     S.skew_25d_pts!=null?`Skew is ${S.skew_25d_pts.toFixed(1)} pts (${pts(X.skew_25d_pts_change)}): downside puts at ${(S.iv_put_25d*100).toFixed(1)}% IV against upside calls at ${(S.iv_call_25d*100).toFixed(1)}%.`:'',
     slope!=null?`The term structure runs from ${(S.atm_iv_front*100).toFixed(1)}% (front) to ${(S.atm_iv_90d*100).toFixed(1)}% (~90 days): ${slope>=0?'rising, the normal calm shape':'falling, a sign of near-term stress'}.`:'',
     X.move_vs_expected!=null?`Today's move was ${X.move_vs_expected.toFixed(1)}× the ${X.expected_move_1d_pct_into_session==null?'':'±'+X.expected_move_1d_pct_into_session.toFixed(2)+'% '}move options priced in going into the session.`:'',
     u0?`${U.length} unusual trade${U.length>1?'s':''}; the largest by premium was ${u0.expiry} ${px(u0.strike)} ${u0.type} with ${n0(u0.volume)} contracts against ${n0(u0.open_interest)} open (${u0.premium_usd==null?'premium n/a':amt(u0.premium_usd)}).`:'No unusual activity today.'],
    [S.expected_move_1d_pct!=null?`Options now price about ±${S.expected_move_1d_pct.toFixed(2)}% for the next session.`:'',
     X.atm_iv_30d_change!=null&&Math.abs(X.atm_iv_30d_change)>=2?`Implied volatility ${X.atm_iv_30d_change>0?'jumped':'fell'} ${Math.abs(X.atm_iv_30d_change).toFixed(1)} pts: protection got ${X.atm_iv_30d_change>0?'pricier':'cheaper'}.`:'',
     X.skew_25d_pts_change!=null&&X.skew_25d_pts_change>=3?'Skew rose sharply: demand for downside protection picked up.':'',
     u0?'New positions from unusual trades appear in tomorrow’s open interest.':'']));

  // 3. gamma by strike (into the session, all expiries)
  const B=(I.by_bucket&&I.by_bucket.all)||{call:[],put:[]}, net=(B.call||[]).map((v,i)=>v+(B.put[i]||0));
  const iMax=argmax(net), iMin=argmax(net,v=>-v);
  out.push(box('strike',
    'Each strike shows the gamma dealers carry there, in dollars per 1% move: calls above zero (green), puts below (red), the dot is the net. Dashed lines mark the previous close, close, flip and walls. The buttons switch between the into-session and after-close snapshots and between expiry groups.',
    [iMax>=0?`The biggest net positive gamma sits at ${px(I.strikes[iMax])} (${amt(net[iMax])} per 1%).`:'',
     iMin>=0&&net[iMin]<0?`The biggest net negative is at ${px(I.strikes[iMin])} (${amt(net[iMin])}).`:'',
     I.net_gex!=null?`In total dealers were ${I.net_gex>=0?'long':'short'} ${amt(Math.abs(I.net_gex))} of gamma per 1% going in (${I.regime}).`:'',
     I.share_0_7d!=null?`${(I.share_0_7d*100).toFixed(0)}% of it expires within 7 days.`:''],
    ['Large gamma strikes near the price can pull it towards them into expiry (pinning).',
     I.share_0_7d!=null&&I.share_0_7d>0.5?`With most gamma short-dated, these levels can shift quickly once ${S.expiry_front||'the front expiry'} passes.`:'']));

  // 4. gamma profile
  const atClose=(()=>{ const pr=AF.profile; if(!pr||cl==null) return null; let j=0,b=Infinity; pr.price.forEach((p,i)=>{ const d=Math.abs(p-cl); if(d<b){b=d;j=i;} }); return pr.net[j]; })();
  out.push(box('profile',
    'This asks: if the price moved to each level on the bottom axis, how much gamma would dealers hold (per 1% move)? Above zero, their hedging leans against moves; below zero, it adds to them. Where the line crosses zero is the gamma flip.',
    [atClose!=null?`At the close (${px(cl)}) the ${A?'after-close':'into-session'} line reads ${money(atClose)} per 1%, so dealers are ${atClose>=0?'damping':'amplifying'} moves there.`:'',
     AF.flip!=null&&cl!=null?`The flip is at ${px(AF.flip)}, ${Math.abs((AF.flip/cl-1)*100).toFixed(1)}% ${AF.flip<cl?'below':'above'} the close.`:'',
     A&&I.flip!=null?`Going into the session it was at ${px(I.flip)}.`:''],
    [AF.flip!=null?`A move ${AF.flip<(cl||0)?'down through':'up through'} ${px(AF.flip)} would switch dealer hedging from ${AF.flip<(cl||0)?'damping to amplifying':'amplifying to damping'}.`:'']));

  // 5. price path
  if(P&&P.close&&P.close.length){ const hit=(lv)=>lv!=null&&P.low_all<=lv&&P.high_all>=lv;
    out.push(box('path',
      '5-minute candles from 4:00 to 20:00 New York time. The shaded parts are pre-market and after-hours. The lines are the options levels going into the session, so you can see whether price respected or broke them.',
      [pc!=null&&P.pre_last!=null?`Pre-market finished at ${px(P.pre_last)} (${pct((P.pre_last/pc-1)*100,2)} vs the previous close).`:'',
       P.reg_open!=null&&P.reg_close!=null?`The regular session ran from ${px(P.reg_open)} to ${px(P.reg_close)} (${pct((P.reg_close/P.reg_open-1)*100,2)}), with a range of ${px(P.reg_low)}–${px(P.reg_high)}.`:'',
       P.after_last!=null&&P.reg_close!=null?`After-hours ended at ${px(P.after_last)} (${pct((P.after_last/P.reg_close-1)*100,2)}).`:'',
       [['flip',I.flip],['call wall',I.call_wall],['put wall',I.put_wall]].filter(x=>x[1]!=null).map(([n,v])=>`${hit(v)?'touched':'did not reach'} the ${n} (${px(v)})`).join(', ').replace(/^./,c=>'Price '+c)+'.'],
      [hit(I.flip)?'Crossing the flip during the day changes how dealer hedging behaves, which can explain a pick-up or slowdown in the move.':'']));
  }

  // 6. open interest and volume
  const oc=argmax(I.oi.call), op=argmax(I.oi.put), vc=argmax(I.volume.call), vp=argmax(I.volume.put);
  out.push(box('oi',
    'Bars show open interest (contracts outstanding) at each strike: calls up, puts down. The diamonds show today’s traded volume. Volume much larger than open interest at a strike usually means new positions were opened today.',
    [oc>=0?`The most call open interest is at ${px(I.strikes[oc])} (${n0(I.oi.call[oc])} contracts) and the most put open interest at ${px(I.strikes[op])} (${n0(I.oi.put[op])}).`:'',
     vc>=0?`Today’s busiest strikes were the ${px(I.strikes[vc])} calls (${n0(I.volume.call[vc])}) and the ${px(I.strikes[vp])} puts (${n0(I.volume.put[vp])}).`:'',
     S.volume_to_oi!=null?`Total volume was ${(S.volume_to_oi*100).toFixed(0)}% of total open interest (${n0(I.total_oi)} contracts).`:''],
    ['Strikes with heavy open interest close to the price are the ones most likely to matter at the next expiry.']));

  // 7. by expiry
  if(I.by_expiry&&I.by_expiry.exp&&I.by_expiry.exp.length){ const E=I.by_expiry, j=argmax(E.net,v=>Math.abs(v));
    out.push(box('exp',
      'Net dealer gamma for each expiry date. Tall bars show where the hedging pressure sits; when a date passes, its gamma disappears and the levels on this page can move.',
      [`The largest net exposure is on ${E.exp[j]} (${money(E.net[j])} per 1%).`,
       `${E.net.filter(v=>v>=0).length} of ${E.net.length} expiries are net positive.`],
      [`The nearest expiry is ${E.exp[0]}; its ${money(E.net[0])} rolls off then.`]));
  }

  // 8. change in open interest
  if(D.prev){ const m=(arr,ks)=>{const o={}; ks.forEach((x,i)=>o[x]=arr[i]); return o;};
    const pcm=m(D.prev.oi.call,D.prev.strikes), ppm=m(D.prev.oi.put,D.prev.strikes), k=I.strikes;
    const dc=k.map((x,i)=>x in pcm? I.oi.call[i]-pcm[x]:null), dp=k.map((x,i)=>x in ppm? I.oi.put[i]-ppm[x]:null);
    const bc=argmax(dc), bp=argmax(dp), all=dc.map((v,i)=>[(v||0)+(dp[i]||0),i]).sort((a,b)=>a[0]-b[0])[0];
    out.push(box('chg',
      `How open interest at each strike changed since the previous snapshot (${D.prev.date}). Bars above zero mean positions were added; below zero, closed.`,
      [bc>=0&&dc[bc]>0?`The biggest call build was at ${px(k[bc])} (+${n0(dc[bc])} contracts).`:'',
       bp>=0&&dp[bp]>0?`The biggest put build was at ${px(k[bp])} (+${n0(dp[bp])}).`:'',
       all&&all[0]<0?`The largest net reduction was at ${px(k[all[1]])} (${n0(all[0])}).`:''],
      ['Fresh builds show where traders are positioning for the next sessions.']));
  }

  // place each dropdown at the foot of its card
  const cardOf={levels:document.getElementById('sum'), sentiment:document.getElementById('sentcard'),
    strike:document.getElementById('p_strike'), profile:document.getElementById('p_profile'), path:document.getElementById('p_path'),
    oi:document.getElementById('p_oi'), exp:document.getElementById('p_exp'), chg:document.getElementById('p_chg')};
  const note=D.note&&D.note.text?D.note:null;
  const esc=s=>String(s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
  out.forEach(b=>{ const el=cardOf[b.key]; const card=el&&(el.classList.contains('card')?el:el.closest('.card')); if(!card) return;
    const d=document.createElement('details'); d.className='exp';
    const ai=note&&note.section===b.key?`<div class="exp-ai"><h4>Claude’s read</h4><p>${esc(note.text)}</p></div>`:'';
    d.innerHTML=`<summary aria-label="What this shows" title="What this shows"><svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M9 18h6M10 21h4"/><path d="M12 3a6 6 0 0 0-3.6 10.8c.7.6 1.1 1.4 1.1 2.2h5c0-.8.4-1.6 1.1-2.2A6 6 0 0 0 12 3z"/></svg></summary><div class="exp-b">${ai}
      <h4>How to read it</h4><p>${b.how}</p>
      ${b.today.length?`<h4>What today’s data says</h4><ul>${b.today.map(t=>`<li>${t}</li>`).join('')}</ul>`:''}
      ${b.watch.length?`<h4>Why it matters / what to watch</h4><ul>${b.watch.map(t=>`<li>${t}</li>`).join('')}</ul>`:''}</div>`;
    const h=card.querySelector(':scope>h2'); if(h) h.after(d); else card.prepend(d); });   // at the top, so it is visible without scrolling
})();
// ---------- the Options flow (inside the dashboard's panel only) ----------
// Five questions answered top to bottom: did options drive the move, where does price sit, are options
// cheap, what are traders betting on, then the evidence (closed). Step 3 is filled by the panel, which
// owns the volatility history (it sends it in a message).
(function(){ if(!document.documentElement.classList.contains('embed')) return;
  const S=D.sentiment||{}, V=A||I, R=D.role||{};
  const E=s=>String(s==null?'':s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
  const ord=n=>{ n=Math.round(n); const t=n%100; return n+((t>=11&&t<=13)?'th':({1:'st',2:'nd',3:'rd'}[n%10]||'th')); };
  const mny=v=>v>=1e6?'$'+(v/1e6).toFixed(1)+'M':v>=1e3?'$'+Math.round(v/1e3)+'K':'$'+Math.round(v);
  const card=id=>{ const e=document.getElementById(id); return e&&(e.classList.contains('card')?e:e.closest('.card')); };
  const sum=card('sum'), strike=card('p_strike'), expc=card('p_exp'), foot=document.getElementById('foot'), howc=foot&&foot.closest('.card');
  if(!sum) return;
  ['chips','read'].forEach(id=>{ const e=document.getElementById(id); if(e) e.style.display='none'; });
  const BULB='<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M9 18h6M10 21h4"/><path d="M12 3a6 6 0 0 0-3.6 10.8c.7.6 1.1 1.4 1.1 2.2h5c0-.8.4-1.6 1.1-2.2A6 6 0 0 0 12 3z"/></svg>';
  const tip=(c,html)=>{ const d=document.createElement('details'); d.className='exp';
    d.innerHTML='<summary aria-label="What this shows" title="What this shows">'+BULB+'</summary><div class="exp-b"><p>'+html+'</p></div>';
    const h=c.querySelector(':scope>h2'); if(h) h.after(d); else c.prepend(d); };
  const mkCard=(id,num,q)=>{ const s=document.createElement('section'); s.className='card step'; s.id=id; s.setAttribute('aria-labelledby',id+'-h');
    s.innerHTML='<h2 class="q" id="'+id+'-h"><i>'+num+'</i><span>'+q+'</span><em class="sm"></em></h2>'; return s; };
  const flow=document.createElement('div'); flow.className='flow'; sum.parentNode.insertBefore(flow,sum);

  // 1. did options drive today's move: the verdict, with the mood gauge
  const h1=document.createElement('h2'); h1.className='q'; h1.id='st-verdict-h'; h1.innerHTML='<i>1</i><span>Did options drive today’s move?</span>';
  sum.prepend(h1); sum.classList.add('step','verdict'); sum.id='sum';
  const RN={'possible driver':'Driver','amplifier':'Amplifier','damper':'Damper','context':'Neutral'}[R.role]||'n/a';
  const HEAD={'possible driver':'Options may have helped drive today’s move.','amplifier':'Options probably made today’s move bigger.','damper':'Options hedging calmed today’s move.','context':'Options did not drive today’s move.'}[R.role]||'';
  const vd=document.createElement('div'); vd.className='vd';
  vd.innerHTML='<div class="vrow"><div><div class="vbig">'+RN+'</div><div class="vlab">Options’ role in the move</div></div><div class="scale" aria-label="Role scale">'
    +['Damper','Neutral','Amplifier','Driver'].map(n=>'<span'+(n===RN?' class="cur"':'')+'>'+n+'</span>').join('')+'</div></div>'
    +(HEAD?'<p class="say"><b>'+E(HEAD)+'</b></p>':'')+(R.signals&&R.signals.length?'<p class="note">Signals: '+E(R.signals.join('; '))+'.</p>':'');
  const sr=sum.querySelector('.sumright'); sr.insertBefore(vd,sr.firstChild); const kc=document.getElementById('kchips'); if(kc) kc.style.display='none';

  // 2. where does price sit now: the ladder, four levels, one sentence
  const st2=mkCard('st-where',2,'Where does price sit now?');
  const lh=sum.querySelector(':scope>h3'); if(lh) lh.remove();
  const lad=document.getElementById('ladder'), lkey=sum.querySelector('.lkey'), lcap=document.getElementById('lcap');
  const pct=v=>(v==null||!D.close)?'':'<em>'+((v/D.close-1)>=0?'+':'')+((v/D.close-1)*100).toFixed(1)+'%</em>';
  const fact=(l,v,x,c)=>v==null?'':'<div class="fact"><small>'+l+'</small><b'+(c?' style="color:var(--'+c+')"':'')+'>'+v+'</b>'+(x||'')+'</div>';
  const facts=document.createElement('div'); facts.className='facts';
  facts.innerHTML=fact('Dealer hedging',V.regime==null?null:(V.regime==='positive'?'Dampens moves':'Amplifies moves'),'',V.regime==='positive'?'up':'down')
    +fact('Floor (put wall)',V.put_wall==null?null:px(V.put_wall),pct(V.put_wall))+fact('Calm-down line (flip)',V.flip==null?null:px(V.flip),pct(V.flip))+fact('Ceiling (call wall)',V.call_wall==null?null:px(V.call_wall),pct(V.call_wall));
  st2.append(lad,lkey,facts,lcap);
  tip(st2,'Below the gamma flip, dealer hedging tends to push price further in the direction it is already moving. Above it, hedging tends to calm moves. The put wall often acts as a floor and the call wall as a ceiling. These are tendencies, not forecasts.');

  // 3. are options cheap or expensive: filled when the panel sends its data
  const st3=mkCard('st-pricing',3,'Are options cheap or expensive?'); st3.hidden=true;
  tip(st3,'Implied volatility is the yearly move that option prices assume. Realized volatility is how much price actually moved. Options costing far more than recent moves means traders expect, or are insuring against, a bigger move. The smile shows what puts and calls cost at each strike.');
  function smile(sm){ if(!sm||!sm.m||sm.m.length<5) return '';
    const W=340,H=170,l=14,rr=14,t=22,b=34, ms=sm.m, v=sm.iv, lo=Math.min(...v), hi=Math.max(...v), pd=(hi-lo)*.15||1;
    const x=m=>l+(m-ms[0])/(ms[ms.length-1]-ms[0])*(W-l-rr), y=q=>H-b-(q-(lo-pd))/(hi-lo+2*pd)*(H-t-b), f=q=>q.toFixed(1);
    const at=m=>{ for(let i=1;i<ms.length;i++) if(m<=ms[i]) return v[i-1]+(v[i]-v[i-1])*(m-ms[i-1])/(ms[i]-ms[i-1]); return v[v.length-1]; };
    const seg=(a,z)=>ms.map((m,i)=>[m,v[i]]).filter(([m])=>m>=a&&m<=z).map(([m,q],i)=>(i?'L':'M')+f(x(m))+' '+f(y(q))).join('');
    const mk=(m,lab,c)=>ms[0]<=m&&m<=ms[ms.length-1]?'<line x1="'+f(x(m))+'" x2="'+f(x(m))+'" y1="'+f(y(at(m)))+'" y2="'+(H-b)+'" stroke="var(--muted)" stroke-dasharray="3 3"/><circle cx="'+f(x(m))+'" cy="'+f(y(at(m)))+'" r="4.5" fill="'+c+'" stroke="var(--panel)" stroke-width="2"/><text class="pr-lb" x="'+f(x(m))+'" y="'+f(y(at(m))-10)+'" text-anchor="middle">'+lab+' '+at(m).toFixed(1)+'%</text>':'';
    return '<svg viewBox="0 0 '+W+' '+H+'" role="img" aria-label="Implied volatility by strike, puts on the left and calls on the right"><line x1="'+l+'" x2="'+(W-rr)+'" y1="'+(H-b)+'" y2="'+(H-b)+'" stroke="var(--line)"/>'
      +'<path d="'+seg(ms[0],100)+'" fill="none" stroke="var(--muted)" stroke-width="2"/><path d="'+seg(100,ms[ms.length-1])+'" fill="none" stroke="var(--gold)" stroke-width="2"/>'
      +mk(95,'Put','var(--muted)')+mk(105,'Call','var(--gold)')
      +'<text class="pr-ax" x="'+l+'" y="'+(H-16)+'">Puts: price falls</text><text class="pr-ax" x="'+(W-rr)+'" y="'+(H-16)+'" text-anchor="end">Calls: price rises</text><text class="pr-ax" x="'+((l+W-rr)/2)+'" y="'+(H-3)+'" text-anchor="middle">Strike vs today’s price (dots at 95% and 105%)</text></svg>'; }
  function pricing(msg){ const o=msg&&msg.opt; const old=st3.querySelector('.pr'); if(old) old.remove();
    if(!o||o.word==='n/a'||o.iv==null){ st3.hidden=true; send(); return; }
    const mx=Math.max(o.iv,o.rv||0)*1.15, bar=(l,q,c)=>'<div class="pr-vb"><span>'+l+'</span><i style="--w:'+(q/mx*100).toFixed(1)+'%;--c:'+c+'"></i><span>'+q+'%</span></div>';
    const sc={info:'blue',flag:'gold',calm:'muted'}[o.state]||'muted', sk=o.skew;
    const skx=sk==null?'':'<div class="pr-sub">Calls vs puts</div><span class="pr-chip" style="--c:var(--'+((o.skew_pct!=null&&(o.skew_pct>=80||o.skew_pct<=20))?'gold':'blue')+')">'+(sk>0?'Put':'Call')+' skew +'+Math.abs(sk).toFixed(1)+' pts'+(o.skew_pct!=null?', '+ord(o.skew_pct)+' percentile of stored sessions':'')+'</span>'+smile(o.smile)
      +'<p class="say">'+(sk>0?'<b>Downside puts cost more than upside calls at the same distance.</b> This is the usual pattern for stocks: protection costs extra.':'<b>Upside calls cost more than downside puts at the same distance.</b> Traders are paying extra for a rise.')+' The chip compares the 25-delta options; the dots mark strikes 5% either side of today’s price.</p>';
    const d=document.createElement('div'); d.className='pr';
    d.innerHTML='<span class="pr-chip" style="--c:var(--'+sc+')">'+E(o.chip)+'</span><div class="pr-sub">Priced for vs actually moved (yearly rate)</div>'+bar('Priced for (implied vol)',o.iv,'var(--blue)')+(o.rv!=null?bar('Actually moved (realized)',o.rv,'var(--muted)'):'')
      +'<p class="say"><b>Options price about ±'+o.ivm+'% by expiry, '+o.td+' trading days away.</b> '+(o.rvm!=null?'Over the last '+o.rv_n+' sessions it moved about ±'+o.rvm+'% over the same span. ':'')+'Both are one-standard-deviation estimates.</p>'+skx
      +(o.proxy?'<p class="note">Options on '+E(o.options_symbol||'a stand-in')+' are used as a stand-in for this asset.</p>':'');
    (st3.querySelector('.fbi')||st3).append(d); const hd=st3.querySelector('h2.q'); if(window.__smSet) window.__smSet(st3,o.word,{flag:'gold'}[o.state]||'blue');  let ex=st3.querySelector('.ex'); if(msg.demo&&!ex){ ex=document.createElement('span'); ex.className='ex'; ex.textContent='Example data'; hd.append(ex); }
    st3.hidden=false; send(); }

  // 4. what are traders betting on: the call/put split and the unusual-trades table
  const st4=mkCard('st-bets',4,'What are traders betting on?');
  const U=S.unusual||[], sumP=t=>U.filter(u=>u.type===t).reduce((a,u)=>a+(u.premium_usd||0),0), cp=sumP('call'), pp=sumP('put'), tot=cp+pp;
  const u0=U.slice().sort((a,b)=>(b.premium_usd||0)-(a.premium_usd||0))[0];
  if(tot>0){ const sp=document.createElement('div'); sp.innerHTML='<div class="split" aria-hidden="true"><div class="c" style="width:'+(cp/tot*100).toFixed(1)+'%"></div><div class="p" style="width:'+(pp/tot*100).toFixed(1)+'%"></div></div><div class="splitlab"><span style="color:var(--up)">Calls '+mny(cp)+'</span><span style="color:var(--down)">Puts '+mny(pp)+'</span></div>'; st4.append(sp); }
  const un=document.getElementById('unusual'); if(un) st4.append(un);
  const uc=document.getElementById('unuscard'); if(uc) uc.remove();
  if(U.length){ const p=document.createElement('p'); p.className='say';
    p.innerHTML=U.length+' unusual trade'+(U.length>1?'s':'')+'.'+(tot>0?' <b>More money went into '+(cp>=pp?'calls':'puts')+'</b>'+(u0?', led by the '+E(u0.expiry)+' '+px(u0.strike)+' '+E(u0.type)+'.':'.'):''); st4.append(p); }
  else { const p=document.createElement('p'); p.className='say'; p.textContent='No unusual trading today.'; st4.append(p); }
  tip(st4,'Contracts that traded at least twice their open interest today, which usually means new positions were opened. Premium is the money paid. Calls gain if price rises, puts if it falls. This shows what was bought, not what will happen.');

  // 5. the evidence, closed
  const st5=mkCard('st-evidence',5,'The evidence <small>(optional)</small>');
  const more=(title,sub,body)=>{ const d=document.createElement('details'); d.className='more';
    d.open=true;   // both open by default; their charts animate when step 5 opens
    d.innerHTML='<summary>'+title+'<span>'+sub+'</span></summary>'; const w=document.createElement('div'); w.className='in'; w.append(body); d.append(w);
    d.addEventListener('toggle',()=>{ if(!d.open||d.closest('.fold:not(.open)')) return; requestAnimationFrame(()=>{ d.querySelectorAll('.js-plotly-plot').forEach(gd=>{ try{ Plotly.Plots.resize(gd); }catch(e){} }); if(window.__ptPlay) window.__ptPlay(d); }); });
    st5.append(d); };
  if(strike) more('Gamma by strike','where the walls come from',strike);
  if(expc) more('Exposure by expiry','which dates hold the most',expc);
  if(howc){ const hd=howc.querySelector('details'), hb=document.createElement('div');
    if(hd) [...hd.children].filter(c=>c.tagName!=='SUMMARY').forEach(c=>hb.append(c)); if(foot) hb.append(foot); howc.remove();
    const d=document.createElement('details'); d.className='exp'; d.innerHTML='<summary aria-label="How to read this page, and its limits" title="How to read this page, and its limits">'+BULB+'</summary><div class="exp-b how"></div>';
    d.querySelector('.exp-b').append(hb); const h=st5.querySelector(':scope>h2'); h.after(d); }

  flow.append(sum,st2,st3,st4,st5);
  // steps 2 to 5 fold: the question stays, the answer opens under it
  const sm=(c,t,col)=>{ const e=c.querySelector('h2.q .sm'); if(e){ e.textContent=t||''; e.style.setProperty('--c','var(--'+(col||'blue')+')'); } };
  sm(st2,V.regime==null?'':(V.regime==='positive'?'Dampens moves':'Amplifies moves'),V.regime==='positive'?'up':'down'); sm(st4,tot>0?('More into '+(cp>=pp?'calls':'puts')):(U.length?'':'Quiet'),cp>=pp?'up':'down'); window.__smSet=sm;
  const folds=[st2,st3,st4,st5];
  const setOpen=(c,on)=>{ c.classList.remove('settled'); c.classList.toggle('open',on); const h=c.querySelector(':scope>h2.q'); h.setAttribute('aria-expanded',String(on));
    if(on) requestAnimationFrame(()=>{ window.dispatchEvent(new Event('resize')); c.querySelectorAll('.js-plotly-plot').forEach(gd=>{ try{ Plotly.Plots.resize(gd); }catch(e){} }); if(window.__ptPlay) window.__ptPlay(c); send(); }); else requestAnimationFrame(send); };
  folds.forEach(c=>{ c.classList.add('fold'); const h=c.querySelector(':scope>h2.q'), body=document.createElement('div'), inner=document.createElement('div'); body.className='fb'; inner.className='fbi';
    [...c.children].filter(x=>x!==h&&!(x.matches&&x.matches('details.exp'))).forEach(x=>inner.append(x)); body.append(inner); c.append(body);
    // the box grows open like a headline card; once settled, its content may overflow (hover labels)
    body.addEventListener('transitionend',e=>{ if(e.target===body&&c.classList.contains('open')) c.classList.add('settled'); });
    h.tabIndex=0; h.setAttribute('role','button'); h.setAttribute('aria-expanded','false');
    const tg=()=>{ const on=!c.classList.contains('open'); setOpen(c,on);
      // opened: centre that step; closed: centre the whole page, title to step 5
      // the box is still animating, so aim for where things will be once it has finished
      if(parent!==window) requestAnimationFrame(()=>requestAnimationFrame(()=>{ const a=(on?c:(document.getElementById('title')||sum)).getBoundingClientRect(), z=(on?c:st5).getBoundingClientRect();
        const now=body.offsetHeight, grow=on?inner.scrollHeight-(parseFloat(getComputedStyle(inner).paddingTop)||0)+12-now:-now;
        try{ parent.postMessage({type:'pt-center',y:a.top+scrollY,h:z.bottom-a.top+grow,doc:document.documentElement.scrollHeight+grow,close:!on},'*'); }catch(x){} })); if(parent!==window) try{ parent.postMessage({type:'pt-sfx',k:on?'section':'sectionClose'},'*'); }catch(x){} };
    h.addEventListener('click',tg); h.addEventListener('keydown',e=>{ if(e.key==='Enter'||e.key===' '){ e.preventDefault(); tg(); } }); });
  addEventListener('message',e=>{ if(e.source===parent&&e.data&&e.data.type==='pt-open'){ const c=document.getElementById(e.data.id); if(c&&c.classList.contains('fold')&&!c.classList.contains('open')) setOpen(c,true); } });
  // a lightbulb opens with the bulb flickering on with a warm glow while its explanation eases open and fades in
  // through a brief amber wash that settles to its normal colour; closing eases it shut. Reduced motion: instant
  if(!matchMedia('(prefers-reduced-motion:reduce)').matches&&'animate' in Element.prototype)
  document.addEventListener('click',e=>{ const sm=e.target.closest&&e.target.closest('details.exp>summary'); if(!sm) return;
    const d=sm.parentNode, b=d.querySelector(':scope>.exp-b'); if(!b) return; e.preventDefault(); if(d.dataset.busy) return; d.dataset.busy='1';
    const E='cubic-bezier(.3,.7,.2,1)', EI='cubic-bezier(.5,0,.75,0)', AM='rgba(217,162,27,';
    if(!d.open){ d.open=true; const H=d.offsetHeight, mb=getComputedStyle(d).marginBottom; d.style.overflow='hidden';
      sm.animate([{color:'var(--muted)'},{color:'#d9a21b',offset:.15},{color:'var(--muted)',offset:.3},{color:'#d9a21b',offset:.45},{color:'#d9a21b'}],{duration:420});
      sm.animate([{boxShadow:'0 0 0 0 '+AM+'0)'},{boxShadow:'0 0 18px 4px '+AM+'.45)',offset:.5},{boxShadow:'0 0 0 0 '+AM+'0)'}],{duration:900});
      b.animate([{opacity:0,background:AM+'.22)',borderColor:'#d9a21b'},{opacity:1,background:AM+'.16)',borderColor:'#d9a21b',offset:.35},{opacity:1}],{duration:1100,delay:180,easing:'ease-out',fill:'backwards'});
      d.animate([{height:'0px',marginBottom:'0px'},{height:H+'px',marginBottom:mb}],{duration:420,easing:E}).finished.then(()=>{ d.style.overflow=''; delete d.dataset.busy; },()=>{ d.style.overflow=''; delete d.dataset.busy; }); }
    else { const H=d.offsetHeight, mb=getComputedStyle(d).marginBottom; d.style.overflow='hidden';
      b.animate([{opacity:1},{opacity:0}],{duration:200,fill:'forwards'});
      const a=d.animate([{height:H+'px',marginBottom:mb},{height:'0px',marginBottom:'0px'}],{duration:320,easing:EI,fill:'forwards'});
      const fin=()=>{ d.open=false; d.style.overflow=''; d.getAnimations().forEach(x=>x.cancel()); b.getAnimations().forEach(x=>x.cancel()); delete d.dataset.busy; };
      a.finished.then(fin,fin); } });
  // mechanical click when a section or a lightbulb panel opens or closes (the dashboard plays the sound)
  addEventListener('toggle',e=>{ const d=e.target; if(!d||!d.matches||!d.matches('details.more,details.exp')||parent===window||d.closest('.fold:not(.open)')) return;
    try{ parent.postMessage({type:'pt-sfx',k:d.open?'section':'sectionClose'},'*'); }catch(x){} },true);
  window.dispatchEvent(new Event('resize'));   // redraw the ladder at its new width
  // step 3 data comes from the dashboard panel
  const send=()=>{ if(parent===window) return; const r=st3.hidden?-1:st3.getBoundingClientRect().top+scrollY; try{ parent.postMessage({type:'pt-anchors',opt:r},'*'); }catch(e){} };
  window.__ptSendAnchors=send;
  if(parent!==window){ addEventListener('message',e=>{ if(e.source===parent&&e.data&&e.data.type==='pt-gates') pricing(e.data); });
    try{ parent.postMessage({type:'pt-need-gates'},'*'); }catch(e){} }
})();
// ---------- entrance (inside the dashboard's panel) ----------
// Each section fades in while rising 16px, in page order, 90 ms apart; sections further down do
// the same as they scroll into view. The mood gauge's needle shows with the card, resting at
// the far left, then swings to the reading; the matching segment and mood word light up.
(function(){ const de=document.documentElement; if(!de.classList.contains('rv')) return;
  const EASE='cubic-bezier(.2,.7,.2,1)', gauge=document.getElementById('gauge');
  function needle(show,wait){ const delay=show+wait; const n=document.getElementById('gneedle'), arcEl=document.getElementById('garc'), mw=document.getElementById('moodword');
    if(!n){ if(mw) mw.animate([{opacity:0},{opacity:1}],{duration:400,delay,fill:'forwards'}); return; }
    // the needle shows with the card, resting at the far left, then swings to the reading
    n.style.transformBox='view-box'; n.style.transformOrigin='100px 105px'; n.style.visibility='visible';
    n.animate([{transform:`rotate(-${n.dataset.turn}deg)`},{transform:'rotate(0deg)'}],
      {duration:700,delay,easing:'cubic-bezier(.3,1.35,.5,1)',fill:'both'});
    // the mood word and its segment light up as the needle nears the reading, not after it settles
    if(arcEl) arcEl.animate([{opacity:.35},{opacity:1}],{duration:300,delay:delay+250,fill:'both'});
    if(mw) mw.animate([{opacity:0,translate:'0 6px'},{opacity:1,translate:'0 0'}],{duration:350,delay:delay+200,easing:EASE,fill:'both'}); }
  // charts: bars and lines grow up from zero (axes held still), the candles wipe in left to right,
  // and the ladder's move arrow draws from the previous close to the close
  const STILL=['p_smile','p_term','p_profile'];   // the sentiment charts and the gamma profile just appear with their card
  const plots=[...document.querySelectorAll('.js-plotly-plot')].filter(gd=>!STILL.includes(gd.id)).map(gd=>{
    if(gd.data.some(t=>t.type==='candlestick')) return {gd,kind:'wipe'};
    try{ const yr=gd._fullLayout.yaxis.range.slice(), orig=gd.data.map(t=>t.y?Array.from(t.y):null);
      Plotly.relayout(gd,{'yaxis.range':yr,'yaxis.autorange':false});
      const idx=orig.map((y,i)=>y?i:-1).filter(i=>i>=0);
      Plotly.restyle(gd,{y:idx.map(i=>orig[i].map(()=>0))},idx);
      return {gd,kind:'grow',orig,idx}; }catch(e){ return null; } }).filter(Boolean);
  const shut=x=>!!x.closest('details.more:not([open]),.fold:not(.open)');   // inside a closed evidence section
  let swung=false;
  function play(el,delay){
    plots.filter(p=>el.contains(p.gd)&&!p.done&&!shut(p.gd)).forEach(p=>{ p.done=true;
      if(p.kind==='wipe'){ p.gd.animate([{clipPath:'inset(0 100% 0 0)'},{clipPath:'inset(0 0 0 0)'}],{duration:1100,delay:delay+250,easing:EASE,fill:'backwards'}); return; }
      setTimeout(()=>{ try{ Plotly.animate(p.gd,{data:p.idx.map(i=>({y:p.orig[i]})),traces:p.idx},
        {transition:{duration:900,easing:'cubic-out'},frame:{duration:900,redraw:false},mode:'immediate'}); }catch(e){ Plotly.restyle(p.gd,{y:p.idx.map(i=>p.orig[i])},p.idx); } },delay+300); });
    // the priced-for and actually-moved bars grow from empty to their lengths, one after the other
    el.querySelectorAll('.pr-vb i').forEach((b,i)=>{ if(b.dataset.done||shut(b)) return; b.dataset.done='1';
      try{ b.animate([{'--g':0},{'--g':1}],{duration:900,delay:delay+200+i*140,easing:EASE,fill:'backwards'}); }catch(e){} });
    // the calls/puts split starts even (50/50) and slides to the real shares
    el.querySelectorAll('.split').forEach(sp=>{ if(sp.dataset.done||shut(sp)) return; sp.dataset.done='1';
      [...sp.children].forEach(x=>{ try{ x.animate([{width:'50%'},{width:x.style.width}],{duration:1000,delay:delay+350,easing:EASE,fill:'backwards'}); }catch(e){} }); });
    const mv=el.querySelector('.lad-mv'), cl=el.querySelector('.lad-cl');
    if(gauge&&el.contains(gauge)&&!swung&&!shut(gauge)){ swung=true; needle(delay,80); }
    if(mv&&(mv.dataset.done||shut(mv))) return; if(mv) mv.dataset.done='1';
    // the move arrow grows from the previous close to the close, its head riding the tip; the close dot lands as it arrives
    if(mv){ mv.ownerSVGElement.dataset.played='1'; const x1=mv.x1.baseVal.value, xe=mv.x2.baseVal.value, t0=performance.now()+delay+250, dur=850;
      mv.setAttribute('x2',x1); mv.style.visibility='hidden';
      const grow=now=>{ if(!mv.isConnected) return; const t=Math.min(1,Math.max(0,(now-t0)/dur)), e=1-Math.pow(1-t,3);
        if(t>0){ mv.style.visibility=''; mv.setAttribute('x2',x1+(xe-x1)*Math.max(e,.02)); } if(t<1) requestAnimationFrame(grow); else mv.setAttribute('x2',xe); };
      requestAnimationFrame(grow); }
    if(cl){ cl.style.transformBox='fill-box'; cl.style.transformOrigin='center';
      cl.animate([{opacity:0,transform:'scale(.4)'},{opacity:1,transform:'none'}],{duration:320,delay:delay+(mv?250+760:450),easing:'cubic-bezier(.3,1.5,.5,1)',fill:'backwards'}); } }
  const els=[...document.querySelectorAll('main>*:not(#full),#full>*')].filter(e=>getComputedStyle(e).display!=='none')
    .filter(e=>!(de.classList.contains('ld')&&e.matches('#title,#subtitle,.flow,#ld')));   // the loader reveals these
  const order=(a,b)=>a.compareDocumentPosition(b)&Node.DOCUMENT_POSITION_FOLLOWING?-1:1;
  let base=120;
  const io=new IntersectionObserver(entries=>{ let i=0;
    entries.filter(e=>e.isIntersecting).map(e=>e.target).sort(order).forEach(el=>{ io.unobserve(el); const d=base+(i++)*90;
      el.classList.add('rv-done'); el.animate([{opacity:0,translate:'0 16px'},{opacity:1,translate:'0 0'}],{duration:720,delay:d,easing:EASE,fill:'backwards'});
      play(el,d); });
    base=0; },{rootMargin:'0px 0px -6% 0px',threshold:0.12});
  els.forEach(e=>io.observe(e));
  window.__ptPlay=el=>play(el,0);   // an evidence section opened: animate its charts the first time
})();
// inside the dashboard: tell the panel how tall the page is, so it can show it without a second scrollbar
if(document.documentElement.classList.contains('embed') && parent!==window){
  const send=()=>{ parent.postMessage({type:'pt-embed-height',h:document.documentElement.scrollHeight},'*'); if(window.__ptSendAnchors) window.__ptSendAnchors(); };
  addEventListener('load',send); if(window.ResizeObserver) new ResizeObserver(send).observe(document.body); send(); }
</script><script type="text/x-pt">
// Squircle corners. Chrome and Edge draw them natively (corner-shape, see the CSS); other browsers
// (Safari, Firefox) get the same shape drawn here: an SVG of the box's own fill and border as its
// background, clipped to the shape, redrawn when the box resizes, changes class or the theme changes.
(function(SEL,SHADOW){ if(window.CSS&&CSS.supports&&CSS.supports('corner-shape','squircle')) return;
 if(!('ResizeObserver' in window)) return;
 const F=1.75, PW=0.5, K=12, seen=new WeakSet(), q=new Set(); let raf=0;
 const st=document.createElement('style');
 st.textContent='.sqf{background-color:transparent!important;background-image:var(--sqbg)!important;background-size:100% 100%!important;background-repeat:no-repeat!important;background-origin:border-box!important;border-color:transparent!important;border-radius:0!important}.sqf.sqc{clip-path:var(--sqclip)}.sqf.sqs{box-shadow:none!important}';
 document.head.append(st);
 const cs_=i=>Math.pow(Math.cos(i/K*Math.PI/2),PW), sn_=i=>Math.pow(Math.sin(i/K*Math.PI/2),PW);
 const pth=(w,h,r)=>{ const P=[]; let e=r[0];
   for(let i=0;i<=K;i++) P.push([e-e*cs_(i),e-e*sn_(i)]);
   e=r[1]; for(let i=K;i>=0;i--) P.push([w-e+e*cs_(i),e-e*sn_(i)]);
   e=r[2]; for(let i=0;i<=K;i++) P.push([w-e+e*cs_(i),h-e+e*sn_(i)]);
   e=r[3]; for(let i=K;i>=0;i--) P.push([e-e*cs_(i),h-e+e*sn_(i)]);
   return 'M'+P.map(p=>p[0].toFixed(2)+' '+p[1].toFixed(2)).join('L')+'Z'; };
 const key=el=>el.className.split(' ').filter(c=>c&&c.indexOf('sq')!==0).join(' ');
 function paint(el){ const w=el.offsetWidth, h=el.offsetHeight; if(!w||!h) return;
   const tr=el.style.transition; el.style.transition='none'; el.classList.remove('sqf');
   const cs=getComputedStyle(el), rad=['TopLeft','TopRight','BottomRight','BottomLeft'].map(k=>Math.min((parseFloat(cs['border'+k+'Radius'])||0)*F,w/2,h/2));
   const bg=cs.backgroundColor, tw=parseFloat(cs.borderTopWidth)||0, tc=cs.borderTopColor, lw=parseFloat(cs.borderLeftWidth)||0, lc=cs.borderLeftColor, sh=cs.boxShadow;
   const d=pth(w,h,rad);
   let s='<svg xmlns="http://www.w3.org/2000/svg" width="'+w+'" height="'+h+'" viewBox="0 0 '+w+' '+h+'"><defs><clipPath id="c"><path d="'+d+'"/></clipPath></defs><path d="'+d+'" fill="'+bg+'"/>';
   if(lw>tw+0.5) s+='<rect width="'+lw+'" height="'+h+'" fill="'+lc+'" clip-path="url(#c)"/>';
   if(tw>0) s+='<path d="'+pth(w-tw,h-tw,rad.map(x=>Math.max(0,x-tw/2)))+'" transform="translate('+(tw/2)+' '+(tw/2)+')" fill="none" stroke="'+tc+'" stroke-width="'+tw+'"/>';
   el.style.setProperty('--sqbg','url("data:image/svg+xml,'+encodeURIComponent(s+'</svg>')+'")');
   let ds=null; for(const k in SHADOW) if(el.matches(k)) ds=SHADOW[k];
   if(sh==='none'||!ds){ el.style.setProperty('--sqclip',"path('"+d+"')"); el.classList.add('sqc'); }
   if(sh!=='none'&&ds){ el.classList.add('sqs'); el.style.filter=ds; }
   el.classList.add('sqf'); el.__sqk=key(el); void el.offsetWidth; el.style.transition=tr; }
 const kick=()=>{ if(!raf) raf=requestAnimationFrame(()=>{ raf=0; const a=[...q]; q.clear(); a.forEach(el=>{ if(el.isConnected) paint(el); }); }); };
 const ro=new ResizeObserver(es=>{ es.forEach(e=>q.add(e.target)); kick(); });
 const cmo=new MutationObserver(ms=>{ ms.forEach(m=>{ if(key(m.target)!==m.target.__sqk) q.add(m.target); }); kick(); });
 let sc=0; const scan=()=>{ sc=0; document.querySelectorAll(SEL).forEach(el=>{ if(seen.has(el)) return; seen.add(el); ro.observe(el); cmo.observe(el,{attributes:true,attributeFilter:['class']}); q.add(el); }); kick(); };
 new MutationObserver(()=>{ if(!sc) sc=requestAnimationFrame(scan); }).observe(document.documentElement,{childList:true,subtree:true});
 const all=()=>{ document.querySelectorAll(SEL).forEach(el=>q.add(el)); kick(); };
 new MutationObserver(all).observe(document.documentElement,{attributes:true,attributeFilter:['data-theme']});
 try{ matchMedia('(prefers-color-scheme: dark)').addEventListener('change',all); }catch(e){}
 scan(); })('.step,details.more,.unus,details.exp[open]>.exp-b',{});
</script><script>
// Plotly loads without holding up the page; the page's own scripts run once it has arrived.
// Inside the dashboard's panel a loader shows meanwhile: the five section numbers, each with a
// ring that fills as its section loads (step 3 waits for the panel's data). When all five are in,
// the numbers glide onto the real cards, each card grows out of its number as a square and
// unfolds to full width, then step 1 opens to show its answer.
(function(){ const de=document.documentElement, PL='https://cdn.jsdelivr.net/npm/plotly.js-dist-min@2.35.2/plotly.min.js';
  const run=()=>document.querySelectorAll('script[type="text/x-pt"]').forEach(x=>{ const n=document.createElement('script'); n.textContent=x.textContent; x.replaceWith(n); });
  const load=f=>{ const x=document.createElement('script'); x.src=PL; let once=0; x.onload=x.onerror=()=>{ if(!once++) f(); }; document.head.append(x); };
  if(!de.classList.contains('ld')){ load(run); return; }
  const main=document.querySelector('main'), T0=performance.now(), SOFT='cubic-bezier(.2,.8,.2,1)', E='cubic-bezier(.6,0,.2,1)';
  const ld=document.getElementById('ld'); if(!ld){ load(run); return; }
  const L=[...ld.children], NS=L.map(l=>+l.dataset.n);
  const P=L.map(()=>0), ok=L.map(()=>0), fin=L.map(()=>0); let raf=0, ended=0;
  const tick=now=>{ const t=(now-T0)/1000; let all=1;
    L.forEach((l,i)=>{ const goal=ok[i]?1:.86*(1-Math.exp(-Math.max(0,t-.6-i*.12)/.8)); P[i]+=(goal-P[i])*(ok[i]?.2:.1); if(ok[i]&&P[i]>.99) P[i]=1;
      l.querySelector('.ldr .f').style.strokeDashoffset=String(100-P[i]*100);
      if(P[i]===1&&!fin[i]){ fin[i]=1; l.querySelector('.ldr').animate([{opacity:1},{opacity:0}],{duration:300,delay:150,fill:'forwards'}); l.querySelector('h2.q>i').animate([{transform:'scale(1)'},{transform:'scale(1.15)'},{transform:'scale(1)'}],{duration:300}); }
      if(P[i]<1) all=0; });
    if(all){ if(!ended){ ended=1; setTimeout(handoff,700); } } else raf=requestAnimationFrame(tick); };   // the title may still be typing
  raf=requestAnimationFrame(tick);
  const mark=n=>{ const i=NS.indexOf(n); if(i>=0) setTimeout(()=>{ ok[i]=1; },Math.max(0,1000+i*170-(performance.now()-T0))); };
  load(()=>{ run(); [1,2,4,5].forEach(mark);
    if(parent===window) mark(3);
    else { addEventListener('message',e=>{ if(e.source===parent&&e.data&&e.data.type==='pt-gates') mark(3); }); setTimeout(()=>mark(3),3000); } });
  function plain(){ ld.remove(); de.classList.remove('ld'); [...main.children].forEach(x=>x.classList.add('rv-done')); }
  function handoff(){ cancelAnimationFrame(raf);
    const flow=document.querySelector('main>.flow:not(#ld)'), sum=document.getElementById('sum');
    if(!flow||!sum||!sum.querySelector(':scope>h2.q')){ plain(); return; }
    // step 1 closes to its question while the cards unfold
    const cs=getComputedStyle(sum), hq=sum.querySelector(':scope>h2.q'), px=v=>parseFloat(v)||0;
    const CH=hq.offsetHeight+px(cs.paddingTop)+px(cs.paddingBottom)+px(cs.borderTopWidth)+px(cs.borderBottomWidth);
    sum.style.height=CH+'px'; sum.classList.add('shut');
    const cards=[...flow.children];
    { ld.remove(); de.classList.remove('ld');
      const fadeUp=(el,d)=>el.animate([{opacity:0,transform:'translateY(8px)'},{opacity:1,transform:'none'}],{duration:420,delay:d,easing:SOFT,fill:'backwards'});
      flow.classList.add('rv-done');
      const vis=cards.filter(c=>!c.hidden&&c.querySelector(':scope>h2.q'));
      // one square size for every card: the largest that stays inside each card around its number
      const SQ=Math.round(Math.min(...vis.map(c=>{ const q=c.querySelector(':scope>h2.q>i').getBoundingClientRect(), r=c.getBoundingClientRect(); return Math.min(2*(q.left+q.width/2-r.left),c.offsetHeight); })));
      vis.forEach((c,k)=>{ const d=120+k*90, U=d+420, q=c.querySelector(':scope>h2.q'), n=q.querySelector('i'), W=c.offsetWidth, H=c.offsetHeight;
        const cr=c.getBoundingClientRect(), nr=n.getBoundingClientRect(), hr=q.getBoundingClientRect(), cc=getComputedStyle(c);
        // a square centred on the number (which never moves), small enough to stay inside the card; it then grows to the full card
        const cx=nr.left+nr.width/2-cr.left, cy=nr.top+nr.height/2-cr.top, S=SQ, x0=cx-S/2-1, y0=cy-S/2-1;
        const sp=document.createElement('span'); sp.className='ld-shape'; sp.style.borderRadius=cc.borderRadius; const cs2=cc.getPropertyValue('corner-shape'); if(cs2) sp.style.setProperty('corner-shape',cs2);
        c.prepend(sp); c.classList.add('unf');
        sp.animate([{opacity:0,transform:'scale(.85)'},{opacity:1,transform:'none'}],{duration:300,delay:d,easing:SOFT,fill:'backwards'});
        sp.animate([{left:x0+'px',top:y0+'px',width:S+'px',height:S+'px'},{left:'-1px',top:'-1px',width:W+'px',height:H+'px'}],{duration:620,delay:U,easing:E,fill:'backwards'});
        const vr=cr.left+cx+S/2-hr.left;   // the square's right edge, in the question line's own coordinates
        q.animate([{clipPath:'inset(-4px '+Math.max(0,q.offsetWidth-vr)+'px -4px -20px)'},{clipPath:'inset(-4px 0px -4px -20px)'}],{duration:620,delay:U,easing:E,fill:'both'})
          .onfinish=e=>{ e.target.cancel(); sp.remove(); c.classList.remove('unf'); };
        // the question, chips and lightbulb fade in where they sit (no slide: moving the lightbulb's box would
        // throw the bulb to the bottom of the card while it animates)
        const fadeIn=(el,dl)=>el.animate([{opacity:0},{opacity:1}],{duration:380,delay:dl,easing:SOFT,fill:'backwards'});
        [...q.children].filter(x=>x!==n).forEach((x,j)=>fadeIn(x,d+560+j*40));
        c.querySelectorAll(':scope>details.exp').forEach(x=>fadeIn(x,U+560)); });
      // then step 1 opens to its answer, and its gauge needle swings
      setTimeout(()=>{ sum.style.height=''; sum.classList.remove('shut'); const fh=sum.offsetHeight; sum.style.overflow='hidden';
        sum.animate([{height:CH+'px'},{height:fh+'px'}],{duration:520,easing:'cubic-bezier(.3,.7,.2,1)'}).onfinish=()=>{ sum.style.overflow=''; };
        [...sum.children].filter(x=>x!==hq&&!x.matches('details.exp')).forEach(x=>x.animate([{opacity:0},{opacity:1}],{duration:420,delay:120,fill:'backwards'}));
        if(window.__ptPlay) window.__ptPlay(sum); },120+(vis.length-1)*90+420+620+150); } }
})();
</script>
</body></html>
"""

def write_page(site: Path, date: pd.Timestamp, payload: dict) -> Path:
    out = site / str(date.date()) / f"{payload['ticker']}.html"
    out.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(clean(payload), separators=(",", ":"), allow_nan=False).replace("</", "<\\/")
    h1 = payload["ticker"] + (f" (options: {payload.get('options')})" if payload.get("proxy") else "") + " — gamma exposure"
    sub = f"{payload.get('date_long', '')} · chains: {payload.get('source', '')}"
    # the loading skeleton carries the same chips as the real cards, so it wraps the same way
    reg = ((payload.get("after") or payload.get("into")) or {}).get("regime")
    sm2 = "" if reg is None else ("Dampens moves" if reg == "positive" else "Amplifies moves")
    un = (payload.get("sentiment") or {}).get("unusual") or []
    prem = lambda t: sum((u.get("premium_usd") or 0) for u in un if u.get("type") == t)
    cp, pp = prem("call"), prem("put")
    sm4 = ("More into calls" if cp >= pp else "More into puts") if cp + pp > 0 else ("" if un else "Quiet")
    out.write_text(PAGE.replace("__TITLE__", f"{payload['ticker']} GEX · {date.date()}")
                   .replace("__H1__", html.escape(h1)).replace("__SUB__", html.escape(sub))
                   .replace("__SM2__", sm2).replace("__SM4__", sm4)
                   .replace("__DATA__", data))
    (out.parent / f"{payload['ticker']}.json").write_text(
        json.dumps(clean({**{k: payload[k] for k in ("ticker", "options", "date", "into")},
                          "sentiment": {k: v for k, v in (payload.get("sentiment") or {}).items()
                                        if k not in ("smile", "unusual")}}),
                   separators=(",", ":")))
    return out


def prune(site: Path, keep: int = KEEP_DAYS) -> None:
    import shutil
    days = sorted([p for p in site.iterdir() if p.is_dir() and re.match(r"\d{4}-\d{2}-\d{2}$", p.name)])
    for p in days[:-keep]:
        shutil.rmtree(p)


# ================================================================ inputs ===
def load_watch() -> list[dict]:
    import csv
    with open(HERE / "watchlist.csv", newline="") as f:
        rows = [r for r in csv.DictReader(f) if r.get("ticker", "").strip()]
    return [r for r in rows if (r.get("options") or "").strip()]


def intraday(symbols: list[str]) -> dict[str, pd.DataFrame]:
    import yfinance as yf
    out = {}
    for i in range(2):
        try:
            raw = yf.download(symbols, period="5d", interval="5m", prepost=True,
                              progress=False, threads=True, timeout=30, auto_adjust=False)
            break
        except Exception as e:
            log(f"intraday download problem: {e}")
            raw = None
            time.sleep(10)
    if raw is None or raw.empty:
        return out
    idx = pd.DatetimeIndex(raw.index)
    idx = (idx.tz_localize("UTC") if idx.tz is None else idx).tz_convert(NY).tz_localize(None)
    raw.index = idx
    for s in symbols:
        try:
            df = raw.xs(s, axis=1, level=1) if isinstance(raw.columns, pd.MultiIndex) else raw
            df = df[["Open", "High", "Low", "Close"]].dropna()
            if len(df):
                out[s] = df
        except Exception:
            continue
    return out


def demo_chain(spot: float, seed: int, move: float = 0.0) -> pd.DataFrame:
    """Simulated chain for previews; a big fall adds put demand and implied vol."""
    rng = np.random.default_rng(seed)
    fear = max(min(-move / 5, 1.5), -0.6)
    rows = []
    today = pd.Timestamp(datetime.now(NY).date())
    exps = [today + pd.Timedelta(days=d) for d in (0, 1, 2, 3, 4, 7, 14, 21, 30, 45, 60, 91, 182, 365)]
    step = 10 ** math.floor(math.log10(spot)) / (2 if spot / 10 ** math.floor(math.log10(spot)) < 3 else 1) / 10
    strikes = np.round(np.arange(spot * 0.6, spot * 1.4, step) / step) * step
    for e in exps:
        dte = max((e - today).days, 1)
        for k in strikes:
            mny = k / spot - 1
            base = 4000 * math.exp(-(mny / 0.08) ** 2) / math.sqrt(dte / 7 + 0.4)
            for cp in "CP":
                tilt = (1.6 if (cp == "C" and mny > 0.02) else 1.0) * (1.9 if (cp == "P" and mny < -0.03) else 1.0)
                vtilt = (1 + 0.6 * fear) if cp == "P" else (1 - 0.3 * fear)
                oi = max(int(base * tilt * rng.uniform(0.3, 1.7)), 0)
                iv = 0.35 + 0.08 * fear + 0.6 * mny ** 2 * 10 - (0.2 + 0.1 * fear) * mny + rng.normal(0, 0.01)
                intrinsic = max(spot - k, 0) if cp == "C" else max(k - spot, 0)
                tv = spot * max(iv, 0.05) * math.sqrt(dte / 365) * 0.4 * math.exp(-(mny / 0.15) ** 2)
                vol = int(oi * rng.uniform(0, 0.6) * max(vtilt, 0.2)) if rng.random() > 0.01 else int(oi * 4 + 500)
                rows.append({"exp": e, "cp": cp, "strike": float(k), "oi": oi,
                             "vol": vol, "iv": max(iv, 0.05),
                             "bid": intrinsic + tv * 0.97, "ask": intrinsic + tv * 1.03})
    return pd.DataFrame(rows)


def demo_path(t: pd.Timestamp, prev: float, move: float, seed: int) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    times = pd.date_range(t + pd.Timedelta(hours=4), t + pd.Timedelta(hours=19, minutes=55), freq="5min")
    n = len(times)
    drift = np.interp(np.arange(n), [0, 66, 144, n - 1], [0, move * 0.15, move, move * 1.05]) / 100
    lvl = prev * (1 + drift + np.cumsum(rng.normal(0, 0.0012, n)))
    o = np.r_[prev, lvl[:-1]]
    return pd.DataFrame({"Open": o, "High": np.maximum(o, lvl) * 1.001,
                         "Low": np.minimum(o, lvl) * 0.999, "Close": lvl}, index=times)


# ================================================================== main ===
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--date", help="session YYYY-MM-DD (default: data/latest.json's)")
    ap.add_argument("--site", default=str(HERE / "site"), help="GitHub Pages folder to write into")
    ap.add_argument("--data-dir", default=str(HERE / "data"))
    ap.add_argument("--demo", action="store_true", help="simulated chains and prices (no network)")
    ap.add_argument("--only", help="comma-separated watchlist tickers (testing)")
    ap.add_argument("--analysis-dir", default=str(HERE / "analysis"),
                    help="where the digest saves analysis/<date>.json (its options_notes go into the pages)")
    args = ap.parse_args()

    data_dir, site = Path(args.data_dir), Path(args.site)
    site.mkdir(parents=True, exist_ok=True)
    latest = json.loads((data_dir / "latest.json").read_text())
    date = args.date or latest["session_date"]
    t = pd.Timestamp(date)
    day_file = data_dir / f"{date}.json"
    day = json.loads(day_file.read_text()) if day_file.exists() else latest
    if day.get("session_date") != date:
        sys.exit(f"no data file for {date}")
    assets = {a["ticker"]: a for a in day["assets"]}
    # Claude's one combined options note per mover, written by the daily digest (optional)
    notes = {}
    try:
        notes = json.loads((Path(args.analysis_dir) / f"{date}.json").read_text()).get("options_notes") or {}
    except Exception:
        pass
    r = 0.04
    for sid in ("DGS2",):
        try:
            r = float(day["fred"][sid]["value"]) / 100
        except Exception:
            pass

    watch = load_watch()
    if args.only:
        keep = set(args.only.split(","))
        watch = [w for w in watch if w["ticker"] in keep]
    syms = [w["options"].strip() for w in watch]
    bars = {} if args.demo else intraday(syms)

    repo = os.environ.get("GITHUB_REPOSITORY", "ansel-lau/project-ticker")
    owner, name = repo.split("/")
    base_url = f"https://{owner.lower()}.github.io/{name}"

    summary, errors = {}, []
    for k, w in enumerate(watch):
        tk, opt = w["ticker"], w["options"].strip()
        proxy = opt != (w.get("symbol") or "").strip()
        a = assets.get(tk, {})
        move = a.get("move_pct")
        close = a.get("close")
        prev_close = None
        if close is not None and move is not None:
            prev_close = close / (1 + move / 100)
        try:
            if args.demo:
                spot0 = prev_close or (100.0 + 37 * k)
                ch, cur, src = demo_chain(spot0, k + t.day, move or 0.0), spot0, "SIMULATED chain (demo)"
                prev_close_o, close_o = spot0, spot0 * (1 + (move or 1.5) / 100)
                path_df = demo_path(t, prev_close_o, (move or 1.5), k)
            else:
                log(f"{tk}: downloading {opt} options")
                ch, cur, src = get_chain(opt)
                path_df = bars.get(opt)
                # prices of the options symbol itself (a stand-in differs from the asset)
                if proxy or prev_close is None:
                    pc, cl = _proxy_closes(opt, t)
                    prev_close_o, close_o = pc, cl
                else:
                    prev_close_o, close_o = prev_close, close
                if prev_close_o is None or close_o is None:
                    raise RuntimeError("no closing prices for the options symbol")
            ref_open = datetime(t.year, t.month, t.day, 9, 30, tzinfo=NY)
            ref_close = datetime(t.year, t.month, t.day, 16, 0, tzinfo=NY)
            into = analyse(ch, prev_close_o, ref_open, t, r, "into")
            try:
                after = analyse(ch, close_o, ref_close, t, r, "after")
            except Exception as e:
                after = None
                log(f"  {tk}: no after-close view ({e})")
            path = path_stats(path_df, t, prev_close_o) if path_df is not None else {}
            facts = interpret(into, path, close_o, prev_close_o)
            mv_o = (close_o / prev_close_o - 1) * 100
            prev, prev_sent, hist, pcvh = None, None, [], []
            prev_dirs = sorted([p for p in site.iterdir() if p.is_dir() and p.name < date
                                and re.match(r"\d{4}-\d{2}-\d{2}$", p.name)])
            for pd_ in reversed(prev_dirs):
                pj = pd_ / f"{tk}.json"
                if not pj.exists():
                    continue
                pv = json.loads(pj.read_text())
                if prev is None:
                    prev = {"date": pv["date"], "strikes": pv["into"]["strikes"], "oi": pv["into"]["oi"]}
                    prev_sent = pv.get("sentiment")
                if pv.get("sentiment"):
                    hist.append(pv["sentiment"])
                    if pv["sentiment"].get("put_call_volume") is not None:
                        pcvh.append([pv["date"], round(pv["sentiment"]["put_call_volume"], 3)])
            try:
                sent = sentiment(ch, close_o, ref_close, t, r)
            except Exception as e:
                sent = {}
                log(f"  {tk}: no sentiment ({e})")
            sent_x = sentiment_vs_history(sent, hist, mv_o, prev_sent)
            md = mood(sent, sent_x, mv_o, close_o, after)
            role = options_role(into, facts, sent, sent_x, mv_o, t)
            tk_line = takeaway(md, into, after, sent_x, mv_o)
            payload = {
                "ticker": tk, "options": opt, "proxy": proxy, "date": date,
                "date_long": f"{t:%A %-d %B %Y}", "source": src,
                "generated": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M"),
                "move_pct": mv_o, "prev_close": prev_close_o, "close": close_o,
                "into": into, "after": after, "path": path, "prev": prev,
                "sentiment": sent, "sentiment_x": sent_x, "mood": md, "takeaway": tk_line, "role": role, "prev_sentiment_date": prev["date"] if prev else None,
                "read": read_text(tk, opt, proxy, into, after, facts, mv_o, close_o, prev_close_o, t),
                "note": notes.get(tk) if isinstance(notes.get(tk), dict) else None,
            }
            write_page(site, t, payload)
            url = f"{base_url}/{date}/{tk}.html"
            summary[tk] = {
                "options_symbol": opt, "proxy": proxy, "source": src, "page": url,
                "into_session": {k2: into[k2] for k2 in ("spot", "net_gex", "regime", "flip", "call_wall",
                                                          "put_wall", "largest_net_strike", "share_0_7d",
                                                          "share_expiring_today")},
                "after_close": ({k2: after[k2] for k2 in ("spot", "net_gex", "regime", "flip", "call_wall",
                                                           "put_wall")} if after else None),
                "session_vs_levels": facts,
                "options_symbol_move_pct": mv_o,
                "sentiment": {k2: v for k2, v in sent.items() if k2 != "smile"},
                "sentiment_vs_history": sent_x,
                "mood": md, "takeaway": tk_line, "options_role": role,
                # puts per call traded on earlier sessions (oldest first) and their normal range,
                # for the Positioning check on the dashboard
                "pcv_hist": list(reversed(pcvh[:23])),
                "pcv_band": pcv_band([x[1] for x in pcvh]),
            }
            log(f"  {tk}: {into['regime']} gamma into session, net {into['net_gex'] / 1e6:,.1f}M, "
                f"flip {into['flip']}, walls {into['put_wall']} / {into['call_wall']}")
        except Exception as e:
            errors.append(f"GEX {tk} ({opt}): {e}")
            log(f"  {tk}: GEX failed: {e}")
        if not args.demo:
            time.sleep(1.0)

    prune(site)

    block = {"generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M"),
             "index": f"{base_url}/index.html", "assets": summary, "errors": errors,
             "method": "naive dealer GEX: calls +, puts -, gamma x OI x 100 x spot^2 x 1%; "
                       "into_session = previous close at the open (explains the move), "
                       "after_close = today's close (set-up for the next session); "
                       "sentiment = the chain at today's close: put/call ratios (open interest, "
                       "today's volume), at-the-money implied vol (front/30d/90d), expected 1-day "
                       "move = 30d IV x sqrt(1/252), 25-delta skew (put IV - call IV, vol points), "
                       "unusual = volume >= 2x open interest"}
    targets = [day_file] + ([data_dir / "latest.json"] if latest.get("session_date") == date else [])
    if args.demo and data_dir == HERE / "data":     # never put simulated levels into the real feed
        log("Demo: the data files in data/ are left unchanged")
        targets = []
    # A rerun for the same session must not lose assets an earlier run got (on 3 Dec a rerun was
    # rate-limited by Yahoo and dropped 12 of 18, greying out their Options tab): an asset that
    # failed now keeps the earlier run's summary, and its page from that run stays on the site.
    if not args.demo:
        prev = {}
        # the data step has already rewritten today's file without its options block, so the
        # earlier run's block is read from the last saved (committed) copy
        for src_ in (["git", "-C", str(data_dir), "show", f"HEAD:./{date}.json"], None):
            try:
                txt = (subprocess.run(src_, capture_output=True, text=True, check=True).stdout
                       if src_ else day_file.read_text())
                prev = json.loads(txt).get("gex") or {}
            except Exception:
                prev = {}
            if prev.get("assets"):
                break
        ran = {w["ticker"] for w in watch}
        errors += [e for e in prev.get("errors") or []
                   if not any(e.startswith(f"GEX {tk} (") for tk in ran) and e not in errors]
        block["errors"] = errors
        kept = [tk for tk, v in (prev.get("assets") or {}).items() if tk not in summary
                and (site / date / f"{tk}.html").exists()]
        for tk in kept:
            summary[tk] = prev["assets"][tk]
        if kept:
            errors = [e for e in errors if not any(e.startswith(f"GEX {tk} (") for tk in kept)]
            block["assets"], block["errors"] = summary, errors
            log(f"Kept the earlier run's options for {', '.join(kept)} (failed this time)")
    for f in targets:
        if f.exists():
            d = json.loads(f.read_text())
            d["gex"] = clean(block)
            f.write_text(json.dumps(d, indent=1, ensure_ascii=False))
    log(f"GEX done: {len(summary)} assets, {len(errors)} errors; pages in {site}")
    if not summary:
        sys.exit(1)


def _proxy_closes(sym: str, t: pd.Timestamp):
    """Previous close and close on session t for an options symbol not in the feed (from the
    daily history, or 5-minute bars when Yahoo has no daily row yet: see closes.py)."""
    from closes import last_two_closes
    return last_two_closes(sym, t)


if __name__ == "__main__":
    main()
