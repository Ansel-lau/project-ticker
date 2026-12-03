#!/usr/bin/env python3
"""
The four gates: the context checks the dashboard shows beside each asset's move.

  Story           what price did (breakout / breakdown / in range of its recent sessions)
  Positioning     fund positioning from the CFTC report where it exists (copper, gold, oil,
                  dollar index); otherwise what options traders hold (put/call volume)
  Options pricing implied vs realized volatility, the move options price in, call/put skew
  Catalysts       scheduled events (FOMC, CPI, jobs, ISM, China PMI, earnings) in the next weeks

Each gate has a state: "info" (blue), "flag" (amber: extra context to weigh), "calm" (teal)
or "na". The colour is about how much context to weigh. It is never a direction and
never a buy or sell signal; the wording below is written to match.

Pure functions only (no network), so build_site.py and make_brief.py can both use them.
"""
from __future__ import annotations

import json
import math
import random
from datetime import date, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
RANGE_SESSIONS = 63          # about 3 months of trading days
MIN_RANGE = 10               # fewest prior sessions that make a range worth showing
MIN_RV = 15                  # fewest daily moves that make a realized volatility worth showing
GRID_DAYS = 28               # the catalyst grid covers 4 weeks
COT_WEEKS = 156              # 3 years
COT_MIN_WEEKS = 52

NOUN = {"rate": "The yield", "policy": "The rate"}
# events each kind of asset reacts to (names as in events.json); earnings come from the feed
REL = {"stock": ["Earnings", "FOMC", "US CPI", "US jobs"], "etf": ["FOMC", "US CPI", "US jobs"],
       "commodity": ["FOMC", "US CPI", "US jobs"], "rate": ["FOMC", "US CPI", "US jobs"],
       "policy": ["FOMC", "US CPI"], "fx": ["FOMC", "US CPI", "US jobs"], "crypto": ["FOMC", "US CPI"]}
REL_EXTRA = {"COPPER": ["US ISM", "China PMI"], "OIL": ["US ISM", "China PMI"]}


def load_json(path: Path, default=None):
    try:
        return json.loads(Path(path).read_text())
    except Exception:
        return default


def to_date(s: str) -> date:
    return date.fromisoformat(str(s)[:10])


def pct_rank(values: list[float], x: float) -> float:
    """Share of `values` that are <= x, in percent."""
    return 100.0 * sum(1 for v in values if v <= x) / len(values) if values else 0.0


def ordinal(n: float) -> str:
    n = int(round(n))
    return f"{n}{'th' if 10 <= n % 100 <= 20 else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')}"


def history(days: list[dict]) -> dict[str, list[tuple]]:
    """{ticker: [(date, close, move_pct), ...]} oldest first, from the daily data files."""
    out: dict[str, list] = {}
    for d in sorted(days, key=lambda x: x["session_date"]):
        for a in d.get("assets") or []:
            out.setdefault(a["ticker"], []).append((d["session_date"], a.get("close"), a.get("move_pct")))
    return out


# ---------------------------------------------------------------- story
def story(a: dict, prior: list[tuple]) -> dict:
    closes = [c for (_, c, _) in prior if c is not None][-RANGE_SESSIONS:]
    close = a.get("close")
    noun = NOUN.get(a.get("class"), "Price")
    if close is None or len(closes) < MIN_RANGE:
        return {"state": "calm", "word": "n/a", "n": len(closes),
                "text": f"Needs at least {MIN_RANGE} earlier sessions to show a range; {len(closes)} so far."}
    hi, lo, n = max(closes), min(closes), len(closes)
    if close > hi:
        state, word = "info", "Breakout"
        text = f"{noun} closed above the top of its last {n}-session range ({hi:,.2f})."
    elif close < lo:
        state, word = "info", "Breakdown"
        text = f"{noun} closed below the bottom of its last {n}-session range ({lo:,.2f})."
    else:
        state, word = "calm", "In range"
        pos = 0 if hi == lo else (close - lo) / (hi - lo) * 100
        text = (f"{noun} is unchanged across its last {n} sessions." if hi == lo else
                f"{noun} sits {pos:.0f}% of the way up its last {n}-session range ({lo:,.2f} to {hi:,.2f}).")
    series = [round(c, 4) for c in closes[-RANGE_SESSIONS + 1:]] + [round(close, 4)]
    return {"state": state, "word": word, "n": n, "hi": round(hi, 4), "lo": round(lo, 4), "series": series,
            "close": round(close, 4), "text": text,
            "lead": {"Breakout": "This is the idea most people see first.", "Breakdown": "This is the idea most people see first.",
                     "In range": "No range break today."}[word]}


