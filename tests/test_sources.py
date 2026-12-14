"""The second news source (Google News RSS) and the third options source (Nasdaq)."""
from __future__ import annotations

import sys
from math import erf, exp, log, sqrt
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import daily_data as dd  # noqa: E402
import gex  # noqa: E402

RSS = """<?xml version="1.0"?><rss><channel>
<item><title>STI ends higher as banks rally - The Business Times</title>
<link>https://news.google.com/rss/articles/abc</link>
<pubDate>Fri, 11 Dec 2026 09:30:00 GMT</pubDate><source url="https://www.businesstimes.com.sg">The Business Times</source></item>
<item><title>Singapore shares slip on rate worries - The Straits Times</title>
<link>https://news.google.com/rss/articles/def</link>
<pubDate>Thu, 10 Dec 2026 09:30:00 GMT</pubDate><source url="https://www.straitstimes.com">The Straits Times</source></item>
<item><title>Chagee opens 100th overseas store - Reuters</title>
<link>https://news.google.com/rss/articles/ghi</link>
<pubDate>Fri, 11 Dec 2026 15:00:00 GMT</pubDate><source url="https://www.reuters.com">Reuters</source></item>
</channel></rss>"""

T, PREV = pd.Timestamp("2026-12-11"), pd.Timestamp("2026-12-10")


def test_parse_gnews_strips_publisher():
    items = dd.parse_gnews(RSS)
    assert items[0]["headline"] == "STI ends higher as banks rally"
    assert items[0]["source"] == "The Business Times" and items[0]["via"] == "Google News"


def test_etf_theme_news_tagged_without_name_filter():
    rows, dropped = dd.headlines(dd.parse_gnews(RSS), T, PREV, None)
    by = {r["headline"]: r for r in rows}
    assert by["STI ends higher as banks rally"]["when"] == "before the open"   # 04:30 New York
    assert by["Singapore shares slip on rate worries"]["when"] == "earlier"
    assert dropped == 0


def test_stock_news_must_name_the_company():
    names = dd.news_names({"ticker": "CHA", "name": "Chagee Holdings (ADS)"})
    rows, dropped = dd.headlines(dd.parse_gnews(RSS), T, PREV, names)
    assert [r["headline"] for r in rows] == ["Chagee opens 100th overseas store"] and dropped == 2


def test_merge_keeps_first_source_and_drops_repeats():
    a = [{"headline": "Chagee opens 100th overseas store", "when": "during the session"}]
    b = [{"headline": "chagee opens 100th  overseas store", "when": "during the session"},
         {"headline": "Other", "when": "before the open"}]
    out = dd.merge_headlines(a, b)
    assert [h["headline"] for h in out] == ["Chagee opens 100th overseas store", "Other"]


def test_news_queries():
    assert dd.news_query({"ticker": "ES3", "class": "etf", "name": "x"}).startswith('"Straits Times Index"')
    assert dd.news_query({"ticker": "V", "class": "stock", "name": "Visa"}) == '"Visa"'
    assert dd.news_query({"ticker": "GOLD", "class": "commodity", "name": "Gold"}) is None


def test_nasdaq_chain_parses_and_solves_iv():
    S, K, T_, v, r = 50, 52, 0.25, 0.30, 0.04
    N = lambda x: 0.5 * (1 + erf(x / sqrt(2)))
    d1 = (log(S / K) + (r + v * v / 2) * T_) / (v * sqrt(T_))
    call = S * N(d1) - K * exp(-r * T_) * N(d1 - v * sqrt(T_))
    assert abs(gex.implied_vol(call, S, K, T_, True) - 0.30) < 1e-3
    js = {"data": {"lastTrade": "LAST TRADE: $50.00 (AS OF DEC 11, 2026)", "table": {"rows": [
        {"expirygroup": "March 19, 2027"},
        {"expirygroup": "", "strike": "52.00", "c_Bid": "2.30", "c_Ask": "2.40", "c_Openinterest": "1,234",
         "c_Volume": "10", "p_Bid": "3.40", "p_Ask": "3.60", "p_Openinterest": "567", "p_Volume": "--"}]}}}
    df, spot = gex.parse_nasdaq(js, pd.Timestamp("2026-12-11"))
    assert spot == 50.0 and len(df) == 2
    assert df.loc[df.cp == "C", "oi"].item() == 1234 and df["iv"].between(0.1, 1).all()
