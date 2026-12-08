"""Every step must cope with Yahoo not having posted the day's daily row yet.

At ~20:10 New York Yahoo's daily download often stops at the previous day (3, 4 and 7 Dec 2026).
The prices step, the options pages and the heatmap each failed on that in turn. These tests give
each step fake Yahoo data with today's daily row missing but 5-minute bars present, and check that
the step still produces the day with the 4 pm close.

Run: python -m pytest -q tests
"""
from __future__ import annotations

import datetime as dt
import json
import sys
import types
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import closes  # noqa: E402

NY = closes.NY
T = pd.Timestamp("2026-12-07")                    # a Monday
PREV = pd.bdate_range(end=T - pd.Timedelta(days=1), periods=12)
CLOSE_4PM = 101.0                                  # every regular-session bar closes here...
AFTER = 102.0                                      # ...and after-hours bars here


def bars_5m(symbols, t=T):
    idx = pd.date_range(t + pd.Timedelta(hours=4), t + pd.Timedelta(hours=19, minutes=55), freq="5min", tz=NY)
    cols = pd.MultiIndex.from_product([["Open", "High", "Low", "Close"], symbols])
    df = pd.DataFrame(CLOSE_4PM, index=idx, columns=cols)
    df.loc[df.index.hour >= 16, :] = AFTER
    df.loc[df.index.hour < 9, :] = 99.0
    return df


def daily(symbols, dates=PREV):
    cols = pd.MultiIndex.from_product([["Open", "High", "Low", "Close"], symbols])
    return pd.DataFrame(100.0, index=dates, columns=cols)


class FakeTicker:
    def __init__(self, sym):
        self.sym = sym

    def history(self, period=None, interval="1d", **kw):
        if interval == "1d":
            return pd.DataFrame({"Close": 100.0}, index=PREV.tz_localize(NY))
        return bars_5m([self.sym]).xs(self.sym, axis=1, level=1)


def fake_download(symbols, **kw):
    symbols = [symbols] if isinstance(symbols, str) else list(symbols)
    if kw.get("interval") in ("5m",):
        return bars_5m(symbols)
    return daily(symbols)                          # no row for T: the problem being tested


@pytest.fixture(autouse=True)
def fake_yahoo(monkeypatch):
    monkeypatch.setitem(sys.modules, "yfinance", types.SimpleNamespace(download=fake_download, Ticker=FakeTicker))


def frozen(module, monkeypatch, hour=20, minute=15):
    class FakeDT(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return dt.datetime(T.year, T.month, T.day, hour, minute, tzinfo=tz or NY)
    monkeypatch.setattr(module, "datetime", FakeDT)


# ---------------------------------------------------------------- shared helper ---
def test_session_close_series_and_frame():
    b = bars_5m(["AAA", "BBB"])
    b.index = closes.to_ny_naive(b.index)
    assert closes.session_close(b["Close"]["AAA"], T) == CLOSE_4PM
    s = closes.session_close(b["Close"], T)
    assert list(s.round(2)) == [CLOSE_4PM, CLOSE_4PM]


def test_last_two_closes_without_daily_row():
    prev, last = closes.last_two_closes("GLD", T)
    assert prev == 100.0 and last == CLOSE_4PM


def test_last_two_closes_with_daily_row_uses_it():
    s = pd.Series([100.0, 105.0], index=[PREV[-1], T])
    assert closes.last_two_closes("GLD", T, daily=s) == (100.0, 105.0)


# ------------------------------------------------------------------ each step ---
def test_options_stand_in_closes(monkeypatch):
    import gex
    assert gex._proxy_closes("IBIT", T) == (100.0, CLOSE_4PM)


def test_heatmap_builds_without_daily_row(monkeypatch):
    import heatmap_data as hm
    frozen(hm, monkeypatch)
    meta = pd.DataFrame({"symbol": ["AAA", "BBB"], "shares": [1e9, 2e9],
                         "sector": ["Information Technology", "Financials"], "name": ["A", "B"]})
    monkeypatch.setattr(hm, "load_meta", lambda: meta)
    monkeypatch.setattr(hm, "_download", fake_download)
    out = hm.build_real(str(T.date()))
    assert out["date"] == str(T.date())


def test_prices_step_fills_today(monkeypatch):
    import daily_data as dd
    frozen(dd, monkeypatch)
    prices = daily(["SPY", "QQQ"])["Close"]
    out = dd.fill_todays_closes(prices, ["SPY", "QQQ"])
    assert T in out.index and out.loc[T, "SPY"] == CLOSE_4PM


# --------------------------------------------------------------- the run check ---
def test_check_finds_missing_pieces(tmp_path):
    import check_run
    data, site = tmp_path / "data", tmp_path / "site"
    (site / str(T.date())).mkdir(parents=True)
    data.mkdir()
    watch = check_run.watchlist()
    with_options = [w["ticker"] for w in watch if (w.get("options") or "").strip()]
    assert len(with_options) >= 3
    ok, gone, none_listed = with_options[0], with_options[1], with_options[2]
    (site / str(T.date()) / f"{ok}.html").write_text("page")
    for w in with_options[3:]:
        (site / str(T.date()) / f"{w}.html").write_text("page")
    day = {"session_date": str(T.date()), "assets": [],
           "gex": {"errors": [f"GEX {gone} (X): no closing prices for the options symbol",
                              f"GEX {none_listed} (Y): chain_yahoo: Yahoo lists no expiries"]}}
    (data / f"{T.date()}.json").write_text(json.dumps(day))
    (data / "latest.json").write_text(json.dumps(day))
    res = check_run.check(str(T.date()), site, data)
    assert "heatmap" in res["missing"]
    assert f"options: {gone}" in res["missing"]                  # a failed download counts
    assert not any(none_listed in m for m in res["missing"])     # "no expiries" is not a failure
    (site / str(T.date()) / "heatmap.json").write_text("{}")
    (site / str(T.date()) / f"{gone}.html").write_text("page")
    assert check_run.check(str(T.date()), site, data)["missing"] == []