# ---------------------------------------------------------------- positioning
def cot_reading(entry: dict, session: str) -> dict | None:
    s = [r for r in entry.get("series", []) if to_date(r[0]) + timedelta(days=3) <= to_date(session)][-COT_WEEKS:]
    if len(s) < COT_MIN_WEEKS:
        return None
    nets = [r[1] / r[2] for r in s if r[2]]
    if not nets:
        return None
    last = s[-1]
    pct = pct_rank(nets[:-1] + [nets[-1]], nets[-1])
    return {"net": last[1], "net_pct_oi": round(nets[-1] * 100, 1), "pct": round(pct, 1), "asof": last[0],
            "years": round(len(s) / 52, 1), "group": entry.get("group", "Funds"), "market": entry.get("market", "")}


PCV_SESSIONS = 23            # sessions of puts-per-call history the Positioning chart shows
PCV_MIN = 10                 # fewest sessions that make a normal range


def pcv_band(vals: list) -> list | None:
    """Normal range of puts per call traded: the 20th to 80th percentile (same rule as gex.py)."""
    v = sorted(x for x in vals if x is not None)
    if len(v) < PCV_MIN:
        return None
    q = lambda p: v[min(len(v) - 1, max(0, int(round(p * (len(v) - 1)))))]
    return [round(q(0.2), 3), round(q(0.8), 3)]


def pcv_series(tk: str, g: dict, session: str, demo: bool) -> tuple[list, list | None]:
    """Puts per call on earlier sessions (oldest first) and their normal range. The demo build
    invents a history when too few sessions are stored, so the chart has something to show."""
    hist = [v for (_, v) in (g or {}).get("pcv_hist") or [] if v is not None][-PCV_SESSIONS:]
    band = (g or {}).get("pcv_band") or pcv_band(hist)
    if demo and len(hist) < PCV_MIN:
        S = (g or {}).get("sentiment") or {}
        r = random.Random(f"pcv{tk}{session}")
        base = (S.get("put_call_volume") or 1.0) * r.uniform(0.6, 1.8)
        hist = [round(base * (0.72 + r.random() * 0.56), 3) for _ in range(PCV_SESSIONS)]
        band = pcv_band(hist)
    return hist, band


