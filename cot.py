#!/usr/bin/env python3
"""
Fund positioning from the CFTC Commitments of Traders (COT) report, for the
dashboard's "Positioning" gate.

The CFTC publishes, every Friday, how each group of traders was positioned in
each futures market on the Tuesday before. This script downloads about 3 years
of weekly history for the markets below and stores, per watchlist asset, the
funds' net position (longs minus shorts) and the open interest, so the
dashboard can say where today's reading sits against the last 3 years.

Free source: CFTC Public Reporting Environment (publicreporting.cftc.gov), no key.

Only assets where the funds' net position means something simple are included.
Treasury and stock-index futures are left out on purpose: leveraged funds hold
large, permanent short positions there as the other side of "basis" trades, so
a big net short is normal and would read as a false warning. Single stocks and
ETFs have no such report.

Writes  data/cot.json
Usage   python cot.py [--out data/cot.json] [--years 3]
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
BASE = "https://publicreporting.cftc.gov/resource/"
# asset -> (dataset, market code, group name, long field, short field, plain-English market)
DISAGG = ("72hh-3qpy", "Managed money", "m_money_positions_long_all", "m_money_positions_short_all")
TFF = ("gpe5-46if", "Leveraged funds", "lev_money_positions_long", "lev_money_positions_short")
MARKETS = {
    "COPPER": (DISAGG, "085692", "COMEX copper futures"),
    "GOLD": (DISAGG, "088691", "COMEX gold futures"),
    "OIL": (DISAGG, "067651", "NYMEX WTI crude futures (the closest liquid report to Brent)"),
    "DXY": (TFF, "098662", "ICE US dollar index futures"),
}


def parse(rows: list[dict], long_f: str, short_f: str) -> list[list]:
    """CFTC rows -> [[date, net, open_interest], ...] oldest first, skipping unusable rows."""
    out = []
    for r in rows:
        try:
            d = str(r["report_date_as_yyyy_mm_dd"])[:10]
            oi = float(r["open_interest_all"])
            net = float(r[long_f]) - float(r[short_f])
        except (KeyError, TypeError, ValueError):
            continue
        if oi > 0:
            out.append([d, int(net), int(oi)])
    return sorted(out, key=lambda x: x[0])


def fetch(dataset: str, code: str, since: str, fields: list[str], tries: int = 3) -> list[dict]:
    q = urllib.parse.urlencode({
        "$select": ",".join(["report_date_as_yyyy_mm_dd", "open_interest_all", *fields]),
        "$where": f"cftc_contract_market_code='{code}' AND report_date_as_yyyy_mm_dd>='{since}T00:00:00'",
        "$order": "report_date_as_yyyy_mm_dd ASC", "$limit": "500"}, quote_via=urllib.parse.quote)
    url = f"{BASE}{dataset}.json?{q}"
    err = None
    for i in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "project-ticker"}), timeout=40) as f:
                return json.load(f)
        except Exception as e:          # network or API hiccup: wait and retry
            err = e
            time.sleep(4 * (i + 1))
    raise RuntimeError(f"{dataset}/{code}: {err}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(HERE / "data" / "cot.json"))
    ap.add_argument("--years", type=int, default=3)
    args = ap.parse_args()
    out = Path(args.out)
    old = {}
    if out.exists():
        try:
            old = json.loads(out.read_text()).get("assets", {})
        except Exception:
            old = {}
    since = (date.today() - timedelta(days=365 * args.years + 14)).isoformat()
    assets, failed = {}, []
    for asset, ((ds, group, lf, sf), code, label) in MARKETS.items():
        try:
            series = parse(fetch(ds, code, since, [lf, sf]), lf, sf)
            if len(series) < 20:
                raise RuntimeError(f"only {len(series)} weekly rows")
            assets[asset] = {"market": label, "code": code, "group": group, "series": series}
            print(f"{asset}: {len(series)} weeks, latest {series[-1][0]}, net {series[-1][1]:+,}")
        except Exception as e:
            failed.append(asset)
            print(f"{asset}: FAILED ({e})", file=sys.stderr)
            if asset in old:                      # keep what we had rather than show nothing
                assets[asset] = old[asset]
    if not assets:
        sys.exit("No positioning data downloaded; the old file (if any) is unchanged.")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({
        "updated_utc": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M"),
        "source": "CFTC Commitments of Traders (publicreporting.cftc.gov): weekly, Tuesday positions, published Friday",
        "failed": failed, "assets": assets}, separators=(",", ":")))
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