def positioning(tk: str, g: dict, session: str, cot: dict | None, demo: bool = False) -> dict:
    entry = ((cot or {}).get("assets") or {}).get(tk)
    r = cot_reading(entry, session) if entry else None
    if r:
        net, pct, grp, yrs = r["net"], r["pct"], r["group"].lower(), r["years"]
        if net > 0 and pct >= 90:
            state, word = "flag", "Crowded long"
            lead = f"Funds hold one of their largest bets on a rise in {yrs:g} years."
            text = "Much of the buying that could push price up has already happened. That limits fuel; it does not predict a fall."
        elif net < 0 and pct <= 10:
            state, word = "flag", "Crowded short"
            lead = f"Funds hold one of their largest bets on a fall in {yrs:g} years."
            text = "Much of the selling that could push price down has already happened, and sellers buying back can add fuel to a rise. It does not predict a rise."
        else:
            state, word = "calm", "Not crowded"
            lead = f"Funds are at the {ordinal(pct)} percentile of their {yrs:g}-year range, not at an extreme."
            text = "There is room for positioning to move either way."
        return {"kind": "cot", "state": state, "word": word, **r, "lead": lead, "text": text,
                "label": f"{r['group']}: net {'long' if net >= 0 else 'short'}, {ordinal(pct)} percentile",
                "source": "CFTC Commitments of Traders report"}
    S, sv = (g or {}).get("sentiment") or {}, (g or {}).get("sentiment_vs_history") or {}
    pcv = S.get("put_call_volume")
    if pcv is not None:
        hist, band = pcv_series(tk, g, session, demo)
        if not band:
            return {"kind": "options", "state": "info", "word": "Building", "ratio": round(pcv, 2), "hist": hist, "band": None,
                    "label": f"Options traders: {pcv:.2f} puts per call traded", "lead": f"{pcv:.2f} puts were traded per call today.",
                    "text": f"A normal range needs about {PCV_MIN} stored sessions before today can be compared with it."}
        p = pct_rank(hist, pcv)
        # where today sits against the normal range (the shaded band on the chart)
        zone = "put" if pcv > band[1] else "call" if pcv < band[0] else "norm"
        if zone == "put":
            state, word = "flag", "Put-heavy"
            lead = f"Options traders bought more puts than usual: more than on {p:.0f}% of stored sessions."
            text = "More puts than normal can mean hedging or bets on a fall. It is context for the move, not a forecast."
        elif zone == "call":
            state, word = "flag", "Call-heavy"
            lead = f"Options traders bought more calls than usual: more than on {100 - p:.0f}% of stored sessions."
            text = "More calls than normal can mean bets on a rise or chasing. It is context for the move, not a forecast."
        else:
            state, word = "calm", "Balanced"
            lead = "Puts and calls traded in about their usual mix."
            text = "Nothing unusual in what options traders are holding."
        return {"kind": "options", "state": state, "word": word, "pct": round(p, 1), "ratio": round(pcv, 2),
                "hist": hist, "band": band, "zone": zone,
                "n": sv.get("history_days"), "label": f"Options traders: {pcv:.2f} puts per call traded",
                "lead": lead, "text": text + " No fund positioning report exists for this asset, so this uses options trading.",
                "source": "options volume"}
    return {"kind": "na", "state": "calm", "word": "n/a", "text": "No positioning data for this asset.", "lead": ""}


# ---------------------------------------------------------------- options pricing
def realized_vol(moves: list[float]) -> float | None:
    m = [x for x in moves if x is not None]
    if len(m) < MIN_RV:
        return None
    mu = sum(m) / len(m)
    return math.sqrt(sum((x - mu) ** 2 for x in m) / (len(m) - 1)) * math.sqrt(252)


def smile_mini(S: dict) -> dict | None:
    sm = S.get("smile_mini")
    return sm if sm and len(sm.get("m", [])) >= 5 else None


def options_pricing(a: dict, tk: str, g: dict, prior: list[tuple], session: str, demo: bool) -> dict:
    S, sv = (g or {}).get("sentiment") or {}, (g or {}).get("sentiment_vs_history") or {}
    iv = S.get("atm_iv_30d")
    if iv is None:
        return {"state": "calm", "word": "n/a", "text": "No options data for this asset."}
    iv *= 100
    moves = [m for (_, _, m) in prior[-RANGE_SESSIONS:]] + [a.get("move_pct")]
    rv = realized_vol(moves) if a.get("class") not in ("rate", "policy") else None
    pct = sv.get("atm_iv_30d_percentile")
    hn = sv.get("history_days")
    seed = random.Random(f"{tk}{session}")
    if demo and pct is None:
        pct, hn = round(seed.uniform(35, 92), 1), 40
    exp = S.get("expiry_30d")
    dte = max(1, (to_date(exp) - to_date(session)).days) if exp else 30
    td = max(1, round(dte * 252 / 365))
    ivm = iv * math.sqrt(td / 252)
    rvm = rv * math.sqrt(td / 252) if rv else None
    if pct is not None:
        state, word = ("flag", "Expensive") if pct >= 80 else ("calm", "Cheap") if pct <= 20 else ("calm", "Normal")
        ptxt = f"Implied vol at the {ordinal(pct)} percentile of {hn} stored sessions"
    elif rv:
        r = iv / rv
        state, word = ("flag", "Expensive") if r >= 1.4 else ("calm", "Cheap") if r <= 0.8 else ("calm", "Normal")
        ptxt = f"Implied vol {iv:.1f}% vs realized {rv:.1f}%; the percentile appears after about 10 stored sessions"
    else:
        state, word, ptxt = "info", f"IV {iv:.0f}%", f"Implied vol {iv:.1f}%"
    sk, skp = S.get("skew_25d_pts"), sv.get("skew_25d_pts_percentile")
    sm = smile_mini(S)
    if demo and sm is None and S.get("iv_put_25d") is not None:
        # simulated example curve through the 25-delta points (demo only)
        p25, c25, a0 = S["iv_put_25d"] * 100, S["iv_call_25d"] * 100, iv
        ms = [85 + 2.5 * i for i in range(13)]
        sm = {"m": ms, "iv": [round(a0 + (p25 - a0) * max(0, (100 - m) / 7.5) ** 1.4 * (1 if m < 100 else 0)
                                  + (c25 - a0) * max(0, (m - 100) / 7.5) ** 1.4 * (1 if m >= 100 else 0), 2) for m in ms]}
    if demo and sk is not None and skp is None:
        skp = round(seed.uniform(40, 90), 1)
    out = {"state": state, "word": word, "iv": round(iv, 1), "rv": round(rv, 1) if rv else None,
           "rv_n": len([m for m in moves if m is not None]), "pct": round(pct, 1) if pct is not None else None,
           "hist_n": hn, "dte": dte, "td": td, "ivm": round(ivm, 1), "rvm": round(rvm, 1) if rvm else None,
           "chip": ptxt, "skew": round(sk, 1) if sk is not None else None,
           "skew_pct": round(skp, 1) if skp is not None else None, "smile": sm,
           "put25": round(S["iv_put_25d"] * 100, 1) if S.get("iv_put_25d") is not None else None,
           "call25": round(S["iv_call_25d"] * 100, 1) if S.get("iv_call_25d") is not None else None,
           "proxy": (g or {}).get("proxy"), "options_symbol": (g or {}).get("options_symbol")}
    return out


# ---------------------------------------------------------------- catalysts
def catalysts(a: dict, tk: str, session: str, events: dict | None, dte: int | None) -> dict:
    if not events or not (events.get("covered_from", "") <= session <= events.get("covered_to", "9999")):
        return {"state": "calm", "word": "n/a", "items": [],
                "text": "The event calendar does not cover this date."}
    cls = a.get("class") or "stock"
    want = set(REL.get(cls, REL["stock"]) + REL_EXTRA.get(tk, []))
    s0 = to_date(session)
    items = []
    for e in events.get("events", []):
        if e["name"] in want:
            d = (to_date(e["date"]) - s0).days
            if 1 <= d <= GRID_DAYS:
                items.append({"n": e["name"], "d": d, "date": e["date"], **({"approx": True} if e.get("approx") else {})})
    if "Earnings" in want:
        for e in a.get("earnings") or []:
            try:
                d = (to_date(e["date"]) - s0).days
            except Exception:
                continue
            if 1 <= d <= GRID_DAYS:
                items.append({"n": "Earnings", "d": d, "date": e["date"]})
    items.sort(key=lambda x: x["d"])
    window = GRID_DAYS   # always the full 4 weeks; the options expiry is drawn as its own countdown row
    for i in items:
        i["in"] = i["d"] <= window
    inside = [i for i in items if i["in"]]
    n = len(inside)
    word = "None" if n == 0 else "1 event" if n == 1 else f"{n} events"
    if n:
        bits = ", ".join(f"{i['n']} in {i['d']} day{'s' if i['d'] != 1 else ''}" for i in inside)
        text = f"{bits}, inside the next {window} days. Moves in this window may be about the event, not the chart."
    else:
        text = f"No scheduled events in the next {window} days that this asset usually reacts to."
    return {"state": "flag" if n else "calm", "word": word, "items": items, "window": window, "n_in": n, "text": text,
            "has_approx": any(i.get("approx") for i in items)}


# ---------------------------------------------------------------- everything for one asset
def build(a: dict, g: dict, hist: list[tuple], session: str, cot: dict | None, events: dict | None,
          demo: bool = False) -> dict:
    tk = a["ticker"]
    prior = [h for h in hist if h[0] < session]
    opt = options_pricing(a, tk, g or {}, prior, session, demo)
    return {"demo": demo, "story": story(a, prior), "pos": positioning(tk, g or {}, session, cot, demo),
            "opt": opt, "cat": catalysts(a, tk, session, events, opt.get("dte") if opt.get("iv") else None)}


def digest_lines(gt: dict) -> dict:
    """The three labelled lines the daily digest prints under a top mover."""
    out = {}
    p = gt.get("pos") or {}
    if p.get("kind") == "cot":
        out["positioning"] = (f"{p['group']} are net {'long' if p['net'] >= 0 else 'short'} at the {ordinal(p['pct'])} percentile of "
                              f"{p['years']:g} years (as of {p['asof']}). {p.get('lead', '')} {p.get('text', '')}").replace("  ", " ").strip()
    elif p.get("kind") == "options" and p.get("lead"):
        out["positioning"] = f"{p['lead']} {p.get('text', '')}".strip()
    o = gt.get("opt") or {}
    if o.get("iv") is not None:
        bits = [f"Options price about ±{o['ivm']}% by expiry in {o['dte']} days"]
        if o.get("rvm"):
            bits[0] += f" against about ±{o['rvm']}% actually moved over the last {o['rv_n']} sessions"
        bits[0] += f" (implied vol {o['iv']}%" + (f", {ordinal(o['pct'])} percentile" if o.get("pct") is not None else "") + ")."
        if o.get("skew") is not None:
            bits.append(("Puts cost more than calls" if o["skew"] > 0 else "Calls cost more than puts")
                        + f" by {abs(o['skew'])} vol points at the 25-delta strikes.")
        out["options"] = " ".join(bits)
    c = gt.get("cat") or {}
    if c.get("items") is not None and c.get("word") != "n/a":
        out["catalysts"] = (", ".join(f"{i['n']} in {i['d']} days" for i in c["items"] if i["in"]) or "No scheduled events in the window") + "."
    return out


def demo_cot(seed: int = 5) -> dict:
    """Simulated fund positioning for the demo build (never written to data/)."""
    r = random.Random(seed)
    assets = {}
    target = {"COPPER": 91, "GOLD": 62, "OIL": 24, "DXY": 8}
    for k, tgt in target.items():
        oi, s, v = 300000, [], r.uniform(-0.1, 0.1)
        d0 = date(2026, 11, 10) - timedelta(weeks=159)   # the last report lands on 10 Nov 2026
        vals = []
        for i in range(160):
            v += r.gauss(0, 0.03)
            v = max(-0.4, min(0.4, v))
            vals.append(v)
        order = sorted(vals)
        vals[-1] = order[min(len(order) - 1, int(tgt / 100 * len(order)))]
        for i, val in enumerate(vals):
            s.append([(d0 + timedelta(days=7 * i)).isoformat(), int(val * oi), oi])
        assets[k] = {"market": k + " futures (example)", "code": "demo", "group": "Managed money" if k != "DXY" else "Leveraged funds", "series": s}
    return {"assets": assets, "source": "simulated"}
