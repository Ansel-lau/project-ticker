#!/usr/bin/env python3
"""
Build the Project Ticker dashboard home pages.

For every session in data/ (the last 30), writes <site>/<date>/index.html:
  * the S&P 500 heatmap for 4:00-20:00 New York (from heatmap_data.py), with
    the candle chart of the market or the selected sector above it,
  * the market strip (S&P, Nasdaq, VIX, 10-year yield, dollar, oil, gold, bitcoin),
  * top-mover cards, ranked by how many sigmas each asset moved: every asset
    that crossed its sigma trigger, and at least 3 cards on quiet days,
  * each card: move, sigma vs trigger, a 4:00-20:00 sparkline and the one-line
    "why" from analysis/<date>.json (written by the daily digest),
  * everything else in one compact list,
  * a drawer of the last 30 sessions (the Days button, top left), each tinted
    red or green by the S&P 500's move that day.
<site>/index.html is the latest session. The per-asset options pages made by
gex.py sit in the same dated folders, and the cards link to them.

Usage:
  python build_site.py --site /path/to/site [--data-dir data] [--analysis-dir analysis]
  python build_site.py --site /tmp/site --demo     # fills missing sparklines/whys with examples
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import re
from datetime import datetime, timezone
from pathlib import Path

import gates

HERE = Path(__file__).resolve().parent
KEEP = 30
MIN_CARDS = 3
STRIP = ["SPY", "QQQ", "^VIX", "^TNX", "DX-Y.NYB", "BZ=F", "GC=F", "BTC-USD"]
STRIP_NAMES = {"SPY": "S&P 500", "QQQ": "Nasdaq 100", "^VIX": "VIX", "^TNX": "US 10Y",
               "DX-Y.NYB": "Dollar", "BZ=F": "Brent", "GC=F": "Gold", "BTC-USD": "Bitcoin"}


def load_watch() -> dict:
    out = {}
    with open(HERE / "watchlist.csv", newline="") as f:
        for w in csv.DictReader(f):
            if not (w.get("ticker") or "").strip():
                continue
            try:
                trig = float(w.get("sigma_trigger") or "")
            except ValueError:
                trig = None
            out[w["ticker"]] = {"trigger": trig, "unit": (w.get("threshold_unit") or "").strip(),
                                "active": (w.get("active") or "yes").strip().lower() not in ("no", "false", "0"),
                                "options": (w.get("options") or "").strip()}
    return out


def fmt_move(a: dict) -> str:
    if a.get("move_bp") is not None:
        return f"{a['move_bp']:+.1f} bp"
    if a.get("move_pct") is not None:
        return f"{a['move_pct']:+.2f}%"
    return "n/a"


def demo_spark(seed: int, move: float) -> list[float]:
    """Example 4:00-20:00 path (33 half-hour points) ending at `move` %."""
    import random
    r = random.Random(seed)
    pts, lvl = [], 0.0
    for i in range(33):
        target = move * min(1, max(0, (i - 4) / 22))
        lvl += (target - lvl) * 0.35 + r.gauss(0, abs(move) * 0.06 + 0.05)
        pts.append(round(lvl, 3))
    pts[-1] = round(move + r.gauss(0, abs(move) * 0.05), 3)
    return pts


NEWS_SUMMARY_DEMO = "The news feed's own short summary of this story appears here once the robot has run with the new version."
NEWS_NOTE_DEMO = "Example text: the daily digest's one line on why this story might matter for the stock."


def news_note(notes, i: int, h: dict):
    """The digest's one line on why a headline matters, if it wrote one. Notes come from the analysis
    file as a list (same order as the headlines) or a map keyed by the story's link or headline."""
    if isinstance(notes, list):
        return notes[i] if i < len(notes) and isinstance(notes[i], str) else None
    if isinstance(notes, dict):
        return notes.get(h.get("url") or "") or notes.get(h.get("headline") or "")
    return None


def details(a: dict, path: dict, g: dict, notes=None, demo: bool = False) -> dict:
    """What the stock's expanded panel shows: the split, the day's path, peers, options, headlines."""
    def r(v, n=2):
        return None if v is None else round(v, n)
    at = a.get("attribution") or {}
    into, sent = g.get("into_session") or {}, g.get("sentiment") or {}
    return {
        "prev": a.get("prev_date"), "unit": "bp" if a.get("move_bp") is not None and a.get("move_pct") is None else "%",
        "earn": [{"date": e.get("date"), "hour": e.get("hour")} for e in (a.get("earnings") or [])][:2],
        "attr": None if not at else {
            "market": at.get("market"), "sector": at.get("sector"),
            "m": at.get("market_pp"), "s": None if at.get("sector_fit_poor") else at.get("sector_pp"), "x": at.get("specific_pp"),
            "bm": at.get("beta_market"), "bs": at.get("beta_sector"), "r2": at.get("r2"),
            "n": at.get("observations"), "na": at.get("na_reason")},
        "path": {k: r(path.get(k)) for k in ("premarket_move_pct", "open_gap_pct", "regular_move_from_open_pct",
                                              "afterhours_move_pct", "high_vs_prev_close_pct", "low_vs_prev_close_pct",
                                              "overnight_move_pct")}
                | {"high_et": path.get("high_et"), "low_et": path.get("low_et"),
                   "on_thin": path.get("overnight_thin"), "spark_on": None if path.get("local_session") else path.get("spark_on"),
                   "local": path.get("local_session")},
        "peers": [{"t": k, "m": r(v.get("move_pct"))} for k, v in (a.get("peers") or {}).items()][:6],
        # each story opens in place: the feed's own summary, plus the digest's note on why it matters
        "news": [{"time": h.get("time_utc"), "when": h.get("when"), "src": h.get("source"), "h": h.get("headline"), "url": h.get("url"),
                  "s": h.get("summary") or (NEWS_SUMMARY_DEMO if demo else None),
                  "w": news_note(notes, i, h) or (NEWS_NOTE_DEMO if demo and i == 0 else None)}
                 for i, h in enumerate((a.get("headlines") or [])[:5])],
        "opt": None if not into else {
            "spot": r(into.get("spot")), "flip": r(into.get("flip")), "cw": into.get("call_wall"), "pw": into.get("put_wall"),
            "regime": into.get("regime"), "pc_oi": r(sent.get("put_call_oi")), "pc_vol": r(sent.get("put_call_volume")),
            "iv": r((sent.get("atm_iv_front") or 0) * 100, 1) if sent.get("atm_iv_front") else None,
            "exp": r(sent.get("expected_move_1d_pct")), "skew": r(sent.get("skew_25d_pts"), 1),
            "mood": (g.get("mood") or {}).get("label"), "proxy": g.get("proxy"), "src": g.get("source")},
    }


def full_why(an: dict) -> dict | None:
    """The digest's full explanation for the Breakdown tab, cleaned to plain strings and https links:
    ranked drivers (each with its sources), a context paragraph and the confidence line."""
    def txt(v, n=900):
        return v.strip()[:n] if isinstance(v, str) and v.strip() else None
    drivers = []
    for dr in an.get("drivers") or []:
        if not isinstance(dr, dict) or not txt(dr.get("text")):
            continue
        srcs = [{"name": txt(x.get("name"), 60) or "source", "url": x["url"]} for x in dr.get("sources") or []
                if isinstance(x, dict) and isinstance(x.get("url"), str) and x["url"].startswith("https://")][:4]
        drivers.append({"rank": txt(dr.get("rank"), 20), "label": txt(dr.get("label"), 60),
                        "text": txt(dr.get("text")), "sources": srcs})
    conf = an.get("confidence") if isinstance(an.get("confidence"), dict) else {}
    out = {"drivers": drivers[:5], "context": txt(an.get("context"), 1200),
           "conf": txt(conf.get("level"), 12), "conf_why": txt(conf.get("reason"), 300)}
    return out if drivers or out["context"] else None


def auto_why(a: dict, earn, trig=None) -> str | None:
    """A first answer to "why did it move", worked out from the price split alone, for when the
    digest's own explanation isn't on the site (the digest replies in chat and doesn't write back).
    It never names a cause it can't see: it says how much the market and the sector explain."""
    at = a.get("attribution") or {}
    mv = a.get("move_pct")
    pre = "Earnings day. " if earn else ""
    if mv is None:
        return None
    if at.get("na_reason") or at.get("specific_pp") is None:
        if "no split for" in (at.get("na_reason") or ""):
            return None                    # rates, FX, policy, the market itself: no split to read
        return (pre + "The market and its sector explain little of this move (no clean split), "
                "so its own news is the likely driver. See the headlines.")
    m, sct, x = at.get("market_pp") or 0.0, at.get("sector_pp") or 0.0, at.get("specific_pp") or 0.0
    bits = [f"market {m:+.2f}pp ({at.get('market')})"]
    if at.get("sector") and at.get("sector_pp") is not None and not at.get("sector_fit_poor"):
        bits.append(f"sector {sct:+.2f}pp ({at.get('sector')})")
    bits.append(f"own {x:+.2f}pp")
    shared, big = m + sct, max(abs(mv), 0.01)
    own = at.get("specific_sigma")
    if own is not None and trig:
        # same test as the digest: is the stock's own part unusual once the market and sector are out?
        with_mkt = shared * mv > 0 and abs(shared) >= 0.5 * abs(mv)
        lead = (f"Its own part was unusual ({abs(own):.1f}\u03c3 with the market and sector taken out), "
                "so its own news is the likely driver" if abs(own) >= trig else
                f"Moved with the market" + (" and its sector" if len(bits) == 3 else "") +
                f" (its own part was {abs(own):.1f}\u03c3, within its normal range)" if with_mkt else
                f"Partly the market; its own part ({abs(own):.1f}\u03c3) was large but within its normal range")
    elif shared * mv > 0 and abs(shared) >= 0.7 * big and abs(x) <= 0.5 * big:
        lead = "Mostly moved with the market" + (" and its sector" if len(bits) == 3 else "")
    elif x * mv > 0 and abs(x) >= 0.7 * big and abs(shared) <= 0.5 * big:
        lead = "Mostly its own move; the market" + (" and sector explain" if len(bits) == 3 else " explains") + \
               " little, so its own news is the likely driver"
    elif shared * mv > 0 and x * mv > 0:
        lead = "Partly with the market" + (" and its sector" if len(bits) == 3 else "") + ", partly its own move"
    else:
        lead = "Pulled different ways"
    return f"{pre}{lead}: {', '.join(bits)} of the {mv:+.2f}% move."


def no_options_reason(a: dict, w: dict, d: dict) -> str:
    """Why this asset has no options page on this day, in one line (shown in its Options tab)."""
    name, tk = a.get("name") or a["ticker"], a["ticker"]
    if not (w.get("options") or "").strip():
        return f"{name} has no listed options, so there is no options page for it."
    g = d.get("gex")
    if not g:
        return "Options pages weren't made for this day. They start from 2 December 2026."
    err = next((e for e in g.get("errors") or [] if e.startswith(f"GEX {tk} (")), "")
    if "no expiries" in err or "no open interest" in err or "no 'options'" in err:
        return f"{tk} has no options with open positions to read (none of Cboe, Yahoo or Nasdaq lists any), so there is no options page."
    return f"The options data for {tk} couldn't be downloaded for this day, so there is no options page."


def day_model(d: dict, watch: dict, analysis: dict, demo: bool, hist: dict | None = None,
              cot: dict | None = None, events: dict | None = None) -> dict:
    gex = (d.get("gex") or {}).get("assets") or {}
    rows = []
    for k, a in enumerate(d["assets"]):
        w = watch.get(a["ticker"], {})
        if not w.get("active", True):
            continue
        s, trig = a.get("sigma"), w.get("trigger")
        hit = s is not None and trig is not None and abs(s) >= trig
        own = (a.get("attribution") or {}).get("specific_sigma")
        if not hit and own is not None and trig is not None and abs(own) >= trig \
                and not (a.get("attribution") or {}).get("na_reason"):
            hit = True                         # unusual own move hidden inside an ordinary total
        if w.get("unit") == "fomc" and (a.get("move_bp") or 0) != 0:
            hit = True
        earn = any(e.get("date") in (d["session_date"], a.get("prev_date")) for e in a.get("earnings") or [])
        p = a.get("session_path") or {}
        spark = p.get("spark")
        mv = a.get("move_pct") if a.get("move_pct") is not None else (a.get("move_bp") or 0) / 10
        if not spark and demo and mv is not None:
            spark = demo_spark(hash(a["ticker"] + d["session_date"]) % 10_000, mv)
        an = analysis.get(a["ticker"]) or {}
        why = an.get("why")
        auto = False
        if not why and not demo:
            if not hit and not earn:
                # not a mover (the digest also researches earnings days): not researched
                why = (f"Within its normal range today ({abs(s):.1f}σ; a mover needs {trig:g}σ). Not researched."
                       if s is not None and trig else "No big move today. Not researched.")
            else:
                # a mover the digest hasn't written up (yet): the automatic split line, labelled
                why = auto_why(a, earn, trig)
                auto = bool(why)
        if not why and demo:
            why = "Example text: the one-line reason from the daily digest appears here."
        rows.append({
            "t": a["ticker"], "name": a.get("name", a["ticker"]),
            "move": fmt_move(a), "mv": mv, "sigma": s, "trigger": trig, "hit": hit, "earn": earn, "auto": auto,
            "close": a.get("close"), "spark": spark, "why": why, "full": full_why(an),
            "page": f"{a['ticker']}.html" if a["ticker"] in gex else None,
            "nopt": None if a["ticker"] in gex else no_options_reason(a, w, d),
            "mood": (gex.get(a["ticker"], {}).get("mood") or {}).get("label"),
            "x": details(a, p, gex.get(a["ticker"]) or {}, an.get("news"), demo) | {
                "g": gates.build(a, gex.get(a["ticker"]) or {}, (hist or {}).get(a["ticker"], []),
                                 d["session_date"], cot, events, demo)},
        })
        if demo and not rows[-1]["x"]["news"]:
            rows[-1]["x"]["news"] = [{"time": d["session_date"] + " 14:05", "src": "Example", "url": None,
                                      "h": f"Example headline about {a['ticker']} (real headlines come from the daily robot)",
                                      "s": "The news feed's own two- or three-sentence summary of the story appears here, "
                                           "so you can get the gist without leaving the dashboard.",
                                      "w": NEWS_NOTE_DEMO},
                                     {"time": d["session_date"] + " 18:40", "src": "Example", "url": None,
                                      "h": "A second example headline, shown with its source and time",
                                      "s": "Stories without a digest note show the summary only.", "w": None}]
    key = lambda r: -abs(r["sigma"]) if r["sigma"] is not None else 0
    cards = sorted([r for r in rows if r["hit"] or r["earn"]], key=key)
    rest = sorted([r for r in rows if r not in cards], key=key)
    while len(cards) < MIN_CARDS and rest and rest[0]["sigma"] is not None:
        r = rest.pop(0)
        r["filler"] = True
        cards.append(r)
    back = {b["symbol"]: b for b in d.get("backdrop") or []}
    strip = []
    for sym in STRIP:
        b = back.get(sym)
        if b:
            strip.append({"n": STRIP_NAMES[sym], "close": b.get("close"),
                          "chg": (f"{b['move_bp']:+.1f} bp" if b.get("move_bp") is not None
                                  else f"{b.get('move_pct', 0):+.2f}%"),
                          "up": (b.get("move_bp") if b.get("move_bp") is not None else b.get("move_pct", 0)) >= 0})
    return {"date": d["session_date"], "cards": cards, "rest": rest, "strip": strip,
            "triggered": sum(1 for r in rows if r["hit"] or r["earn"]),
            "spy": next((b.get("move_pct") for b in d.get("backdrop") or [] if b.get("symbol") == "SPY"), None)}


PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<script>/* appearance chosen in the Days menu (Auto follows the device) */(function(){ var de=document.documentElement;
 try{ var m=localStorage.getItem('pt-theme'); if(m==='light'||m==='dark'){ de.setAttribute('data-theme',m);
   new MutationObserver(function(){ if(de.getAttribute('data-theme')!==m) de.setAttribute('data-theme',m); }).observe(de,{attributes:true,attributeFilter:['data-theme']}); } }catch(e){}
 var resume=false; try{ if(sessionStorage.getItem('pt-resume')){ resume=true; de.classList.add('pt-in'); } }catch(e){}
 if(!resume) de.classList.add('pt-gate'); })();</script>
<title>Project Ticker · __DATE__</title>
<style>
:root{color-scheme:dark;--bg:#0b0d12;--panel:#12151d;--panel2:#171b25;--line:#232838;--text:#e8eaf0;--muted:#8a90a2;--up:#30cc5a;--down:#f63538;--blue:#5aa2ff;--gold:#d9b45a;--amber:#e3a23b;--teal:#4fc3b2;--violet:#a68cff;--put:#f08a4b}
@media (prefers-color-scheme: light){:root:not([data-theme="dark"]){--bg:#f4f5f8;--panel:#ffffff;--panel2:#f8f9fb;--line:#e3e6ec;--text:#14171f;--muted:#5b6274;--up:#178a3c;--down:#c62828;--blue:#1f6fd1;--gold:#a67c00;--amber:#b7791f;--teal:#0f8f7d;--violet:#6d4fc4;--put:#c2410c;color-scheme:light}}
:root[data-theme="light"]{--bg:#f4f5f8;--panel:#ffffff;--panel2:#f8f9fb;--line:#e3e6ec;--text:#14171f;--muted:#5b6274;--up:#178a3c;--down:#c62828;--blue:#1f6fd1;--gold:#a67c00;--amber:#b7791f;--teal:#0f8f7d;--violet:#6d4fc4;--put:#c2410c;color-scheme:light}
*{box-sizing:border-box}html,body{margin:0}
/* the page colour sits on <html> so the ASCII wake canvas can sit between it and the page */
html{background:var(--bg)}#wake{position:fixed;inset:0;width:100%;height:100%;z-index:-1;pointer-events:none;color:var(--text);display:block}
body{background:transparent;color:var(--text);font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;font-variant-numeric:tabular-nums}
a{color:inherit;text-decoration:none}
.wrap{min-height:100vh}
aside{position:fixed;top:0;left:0;bottom:0;width:min(86vw,320px);z-index:60;background:var(--bg);border-right:1px solid var(--line);
 padding:max(18px,env(safe-area-inset-top,0px)) 10px 18px max(10px,env(safe-area-inset-left,0px));overflow:auto;transform:translateX(-102%);transition:transform .32s cubic-bezier(0.3,0.9,0.1,1)}
aside.open{transform:none}
/* Appearance control, pinned to the bottom of the Days menu */
.aside-f{position:sticky;bottom:-18px;margin:14px -10px -18px;padding:12px 14px 18px;background:var(--bg);border-top:1px solid var(--line)}
.aside-f small{display:block;font-size:11px;font-weight:700;letter-spacing:.08em;text-transform:uppercase;color:var(--muted);margin:0 0 8px 2px}
.seg{position:relative;display:grid;grid-template-columns:repeat(3,1fr);background:var(--panel);border:1px solid var(--line);border-radius:999px;padding:3px}
.seg button{position:relative;z-index:1;border:0;background:transparent;color:var(--muted);font:600 12.5px/1 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;padding:9px 0;border-radius:999px;cursor:pointer;display:flex;gap:5px;justify-content:center;align-items:center;-webkit-user-select:none;user-select:none}
.seg button svg{width:14px;height:14px}
.seg button[aria-checked="true"]{color:#fff}.seg button:not([aria-checked="true"]):hover{color:var(--text)}
.seg button:focus-visible{outline:2px solid var(--blue);outline-offset:2px}
.seg>i{position:absolute;top:3px;bottom:3px;left:3px;width:calc((100% - 6px)/3);border-radius:999px;background:var(--blue);transition:transform .32s cubic-bezier(.3,1.3,.5,1)}
html.pt-out body{opacity:0;transition:opacity .18s ease-in}html.pt-in body{opacity:0}html.pt-fade body{transition:opacity .28s ease-out}
@media (prefers-reduced-motion:reduce){.seg>i{transition:none}html.pt-out body,html.pt-fade body{transition:none}}
.aside-h{display:flex;justify-content:space-between;align-items:center}
.aside-x{border:0;background:transparent;color:var(--muted);font-size:20px;cursor:pointer;padding:4px 10px}
aside h2{font-size:12px;letter-spacing:.08em;text-transform:uppercase;color:var(--muted);margin:4px 10px 10px}
.day{display:flex;justify-content:space-between;align-items:center;padding:8px 10px;border-radius:8px;font-size:14px;margin-bottom:3px;
 background:rgba(var(--tint),var(--ta));transition:box-shadow .15s,translate .2s cubic-bezier(.2,.7,.2,1)}
@media (hover:hover) and (pointer:fine) and (prefers-reduced-motion:no-preference){aside{overflow-x:hidden}#days .day{margin-right:14px}}
.day:hover{box-shadow:inset 0 0 0 1px color-mix(in srgb,var(--text) 22%,transparent)}
.day.on{font-weight:600;box-shadow:inset 0 0 0 2px var(--blue)}
.day .spx{font-variant-numeric:tabular-nums}
.day .dr{display:flex;align-items:center;gap:8px}.day .dfl{display:inline-flex;color:var(--gold)}.day .dfl .fl path{fill:currentColor}
.day small{color:var(--muted);font-size:12px}
.badge{min-width:22px;text-align:center;font-size:11.5px;border-radius:999px;padding:1px 7px;background:var(--panel2);border:1px solid var(--line);color:var(--muted)}
.badge.hot{color:var(--text);border-color:var(--blue)}
main{min-width:0;margin:0 auto;padding-block:calc(84px + env(safe-area-inset-top,0px)) 40px;padding-left:max(20px,env(safe-area-inset-left,0px));padding-right:max(20px,env(safe-area-inset-right,0px));max-width:1180px;width:100%}
.sub{color:var(--muted);font-size:13px;text-align:center;margin:0}
/* ---- floating navbar (Annnimate kit, adapted to the dashboard tokens) ---- */
.fnb_wrap{--fnb-bar-h:84px;--fnb-margin:clamp(16px,2.8vw,40px);position:fixed;top:0;left:0;right:0;z-index:50;height:var(--fnb-bar-h);
 padding-top:env(safe-area-inset-top,0px);letter-spacing:-0.01em;-webkit-font-smoothing:antialiased;pointer-events:none}
.fnb_bg{--fnb-ct:0px;--fnb-cx:0px;--fnb-cb:32px;--fnb-cr:0px;--fnb-fill:0;--fnb-blur:0px;--fnb-sat:1;position:absolute;top:0;left:0;right:0;
 height:calc(var(--fnb-bar-h) + 32px);background-color:var(--panel);opacity:calc(var(--fnb-fill) * 1.6);
 -webkit-backdrop-filter:blur(var(--fnb-blur)) saturate(var(--fnb-sat));backdrop-filter:blur(var(--fnb-blur)) saturate(var(--fnb-sat));
 clip-path:inset(var(--fnb-ct) var(--fnb-cx) var(--fnb-cb) var(--fnb-cx) round var(--fnb-cr));pointer-events:none;will-change:clip-path}
.fnb_nav{position:relative;display:grid;grid-template-columns:1fr auto 1fr;align-items:center;height:100%;padding:0 var(--fnb-margin);color:var(--text)}
.fnb_lead{grid-column:1;justify-self:start;display:flex;align-items:center}
.fnb_trail{grid-column:3;justify-self:end;display:flex;align-items:center}
.fnb_flag .fl path{fill:none;transition:fill .2s,color .2s}
.fnb_flag[aria-pressed="true"]{color:var(--gold)}.fnb_flag[aria-pressed="true"] .fl path{fill:currentColor}
.fnb_flag[aria-pressed="true"]::before{opacity:.16}
.fnb_links{grid-column:2;display:flex;align-items:center;gap:14px;margin:0;padding:0;list-style:none}
.fnb_links_item{display:block}
.fnb_link{display:inline-block;padding:6px 0;line-height:1;color:inherit;pointer-events:auto;border-radius:2px}
.fnb_date{font-size:17px;font-weight:650;letter-spacing:-0.02em;white-space:nowrap;text-align:center}
.fnb_date .dl{display:inline-block;min-width:14.6em}.fnb_date .ds{min-width:6.6em}.fnb_date .ds{display:none}
.fnb_arrow{font-size:20px;width:30px;height:30px;padding:0;display:inline-flex;align-items:center;justify-content:center;border-radius:50%;opacity:.75;transition:opacity .18s,background-color .18s}
.fnb_arrow:hover{opacity:1;background:color-mix(in srgb,var(--text) 10%,transparent)}.fnb_arrow.off{opacity:.2;pointer-events:none}
.fnb_cta{position:relative;isolation:isolate;display:inline-flex;align-items:center;gap:7px;height:36px;padding:0 15px;border:0;border-radius:999px;
 background:transparent;font:inherit;font-size:14px;font-weight:600;line-height:1;color:inherit;cursor:pointer;pointer-events:auto}
.fnb_cta::before{content:'';position:absolute;inset:0;z-index:-1;border-radius:inherit;background-color:currentColor;opacity:.12;transition:opacity .2s}
.fnb_cta:hover::before{opacity:.22}
/* light mode: white pills with a hairline edge instead of a grey tint */
@media (prefers-color-scheme: light){
 :root:not([data-theme="dark"]) .fnb_cta::before{background:#fff;opacity:1;box-shadow:0 0 0 1px var(--line),0 1px 2px rgba(20,23,31,.06)}
 :root:not([data-theme="dark"]) .fnb_cta:hover::before{background:#f1f3f6}
 :root:not([data-theme="dark"]) .fnb_flag[aria-pressed="true"]::before{background:color-mix(in srgb,var(--gold) 14%,#fff);opacity:1}}
:root[data-theme="light"] .fnb_cta::before{background:#fff;opacity:1;box-shadow:0 0 0 1px var(--line),0 1px 2px rgba(20,23,31,.06)}
:root[data-theme="light"] .fnb_cta:hover::before{background:#f1f3f6}
:root[data-theme="light"] .fnb_flag[aria-pressed="true"]::before{background:color-mix(in srgb,var(--gold) 14%,#fff);opacity:1}
.fnb_cta .n{font-size:11.5px;border-radius:999px;padding:1px 7px;background:var(--blue);color:#fff}
.fnb_link:focus-visible,.fnb_cta:focus-visible{outline:2px solid var(--blue);outline-offset:2px}
.fnb_wrap{transition:transform .42s cubic-bezier(0.3,0.9,0.1,1)}
.fnb_wrap.is-hidden{transform:translateY(calc(-100% - 12px));transition:transform .36s cubic-bezier(0.7,0,0.16,1)}
.fnb_wrap.is-hidden:focus-within{transform:none}
.fnb_wrap.is-measuring .fnb_nav{display:flex;justify-content:center}
.fnb_wrap.is-measuring .fnb_lead{margin-right:14px}.fnb_wrap.is-measuring .fnb_trail{margin-left:12px}
.fnb_wrap.is-measuring .fnb_links{gap:8px;margin-right:10px}
.strip{position:relative;overflow:hidden;padding:12px 0 4px;--fade:56px;
 -webkit-mask-image:linear-gradient(90deg,transparent,#000 var(--fade),#000 calc(100% - var(--fade)),transparent);mask-image:linear-gradient(90deg,transparent,#000 var(--fade),#000 calc(100% - var(--fade)),transparent)}
.strack{display:flex;width:max-content;animation:smarq var(--sdur,60s) linear infinite}
.sset{display:flex;gap:8px;padding-right:8px}
.strip:hover .strack,.strip.paused .strack{animation-play-state:paused}
@keyframes smarq{to{transform:translateX(-50%)}}
@media (max-width:520px){.strip{--fade:28px}}
@media (prefers-reduced-motion: reduce){.strip{overflow-x:auto;scrollbar-width:none}.strip::-webkit-scrollbar{display:none}.strack{animation:none}}
.tick{flex:0 0 auto;background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:6px 11px;font-size:12.5px}
.tick span{color:var(--muted);display:block;font-size:11.5px}.tick b{font-weight:600}
.pos{color:var(--up)}.neg{color:var(--down)}
h2.sec{font-size:13px;letter-spacing:.07em;text-transform:uppercase;color:var(--muted);margin:22px 0 10px;font-weight:600}
.cards{display:grid;grid-template-columns:repeat(auto-fill,minmax(300px,1fr));gap:12px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:14px;padding:14px 14px 12px;display:flex;flex-direction:column;gap:8px;transition:transform .15s ease,border-color .15s ease;min-width:0}
a.card:hover{border-color:var(--blue);transform:translateY(-2px)}
.ch{display:flex;justify-content:space-between;align-items:flex-start;gap:8px}
.ch .t{font-size:18px;font-weight:700;letter-spacing:.01em}.ch .n{color:var(--muted);font-size:12.5px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;max-width:170px}
.mv{font-size:22px;font-weight:700;text-align:right;line-height:1.1}
.sig{display:flex;align-items:center;gap:8px;font-size:12.5px;color:var(--muted)}
.meter{flex:1;height:6px;background:var(--panel2);border-radius:999px;position:relative;overflow:hidden;border:1px solid var(--line)}
.meter i{position:absolute;left:0;top:0;bottom:0;border-radius:999px}
.meter u{position:absolute;top:-2px;bottom:-2px;width:2px;background:var(--muted)}
.spark{width:100%;height:46px;display:block}
.spk{position:relative;margin-top:12px}
.spk_dot{position:absolute;left:100%;top:50%;width:7px;height:7px;margin:-3.5px 0 0 -3.5px;border-radius:50%;pointer-events:none}
.spk_t{position:absolute;right:0;top:-16px;line-height:1;font-size:10.5px;color:var(--muted);font-variant-numeric:tabular-nums;opacity:0;transition:opacity .2s}
.prl_wrap.is-live .spk_t{opacity:1}
.why{font-size:14px;margin:0}.why.pending{color:var(--muted);font-style:italic}
.tags{display:flex;gap:6px;flex-wrap:wrap}.tag{font-size:11.5px;border:1px solid var(--line);border-radius:999px;padding:1px 8px;color:var(--muted)}
.tag.warn{border-color:var(--gold);color:var(--gold)}
.tag.mood{color:var(--mc);border-color:color-mix(in srgb,var(--mc) 55%,transparent);background:color-mix(in srgb,var(--mc) 12%,transparent)}
.list{background:var(--panel);border:1px solid var(--line);border-radius:14px;overflow:hidden}
.row{display:grid;grid-template-columns:88px minmax(0,1fr) 92px 64px;gap:10px;align-items:center;padding:9px 14px;border-top:1px solid var(--line);font-size:14px}
.row:first-child{border-top:0}.row b{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}.row .nm{color:var(--muted);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.row .r{text-align:right}.row .sg{color:var(--muted);text-align:right;font-size:13px}
a.row:hover{background:var(--panel2)}
.note{color:var(--muted);font-size:12.5px;margin-top:14px}
.empty{color:var(--muted);padding:12px}
.hm{background:var(--panel);border:1px solid var(--line);border-radius:14px;padding:12px;margin-top:14px}
.hmbar{display:flex;align-items:center;gap:12px}
.hmclock{flex:0 0 auto}
.hmbar .lab{display:flex;align-items:baseline;gap:8px;font-size:15px;white-space:nowrap}
.hmbar .tm{display:inline-block;min-width:3.1em;font-weight:700;font-size:17px;font-variant-numeric:tabular-nums}
.hmbar .per{color:var(--muted);font-weight:600}
.hmsub{color:var(--muted);font-size:12px}.hmbar .idx{font-weight:700;font-size:15px;font-variant-numeric:tabular-nums}
.mcap{margin:12px 0 2px}
.mcaph{display:flex;justify-content:space-between;align-items:flex-end;gap:16px;margin-bottom:10px}
.mst{min-width:0;flex:1 1 auto;display:flex;flex-direction:column;gap:3px}.mst.r{align-items:flex-end;text-align:right;flex:0 0 auto}
.mk{font-size:10.5px;font-weight:600;letter-spacing:.07em;text-transform:uppercase;color:var(--muted);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;max-width:100%}
.mk .mkn{color:var(--text);opacity:.8}.mkb{display:none}
/* scramble text (dual scramble): an invisible copy holds the final width, the visible layer sits on top */
.scr{position:relative;white-space:nowrap}
.scr_sr{position:absolute;width:1px;height:1px;padding:0;margin:-1px;overflow:hidden;clip:rect(0,0,0,0);white-space:nowrap;border:0}
.mkp{white-space:pre}.scr_sp{visibility:hidden;white-space:pre}.scr_ly{position:absolute;top:0;left:0;white-space:pre;pointer-events:none}
.scr-c1{color:#8fa67a}.scr-c2{color:inherit}
@media (prefers-color-scheme: light){:root:not([data-theme="dark"]) .scr-c1{color:#5f7a4c}}:root[data-theme="light"] .scr-c1{color:#5f7a4c}
.mv{display:flex;align-items:center;gap:8px;font-size:22px;font-weight:650;line-height:1.15;font-variant-numeric:tabular-nums;white-space:nowrap;letter-spacing:-.01em}
#mcapt{color:var(--text)}
.mpill{font-size:12.5px;font-weight:600;padding:2px 8px;border-radius:999px;background:var(--panel2);border:1px solid var(--line)}
.mpill.pos{background:color-mix(in srgb,var(--up) 13%,transparent);border-color:color-mix(in srgb,var(--up) 30%,transparent)}
.mpill.neg{background:color-mix(in srgb,var(--down) 13%,transparent);border-color:color-mix(in srgb,var(--down) 30%,transparent)}
.mcap{position:relative}
#mcapsvg .cx{font-size:10px;fill:var(--muted)}
.ctip{position:absolute;z-index:5;pointer-events:none;background:var(--panel2);border:1px solid var(--line);border-radius:8px;padding:6px 8px;font-size:11.5px;line-height:1.45;font-variant-numeric:tabular-nums;white-space:nowrap;box-shadow:0 6px 20px rgba(0,0,0,.25)}
#mcapsvg{display:block;width:100%;height:184px;cursor:ew-resize;touch-action:pan-y;user-select:none;-webkit-user-select:none}
@media (max-width:520px){.mlong{display:none}.mk .mcs{display:none}.mv{font-size:19px;gap:6px}.mpill{font-size:11.5px;padding:1px 6px}.mcaph{gap:10px}}
@media (max-width:400px){.mkn.has-short .mkf{display:none}.mkn.has-short .mkb{display:inline}}
.hmctl{display:flex;align-items:center;gap:6px;flex:0 0 auto}
.play{width:40px;height:40px;border-radius:50%;border:1px solid var(--line);background:var(--panel2);color:var(--text);cursor:pointer;flex:0 0 auto;display:grid;place-items:center;padding:0;transition:border-color .2s,transform .12s}
.play.sm{width:32px;height:32px;color:var(--muted)}.play.sm:hover{color:var(--text)}
.play svg{width:18px;height:18px;grid-area:1/1}.play.sm svg{width:15px;height:15px}
.play .i-pause{display:none}.play.on .i-play{display:none}.play.on .i-pause{display:block}
.play:hover{border-color:var(--blue)}.play:active{transform:scale(.93)}
.play:focus-visible{outline:2px solid var(--blue);outline-offset:2px}
.hmbar input[type=range]{flex:1 1 auto;width:auto;min-width:120px;margin:0 4px;accent-color:var(--blue)}
@media (max-width:520px){.hmbar{flex-wrap:wrap}.hmclock{flex:1 1 auto}.hmbar input[type=range]{flex:1 1 100%;order:3;margin:0}}
.secs{display:flex;gap:6px;overflow-x:auto;padding:8px 0 6px;scrollbar-width:none}.secs::-webkit-scrollbar{display:none}
.secs button{flex:0 0 auto;border:1px solid var(--line);background:transparent;color:var(--muted);border-radius:999px;padding:3px 10px;font-size:12px;cursor:pointer}
.secs button.on{background:var(--blue);border-color:var(--blue);color:#fff}
.hmback{position:absolute;top:4px;right:6px;z-index:3;border:1px solid var(--line);background:var(--panel);color:var(--text);border-radius:999px;padding:2px 10px;font-size:12px;font-weight:600;cursor:pointer}
.hmback:hover{border-color:var(--blue)}.tip .hint{color:var(--blue)}
.hmc{position:relative;width:100%}.hmc canvas{display:block;width:100%;border-radius:8px;touch-action:manipulation}
.tip{position:absolute;pointer-events:none;background:var(--panel2);border:1px solid var(--line);border-radius:10px;padding:8px 10px;font-size:13px;box-shadow:0 6px 20px rgba(0,0,0,.25);min-width:170px;z-index:5}
.tip b{font-size:15px}.tip .m{color:var(--muted);font-size:12px}
.hmfoot{display:flex;justify-content:space-between;gap:8px;color:var(--muted);font-size:11.5px;margin-top:6px;flex-wrap:wrap}
.scale{display:flex;align-items:center;gap:4px}.scale i{display:inline-block;width:22px;height:9px;border-radius:2px}
/* ---- stock panel: grows out of the card / row that was clicked ---- */
.xp-scrim{position:fixed;inset:0;z-index:200;background:rgba(0,0,0,.5);opacity:0;transition:opacity .3s}
.xp-scrim.on{opacity:1}
.xp-shell{position:fixed;z-index:201;background:var(--panel);border:1px solid var(--line);border-radius:14px;box-shadow:0 24px 60px rgba(0,0,0,.35);pointer-events:none}
.xp{position:fixed;z-index:202;left:50%;top:50%;transform:translate(-50%,-50%);width:min(920px,calc(100vw - 32px));max-height:calc(100vh - 32px);max-height:calc(100dvh - 32px);
 border-radius:14px;display:flex;flex-direction:column;outline:none;overflow:hidden}
/* Options tab: fills the screen with the same 16px gap on every side, so its size is known before the page inside loads */
.xp.wide{height:calc(100vh - 32px);height:calc(100dvh - 32px)}.xp.wide .xg-strip{display:none}.xp.wide .xp-in{flex:1;min-height:0}
.xp-in{overflow:auto;overscroll-behavior:contain;padding:18px 22px 20px;display:flex;flex-direction:column;gap:18px}
/* main page: no system scrollbar; a slim rail with a sliding dot (black in light mode, white in dark)
   shows only while scrolling, then fades */
html{scrollbar-width:none}html::-webkit-scrollbar{display:none}
:root{--sbdot:#fff}
@media (prefers-color-scheme: light){:root:not([data-theme="dark"]){--sbdot:#000}}
:root[data-theme="light"]{--sbdot:#000}
.pg-sb{position:fixed;right:max(6px,env(safe-area-inset-right,0px));top:calc(84px + env(safe-area-inset-top,0px));bottom:calc(18px + env(safe-area-inset-bottom,0px));width:3px;border-radius:3px;
 background:color-mix(in srgb,var(--muted) 24%,transparent);opacity:0;pointer-events:none;z-index:40;transition:opacity .35s ease}
.pg-sb i{position:absolute;left:50%;top:0;width:9px;height:9px;margin:-4.5px 0 0 -4.5px;border-radius:50%;background:var(--sbdot);
 box-shadow:0 0 0 3px color-mix(in srgb,var(--sbdot) 18%,transparent)}
.pg-sb.on{opacity:1;transition-duration:.12s}
.pg-sb.side{left:calc(min(86vw,320px) - 8px);right:auto;top:calc(max(18px,env(safe-area-inset-top,0px)) + 4px);z-index:61}
aside{scrollbar-width:none}aside::-webkit-scrollbar{display:none}
@media (prefers-reduced-motion:reduce){.pg-sb{transition:none}}
/* no system scrollbar: a short rail with a sliding dot shows only while scrolling, then fades */
.xp-in{scrollbar-width:none}.xp-in::-webkit-scrollbar{display:none}
.xp-sb{position:absolute;right:5px;top:0;width:6px;height:96px;opacity:0;pointer-events:none;z-index:2;transition:opacity .35s ease}
.xp-sb::before{content:"";position:absolute;left:2px;top:5px;bottom:5px;width:2px;border-radius:2px;background:var(--muted);opacity:.3}
.xp-sb i{position:absolute;left:0;top:0;width:6px;height:16px;border-radius:4px;background:var(--text);box-shadow:0 0 0 3px var(--panel)}
.xp-sb.on{opacity:1;transition-duration:.12s}
.xp-hd{display:flex;justify-content:space-between;align-items:flex-start;gap:14px}
.xp-t{font-size:26px;font-weight:700;letter-spacing:-.02em;line-height:1.1}.xp-n{color:var(--muted);font-size:14px;margin-top:2px}
.xp-hd{padding-right:40px}
.xp-mv{text-align:right;white-space:nowrap}.xp-mv b{display:block;font-size:26px;line-height:1.1;letter-spacing:-.01em}.xp-mv span{display:block;color:var(--muted);font-size:13px}
.xp-x{position:absolute;top:14px;right:14px;border:0;background:var(--panel2);color:var(--muted);width:32px;height:32px;border-radius:999px;font-size:16px;cursor:pointer;z-index:2}
.xp-x:hover{color:var(--text)}
.xp-sec{display:flex;flex-direction:column;gap:8px}
.xp-h{font-size:10.5px;font-weight:600;letter-spacing:.07em;text-transform:uppercase;color:var(--muted);margin:0}
.xp-box{background:var(--panel2);border:1px solid var(--line);border-radius:12px;padding:12px 14px}
.xp-why{font-size:15px;margin:0}.xp-why.pending{color:var(--muted);font-style:italic}
.xp-bars{display:grid;grid-template-columns:auto 1fr 64px;gap:8px 12px;align-items:center;font-size:13.5px}
.xp-bar{position:relative;height:10px;background:var(--panel);border-radius:999px;border:1px solid var(--line);overflow:hidden}
.xp-bar::after{content:"";position:absolute;left:50%;top:-2px;bottom:-2px;width:1px;background:var(--muted);opacity:.6}
.xp-bar i{position:absolute;top:0;bottom:0;border-radius:999px}
.xp-bars .v{text-align:right;font-variant-numeric:tabular-nums;font-weight:600}
.xp-note{font-size:12px;color:var(--muted);margin:0}
.xp-chart{width:100%;height:150px;display:block}
.xp-stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(118px,1fr));gap:8px}
.xp-stat{background:var(--panel2);border:1px solid var(--line);border-radius:10px;padding:8px 10px}
.xp-stat span{display:block;font-size:11px;color:var(--muted);letter-spacing:.02em}.xp-stat b{font-size:15px;font-variant-numeric:tabular-nums}
.xp-chips{display:flex;flex-wrap:wrap;gap:6px}.xp-chip{border:1px solid var(--line);border-radius:999px;padding:3px 10px;font-size:13px;background:var(--panel2)}
.xp-news{list-style:none;margin:0;padding:0;display:flex;flex-direction:column;gap:8px}
.xn{border:1px solid var(--line);border-radius:12px;background:var(--panel2);transition:border-color .2s}
.xn.open{border-color:color-mix(in srgb,var(--blue) 45%,var(--line))}
.xn-h{all:unset;box-sizing:border-box;width:100%;display:grid;grid-template-columns:1fr auto;gap:10px;align-items:center;padding:10px 12px;cursor:pointer;border-radius:12px;-webkit-user-select:none;user-select:none}
.xn-h:focus-visible{outline:2px solid var(--blue);outline-offset:2px}
.xn-h>i{font-style:normal;color:var(--muted);transition:transform .3s}.xn.open .xn-h>i{transform:rotate(180deg)}
.xn-m{display:flex;gap:6px;align-items:center;margin-bottom:3px;color:var(--muted);font-size:12px}
.xn-src{font-size:10.5px;font-weight:700;padding:2px 7px;border-radius:999px;background:color-mix(in srgb,var(--muted) 16%,transparent)}
.xn-h b{display:block;font-weight:600;font-size:14px;line-height:1.4}
/* headlines type themselves the first time the list comes into view (no cursor) */
.xp-news.wait .xn-h b,.xp-news.wait .xn-m,.xp-news.wait .xn-h>i{visibility:hidden}.xn-ty{opacity:0}.xn-ty.on{opacity:1}
.xn-b{display:grid;grid-template-rows:0fr;transition:grid-template-rows .35s cubic-bezier(.2,.7,.2,1)}.xn.open .xn-b{grid-template-rows:1fr}
.xn-b>div{overflow:hidden}.xn-in{padding:0 12px 12px}
.xn-in p{margin:0 0 10px;font-size:13.5px;line-height:1.5;opacity:.88}
.xn-why{border-left:3px solid var(--amber);background:color-mix(in srgb,var(--amber) 10%,transparent);border-radius:0 8px 8px 0;padding:7px 10px;font-size:13px;line-height:1.45;margin-bottom:10px}
.xn-why b{display:block;font-size:10.5px;letter-spacing:.06em;text-transform:uppercase;color:var(--amber)}
/* Options (Breakdown tab): the mood on a five-step scale, the dealer-hedging regime in words, then the put wall,
   today's close and the call wall side by side */
:root{--m0:#f63538;--m1:#e8833a;--m2:#8a90a2;--m3:#7cc96b;--m4:#30cc5a}
@media (prefers-color-scheme: light){:root:not([data-theme="dark"]){--m0:#c62828;--m1:#c2610f;--m2:#5b6274;--m3:#4f9a3f;--m4:#178a3c}}
:root[data-theme="light"]{--m0:#c62828;--m1:#c2610f;--m2:#5b6274;--m3:#4f9a3f;--m4:#178a3c}
.xo-mood{font-size:24px;font-weight:300;letter-spacing:-.01em;line-height:1;color:var(--mc)}
.xo-seg{display:grid;grid-template-columns:repeat(5,1fr);gap:4px;margin-top:8px}
.xo-seg div{display:flex;flex-direction:column;gap:5px;align-items:center;min-width:0}
.xo-seg i{display:block;width:100%;height:6px;border-radius:3px;background:color-mix(in srgb,var(--muted) 22%,transparent)}
.xo-seg div.on i{background:var(--mc)}.xo-seg span{font-size:10.5px;color:var(--muted);white-space:nowrap}.xo-seg div.on span{color:var(--mc);font-weight:700}
/* the mood's reveal: grey until its segment flickers on; then the word types and the label lights up */
.xo-pre .xo-mood{opacity:0}.xo-pre.typing .xo-mood{opacity:1}
.xo-pre .xo-seg div.on i{background:color-mix(in srgb,var(--muted) 22%,transparent)}.xo-pre .xo-seg div.on.lit i{background:var(--mc)}
.xo-pre .xo-seg div.on span{color:var(--muted);font-weight:400}.xo-pre .xo-seg div.on.lab span{color:var(--mc);font-weight:700;transition:color var(--lt,.6s) ease}
.xo-seg div.on.glow i{box-shadow:0 0 12px color-mix(in srgb,var(--mc) 75%,transparent)}
.xo-ty{opacity:0}.xo-ty.on{opacity:1}
.xo-reg{margin-top:16px;padding:12px 14px;border-radius:0 14px 14px 0;--rc:var(--teal);background:color-mix(in srgb,var(--rc) 9%,transparent);border-left:3px solid var(--rc)}
.xo-reg.neg{--rc:var(--amber)}
.xo-reg b{display:block;font-size:10.5px;letter-spacing:.07em;text-transform:uppercase;color:var(--rc);margin-bottom:2px}.xo-reg p{margin:0;font-size:13px;line-height:1.45}
.xo-tri{display:grid;grid-template-columns:1fr auto 1fr;gap:10px;margin-top:16px;align-items:end;text-align:center}
.xo-tri span{display:block;font-size:11px;color:var(--muted)}.xo-tri b{display:block;font-size:24px;font-weight:200;font-variant-numeric:tabular-nums;line-height:1.1}
.xo-tri em{display:block;font-style:normal;font-size:11.5px;color:var(--muted);font-variant-numeric:tabular-nums}
.xo-tri .md b{font-size:30px;font-weight:300}.xo-tri .pw b{color:var(--put)}.xo-tri .cw b{color:var(--blue)}
.xo-sm{display:flex;justify-content:space-between;gap:10px;margin-top:14px;padding-top:12px;border-top:1px solid var(--line);font-size:12px;color:var(--muted)}.xo-sm b{color:var(--text);font-weight:600;font-variant-numeric:tabular-nums}
.xn-go{color:var(--blue);font-size:12.5px;font-weight:600;text-decoration:none}.xn-go:hover{text-decoration:underline}
@media (prefers-reduced-motion:reduce){.xn-b,.xn-h>i{transition:none}}
.xp-tabs{display:flex;gap:4px;padding:4px;background:var(--panel2);border:1px solid var(--line);border-radius:999px;align-self:flex-start}
.xp-tabs button{border:0;background:transparent;color:var(--muted);font:600 13.5px/1 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;padding:9px 16px;border-radius:999px;cursor:pointer}
.xp-tabs{position:relative}.xp-tabs button{position:relative;z-index:1}.xp-tabs button[aria-selected="true"]{color:#fff}
.xp-ind{position:absolute;z-index:0;top:4px;bottom:4px;left:0;right:0;border-radius:999px;background:var(--blue);pointer-events:none}
.xp-ind.go{transition:left .5s cubic-bezier(.5,0,.2,1),right .5s cubic-bezier(.5,0,.2,1)}
.xp-ind.go.fwd{transition:left .55s cubic-bezier(.5,0,.2,1),right .3s cubic-bezier(.3,.9,.3,1)}
.xp-ind.go.back{transition:left .3s cubic-bezier(.3,.9,.3,1),right .55s cubic-bezier(.5,0,.2,1)}
.xp-tabs button:disabled{opacity:.4;cursor:default}
.xp-tabs button:not([aria-selected="true"]):not(:disabled):hover{color:var(--text)}
.xp-tab{display:flex;flex-direction:column;gap:18px}.xp-tab[hidden]{display:none}
/* ---- four gates: pinned pill strip + separate section cards ---- */
.xg-strip{position:sticky;top:-18px;z-index:1;margin:-18px -22px 0;padding:10px 56px 10px 22px;background:var(--panel);border-bottom:1px solid var(--line)}
/* solid band above the pinned strip, so nothing shows through the panel's top padding */
/* compact header: tighter gaps between the title row, the Breakdown/Options switch and the pills; the pill strip pins flush to the
   panel top (top = minus the top padding) with equal space above and below the pills, pinned or not */
.xp-tabs{margin-top:-6px}.xg-pill{user-select:none;-webkit-user-select:none}
.xg-pills{display:flex;flex-wrap:wrap;gap:7px}
.xg-pill{--c:var(--muted);display:inline-flex;align-items:center;gap:7px;font:inherit;font-size:12.5px;padding:6px 12px;border-radius:999px;color:var(--text);cursor:pointer;
 border:1px solid color-mix(in srgb,var(--c) 45%,var(--line));background:color-mix(in srgb,var(--c) 12%,transparent);transition:background .15s,border-color .15s,box-shadow .15s}
.xg-pill:hover:not(:disabled){background:color-mix(in srgb,var(--c) 22%,transparent);border-color:var(--c)}
.xg-pill[aria-current="true"],.xg-pill.lit{background:color-mix(in srgb,var(--c) 26%,transparent);border-color:var(--c);box-shadow:0 0 0 1px var(--c)}
.xg-pill:disabled{opacity:.45;cursor:default}
.s-nav{--c:var(--muted)}
:root{--g1:#5aa2ff;--g2:#9ccc65;--g3:#4fc3b2;--g4:#f08a4b;--g5:#b18cff}
@media (prefers-color-scheme: light){:root:not([data-theme="dark"]){--g1:#1f6fd1;--g2:#4f8a1f;--g3:#0f8f7d;--g4:#c2410c;--g5:#7a4fd0}}
:root[data-theme="light"]{--g1:#1f6fd1;--g2:#4f8a1f;--g3:#0f8f7d;--g4:#c2410c;--g5:#7a4fd0}
/* group colour on the labels only: the pill's dot, edge and tint, and the dot before a section title.
   A check pill's status word keeps its status colour */
.xg-pill[style*="--gc"]{border-color:color-mix(in srgb,var(--gc) 50%,var(--line));background:color-mix(in srgb,var(--gc) 13%,transparent)}
.xg-pill[style*="--gc"] i{background:var(--gc)}
.xg-pill[style*="--gc"]:hover:not(:disabled){background:color-mix(in srgb,var(--gc) 24%,transparent);border-color:var(--gc)}
.xg-pill[style*="--gc"][aria-current="true"],.xg-pill[style*="--gc"].lit{background:color-mix(in srgb,var(--gc) 28%,transparent);border-color:var(--gc);box-shadow:0 0 0 1px var(--gc)}
.xp-sec>.xp-h{display:flex;align-items:center;gap:8px;transition:color .3s}.xp-sec>.xp-h i{width:8px;height:8px;border-radius:50%;background:var(--gc);flex:0 0 auto}
.xg-card[style*="--gc"] .xg-h i{background:var(--gc)}
.xp-sec{scroll-margin-top:0}.xp-sec.xp-card{transition:border-color .3s}.xp-sec.xp-card.flash,.xg-card[style*="--gc"].flash{border-color:var(--gc)}
.xp-sec.flash>.xp-h{color:var(--gc)}
.xg-pill i,.xg-h i{width:8px;height:8px;border-radius:50%;background:var(--c);display:inline-block;flex:0 0 auto}
.xg-pill b{font-weight:600}.xg-pill em{font-style:normal;color:var(--c);font-weight:600}
.s-info{--c:var(--blue)}.s-flag{--c:var(--amber)}.s-calm{--c:var(--teal)}
.xg-card{background:var(--panel2);border:1px solid var(--line);border-radius:12px;padding:14px 16px;display:flex;flex-direction:column;gap:10px;outline:none;transition:border-color .3s}
.xg-card.flash{border-color:var(--c)}
/* Options, Peers and Headlines sit in the same rounded card as the checks above them; what sits inside
   takes the panel colour so it still stands out from the card */
.xp-sec.xp-card{background:var(--panel2);border:1px solid var(--line);border-radius:12px;padding:14px 16px;gap:10px}
.xp-card .xn,.xp-card .xp-chip,.xp-card .xp-box,.xp-card .xp-stat{background:var(--panel)}
.xp-grp{background:var(--panel2);border:1px solid var(--line);border-radius:12px;padding:0 16px}
.xp-grp>.xg-card,.xp-grp>.xp-sec.xp-card{background:none;border:0;border-radius:0;padding:14px 0;margin:0}
.xp-grp>*+*{border-top:1px solid var(--line)!important}
.xp-grp>.flash .xg-h,.xp-grp>.flash>.xp-h{color:var(--gc)}
/* tapping a pill lights the outline of the section's own rectangle in its group colour for a moment */
.xp-grp{--gr:12px}.flash{position:relative}
.flash::after{content:"";position:absolute;inset:0;border-radius:inherit;pointer-events:none;
 box-shadow:inset 0 0 0 1.5px var(--gc,var(--c));animation:sec-lit 1.4s ease forwards}
.xp-grp>.flash::after{inset:0 -16px;border-radius:0}
.xp-grp>.flash:first-child::after{border-top-left-radius:var(--gr);border-top-right-radius:var(--gr)}
.xp-grp>.flash:last-child::after{border-bottom-left-radius:var(--gr);border-bottom-right-radius:var(--gr)}
@keyframes sec-lit{0%{opacity:0}12%{opacity:1}55%{opacity:1}100%{opacity:0}}
@media (prefers-reduced-motion:reduce){.flash::after{animation-duration:.01s}}
.xg-hd{display:flex;align-items:center;justify-content:space-between;gap:10px}
.xg-h{margin:0;font-size:10.5px;font-weight:600;letter-spacing:.07em;text-transform:uppercase;color:var(--muted);display:flex;align-items:center;gap:8px}
.xg-r{display:flex;align-items:center;gap:8px}
.xg-bulb{width:30px;height:30px;border-radius:50%;display:grid;place-items:center;padding:0;cursor:pointer;color:var(--muted);background:var(--panel);border:1px solid var(--line);transition:color .15s,border-color .15s,background .15s}
.xg-bulb:hover,.xg-bulb[aria-expanded="true"]{color:var(--gold);border-color:var(--gold)}.xg-bulb[aria-expanded="true"]{background:color-mix(in srgb,var(--gold) 14%,transparent)}
.xg-tip{font-size:13px;line-height:1.55;color:var(--text);background:color-mix(in srgb,var(--muted) 8%,transparent);border:1px solid var(--line);border-radius:10px;padding:10px 12px}
.xg-ex{font-size:10.5px;color:var(--muted);border:1px solid var(--line);border-radius:999px;padding:1px 8px}
.xg-chip{align-self:flex-start;font-size:12px;font-weight:600;padding:3px 10px;border-radius:999px;color:var(--c);border:1px solid color-mix(in srgb,var(--c) 45%,var(--line));background:color-mix(in srgb,var(--c) 12%,transparent)}
.xg-note{margin:0;font-size:13.5px;line-height:1.55}.xg-note b{font-weight:600}.xg-mut{color:var(--muted);font-size:12px}
.xg-sub{font-size:12px;font-weight:600;margin:4px 0 -2px}
.xg-card svg{display:block;width:100%;height:auto;max-width:520px}.xg-card svg.xg-band{max-width:none}
.xg-card .xg-bulb svg{width:16px;height:16px;max-width:none}   /* same bulb size as the options pages */
.xg-card svg .gl{stroke:var(--line);stroke-width:1}
.xg-ax{fill:var(--muted);font:10px -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif}
.xg-lb{fill:var(--text);font:600 10.5px -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif}
.xg-pbar{position:relative;height:14px;border-radius:7px;margin:26px 0 22px;background:linear-gradient(90deg,var(--panel) 0 50%,color-mix(in srgb,var(--muted) 18%,var(--panel)) 50% 90%,color-mix(in srgb,var(--amber) 45%,var(--panel)) 90%);border:1px solid var(--line)}
.xg-pbar .m{position:absolute;top:-7px;bottom:-7px;width:3px;background:var(--text);border-radius:2px;transform:translateX(-50%)}
.xg-pbar .m span{position:absolute;bottom:100%;left:50%;transform:translateX(-50%);margin-bottom:3px;font-size:11.5px;font-weight:700;white-space:nowrap}
.xg-pbar .tk{position:absolute;top:100%;margin-top:6px;font-size:10.5px;color:var(--muted);white-space:nowrap}.xg-pbar .tk.mid{left:50%;transform:translateX(-50%)}
.xg-vb{display:grid;grid-template-columns:150px 1fr 52px;gap:8px;align-items:center;font-size:12.5px;color:var(--muted)}
.xg-vb i{height:10px;border-radius:5px;background:var(--panel);border:1px solid var(--line);position:relative;overflow:hidden;display:block}
.xg-vb i::after{content:"";position:absolute;inset:0 auto 0 0;width:var(--w);background:var(--c);border-radius:5px}
.xg-vb span:last-child{text-align:right;color:var(--text);font-variant-numeric:tabular-nums}
/* Positioning (stocks): big number beside the recent sessions as dots; only today's dot is coloured */
.xg-ps{display:flex;align-items:flex-start;gap:18px;flex-wrap:wrap;margin-bottom:4px}
.xg-ps .word{font-size:12px;font-weight:700;letter-spacing:.06em;text-transform:uppercase;color:var(--zc)}
.xg-ps .big{font-size:44px;font-weight:200;line-height:1;letter-spacing:-.04em;font-variant-numeric:tabular-nums}
.xg-ps .unit{font-size:12.5px;color:var(--muted);margin-top:4px}
.xg-ps .viz{flex:1 1 230px;min-width:0}.xg-card .xg-ps svg{display:block;width:100%;max-width:none;height:auto;overflow:visible;margin:0}
.xg-ps .axl{display:flex;justify-content:space-between;gap:8px;margin-top:6px;font-size:11px;color:var(--muted)}
.xg-ps svg.wait .pd-t,.xg-ps svg.wait .pd-l{opacity:0}.xg-ps .pd-t{transition:fill .35s ease}
.xg-ps.z-put{--zc:var(--put)}.xg-ps.z-call{--zc:var(--blue)}.xg-ps.z-norm{--zc:var(--teal)}
/* Timeline card, editorial: big light countdown numbers, text centred on them, no boxes */
.xg-quiet{font-size:13px;color:var(--muted);font-style:italic;margin:0 0 6px}.xg-quiet b{font-style:normal;color:var(--text)}.xg-quiet.warn b{color:var(--amber)}
.xg-evs{display:flex;flex-direction:column}.xg-evs.wait .xg-ev{opacity:0}
.xg-ev{display:grid;grid-template-columns:68px minmax(0,1fr) auto;gap:0 14px;align-items:center;padding:9px 0}
.xg-ev.dim{opacity:.45}
.xg-ev .cd{font-size:36px;font-weight:200;line-height:1;letter-spacing:-.04em;font-variant-numeric:tabular-nums;color:var(--c);display:flex;align-items:baseline}
.xg-ev .cd small{font-size:11px;font-weight:600;letter-spacing:.04em;margin-left:2px;color:var(--muted)}
.xg-ev h4{margin:0;font-size:14px;font-weight:600;line-height:1.3}.xg-ev.exp h4{color:var(--c)}
.xg-ev p{margin:1px 0 0;font-size:12.5px;color:var(--muted)}
.xg-ev .dt{font-size:12px;color:var(--muted);text-align:right;white-space:nowrap}
@media (max-width:380px){.xg-ev{grid-template-columns:54px minmax(0,1fr) auto;gap:0 10px}.xg-ev .cd{font-size:30px}}
.xg-wk{display:grid;grid-template-columns:repeat(4,1fr);gap:6px}
.xg-wk .cell{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:8px;min-width:0;display:flex;flex-direction:column;gap:6px;min-height:92px}
.xg-wk h4{margin:0;font-size:10.5px;color:var(--muted);font-weight:600;letter-spacing:.04em;text-transform:uppercase}
.xg-wk .evc{--c:var(--amber);font-size:11.5px;padding:4px 7px;border-radius:7px;border:1px solid color-mix(in srgb,var(--c) 45%,var(--line));background:color-mix(in srgb,var(--c) 12%,transparent);line-height:1.3}
.xg-wk .evc.dim{--c:var(--muted)}.xg-wk .evc b{font-weight:600}.xg-wk .evc small{display:block;color:var(--muted);font-size:10.5px}
.xg-wk .exp{border-radius:8px;border:1px solid color-mix(in srgb,var(--blue) 50%,var(--line));background:color-mix(in srgb,var(--blue) 14%,transparent);color:var(--blue);font-size:11.5px;font-weight:600;padding:6px 8px;text-align:center}
@media (max-width:520px){.xp-tabs button{padding:9px 13px}}
@media (max-width:520px){.xg-strip{top:-14px;margin:-16px -16px 0;padding:9px 50px 9px 16px}
 .xg-pills{gap:6px;flex-wrap:nowrap;overflow-x:auto;scrollbar-width:none;margin-right:-50px;padding-right:50px;
  -webkit-mask-image:linear-gradient(90deg,#000 calc(100% - 64px),transparent calc(100% - 14px));mask-image:linear-gradient(90deg,#000 calc(100% - 64px),transparent calc(100% - 14px))}
 .xg-pills::-webkit-scrollbar{display:none}.xg-pill{flex:0 0 auto}.xg-pill{padding:5px 9px;font-size:11.5px;gap:5px}.xg-vb{grid-template-columns:104px 1fr 46px}}
@media (prefers-reduced-motion:reduce){.xg-card,.xg-pill{transition:none}}
.xp-frame{width:100%;height:70vh;border:0;display:block;background:transparent}
.xp-drv{margin:0;padding-left:22px;display:grid;gap:12px}.xp-drv p{margin:0;font-size:15px;line-height:1.5}
.xp-src{margin-top:4px!important;font-size:13px!important}.xp-src a{color:var(--muted);text-decoration:underline}
.xp-ctx,.xp-conf{margin:12px 0 0;font-size:15px;line-height:1.5}
.xp-auto{margin:8px 0 0;color:var(--muted);font-size:13px}
.xp-noopt{margin:24px 4px;color:var(--muted);font-size:15px;line-height:1.5}   /* Options tab for an asset with no options page: says why */
.xp-tabs button.xpt-none{opacity:.6}
html.xp-open,html.xp-open body{overflow:hidden}
[data-x]{cursor:pointer;-webkit-tap-highlight-color:transparent}
@media (max-width:520px){.xp{width:calc(100vw - 20px);max-height:calc(100dvh - 20px)}.xp.wide{height:calc(100dvh - 20px)}.xp-t,.xp-mv b{font-size:22px}.xp-chart{height:120px}.xp-in{padding:14px 16px 16px;gap:16px}}
/* ---- process rail (Annnimate kit), vertical at every width ---- */
.prl_wrap{position:relative;width:100%;height:var(--prl-track,auto);--prl-fg:var(--text);--prl-grey:var(--muted);--prl-line:var(--line);--prl-bg:var(--bg);--prl-gutter:16px}
.prl_stage{position:relative;display:block;width:100%;padding:0}
.prl_rail{position:relative;width:100%;padding-left:64px}
.prl_svg{display:block;overflow:visible}.prl_svg_desktop{display:none}
.prl_svg_mobile{position:absolute;top:0;left:0;width:64px;height:100%}
.prl_path,.prl_path_ghost{fill:none;stroke:var(--prl-fg);stroke-width:1.2;stroke-linecap:round}
.prl_path_ghost{stroke:var(--prl-line)}
.prl_bead{position:absolute;top:0;left:0;z-index:2;width:var(--prl-bead,10px);height:var(--prl-bead,10px);border-radius:50%;background:var(--prl-fg);
 box-shadow:0 0 0 calc(var(--prl-bead,10px) * .5) var(--prl-bg);pointer-events:none;will-change:transform}
.prl_steps{display:grid;grid-auto-flow:row;row-gap:34px;margin:0;padding:0;list-style:none}
.prl_step{position:relative;min-width:0}
.prl_step_btn{display:block;width:100%}
.prl_step_num{position:absolute;left:-64px;width:64px;text-align:center;top:2px;display:block;height:1em;font-size:13px;font-weight:600;line-height:1;color:var(--prl-grey);font-variant-numeric:tabular-nums}
.prl_step_num::after{content:"";position:absolute;inset:-6px 8px;z-index:-1;background:var(--prl-bg)}
.prl_col{position:relative;display:inline-block;overflow:clip;width:.64em;height:1em;line-height:1;vertical-align:baseline}
.prl_col::before{content:'0';visibility:hidden}
.prl_strip{position:absolute;top:0;left:0;width:100%;will-change:transform}.prl_glyph{display:block;height:1em;line-height:1;text-align:center}
.prl_step_title{display:flex;align-items:baseline;justify-content:space-between;gap:10px;font-size:20px;font-weight:700;line-height:1.15;letter-spacing:-.02em}
.prl_step_title .mv{font-size:20px}
/* dual scramble (Annnimate kit): moves decode as each step is reached */
[data-anm-dual-scramble]{position:relative;display:inline-block;white-space:nowrap}
.dual_scramble_sr{position:absolute;width:1px;height:1px;padding:0;margin:-1px;overflow:hidden;clip:rect(0,0,0,0);white-space:nowrap;border:0}
.dual_scramble_spacer{visibility:hidden;white-space:nowrap;display:inline;pointer-events:none;user-select:none}
.dual_scramble_layer{position:absolute;top:0;right:0;white-space:nowrap;display:inline;pointer-events:none}
.ds_c1{color:var(--muted)}.ds_c2{color:inherit}
.prl_wrap.is-live .prl_step .prl_step_title .mv{opacity:0;transform:translateY(6px);transition:opacity .45s cubic-bezier(0.3,0.9,0.1,1),transform .45s cubic-bezier(0.3,0.9,0.1,1)}
.prl_wrap.is-live .prl_step.is-reached .prl_step_title .mv{opacity:1;transform:none;transition-delay:.12s}
.prl_step_text{display:block;margin-top:3px;font-size:13px;color:var(--prl-grey)}
.prl_step_media{display:block;margin-top:10px;transform-origin:50% 0;will-change:transform,opacity}
.prl_step_media .card{gap:8px;position:relative}
/* hover: the border takes the move's colour, with a short white (dark in light mode) highlight circling it, 8 s a lap */
/* hover: the edge takes the move's colour, and every 3 s a thin, soft white shine sweeps across it diagonally,
   like light catching metal; a faint outer light in the move's colour */
@property --gx{syntax:'<percentage>';inherits:false;initial-value:-30%}
.prl_step_media .card:hover{border-color:var(--gl,var(--blue))}
.prl_step_media .card::before,.prl_step_media .card::after{content:"";position:absolute;pointer-events:none;border-radius:inherit;corner-shape:inherit;opacity:0;transition:opacity .45s ease}
.prl_step_media .card::before{inset:-1px;padding:1.5px;
 background:linear-gradient(115deg,var(--gl,var(--blue)) 0 calc(var(--gx) - 8%),color-mix(in srgb,var(--gl,var(--blue)) 35%,#fff) var(--gx),var(--gl,var(--blue)) calc(var(--gx) + 8%) 100%);
 -webkit-mask:linear-gradient(#000 0 0) content-box,linear-gradient(#000 0 0);-webkit-mask-composite:xor;mask-composite:exclude;
 animation:gx-sweep 3.2s cubic-bezier(.5,0,.3,1) infinite;animation-play-state:paused}
.prl_step_media .card::after{inset:0;z-index:-1;box-shadow:0 0 18px -4px color-mix(in srgb,var(--gl,var(--blue)) 40%,transparent)}
.prl_step_media .card:hover::before{opacity:1;animation-play-state:running}.prl_step_media .card:hover::after{opacity:1}
@keyframes gx-sweep{0%{--gx:-30%}70%,100%{--gx:130%}}
@media (hover:none),(prefers-reduced-motion:reduce){.prl_step_media .card::before,.prl_step_media .card::after{display:none}}
.prl_step_media .list{margin-top:2px}
.prl_step[aria-current] .prl_step_num,.prl_step_btn[aria-current] .prl_step_num{color:var(--prl-fg)}
@media (max-width:820px){.prl_rail{padding-left:46px}.prl_svg_mobile{width:46px}.prl_step_num{left:-46px;width:46px}.prl_step_title,.prl_step_title .mv{font-size:18px}}
@media (prefers-reduced-motion: reduce){.prl_bead,.prl_step,.prl_strip,.prl_step_media{will-change:auto}}
.scrim{display:block;position:fixed;inset:0;background:rgba(0,0,0,.45);z-index:55;opacity:0;pointer-events:none;transition:opacity .25s}
.scrim.open{opacity:1;pointer-events:auto}
@media (max-width:820px){
 .fnb_wrap{--fnb-bar-h:68px}
 .fnb_links{gap:4px}
 .fnb_date{font-size:15px}.fnb_date .dl{display:none}.fnb_date .ds{display:inline}
 .fnb_cta{padding:0 12px}.fnb_cta .lbl{display:none}
 main{padding-top:calc(70px + env(safe-area-inset-top,0px));padding-left:max(16px,env(safe-area-inset-left,0px));padding-right:max(16px,env(safe-area-inset-right,0px))}
 .cards{grid-template-columns:1fr}
 .row{grid-template-columns:78px minmax(0,1fr) 78px 48px;gap:8px;padding:9px 12px}
}
@media (prefers-reduced-motion: reduce){*{transition:none!important}}
@media (min-width:821px){main{padding-top:calc(88px + env(safe-area-inset-top,0px))}}
html.is-loading,html.is-loading body{overflow:hidden;overscroll-behavior:none}
/* tap to start: four turning squares hold the page while it loads. The tap switches the sound
   on; the squares fly to the heatmap card's corners and draw its frame, then the page rises in */
#pre{display:none}
html.pt-gate,html.pt-gate body{overflow:hidden;overscroll-behavior:none}
html.pt-gate #pre{display:block;position:fixed;inset:0;z-index:300;background:var(--bg);cursor:pointer;outline:none;touch-action:none;transition:background-color .6s ease;-webkit-tap-highlight-color:transparent}
html.pt-gate .hm{opacity:0}
#pre.gone{background-color:transparent;pointer-events:none}
#pre .cl{position:absolute;left:50%;top:50%;width:0;height:0}
#pre .sq,.pre-fly{position:absolute;left:0;top:0;width:6px;height:6px;margin:-3px 0 0 -3px;background:var(--text)}
.pre-fly{position:fixed;z-index:301;margin:0;pointer-events:none}
.pre-svg{position:fixed;left:0;top:0;z-index:301;pointer-events:none;overflow:visible}
#pre .hint{position:absolute;left:0;right:0;top:calc(50% + 30px);text-align:center;font-size:13px;color:var(--muted);letter-spacing:.04em;transition:opacity .3s}
#pre .hw{visibility:hidden}#pre .hw.on{visibility:visible}#pre.gone .hint{opacity:0}
html.rv [data-rv]:not(.rv-done),html.rv #h1:not(.rv-done){opacity:0}
#h1 .w{display:inline-block}

/* squircle corners (classic squircle: superellipse corners 1.75x the old radius). Chrome and Edge
   draw them natively; a small script draws the same shape in other browsers (see the end of the page) */
@supports (corner-shape: squircle){
 .card,.list,.hm,.xp-shell,.xp{border-radius:24.5px;corner-shape:squircle}
 .xp-box,.xg-card,.xn,.xp-card,.xp-grp{border-radius:21px;corner-shape:squircle}
 .xp-grp>.xg-card,.xp-grp>.xp-card{border-radius:0}
 .xp-grp{--gr:20px}.flash::after{corner-shape:squircle}
 .tip{border-radius:17.5px;corner-shape:squircle}
 .xn-why,.xo-reg{border-radius:0 14px 14px 0;corner-shape:squircle}}
</style></head><body>
<canvas id="wake" aria-hidden="true"></canvas>
<div id="pre" role="button" tabindex="0" aria-label="Open __PRE_LABEL__"><div class="cl"></div><div class="hint">__PRE_WORDS__</div></div>
<script>
// ---------------- tap to start ----------------
// Four squares turn in a plus while the page loads, one more appearing with each turn; once all
// four are in and the page is ready, the session's day and date come up a word at a time, each with a key
// click, and only then a tap (or Enter) starts
// the page. That tap also wakes the sound, so every later click plays on cue. After the tap the
// squares fly to the heatmap card's four corners; once all have landed they draw its border
// between them, the card fills in and the rest of the page rises in.
(function(){ const de=document.documentElement, pre=document.getElementById('pre'); if(!de.classList.contains('pt-gate')) return;
 const cl=pre.querySelector('.cl'), XY=[[0,-7],[7,0],[0,7],[-7,0]], ps=[];
 let ang=0, ready=false, gone=false, tm=0, loaded=false, typing=false;
 const addSq=()=>{ const [x,y]=XY[ps.length], d=document.createElement('i'); d.className='sq'; d.dataset.x=x; d.dataset.y=y; d.style.transform=`translate(${x}px,${y}px)`; cl.append(d); ps.push(d);
   try{ d.animate([{opacity:0,scale:0},{opacity:1,scale:1}],{duration:320,easing:'cubic-bezier(.3,1.4,.5,1)'}); }catch(e){} };
 // on the turn after the fourth square, once the day is ready, the day and date come up a word at a time
 // (each instantly, with the key sound a mover's panel makes when it closes), quicker than the squares turn; the tap works once the last word is up
 const HW=[...pre.querySelectorAll('.hw')]; let wi=0;
 const word=()=>{ HW[wi++].classList.add('on'); try{ if(typeof SFX==='function') SFX('close'); }catch(e){}   // the same key sound as closing a mover's panel
   if(wi===HW.length){ ready=true; pre.classList.add('ready'); try{ pre.focus({preventScroll:true}); }catch(e){} } };
 const turn=()=>{ if(gone) return; const fresh=ps.length<4; if(fresh) addSq(); const a0=ang; ang+=45;
   try{ cl.animate([{transform:`rotate(${a0}deg)`},{transform:`rotate(${ang}deg)`}],{duration:340,easing:'cubic-bezier(.6,0,.2,1)',fill:'forwards'}); }catch(e){}
   if(!fresh&&loaded&&!typing){ typing=true; HW.forEach((_,i)=>setTimeout(()=>{ if(!gone) word(); },i*190)); } tm=setTimeout(turn,ready?900:520); };
 tm=setTimeout(turn,150);
 const isReady=()=>{ loaded=true; };
 if(!de.classList.contains('is-loading')) isReady(); else addEventListener('pt:ready',isReady,{once:true});
 const EASE='cubic-bezier(.7,0,.2,1)', SOFT='cubic-bezier(.2,.8,.2,1)';
 // the page always starts at the top: nothing may scroll it while the squares are up (phones
 // can scroll a page even when it is locked), and the tap puts it back at the top anyway
 const top=()=>{ try{ scrollTo({top:0,left:0,behavior:'instant'}); }catch(e){ scrollTo(0,0); } };
 const gated=()=>de.classList.contains('pt-gate');
 const block=e=>{ if(gated()) e.preventDefault(); };
 addEventListener('wheel',block,{passive:false}); addEventListener('touchmove',block,{passive:false});
 addEventListener('keydown',e=>{ if(gated()&&e.target!==pre&&['ArrowDown','ArrowUp','PageDown','PageUp','Home','End',' '].includes(e.key)) e.preventDefault(); });
 const open=()=>{ top(); de.classList.remove('pt-gate'); dispatchEvent(new Event('pt:go')); };
 function go(){ if(!ready||gone) return; gone=true; clearTimeout(tm); top();
   try{ if(typeof SFX==='function') SFX('tab'); }catch(e){}
   const hm=document.querySelector('.hm'), motion=de.classList.contains('rv')&&'animate' in Element.prototype;
   if(!motion||!hm){ open(); return; }
   pre.classList.add('gone'); pre.classList.remove('ready');
   ps.forEach(p=>p.animate([{transform:`translate(${p.dataset.x}px,${p.dataset.y}px)`},{transform:`translate(${p.dataset.x*1.5}px,${p.dataset.y*1.5}px)`}],{duration:160,easing:'ease-out',fill:'forwards'}));
   setTimeout(()=>{ try{ SFX('whoosh'); }catch(e){}   // the squares fly out with a soft whoosh...
     const r=hm.getBoundingClientRect(), bot=Math.min(r.bottom,innerHeight+12);   // a card taller than the screen: its frame runs off the bottom edge
     const C=[[r.left,r.top],[r.right,r.top],[r.right,bot],[r.left,bot]];
     const fl=ps.map((p,i)=>{ const b=p.getBoundingClientRect(), x0=b.left+b.width/2, y0=b.top+b.height/2; p.style.visibility='hidden';
       const f=document.createElement('i'); f.className='pre-fly'; f.style.left=(x0-3)+'px'; f.style.top=(y0-3)+'px'; document.body.append(f);
       const dx=C[i][0]-x0, dy=C[i][1]-y0;
       const a=f.animate([{transform:'translate(0,0) rotate(0deg)'},{transform:`translate(${dx*.5-dy*.16}px,${dy*.5+dx*.16}px) rotate(135deg)`,offset:.55},{transform:`translate(${dx}px,${dy}px) rotate(225deg)`}],{duration:620,delay:i*50,easing:EASE,fill:'forwards'});
       a.finished.then(()=>{ try{ SFX('tick'); }catch(e){} });   // ...and each ticks quietly as it lands on its corner
       return {f,a}; });
     Promise.all(fl.map(o=>o.a.finished)).then(()=>{
       const NS='http://www.w3.org/2000/svg', svg=document.createElementNS(NS,'svg'); svg.setAttribute('class','pre-svg'); svg.setAttribute('width',innerWidth); svg.setAttribute('height',innerHeight+24);
       C.forEach((c,i)=>{ const n=C[(i+1)%4], L=Math.hypot(n[0]-c[0],n[1]-c[1]), ln=document.createElementNS(NS,'line');
         [['x1',c[0]],['y1',c[1]],['x2',n[0]],['y2',n[1]],['stroke','var(--muted)'],['stroke-width','1.2'],['stroke-dasharray',L],['stroke-dashoffset',L]].forEach(([k,v])=>ln.setAttribute(k,v));
         svg.append(ln); ln.animate([{strokeDashoffset:L},{strokeDashoffset:0}],{duration:500,easing:'cubic-bezier(.6,0,.2,1)',fill:'forwards'}); });
       document.body.append(svg);
       setTimeout(()=>{ fl.forEach(({f})=>f.animate([{opacity:1},{opacity:0}],{duration:250,fill:'forwards'}).finished.then(()=>f.remove()));
         svg.animate([{opacity:1},{opacity:0}],{duration:400,delay:150,fill:'forwards'}).finished.then(()=>svg.remove());
         hm.animate([{opacity:0},{opacity:1}],{duration:400,easing:SOFT,fill:'backwards'}); open(); },520); });
   },170); }
 pre.addEventListener('click',go);
 pre.addEventListener('keydown',e=>{ if(e.key==='Enter'||e.key===' '){ e.preventDefault(); go(); } });
})();
</script>
<script>
// Every page holds still until it has fully loaded (scripts, fonts, layout and the
// scroll animations measured), then it can scroll. Always opens at the top.
(function(){ const de=document.documentElement; de.classList.add('is-loading');
  // elements wait hidden and rise into place once the page is ready (see "entrance" below)
  if(!matchMedia('(prefers-reduced-motion: reduce)').matches && 'animate' in Element.prototype && 'IntersectionObserver' in window) de.classList.add('rv');
  try{ history.scrollRestoration='manual'; }catch(e){}
  let open=false; const go=()=>{ if(open) return; open=true; scrollTo(0,0);
    try{ if(window.ScrollTrigger) ScrollTrigger.refresh(); }catch(e){}
    requestAnimationFrame(()=>requestAnimationFrame(()=>{ de.classList.remove('is-loading'); dispatchEvent(new Event('pt:ready')); })); };
  const loaded=new Promise(r=>{ if(document.readyState==='complete') r(); else addEventListener('load',r,{once:true}); });
  const fonts=document.fonts&&document.fonts.ready?document.fonts.ready:Promise.resolve();
  const rail=()=>new Promise(r=>{ let n=0; (function t(){ if((window.Anm&&window.Anm.ProcessRail)||!document.querySelector('[data-anm-process-rail]')||++n>200) r(); else setTimeout(t,25); })(); });
  Promise.all([loaded,fonts]).then(rail).then(go,go);
  setTimeout(go,8000);   // never leave the page stuck if something fails to load
  // Back/Forward can bring a page back exactly as it was left (heatmap mid-play, zoomed in,
  // scrolled down); reload it instead so every visit starts fresh
  addEventListener('pageshow',e=>{ if(e.persisted) location.reload(); });
})();
</script>
<header class="fnb_wrap" data-anm-floating-navbar data-anm-dock-threshold="60" data-anm-dock-duration="0.42"
  data-anm-dock-ease="annnimate" data-anm-dock-mode="toggle" data-anm-dock-offset="10" data-anm-undock-speed="1.4">
 <div class="fnb_bg" data-anm-fnb-bg aria-hidden="true"></div>
 <nav class="fnb_nav" data-anm-fnb-nav aria-label="Sessions">
  <div class="fnb_lead">
   <button class="fnb_cta" data-anm-fnb-cta id="menu" data-rv="fade" aria-controls="side" aria-expanded="false"><span class="ic" aria-hidden="true">☰</span><span class="lbl">Days</span></button>
  </div>
  <ul class="fnb_links">
   <li class="fnb_links_item"><a class="fnb_link fnb_arrow" data-anm-fnb-link id="prevday" data-rv="fade" aria-label="Previous session">‹</a></li>
   <li class="fnb_links_item"><h1 class="fnb_link fnb_date" data-anm-fnb-link id="h1" style="margin:0"></h1></li>
   <li class="fnb_links_item"><a class="fnb_link fnb_arrow" data-anm-fnb-link id="nextday" data-rv="fade" aria-label="Next session">›</a></li>
  </ul>
  <div class="fnb_trail"><button class="fnb_cta fnb_flag" data-anm-fnb-link id="flagday" data-rv="fade" aria-pressed="false"><svg class="fl" viewBox="0 0 16 16" width="15" height="15" aria-hidden="true"><path d="M3.5 14.5V2.3M3.5 2.6h8.4l-1.7 3 1.7 3H3.5" stroke="currentColor" stroke-width="1.6" stroke-linejoin="round" stroke-linecap="round"/></svg><span class="lbl">Flag</span></button></div>
 </nav>
</header>
<aside id="side" aria-label="Earlier sessions"><div class="aside-h"><h2>Sessions</h2><button class="aside-x" id="sidex" aria-label="Close">✕</button></div><nav id="days"></nav>
 <div class="aside-f"><small id="aplbl">Appearance</small><div class="seg" id="apseg" role="radiogroup" aria-labelledby="aplbl"><i aria-hidden="true"></i>
  <button role="radio" data-m="auto">Auto</button>
  <button role="radio" data-m="light"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><circle cx="12" cy="12" r="4.2"/><path d="M12 2.5v2.2M12 19.3v2.2M2.5 12h2.2M19.3 12h2.2M5.3 5.3l1.6 1.6M17.1 17.1l1.6 1.6M5.3 18.7l1.6-1.6M17.1 6.9l1.6-1.6"/></svg>Light</button>
  <button role="radio" data-m="dark"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linejoin="round" aria-hidden="true"><path d="M20 14.5A8 8 0 0 1 9.5 4a8 8 0 1 0 10.5 10.5z"/></svg>Dark</button></div></div></aside>
<div class="scrim" id="scrim"></div>
<div class="wrap">
<main>
 <p class="sub" id="sub" data-rv></p>
 <section class="hm" id="hm" aria-label="S&amp;P 500 heatmap">
  <div class="hmbar" data-rv><div class="hmctl" role="group" aria-label="Heatmap playback">
   <button class="play sm" id="hmstart" aria-label="Jump to the start (previous close)"><svg viewBox="0 0 24 24" aria-hidden="true"><rect x="5" y="5.5" width="2.6" height="13" rx="1" fill="currentColor"/><path d="M19 6.2v11.6a.8.8 0 0 1-1.2.7L9.6 12.7a.8.8 0 0 1 0-1.4l8.2-5.8a.8.8 0 0 1 1.2.7z" fill="currentColor"/></svg></button>
   <button class="play" id="hmplay" aria-label="Play the day"><svg class="i-play" viewBox="0 0 24 24" aria-hidden="true"><path d="M8 5.6v12.8a.9.9 0 0 0 1.4.8l10-6.4a.9.9 0 0 0 0-1.6l-10-6.4A.9.9 0 0 0 8 5.6z" fill="currentColor"/></svg><svg class="i-pause" viewBox="0 0 24 24" aria-hidden="true"><rect x="6.5" y="5" width="4" height="14" rx="1.2" fill="currentColor"/><rect x="13.5" y="5" width="4" height="14" rx="1.2" fill="currentColor"/></svg></button>
   <button class="play sm" id="hmend" aria-label="Jump to the end (8 pm)"><svg viewBox="0 0 24 24" aria-hidden="true"><rect x="16.4" y="5.5" width="2.6" height="13" rx="1" fill="currentColor"/><path d="M5 6.2v11.6a.8.8 0 0 0 1.2.7l8.2-5.8a.8.8 0 0 0 0-1.4L6.2 5.5A.8.8 0 0 0 5 6.2z" fill="currentColor"/></svg></button></div>
   <div class="hmclock"><div class="lab"><span class="tm" id="hmtime">--:--</span><span class="per" id="hmper"></span></div>
    <div class="hmsub">S&amp;P 500 <span class="idx" id="hmidx"></span></div></div>
   <input type="range" id="hmslider" min="0" max="1" step="0.01" value="0" autocomplete="off" aria-label="Time of day"></div>
  <div class="mcap" id="mcap"><div class="mcaph" data-rv><div class="mst"><span class="mk" id="mcapl"></span><span class="mv" id="mcapt"></span></div>
    <div class="mst r"><span class="mk">Change<span class="mlong"> vs previous close</span> · est.</span><span class="mv"><span id="mcapv"></span><span class="mpill" id="mcapp"></span></span></div></div>
   <svg id="mcapsvg" data-rv role="img" aria-label="S&amp;P 500 15-minute candles through the day, with the change in total market value"></svg>
   <div class="ctip" id="mcaptip" hidden></div></div>
  <div class="secs" id="hmsecs" data-rv></div>
  <div class="hmc" id="hmc" data-rv><canvas id="hmcv"></canvas><button class="hmback" id="hmback" hidden>← All sectors</button><div class="tip" id="hmtip" hidden></div></div>
  <div class="hmfoot" data-rv><span>Tile size = market value · colour = move vs previous close · 4:00–20:00 New York · tap a stock for details · click a sector to zoom in</span>
   <span class="scale" id="hmscale">−3%<i style="background:#f63538"></i><i style="background:#8b2a33"></i><i style="background:#414554"></i><i style="background:#2f7d47"></i><i style="background:#30cc5a"></i>+3%</span></div>
 </section>
 <div class="strip" id="strip" data-rv aria-label="Market snapshot"><div class="strack" id="strack"></div></div>
 <h2 class="sec" id="cardsTitle" data-rv>Top movers</h2>
 <section class="prl_wrap prl_vertical" data-anm-process-rail data-anm-vertical="true" data-anm-scrub="0.6"
   data-anm-bead-size="10" data-anm-sticky="false" data-anm-stagger="0.08" aria-label="Top movers and the rest of the watchlist">
  <div class="prl_stage"><div class="prl_rail" data-anm-prl-rail>
   <svg class="prl_svg prl_svg_desktop" viewBox="0 0 1200 40" aria-hidden="true" focusable="false"><path class="prl_path" data-anm-prl-path="desktop" d="M 20 20 L 1180 20"/></svg>
   <svg class="prl_svg prl_svg_mobile" viewBox="0 0 80 560" aria-hidden="true" focusable="false"><path class="prl_path" data-anm-prl-path="mobile" d="M 40 16 L 40 544"/></svg>
   <span class="prl_bead" data-anm-prl-bead></span>
   <ol class="prl_steps" id="steps"></ol>
  </div></div>
 </section>
 <p class="note" data-rv>Ranked by sigma: the day's move divided by the asset's typical daily move over the last 60 sessions (earnings days left out). Every asset that crossed its trigger gets its own step (at least three). Prices: Yahoo Finance; regular-session closes, with crypto, futures and currencies taken at 16:00 New York; sparklines 4:00–20:00 New York (a stock's panel adds the overnight session, 21:00 the evening before to 4:00, where it traded). Not investment advice.</p>
</main></div>
<script src="https://cdn.jsdelivr.net/npm/gsap@3.15.0/dist/gsap.min.js"></script>
<script src="https://cdn.jsdelivr.net/npm/gsap@3.15.0/dist/ScrollTrigger.min.js"></script>
<script src="https://cdn.jsdelivr.net/npm/gsap@3.15.0/dist/CustomEase.min.js"></script>
<script src="https://cdn.jsdelivr.net/npm/gsap@3.15.0/dist/MotionPathPlugin.min.js"></script>
<script src="https://cdn.jsdelivr.net/npm/gsap@3.15.0/dist/DrawSVGPlugin.min.js"></script>
<script src="https://cdn.jsdelivr.net/npm/gsap@3.15.0/dist/ScrambleTextPlugin.min.js"></script>
<script>
const M = __DATA__, DAYS = __DAYS__, PREFIX = "__PREFIX__", HM = __HEATMAP__;
// ---------------- sound effects ----------------
// Short keyboard-switch clicks (credits in sfx/CREDITS.md). The files are fetched and decoded
// as soon as the page is idle (decoding needs no click), and the audio output is woken on the
// first press, before the click lands, so even the first sound plays without a delay.
// the Positioning dots, drawn at the chart's real width (and again whenever that width changes)
const pdRO=('ResizeObserver' in window)?new ResizeObserver(es=>es.forEach(e=>drawPdots(e.target,true))):null;
function drawPdots(svg,again){ let d; try{ d=JSON.parse(svg.dataset.v); }catch(e){ return; }
  if(pdRO&&!again) pdRO.observe(svg);
  const W=Math.round(svg.parentElement.clientWidth); if(!W||svg.dataset.w==W) return; svg.dataset.w=W;
  // a small line chart: the recent sessions as muted dots joined by a thin line, today's dot coloured at the
  // right. With only a few sessions stored the points sit close together at the right instead of being
  // scattered across the width; the shaded normal range appears once there are enough sessions.
  const h=86,t=14,b=22, all=d.h.concat([d.t]), lo=d.b?d.b[0]:null, hi=d.b?d.b[1]:null;
  const mn=Math.min(...all,lo??Infinity), mx=Math.max(...all,hi??-Infinity), pad=Math.max((mx-mn)*.15,.05);
  const y0=mn-pad, y1=mx+pad, y=q=>t+(h-t-b)*(1-(q-y0)/((y1-y0)||1)), n=d.h.length;
  const step=Math.min((W-28)/Math.max(n,1),64), x=i=>W-12-(n-i)*step;
  const col=d.z==='put'?'var(--put)':d.z==='call'?'var(--blue)':'var(--teal)';
  const pts=all.map((v,i)=>`${x(i).toFixed(1)},${y(v).toFixed(1)}`).join(' ');
  svg.setAttribute('viewBox',`0 0 ${W} ${h}`); svg.setAttribute('height',h);
  svg.dataset.my=(d.b?(y(hi)+y(lo))/2:(t+h-b)/2).toFixed(1);   // where the reveal's dot starts: the middle of the normal range
  svg.innerHTML=(d.b?`<rect x="${(x(0)-8).toFixed(1)}" y="${y(hi).toFixed(1)}" width="${(W-x(0)+4).toFixed(1)}" height="${(y(lo)-y(hi)).toFixed(1)}" rx="5" fill="var(--muted)" opacity=".1"/>`:'')
    +`<line x1="${(x(0)-8).toFixed(1)}" x2="${W-4}" y1="${h-b+6}" y2="${h-b+6}" stroke="var(--line)" stroke-width="1"/>`
    +`<polyline points="${pts}" fill="none" stroke="var(--muted)" stroke-width="1.5" opacity=".45"/>`
    +d.h.map((v,i)=>`<circle cx="${x(i).toFixed(1)}" cy="${y(v).toFixed(1)}" r="3" fill="var(--muted)" opacity=".7"/>`).join('')
    +`<circle class="pd-t" cx="${x(n).toFixed(1)}" cy="${y(d.t).toFixed(1)}" r="6.5" fill="${col}" stroke="var(--panel2)" stroke-width="2.5"/>`
    +`<text x="${x(0).toFixed(1)}" y="${h-2}" text-anchor="${n>1?'middle':'end'}" font-size="10.5" fill="var(--muted)">${n} session${n>1?'s':''} ago</text>`
    +`<text class="pd-l" x="${x(n).toFixed(1)}" y="${h-2}" text-anchor="end" font-size="10.5" font-weight="700" fill="${col}">today</text>`;
  // beside the chart, the word, number and label sit centred on the shaded normal range (on the chart's middle
  // while there is no range yet); stacked above it on narrow screens, they stay where they are
  const ps=svg.closest('.xg-ps'), num=ps&&ps.querySelector('.num'), viz=svg.closest('.viz'); if(!num||!viz) return;
  num.style.marginTop=''; viz.style.marginTop='';
  if(Math.abs(num.offsetTop-viz.offsetTop)>4) return;
  const mid=(svg.getBoundingClientRect().top-viz.getBoundingClientRect().top)+(d.b?(y(hi)+y(lo))/2:h/2), m=mid-num.offsetHeight/2;
  if(m>=0) num.style.marginTop=m.toFixed(1)+'px'; else viz.style.marginTop=(-m).toFixed(1)+'px'; }
// the stock panel's corner radius (squircle corners make it larger than the old 14px)
const XR=()=>{ const x=document.querySelector('.xp'), r=x?getComputedStyle(x).borderTopLeftRadius:''; return r&&r!=='0px'?r:'14px'; };
const SFX=(()=>{ const F={open:'open',close:'close',tab:'tab',sector:'sector',flagOn:'flag-on',flagOff:'flag-off',section:'section',sectionClose:'section-close',day:'day',play:'play',pause:'pause'};
 let ctx=null; const buf={}, pend={};
 const OAC=window.OfflineAudioContext||window.webkitOfflineAudioContext;
 let dec=null; try{ if(OAC) dec=new OAC(1,1,48000); }catch(e){}
 const decode=a=>new Promise((res,rej)=>{ const c=dec||ctx; if(!c) return rej(); const p=c.decodeAudioData(a,res,rej); if(p&&p.then) p.then(res,rej); });
 const load=n=>pend[n]||(pend[n]=fetch(PREFIX+'sfx/'+n+'.mp3').then(r=>r.ok?r.arrayBuffer():Promise.reject()).then(decode).then(b=>{ buf[n]=b; }).catch(()=>{ delete pend[n]; }));
 const preload=()=>Object.values(F).forEach(load);
 if(dec) (window.requestIdleCallback||(f=>setTimeout(f,300)))(preload);
 // wake the output on the first press; a one-sample silent sound fully unlocks it on iPhone
 const init=()=>{ if(!ctx){ const AC=window.AudioContext||window.webkitAudioContext; if(!AC) return; try{ ctx=new AC({latencyHint:'interactive'}); }catch(e){ try{ ctx=new AC(); }catch(x){ return; } }
     try{ const s=ctx.createBufferSource(); s.buffer=ctx.createBuffer(1,1,ctx.sampleRate); s.connect(ctx.destination); s.start(); }catch(e){}
     if(!dec) preload(); }
   if(ctx.state!=='running') ctx.resume().catch(()=>{}); };
 ['pointerdown','touchend','keydown'].forEach(ev=>addEventListener(ev,init,{capture:true,passive:true}));
 // after a quiet spell the browser (Chrome) and the device (Bluetooth too) switch the sound output off, and a
 // short click is over before it wakes up again. So once the page has been silent for a few seconds, the first
 // mouse move, touch or key press (or coming back to the tab) plays an inaudible hum for about 1.5 s, which wakes
 // the output in time for the click that follows. A sound asked for while the output is still paused waits for it.
 let last=0, warmT=0;
 const warm=()=>{ if(!ctx) return; const now=performance.now(); if(now-last<4000||now-warmT<1200) return; warmT=now;
   if(ctx.state!=='running') ctx.resume().catch(()=>{});
   try{ const o=ctx.createOscillator(), g=ctx.createGain(), t=ctx.currentTime; o.frequency.value=40; g.gain.value=.0004; o.connect(g); g.connect(ctx.destination); o.start(t); o.stop(t+1.5); }catch(e){} };
 ['pointermove','pointerdown','touchstart','keydown'].forEach(ev=>addEventListener(ev,warm,{capture:true,passive:true}));
 document.addEventListener('visibilitychange',()=>{ if(!document.hidden){ last=0; warm(); } });
 const play1=n=>{ last=performance.now(); try{ const src=ctx.createBufferSource(); src.buffer=buf[n]; src.connect(ctx.destination); src.start(); }catch(e){} };
 const go=n=>{ if(ctx.state==='running') play1(n); else ctx.resume().then(()=>play1(n),()=>play1(n)); };
 // two sounds made on the spot (no file), for the loading screen's exit: a soft airy whoosh as the
 // squares fly out, and a quiet tick as each lands on a corner of the heatmap
 const noise=d=>{ const n=Math.floor(ctx.sampleRate*d), b=ctx.createBuffer(1,n,ctx.sampleRate), x=b.getChannelData(0); for(let i=0;i<n;i++) x[i]=Math.random()*2-1; return b; };
 const SYN={
   whoosh:()=>{ const t=ctx.currentTime, D=.65, s=ctx.createBufferSource(), f=ctx.createBiquadFilter(), g=ctx.createGain(); s.buffer=noise(D); f.type='bandpass'; f.Q.value=.9;
     f.frequency.setValueAtTime(500,t); f.frequency.exponentialRampToValueAtTime(2400,t+D*.5); f.frequency.exponentialRampToValueAtTime(700,t+D);
     g.gain.setValueAtTime(0,t); g.gain.linearRampToValueAtTime(.16,t+D*.45); g.gain.linearRampToValueAtTime(0,t+D); s.connect(f); f.connect(g); g.connect(ctx.destination); s.start(t); },
   tick:()=>{ const t=ctx.currentTime, s=ctx.createBufferSource(), f=ctx.createBiquadFilter(), g=ctx.createGain(); s.buffer=noise(.03); f.type='bandpass'; f.frequency.value=3400; f.Q.value=2;
     g.gain.setValueAtTime(.09,t); g.gain.exponentialRampToValueAtTime(.001,t+.028); s.connect(f); f.connect(g); g.connect(ctx.destination); s.start(t); } };
 return k=>{ if(SYN[k]){ init(); if(ctx){ last=performance.now(); try{ SYN[k](); }catch(e){} } return Promise.resolve(); }
   const n=F[k]; if(!n) return Promise.resolve(); init(); if(!ctx) return Promise.resolve();
   if(buf[n]){ go(n); return Promise.resolve(); } return load(n).then(()=>{ if(buf[n]) go(n); }); }; })();
const css=n=>getComputedStyle(document.documentElement).getPropertyValue(n).trim();
const C={up:css('--up'),down:css('--down'),muted:css('--muted'),line:css('--line'),blue:css('--blue')};
// the digest's full "why it moved": ranked drivers with their sources, then context and confidence
const fullWhy=f=>`<ol class="xp-drv">${f.drivers.map(d=>`<li><p>${d.rank?`<b>${esc(d.rank)}</b>${d.label?' — ':''}`:''}${d.label?`<b>${esc(d.label)}:</b> `:''}${esc(d.text)}</p>${d.sources.length?`<p class="xp-src">${d.sources.map(x=>`<a href="${esc(x.url)}" target="_blank" rel="noopener">${esc(x.name)}</a>`).join(' · ')}</p>`:''}</li>`).join('')}</ol>${f.context?`<p class="xp-ctx"><b>Context:</b> ${esc(f.context)}</p>`:''}${f.conf?`<p class="xp-conf"><b>Confidence: ${esc(f.conf)}</b>${f.conf_why?' — '+esc(f.conf_why):''}</p>`:''}`;
const esc=s=>String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
// a headline's time ("2026-11-13 14:05", UTC) as "Fri 13 Nov · 14:05 UTC"
const newsTime=t=>{ const d=new Date(String(t).replace(' ','T')+'Z'); return isNaN(d)?t+' UTC':d.toLocaleDateString('en-GB',{weekday:'short',day:'numeric',month:'short',timeZone:'UTC'})+' · '+String(t).slice(11,16)+' UTC'; };
const d=new Date(M.date+'T12:00:00');
document.getElementById('h1').innerHTML = `<span class="dl">${d.toLocaleDateString(undefined,{weekday:'long',day:'numeric',month:'long',year:'numeric'})}</span><span class="ds">${d.toLocaleDateString(undefined,{weekday:'short',day:'numeric',month:'short'})}</span>`;
(function(){ const i=DAYS.findIndex(x=>x.date===M.date); const older=DAYS[i+1], newer=DAYS[i-1];
  const pv=document.getElementById('prevday'), nx=document.getElementById('nextday');
  if(older) pv.href=`${PREFIX}${older.date}/index.html`; else pv.classList.add('off');
  if(newer) nx.href=`${PREFIX}${newer.date}/index.html`; else nx.classList.add('off'); })();
document.getElementById('sub').textContent = `US session · ${M.triggered} of ${M.cards.length+M.rest.length} assets crossed their trigger`;
// market strip: drifts slowly from right to left like an exchange ticker, on a loop
// (two identical halves; the track slides one half's width, then starts again).
// Hover pauses it, a tap pauses it on a phone, and reduced motion leaves it still.
(function(){ const strip=document.getElementById('strip'), track=document.getElementById('strack'); if(!M.strip||!M.strip.length){ strip.hidden=true; return; }
 const tiles=M.strip.map(s=>`<div class="tick"><span>${esc(s.n)}</span><b>${s.close==null?'':Number(s.close).toLocaleString(undefined,{maximumFractionDigits:2})}</b> <b class="${s.up?'pos':'neg'}">${esc(s.chg)}</b></div>`).join('');
 const SPEED=32;   // pixels per second
 const still=matchMedia('(prefers-reduced-motion: reduce)').matches;
 function build(){ track.innerHTML=`<div class="sset">${tiles}</div>`; if(still) return; const one=track.firstChild.getBoundingClientRect().width||1;
   const reps=Math.max(1,Math.ceil(strip.clientWidth/one));    // each half must be at least as wide as the strip
   const half=`<div class="sset">${Array(reps).fill(tiles).join('')}</div>`;
   track.innerHTML=half+half.replace('class="sset"','class="sset" aria-hidden="true"');
   track.style.setProperty('--sdur',(track.firstChild.getBoundingClientRect().width/SPEED).toFixed(1)+'s'); }
 build(); let rw=strip.clientWidth; addEventListener('resize',()=>{ if(Math.abs(strip.clientWidth-rw)>40){ rw=strip.clientWidth; build(); } });
 if(document.fonts) document.fonts.ready.then(build);
 strip.addEventListener('pointerup',e=>{ if(e.pointerType!=='mouse') strip.classList.toggle('paused'); }); })();
// ---------------- flagged days ----------------
// The flag button (top right) marks the day you're on; flagged days carry a flag in the
// Days list. Flags are kept in this browser (localStorage), so each device has its own.
const FLAG_SVG='<svg class="fl" viewBox="0 0 16 16" width="15" height="15" aria-hidden="true"><path d="M3.5 14.5V2.3M3.5 2.6h8.4l-1.7 3 1.7 3H3.5" stroke="currentColor" stroke-width="1.6" stroke-linejoin="round" stroke-linecap="round"/></svg>';
const FLAGS=(()=>{ try{ const a=JSON.parse(localStorage.getItem('pt_flags')||'[]'); return new Set(Array.isArray(a)?a:[]); }catch(e){ return new Set(); } })();
const flagBtn=document.getElementById('flagday');
function showFlag(){ const on=FLAGS.has(M.date); flagBtn.setAttribute('aria-pressed',on);
  flagBtn.setAttribute('aria-label',on?'Remove the flag from this day':'Flag this day'); flagBtn.querySelector('.lbl').textContent=on?'Flagged':'Flag'; }
flagBtn.addEventListener('click',()=>{ if(FLAGS.has(M.date)){ FLAGS.delete(M.date); SFX('flagOff'); } else { FLAGS.add(M.date); SFX('flagOn'); }
  try{ localStorage.setItem('pt_flags',JSON.stringify([...FLAGS].sort())); }catch(e){} showFlag(); renderDays(); });
// another tab changed the flags: follow it
addEventListener('storage',e=>{ if(e.key!=='pt_flags') return; FLAGS.clear();
  try{ JSON.parse(e.newValue||'[]').forEach(d=>FLAGS.add(d)); }catch(err){} showFlag(); renderDays(); });
function renderDays(){ document.getElementById('days').innerHTML = DAYS.map(x=>{ const dd=new Date(x.date+'T12:00:00');
  // tinted by the S&P 500's move that day: red for a fall, green for a rise, stronger for bigger moves
  const t=x.spy==null?0:Math.max(-1,Math.min(1,x.spy/2)), a=Math.abs(t), rgb=x.spy==null?'128,128,128':t<0?'214,52,58':'40,170,82';
  const spx=x.spy==null?'S&amp;P 500 n/a':`S&amp;P 500 <span class="spx">${x.spy>0?'+':x.spy<0?'−':''}${Math.abs(x.spy).toFixed(2)}%</span>`;
  return `<a class="day ${x.date===M.date?'on':''}" style="--tint:${rgb};--ta:${(x.spy==null?0.06:0.07+0.28*a).toFixed(3)}" href="${PREFIX}${x.date}/index.html"><span>${dd.toLocaleDateString(undefined,{weekday:'short',day:'numeric',month:'short'})}<br><small>${spx}</small></span><span class="dr">${FLAGS.has(x.date)?`<span class="dfl" title="Flagged">${FLAG_SVG}</span>`:''}<span class="badge ${x.n?'hot':''}" title="assets that crossed their trigger">${x.n}</span></span></a>`; }).join(''); }
renderDays(); showFlag();
// switching day: play the click and sweep the loading colour out of the tapped day, then go. New-tab
// clicks (Cmd/Ctrl/middle) go straight through.
document.getElementById('days').addEventListener('click',e=>{ const a=e.target.closest('a.day'); if(!a||e.defaultPrevented||e.button!==0||e.metaKey||e.ctrlKey||e.shiftKey||e.altKey) return;
  e.preventDefault(); const href=a.href; let gone=false; const go=()=>{ if(!gone){ gone=true; location.href=href; } };
  // the loading screen's colour sweeps out of the tapped day: the row stretches sideways into a band
  // across the screen, then the band opens up and down to fill it; the next day loads underneath
  const de=document.documentElement, mo=de.classList.contains('rv')&&'animate' in Element.prototype;
  if(!mo){ SFX('day').then(()=>setTimeout(go,130),go); setTimeout(go,350); return; }
  if(de.classList.contains('pt-sweep')) return; de.classList.add('pt-sweep'); SFX('day');
  const b=a.getBoundingClientRect(), W=innerWidth, H=innerHeight, r=getComputedStyle(a).borderRadius||'8px';
  const o=document.createElement('div'); o.style.cssText='position:fixed;inset:0;z-index:400;background:var(--bg);pointer-events:none'; document.body.append(o);   // not catching the pointer, so the tapped row stays slid out under it
  const at=(t,rt,bt,l,rad)=>`inset(${t}px ${rt}px ${bt}px ${l}px round ${rad})`;
  o.animate([{clipPath:at(b.top,W-b.right,H-b.bottom,b.left,r)},{clipPath:at(b.top,0,H-b.bottom,0,'0px'),offset:.45},{clipPath:at(0,0,0,0,'0px')}],
    {duration:760,easing:'cubic-bezier(.45,0,.25,1)',fill:'forwards'}).finished.then(go,go);
  setTimeout(go,1500);
  addEventListener('pageshow',ev=>{ if(ev.persisted){ o.remove(); de.classList.remove('pt-sweep'); } },{once:true}); });
// Days list (mouse only): the row under the pointer slides out 14px to the right; moving or
// scrolling the list hands the pop from row to row
(function(){ if(!matchMedia('(hover:hover) and (pointer:fine)').matches || matchMedia('(prefers-reduced-motion: reduce)').matches) return;
 const list=document.getElementById('days'), aside=document.getElementById('side'), POP=14;
 let y=null, raf=0;
 function wave(){ raf=0; if(document.documentElement.classList.contains('pt-sweep')) return;   // rows hold still while a day switch sweeps
   list.querySelectorAll('.day').forEach(r=>{ let f=0;
     if(y!=null){ const b=r.getBoundingClientRect(); f=y>=b.top&&y<b.bottom?1:0; }
     r.style.translate=f?`${(POP*f).toFixed(1)}px 0`:''; }); }
 const ask=()=>{ if(!raf) raf=requestAnimationFrame(wave); };
 list.addEventListener('mousemove',e=>{ y=e.clientY; ask(); },{passive:true});
 list.addEventListener('mouseleave',()=>{ y=null; ask(); });
 aside.addEventListener('scroll',ask,{passive:true});   // rows slide under a still pointer
})();
const SPK={}; let spkN=0;
function spark(p, up){ if(!p||p.length<2) return '<div class="spark"></div>'; const id='spk'+(spkN++);
  const W=300,H=46,lo=Math.min(0,...p),hi=Math.max(0,...p),r=(hi-lo)||1;
  const x=i=>i/(p.length-1)*W, y=v=>H-3-(v-lo)/r*(H-6);
  const pts=p.map((v,i)=>`${x(i).toFixed(1)},${y(v).toFixed(1)}`).join(' ');
  const col=up?C.up:C.down, o=Math.round((5.5/16)*(p.length-1)), c=Math.round((12/16)*(p.length-1));
  SPK[id]=p.map((v,i)=>[x(i),y(v)]);
  return `<div class="spk" data-spk="${id}"><svg class="spark" viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" aria-hidden="true">
   <defs><clipPath id="${id}c"><rect class="spk_clip" x="0" y="-4" width="${W}" height="${H+8}"/></clipPath></defs>
   <rect x="0" y="0" width="${x(o)}" height="${H}" fill="${C.muted}" opacity=".08"/><rect x="${x(c)}" y="0" width="${W-x(c)}" height="${H}" fill="${C.muted}" opacity=".08"/>
   <line x1="0" x2="${W}" y1="${y(0)}" y2="${y(0)}" stroke="${C.muted}" stroke-dasharray="3 3" stroke-width="1" vector-effect="non-scaling-stroke"/>
   <g clip-path="url(#${id}c)"><polygon points="0,${y(0)} ${pts} ${W},${y(0)}" fill="${col}" opacity=".12" stroke="none"/>
   <polyline points="${pts}" fill="none" stroke="${col}" stroke-width="2" vector-effect="non-scaling-stroke" stroke-linejoin="round"/></g></svg>
   <span class="spk_dot" style="background:${col}"></span><span class="spk_t"></span></div>`; }
function meter(r){ if(r.sigma==null) return ''; const s=Math.abs(r.sigma), mx=Math.max(4,(r.trigger||2)*1.6), w=Math.min(100,s/mx*100), t=r.trigger?Math.min(100,r.trigger/mx*100):null;
  const col = r.hit? (r.mv>=0?C.up:C.down) : C.muted;
  return `<div class="sig"><b style="color:var(--text)">${s.toFixed(1)}σ</b><div class="meter"><i style="width:${w}%;background:${col}"></i>${t!=null?`<u style="left:${t}%"></u>`:''}</div><span>trigger ${r.trigger??'—'}σ</span></div>`; }
const pad2=n=>String(n).padStart(2,'0');
const moverStep=(r,i)=>{ const up=(r.mv??0)>=0, tag=r.page?'a':'div', href=r.page?` href="${r.page}"`:'';
  // the options mood takes the gauge's colour for that mood
  const MOODC={Fearful:C.down,Cautious:'#e8833a',Neutral:C.muted,Optimistic:'#7cc96b',Greedy:C.up};
  const tags=[r.earn?'<span class="tag warn">earnings</span>':'', r.mood?`<span class="tag mood" style="--mc:${MOODC[r.mood]||C.muted}">options: ${esc(r.mood)}</span>`:''].join('');
  return `<li class="prl_step" data-anm-prl-step><div class="prl_step_btn">
    <span class="prl_step_num" data-anm-prl-num aria-hidden="true">${pad2(i+1)}</span>
    <span class="prl_step_title"><span>${esc(r.t)}</span><span class="mv ${up?'pos':'neg'}" data-anm-dual-scramble data-anm-trigger="manual" data-anm-duration="0.45" data-anm-color1="ds_c1" data-anm-color2="ds_c2">${esc(r.move)}</span></span>
    <span class="prl_step_text">${esc(r.name)}</span>
    <div class="prl_step_media" data-anm-prl-media><${tag} class="card" style="--gl:var(${up?'--up':'--down'})" data-x="${esc(r.t)}"${href}>${meter(r)}${spark(r.spark,up)}
     <p class="why ${r.why?'':'pending'}">${r.why?esc(r.why):'No automatic split for this asset; the 9:45 digest in Claude explains it.'}</p>${tags?`<div class="tags">${tags}</div>`:''}</${tag}></div></div></li>`; };
const restRows = M.rest.map(r=>{ const tag=r.page?'a':'div', href=r.page?` href="${r.page}"`:'';
  return `<${tag} class="row" data-x="${esc(r.t)}"${href}><b>${esc(r.t)}</b><span class="nm">${esc(r.name)}</span><span class="r ${(r.mv??0)>=0?'pos':'neg'}"><span data-anm-dual-scramble data-anm-trigger="manual" data-anm-duration="0.35" data-anm-color1="ds_c1" data-anm-color2="ds_c2">${esc(r.move)}</span></span><span class="sg">${r.sigma==null?'—':Math.abs(r.sigma).toFixed(1)+'σ'}</span></${tag}>`; }).join('');
const restStep = M.rest.length? `<li class="prl_step" data-anm-prl-step><div class="prl_step_btn">
    <span class="prl_step_num" data-anm-prl-num aria-hidden="true">${pad2(M.cards.length+1)}</span>
    <span class="prl_step_title"><span>Everything else</span></span>
    <span class="prl_step_text">${M.rest.length} assets below their trigger, by sigma</span>
    <div class="prl_step_media" data-anm-prl-media><div class="list" data-anm-dual-scramble-group data-anm-trigger="manual" data-anm-stagger="0.035">${restRows}</div></div></div></li>` : '';
document.getElementById('steps').innerHTML = (M.cards.map(moverStep).join('') + restStep) || '<li class="empty">No assets this session.</li>';
document.getElementById('cardsTitle').textContent = M.triggered? `Top movers · ${M.triggered} crossed their trigger` : 'Biggest moves · a quiet day, nothing crossed its trigger';


// ---------------- interactive heatmap ----------------
(function(){
 const H = HM, box=document.getElementById('hm');
 if(!H){ box.innerHTML='<p class="empty" data-rv style="margin:0">The interactive heatmap starts with sessions built after the update.</p>'; return; }
 const K=H.labels.length-1, cv=document.getElementById('hmcv'), ctx=cv.getContext('2d'), tip=document.getElementById('hmtip');
 const sl=document.getElementById('hmslider'), pb=document.getElementById('hmplay'), pbSet=on=>{ pb.classList.toggle('on',on); pb.setAttribute('aria-label',on?'Pause':'Play the day'); }, tmEl=document.getElementById('hmtime'), perEl=document.getElementById('hmper'), idx=document.getElementById('hmidx');
 // time first, then the part of the day: "09:30 · Open", "13:30 · Regular session"
 const openK=Math.max(1,H.labels.findIndex(l=>/^OPEN/.test(l))), closeK=H.close_state||K;
 const hhmm=m=>{ const t=Math.round(240+m), h=Math.floor(t/60), mm=t%60; return String(h).padStart(2,'0')+':'+String(mm).padStart(2,'0'); };
 // continuous clock: st (0..K, 0 = previous close) -> minutes after 4:00
 const openM=H.open_min??(H.minutes[openK]??330), closeM=H.close_min??(H.minutes[closeK]??720);
 function minAt(x){ if(x<=0) return -1; if(x<1) return x*H.minutes[1]; const a=Math.floor(x), b=Math.min(K,a+1); return H.minutes[a]+(H.minutes[b]-H.minutes[a])*(x-a); }
 function stAt(T){ if(T<=0) return 0.0001; if(T<H.minutes[1]) return T/H.minutes[1];
   for(let k=1;k<K;k++) if(T<=H.minutes[k+1]) return k+(T-H.minutes[k])/((H.minutes[k+1]-H.minutes[k])||1); return K; }
 function when(T){ if(T<0) return ['16:00','Previous close']; const r=Math.round(T);
   return [hhmm(r), r<openM?'Pre-market':r===openM?'Open':r<closeM?'Regular session':r===closeM?'Close':'After-hours']; }
 // the time label is exactly as wide as its longest wording, so it never jumps and the slider gets the rest
 function fitClock(){ const ck=document.querySelector('.hmclock'), t0=tmEl.textContent, p0=perEl.textContent, i0=idx.textContent; let w=0;
   ck.style.minWidth='0'; ck.style.width='max-content'; idx.textContent='−10.88%';
   for(const per of ['Previous close','Pre-market','Open','Regular session','Close','After-hours']){ tmEl.textContent='16:00'; perEl.textContent=per; w=Math.max(w,ck.getBoundingClientRect().width); }
   tmEl.textContent=t0; perEl.textContent=p0; idx.textContent=i0; ck.style.width=''; ck.style.minWidth=Math.ceil(w)+'px'; }
 fitClock(); if(document.fonts) document.fonts.ready.then(fitClock);
 const money=v=>{ const a=Math.abs(v); if(a<0.05) return '$0'; return (v<0?'−':'+')+'$'+(a>=1000?(a/1000).toFixed(2)+'T':a.toFixed(a>=100?0:1)+'B'); };
 const pctS=(x,d=2)=>(Math.abs(x)<0.5*10**-d?'':x<0?'−':'+')+Math.abs(x).toFixed(d)+'%';
 // ---- S&P 500 (SPY) candles, 15 minutes each, built from 5-minute bars so the
 // newest candle forms smoothly as the time moves (wick and body grow inside the bar)
 // a "series" is what the chart shows: the whole market (SPY) or the selected sector (its SPDR fund).
 // If a day has no 5-minute bars, candles are rebuilt from the heatmap's own hourly data instead.
 function kfSeries(sec){ const xs=[0], ys=[0];
   for(let k=1;k<=K;k++){ let c=0,d=0; for(let i=0;i<H.t.length;i++){ if(sec>=0&&H.s[i]!==sec) continue; const p=H.p[i][k]; if(p!=null){ c+=H.cap[i]; d+=H.cap[i]*p; } }
     xs.push(H.minutes[k]); ys.push(c?d/c:0); }
   const at=m=>{ let j=0; while(j<xs.length-2&&xs[j+1]<m) j++; const f=Math.max(0,Math.min(1,(m-xs[j])/((xs[j+1]-xs[j])||1))); return 100*(1+(ys[j]+(ys[j+1]-ys[j])*f)/100); };
   const bars=[]; for(let m=0;m+15<=xs[xs.length-1]+1e-6;m+=15){ const o=at(m), c=at(m+15); bars.push([m,o,Math.max(o,c),Math.min(o,c),c]); }
   return {bars,bm:15,ref:100}; }
 function makeSeries(sec){ const cap=sec<0?H.cap.reduce((a,b)=>a+b,0):H.cap.reduce((a,c,i)=>a+(H.s[i]===sec?c:0),0);
   const name=sec<0?'S&P 500':H.sectors[sec]; let base;
   if(sec<0) base=(H.bars&&H.bars.length>2)?{bars:H.bars,bm:H.bar_min||15,ref:H.ref||H.bars[0][1],sym:'SPY'}:kfSeries(-1);
   else { const sb=(H.sector_bars||{})[sec]; base=(sb&&sb.bars.length>2)?{bars:sb.bars,bm:5,ref:sb.ref,sym:sb.etf}:kfSeries(sec); }
   const pAll=base.bars.flatMap(b=>[b[2],b[3]]).concat([base.ref]), lo=Math.min(...pAll), hi=Math.max(...pAll), pad=(hi-lo)*0.08||base.ref*0.002;
   return {...base,cap,name,sec,yLo:lo-pad,yHi:hi+pad}; }
 const SPX=makeSeries(-1); let CUR=SPX; const hasC=SPX.bars.length>2;
 const svgC=document.getElementById('mcapsvg'), capV=document.getElementById('mcapv'), ctip=document.getElementById('mcaptip');
 if(!hasC) document.getElementById('mcap').hidden=true;
 // small label above each figure, so the figures sit in the same place for every sector
 // (on a phone the words "market cap" are dropped from the label)
 // (on a small phone the longest sector names are shortened)
 const SHORT={'Communication Services':'Comm. Services','Consumer Discretionary':'Cons. Disc.','Information Technology':'Info. Tech','Consumer Staples':'Cons. Staples'};
 // Dual scramble (from the Annnimate kit): on a sector change the old words dissolve into
 // random characters (green) and resolve into the new ones. An invisible copy of the final
 // text holds the width, so nothing beside it moves. Reduced motion: the text just swaps.
 const SCR_CHARS=" .'`^\",:;il!i><~+_-?][}{1)(|\\/tfjrxnuvczxyujclq0ozmwqpdbkhao*#mw&8%b@$", SCR_DUR=0.6;
 const scrOK=()=>!matchMedia('(prefers-reduced-motion: reduce)').matches && window.gsap && window.ScrambleTextPlugin;
 if(window.gsap && window.ScrambleTextPlugin) gsap.registerPlugin(ScrambleTextPlugin);
 function scrHost(el){ if(el._scr) return el._scr; const t=el.textContent; el.textContent=''; el.classList.add('scr');
   const mk=(c,hide)=>{ const x=document.createElement('span'); x.className=c; x.textContent=t; if(hide) x.setAttribute('aria-hidden','true'); el.append(x); return x; };
   return el._scr={sr:mk('scr_sr'),sp:mk('scr_sp',true),ly:mk('scr_ly',true),tl:null}; }
 function scrText(el,txt,anim){ const h=scrHost(el); if(h.sp.textContent===txt) return; h.sr.textContent=txt; h.sp.textContent=txt;
   if(!anim||!scrOK()){ if(!h.tl) h.ly.textContent=txt; return; }
   if(h.tl) h.tl.kill(); gsap.killTweensOf(h.ly);
   let rnd=''; for(const ch of txt) rnd+=(ch===' '?' ':SCR_CHARS[Math.floor(Math.random()*SCR_CHARS.length)]);
   const n=txt.replace(/\s/g,'').length, one=n?SCR_DUR/n:0;
   h.tl=gsap.timeline({onComplete:()=>{ h.tl=null; h.ly.textContent=h.sp.textContent; }})
     .to(h.ly,{duration:SCR_DUR,scrambleText:{text:rnd,chars:SCR_CHARS,speed:1,revealDelay:0.1,oldClass:'scr-c2',newClass:'scr-c1'},ease:'none'})
     .to(h.ly,{duration:SCR_DUR,scrambleText:{text:txt,chars:SCR_CHARS,speed:1,revealDelay:0.1,oldClass:'scr-c1',newClass:'scr-c2'},ease:'none'},one); }
 let scrNext=false;   // the next market cap figure written scrambles in
 const lab=document.getElementById('mcapl'), labN=document.createElement('span'), labF=document.createElement('span'), labB=document.createElement('span'), labS=document.createElement('span');
 labN.className='mkn'; labF.className='mkf'; labB.className='mkb'; labS.className='mkp'; labN.append(labF,labB);
 labS.textContent='Market cap · '; lab.replaceChildren(labS,labN);   // fixed prefix, so only the name after it changes
 function setLabel(sec,anim){ const full=sec<0?'S&P 500':H.sectors[sec];
   scrText(labF,full,anim); scrText(labB,SHORT[full]||full,anim); labN.classList.toggle('has-short',!!SHORT[full]);
   lab.title='Market cap · '+full; }
 setLabel(-1,false);
 function setSeries(sec){ CUR=sec<0?SPX:makeSeries(sec);
   setLabel(sec,true); scrNext=true;
   svgC.setAttribute('aria-label',CUR.name+' 15-minute candles through the day, with the change in its market value');
   ctip.hidden=true; capDraw(); try{ svgC.animate([{opacity:.15},{opacity:1}],{duration:320,easing:'ease-out'}); }catch(e){}
 }
 function partial(bar,f){ const [,o,h,l,c]=bar; if(f>=1) return {o,h,l,c};
   // walk open -> low -> high -> close on a rising bar (open -> high -> low -> close on a falling one)
   const pts=c>=o?[o,l,h,c]:[o,h,l,c], seg=[0,1,2].map(i=>Math.abs(pts[i+1]-pts[i])), tot=seg.reduce((x,y)=>x+y,0)||1;
   let left=f*tot, hi=o, lo=o, p=o;
   for(let i=0;i<3;i++){ const d=Math.min(left,seg[i]); p=pts[i]+(pts[i+1]-pts[i])*(seg[i]?d/seg[i]:0); hi=Math.max(hi,p); lo=Math.min(lo,p); left-=d; if(left<=0) break; }
   return {o,h:hi,l:lo,c:p}; }
 function candlesAt(T,S=CUR){ const out=new Map(); let last=null;
   for(const bar of S.bars){ const m=bar[0]; if(m>=T) break; const pb=partial(bar,(T-m)/S.bm), k=Math.floor(m/15)*15;
     const cd=out.get(k); if(!cd) out.set(k,{m:k,o:pb.o,h:pb.h,l:pb.l,c:pb.c}); else { cd.h=Math.max(cd.h,pb.h); cd.l=Math.min(cd.l,pb.l); cd.c=pb.c; }
     last=pb.c; }
   return {list:[...out.values()], last}; }
 function nice(range,n){ const raw=range/n, p=10**Math.floor(Math.log10(raw)); return [1,2,2.5,5,10].map(x=>x*p).find(x=>x>=raw); }
 let G=null;
 function capDraw(){ if(!hasC) return; const SW=svgC.clientWidth||600, narrow=SW<560, L=narrow?4:44, R=58, Hh=narrow?150:184, top=14, bot=18;
   const REF=CUR.ref, yLo=CUR.yLo, yHi=CUR.yHi, capS=CUR.cap;
   const W=SW-L-R, X=m=>L+m/960*W, Y=v=>top+(yHi-v)/(yHi-yLo)*(Hh-top-bot);
   const pct=v=>(v/REF-1)*100, y0=Y(REF);
   let g='';
   // shaded pre-market / after-hours, with labels
   g+=`<rect x="${L}" y="${top}" width="${X(openM)-L}" height="${Hh-top-bot}" fill="var(--muted)" opacity=".08"/>`;
   g+=`<rect x="${X(closeM)}" y="${top}" width="${L+W-X(closeM)}" height="${Hh-top-bot}" fill="var(--muted)" opacity=".08"/>`;
   g+=`<text x="${(L+X(openM))/2}" y="${top-4}" class="cx" text-anchor="middle">PRE-MARKET</text><text x="${(X(closeM)+L+W)/2}" y="${top-4}" class="cx" text-anchor="middle">AFTER-HOURS</text>`;
   // % gridlines (left axis) and $ market value labels (right axis)
   const lo=pct(yLo), hi=pct(yHi), st1=nice(hi-lo,narrow?3:4);
   for(let v=Math.ceil(lo/st1)*st1; v<=hi+1e-9; v+=st1){ const y=Y(REF*(1+v/100)); g+=`<line x1="${L}" x2="${L+W}" y1="${y}" y2="${y}" stroke="var(--line)" stroke-width="1"/>`;
     if(!narrow) g+=`<text x="${L-6}" y="${y+3.5}" class="cx" text-anchor="end">${Math.abs(v)<1e-9?'0%':pctS(v,st1<0.25?2:st1<1?1:0)}</text>`; }
   const dlo=capS*lo/100, dhi=capS*hi/100, st2=nice(dhi-dlo,narrow?3:4);
   for(let v=Math.ceil(dlo/st2)*st2; v<=dhi+1e-9; v+=st2){ const y=Y(REF*(1+v/capS)); g+=`<text x="${SW-2}" y="${y+3.5}" class="cx" text-anchor="end">${money(v)}</text>`; }
   g+=`<line x1="${L}" x2="${L+W}" y1="${y0}" y2="${y0}" stroke="var(--gold)" stroke-dasharray="4 4" stroke-width="1"/>`;
   g+=`<text x="${L+W-3}" y="${y0-4}" class="cx" text-anchor="end" fill="var(--gold)" style="fill:var(--gold)">prev close</text>`;
   [[0,'04:00'],[openM,'09:30'],[(openM+closeM)/2,hhmm((openM+closeM)/2)],[closeM,hhmm(closeM)],[960,'20:00']].forEach(([m,t],j)=>
     g+=`<text x="${X(m)}" y="${Hh-4}" class="cx" text-anchor="${j===0?'start':j===4?'end':'middle'}">${t}</text>`);
   svgC.setAttribute('viewBox',`0 0 ${SW} ${Hh}`); svgC.style.height=Hh+'px';
   svgC.innerHTML=g+'<g id="cdl"></g><g id="ctag"></g><rect id="chov" fill="var(--text)" opacity="0" />';
   G={X,Y,W,L,R,SW,Hh,top,bot,slot:W/64}; capMark(); }
 let liveT=-1, liveC=[];
 function capMark(){ const T=minAt(st), [tm,per]=when(T); tmEl.textContent=tm; perEl.textContent=per;
   if(!hasC){ idx.textContent=''; return; }
   const REF=CUR.ref, {list,last}=candlesAt(T); liveT=T; liveC=list; const px=last??REF, ch=(px/REF-1)*100, dv=CUR.cap*ch/100;
   // the S&P 500 % in the bar above always shows the whole market
   const sp=CUR===SPX?ch:((candlesAt(T,SPX).last??SPX.ref)/SPX.ref-1)*100;
   idx.textContent=pctS(sp); idx.className='idx '+(sp>=0?'pos':'neg');
   capV.textContent=money(dv); capV.className=dv>=0?'pos':'neg';
   const pill=document.getElementById('mcapp'); pill.textContent=pctS(ch); pill.className='mpill '+(dv>=0?'pos':'neg');
   const tot=(CUR.cap+dv)/1000; scrText(document.getElementById('mcapt'),'$'+tot.toFixed(tot>=10?1:2)+'T',scrNext); scrNext=false;
   if(!G) return; const {X,Y,slot}=G, bw=Math.max(1.4,slot*0.64);
   let h='';
   for(const c of list){ const x=X(c.m+7.5), up=c.c>=c.o, col=up?'var(--up)':'var(--down)', y1=Y(Math.max(c.o,c.c)), y2=Y(Math.min(c.o,c.c));
     const dim=(c.m<openM||c.m>=closeM)?' opacity=".75"':'';
     h+=`<g${dim}><line x1="${x}" x2="${x}" y1="${Y(c.h)}" y2="${Y(c.l)}" stroke="${col}" stroke-width="1"/><rect x="${x-bw/2}" y="${y1}" width="${bw}" height="${Math.max(1,y2-y1)}" fill="${col}"/></g>`; }
   document.getElementById('cdl').innerHTML=h;
   let tg='';
   if(last!=null){ const y=Y(px), col=ch>=0?'var(--up)':'var(--down)', lab=pctS(ch), w=lab.length*6.4+8;
     const xr=X(list[list.length-1].m+7.5)+bw/2+2;
     tg=`<line x1="${xr}" x2="${G.SW-w-1}" y1="${y}" y2="${y}" stroke="${col}" stroke-dasharray="2 3" stroke-width="1" opacity=".7"/>
      <rect x="${G.SW-w}" y="${y-8}" width="${w}" height="16" rx="3" fill="${col}"/><text x="${G.SW-w/2}" y="${y+4}" text-anchor="middle" font-size="10.5" font-weight="700" fill="#fff">${lab}</text>`; }
   document.getElementById('ctag').innerHTML=tg; }
 // drag across the chart to move through the day; hover a candle for its numbers
 const capT=e=>{ const r=svgC.getBoundingClientRect(), x=(e.clientX-r.left)*(G.SW/r.width); return Math.max(0,Math.min(960,(x-G.L)/G.W*960)); };
 const capScrub=e=>{ if(!G) return; st=Math.min(K,stAt(capT(e))); playing=false; pbSet(false); tip.hidden=true; ctip.hidden=true; draw(); };
 function capHover(e){ if(!G) return; const T=capT(e), k=Math.floor(T/15)*15, c=liveC.find(c=>c.m===k);
   const hv=document.getElementById('chov');
   if(!c){ ctip.hidden=true; hv.setAttribute('opacity','0'); return; }
   hv.setAttribute('x',G.X(k)); hv.setAttribute('width',G.slot); hv.setAttribute('y',G.top); hv.setAttribute('height',G.Hh-G.top-G.bot); hv.setAttribute('opacity','.06');
   const f=v=>v.toFixed(2), chg=(c.c/CUR.ref-1)*100, forming=liveT<k+15;
   ctip.innerHTML=`<b>${hhmm(k)}–${hhmm(k+15)}</b>${forming?' <span style="color:var(--muted)">forming</span>':''}<br>O ${f(c.o)} · H ${f(c.h)}<br>L ${f(c.l)} · C ${f(c.c)}<br><span class="${chg>=0?'pos':'neg'}">${pctS(chg)} vs prev close · ${money(CUR.cap*chg/100)}</span>`;
   ctip.hidden=false; const r=svgC.getBoundingClientRect(), bx=document.getElementById('mcap').getBoundingClientRect(), tw=ctip.offsetWidth;
   let x=e.clientX-bx.left+12; if(x+tw>bx.width) x=e.clientX-bx.left-tw-12; ctip.style.left=Math.max(0,x)+'px'; ctip.style.top=(r.top-bx.top+G.top)+'px'; }
 let capDrag=false;
 svgC.addEventListener('pointerdown',e=>{ capDrag=true; svgC.setPointerCapture(e.pointerId); capScrub(e); });
 svgC.addEventListener('pointermove',e=>{ if(capDrag) capScrub(e); else if(e.pointerType==='mouse') capHover(e); });
 svgC.addEventListener('pointerleave',()=>{ ctip.hidden=true; const hv=document.getElementById('chov'); hv&&hv.setAttribute('opacity','0'); });
 svgC.addEventListener('pointerup',()=>capDrag=false); svgC.addEventListener('pointercancel',()=>capDrag=false);
 sl.max=K; let st=0, playing=false,   // every page opens at the start (previous close), paused
  sector=-1, rects=[], heads=[], last=0, hover=-1;
 const N=H.t.length;
// tile colours: dark mode keeps the dark slate base; light mode uses a near-white base with bold
 // reds and greens, and dark text on the pale tiles (white on the strong ones)
 const STOPS_D=[[-3,[246,53,56]],[-1.5,[139,42,51]],[0,[65,69,84]],[1.5,[47,125,71]],[3,[48,204,90]]];
 const STOPS_L=[[-3,[229,57,53]],[-1,[244,160,158]],[0,[238,240,243]],[1,[150,214,166]],[3,[34,165,90]]];
 let litBg='', LIT=false;
 const isLight=()=>{ const b=getComputedStyle(document.documentElement).getPropertyValue('--bg').trim(); if(b!==litBg){ litBg=b;
   const m=b.match(/^#?([0-9a-f]{2})([0-9a-f]{2})([0-9a-f]{2})$/i); LIT=!!m&&(parseInt(m[1],16)*.299+parseInt(m[2],16)*.587+parseInt(m[3],16)*.114)>150;
   const sc=document.getElementById('hmscale'); if(sc) [...sc.querySelectorAll('i')].forEach((el,j)=>el.style.background=col([-3,-1.5,0,1.5,3][j])); } return LIT; };
 function rgbAt(p){ const stops=isLight()?STOPS_L:STOPS_D; if(p==null) return LIT?[238,240,243]:[60,62,70]; p=Math.max(-3,Math.min(3,p));
   for(let i=1;i<stops.length;i++){ if(p<=stops[i][0]){ const [a,ca]=stops[i-1],[b,cb]=stops[i],f=(p-a)/(b-a);
     return ca.map((c,j)=>Math.round(c+(cb[j]-c)*f)); } } return stops[stops.length-1][1]; }
 function col(p){ return `rgb(${rgbAt(p).join(',')})`; }
 // readable text on a tile: dark on pale tiles, white on strong ones (light mode only)
 function ink(p){ if(!LIT) return 'rgba(255,255,255,.95)'; const v=rgbAt(p).map(x=>{ x/=255; return x<=.03928?x/12.92:Math.pow((x+.055)/1.055,2.4); });
   return (.2126*v[0]+.7152*v[1]+.0722*v[2])>.36?'rgba(20,23,31,.92)':'rgba(255,255,255,.96)'; }
 function sq(vals,x,y,w,h){ const tot=vals.reduce((a,b)=>a+b,0)||1, sc=w*h/tot, A=vals.map(v=>v*sc), out=[]; let i=0;
   while(i<A.length){ const s0=Math.min(w,h)||1; let row=[A[i]], j=i+1;
     const worst=r=>{const s=r.reduce((a,b)=>a+b,0),mx=Math.max(...r),mn=Math.min(...r);return Math.max(s0*s0*mx/(s*s),s*s/(s0*s0*mn));};
     while(j<A.length && worst([...row,A[j]])<=worst(row)){row.push(A[j]);j++;}
     const s=row.reduce((a,b)=>a+b,0);
     if(w>=h){ const cw=s/h; let yy=y; row.forEach(a=>{const ch=a/cw; out.push([x,yy,cw,ch]); yy+=ch;}); x+=cw; w-=cw; }
     else { const rh=s/w; let xx=x; row.forEach(a=>{const cw2=a/rh; out.push([xx,y,cw2,rh]); xx+=cw2;}); y+=rh; h-=rh; }
     i=j; } return out; }
 function layoutFor(sec,W,Hh){ const rects=new Array(N).fill(null), heads=[];
   const secIdx=[...new Set(H.s)].filter(k=>sec<0||k===sec);
   const capS=secIdx.map(k=>H.cap.reduce((a,c,i)=>a+(H.s[i]===k?c:0),0));
   const ord=secIdx.map((k,i)=>[k,capS[i]]).sort((a,b)=>b[1]-a[1]);
   const boxes=sq(ord.map(o=>o[1]),0,0,W,Hh);
   ord.forEach(([k],bi)=>{ let [x,y,w,h]=boxes[bi]; x+=1.5;y+=1.5;w-=3;h-=3; const head=sec>=0?26:(h>46&&w>70)?15:0;
     heads.push({k,x,y,w,h,head});
     const mem=[]; for(let i=0;i<N;i++) if(H.s[i]===k) mem.push(i); mem.sort((a,b)=>H.cap[b]-H.cap[a]);
     const rs=sq(mem.map(i=>H.cap[i]),x,y+head,w,h-head); mem.forEach((i,j)=>rects[i]=rs[j]); });
   return {rects,heads}; }
 // ---- zooming into a sector: every tile glides from where it is to where it goes.
 // Tiles outside the sector move with the zoom (off the edges), as if the camera flew in.
 let ALL=null, anim=null; const ease=t=>t<.5?4*t*t*t:1-Math.pow(-2*t+2,3)/2;
 function viewPos(view, i, W, Hh, sub){ const a=ALL.rects[i]; if(!a) return null; if(view<0) return a;
   if(H.s[i]===view) return sub.rects[i];
   const b=ALL.heads.find(h=>h.k===view); if(!b) return null; const sx=W/b.w, sy=Hh/b.h;
   return [(a[0]-b.x)*sx,(a[1]-b.y)*sy,a[2]*sx,a[3]*sy]; }
 function setSector(k){ if(k===sector) return; SFX('sector'); const W=cv.clientWidth, Hh=cv.clientHeight;
   const subOld=sector>=0?layoutFor(sector,W,Hh):null, subNew=k>=0?layoutFor(k,W,Hh):null;
   const from=[], to=[]; for(let i=0;i<N;i++){ from[i]=viewPos(sector,i,W,Hh,subOld); to[i]=viewPos(k,i,W,Hh,subNew); }
   const reduce=window.matchMedia('(prefers-reduced-motion: reduce)').matches;
   sector=k; tip.hidden=true; hover=-1; tapped=-1; chips(); back.hidden=k<0; if(hasC) setSeries(k);
   const L=k>=0?subNew:ALL; heads=L.heads;
   if(reduce){ rects=L.rects; draw(); return; }
   anim={from,to,final:L.rects,t0:performance.now(),dur:520};
   const step=now=>{ if(!anim) return; const t=Math.min(1,(now-anim.t0)/anim.dur), e=ease(t);
     rects=anim.from.map((f,i)=>{ const g=anim.to[i]; if(!f||!g) return null; return [f[0]+(g[0]-f[0])*e,f[1]+(g[1]-f[1])*e,f[2]+(g[2]-f[2])*e,f[3]+(g[3]-f[3])*e]; });
     anim.e=e; draw();
     if(t<1) requestAnimationFrame(step); else { rects=anim.final; anim=null; draw(); } };
   requestAnimationFrame(step); }
 function secStats(k){ let c=0,d=0; for(let i=0;i<N;i++) if(H.s[i]===k){ const p=pctAt(i,st); if(p!=null){ c+=H.cap[i]; d+=H.cap[i]*p/100; } }
   return {pct:c?d/c*100:null, dv:d}; }
 function pctAt(i,s){ const a=Math.floor(s), b=Math.min(K,a+1), f=s-a, pa=H.p[i][a], pb2=H.p[i][b];
   if(pa==null) return pb2; if(pb2==null) return pa; return pa+(pb2-pa)*f; }
 const css2=n=>getComputedStyle(document.documentElement).getPropertyValue(n).trim();
 // the app or the device switching theme: repaint in the new palette
 const repaint=()=>{ try{ draw(); }catch(e){} };
 new MutationObserver(repaint).observe(document.documentElement,{attributes:true,attributeFilter:['data-theme']});
 matchMedia('(prefers-color-scheme: dark)').addEventListener('change',repaint);
 function size(){ const w=document.getElementById('hmc').clientWidth, h=Math.round(Math.min(620,Math.max(320, w<600? w*1.35 : w*0.52)));
   const dpr=window.devicePixelRatio||1; cv.width=w*dpr; cv.height=h*dpr; cv.style.height=h+'px'; ctx.setTransform(dpr,0,0,dpr,0,0);
   anim=null; ALL=layoutFor(-1,w,h); const L=sector>=0?layoutFor(sector,w,h):ALL; rects=L.rects; heads=L.heads; draw(); }
 function draw(){ const w=cv.clientWidth, h=cv.clientHeight; ctx.fillStyle=css2(isLight()?'--panel':'--bg'); ctx.fillRect(0,0,w,h);
   for(let i=0;i<N;i++){ const r=rects[i]; if(!r) continue; const [x,y,rw,rh]=r, p=pctAt(i,st); if(x>w||y>h||x+rw<0||y+rh<0) continue;
     ctx.fillStyle=col(p); ctx.fillRect(x+.5,y+.5,Math.max(0,rw-1),Math.max(0,rh-1));
     if(i===hover){ ctx.strokeStyle=LIT?'#14171f':'#fff'; ctx.lineWidth=2; ctx.strokeRect(x+1,y+1,rw-2,rh-2); }
     if(rw>30&&rh>16){ const fs=Math.max(9,Math.min(22,rw/4.2,rh/2.6)); ctx.fillStyle=ink(p); ctx.textAlign='center'; ctx.textBaseline='middle';
       ctx.font=`600 ${fs}px -apple-system,Segoe UI,Roboto,sans-serif`; const two=rh>fs*2.4;
       ctx.fillText(H.t[i],x+rw/2,y+rh/2-(two?fs*.45:0),rw-4);
       if(two&&p!=null){ ctx.font=`${Math.max(8,fs*.72)}px -apple-system,Segoe UI,Roboto,sans-serif`; ctx.fillText((p>=0?'+':'')+p.toFixed(2)+'%',x+rw/2,y+rh/2+fs*.6,rw-4); } } }
   ctx.save(); ctx.globalAlpha=anim?Math.max(0,(anim.e-.6)/.4):1;
   heads.forEach(b=>{ if(!b.head) return; const big=sector>=0, st2=secStats(b.k);
     ctx.fillStyle=css2('--panel2'); ctx.fillRect(b.x,b.y,b.w,b.head);
     ctx.textBaseline='middle'; const cy=b.y+b.head/2+.5;
     ctx.font=`${big?700:600} ${big?13:10.5}px -apple-system,Segoe UI,Roboto,sans-serif`; ctx.fillStyle=big?css2('--text'):css2('--muted'); ctx.textAlign='left';
     const name=big?H.sectors[b.k]:H.sectors[b.k].toUpperCase(); ctx.fillText(name,b.x+(big?8:5),cy,b.w-(big?150:8));
     if(st2.pct!=null && (big||b.w>150)){ const nw=ctx.measureText(name).width; const mv=(st2.pct>=0?'+':'−')+Math.abs(st2.pct).toFixed(2)+'%'+(big?'  ·  '+money(st2.dv):'');
       ctx.font=`600 ${big?13:10.5}px -apple-system,Segoe UI,Roboto,sans-serif`; ctx.fillStyle=st2.pct>=0?css2('--up'):css2('--down');
       ctx.fillText(mv,b.x+(big?8:5)+nw+(big?10:6),cy); } });
   ctx.restore();
   capMark(); if(!hasC){ const a=Math.floor(st), b=Math.min(K,a+1), ip=H.index_pct[a]+(H.index_pct[b]-H.index_pct[a])*(st-a);
     idx.textContent=pctS(ip); idx.className='idx '+(ip>=0?'pos':'neg'); }
   sl.value=st; }
 function hit(x,y){ for(let i=0;i<N;i++){ const r=rects[i]; if(r&&x>=r[0]&&x<r[0]+r[2]&&y>=r[1]&&y<r[1]+r[3]) return i; } return -1; }
 function showTip(i,x,y){ if(i<0){ tip.hidden=true; hover=-1; draw(); return; } hover=i; const p=pctAt(i,st), cap=H.cap[i];
   const dv=p==null?null:cap*p/100; tip.innerHTML=`<b>${H.t[i]}</b> <span class="${(p??0)>=0?'pos':'neg'}">${p==null?'n/a':(p>=0?'+':'')+p.toFixed(2)+'%'}</span><div>${H.n[i]||''}</div><div class="m">${H.sectors[H.s[i]]} · ${cap>=1000?'$'+(cap/1000).toFixed(2)+'T':'$'+cap.toFixed(0)+'B'} market value${dv==null?'':` · ${dv>=0?'+':'−'}$${Math.abs(dv).toFixed(dv>=10?0:1)}B`}</div>${sector<0?`<div class="m hint">${matchMedia('(hover: hover)').matches?'Click':'Tap again'} to open ${H.sectors[H.s[i]]}</div>`:''}`;
   tip.hidden=false; const W=cv.clientWidth, tw=tip.offsetWidth, th=tip.offsetHeight;
   tip.style.left=Math.max(4,Math.min(W-tw-4,x+12))+'px'; tip.style.top=Math.max(4,(y+th+16>cv.clientHeight? y-th-12 : y+14))+'px'; draw(); }
 const pos=e=>{ const r=cv.getBoundingClientRect(); return [e.clientX-r.left,e.clientY-r.top]; };
 cv.addEventListener('pointermove',e=>{ if(e.pointerType==='mouse' && !anim){ const [x,y]=pos(e), i=hit(x,y); cv.style.cursor=sector<0&&(i>=0||headAt(x,y))?'zoom-in':'default'; showTip(i,x,y);} });
 cv.addEventListener('pointerleave',()=>showTip(-1));
 let tapped=-1;
 function headAt(x,y){ return heads.find(b=>b.head&&x>=b.x&&x<b.x+b.w&&y>=b.y&&y<b.y+b.head); }
 cv.addEventListener('click',e=>{ if(anim) return; const [x,y]=pos(e), hd=headAt(x,y);
   if(sector<0 && hd){ setSector(hd.k); return; }
   const i=hit(x,y);
   if(sector<0 && i>=0 && (e.pointerType==='mouse' || i===tapped)){ setSector(H.s[i]); return; }
   tapped=i; showTip(i,x,y); });
 const back=document.getElementById('hmback'); back.onclick=()=>setSector(-1);
 document.addEventListener('keydown',e=>{ if(e.key==='Escape' && sector>=0 && !side.classList.contains('open')) setSector(-1); });
 function tick(ts){ if(!playing) return; const dt=last?(ts-last)/1000:0; last=ts; st=Math.min(K,st+dt/0.65); draw();
   if(st>=K){ playing=false; pbSet(false); return; } requestAnimationFrame(tick); }
 pb.onclick=()=>{ if(playing){ playing=false; pbSet(false); SFX('pause'); return; } SFX('play'); if(st>=K) st=0; playing=true; last=0; pbSet(true); tip.hidden=true; hover=-1; requestAnimationFrame(tick); };
 document.getElementById('hmstart').onclick=()=>{ playing=false; pbSet(false); SFX('tab'); st=0; tip.hidden=true; hover=-1; draw(); };
 document.getElementById('hmend').onclick=()=>{ playing=false; pbSet(false); SFX('tab'); st=K; tip.hidden=true; hover=-1; draw(); };
 sl.oninput=()=>{ playing=false; pbSet(false); st=parseFloat(sl.value); tip.hidden=true; draw(); };
 const secs=document.getElementById('hmsecs');
 const opts=[[-1,'All sectors'],...H.sectors.map((n,k)=>[k,n])];
 function chips(){ secs.innerHTML=''; opts.forEach(([k,n])=>{ const b=document.createElement('button'); b.textContent=n; if(k===sector) b.className='on';
   b.onclick=()=>setSector(k); secs.appendChild(b); }); }
 chips(); capDraw(); size();
 window.PTHM={cv, heads:()=>ALL?ALL.heads.map(h=>({k:h.k,x:h.x,y:h.y,w:h.w,h:h.h})):[], color:k=>col(secStats(k).pct)};
 let rt; window.addEventListener('resize',()=>{clearTimeout(rt); rt=setTimeout(()=>{ size(); capDraw(); },120);});
})();
const side=document.getElementById('side'), scrim=document.getElementById('scrim'), mb=document.getElementById('menu');
const tog=on=>{ side.classList.toggle('open',on); scrim.classList.toggle('open',on); mb.setAttribute('aria-expanded',on); };
scrim.onclick=()=>tog(false); document.getElementById('sidex').onclick=()=>tog(false);
// with a mouse: hovering Days opens the list, and moving past its right edge closes it
// (a click opens it too); on touch screens Days toggles it
const hoverDays=matchMedia('(hover: hover) and (pointer: fine)').matches;
mb.onclick=()=>tog(hoverDays?true:!side.classList.contains('open'));
if(hoverDays){ mb.addEventListener('mouseenter',()=>tog(true));
  document.addEventListener('mousemove',e=>{ if(side.classList.contains('open') && e.clientX>side.offsetWidth+4) tog(false); },{passive:true}); }
document.addEventListener('keydown',e=>{ if(e.key==='Escape') tog(false); });
// the page's own scroll rail: shows while scrolling, the dot tracks the position, then it fades
(function(){ const r=document.createElement('div'); r.className='pg-sb'; r.setAttribute('aria-hidden','true'); r.innerHTML='<i></i>'; document.body.append(r);
  const dot=r.firstChild, de=document.documentElement; let to=0, raf=0;
  const upd=()=>{ raf=0; const max=de.scrollHeight-innerHeight; if(max<=4){ r.classList.remove('on'); return; }
    dot.style.top=(Math.min(1,Math.max(0,scrollY/max))*100)+'%'; r.classList.add('on'); clearTimeout(to); to=setTimeout(()=>r.classList.remove('on'),900); };
  addEventListener('scroll',()=>{ if(!raf) raf=requestAnimationFrame(upd); },{passive:true}); })();
// the same rail for the Days menu, along its right edge, while the menu is open
(function(){ const r=document.createElement('div'); r.className='pg-sb side'; r.setAttribute('aria-hidden','true'); r.innerHTML='<i></i>'; document.body.append(r);
  const dot=r.firstChild; let to=0, raf=0;
  const upd=()=>{ raf=0; const max=side.scrollHeight-side.clientHeight; if(max<=4||!side.classList.contains('open')){ r.classList.remove('on'); return; }
    dot.style.top=(Math.min(1,Math.max(0,side.scrollTop/max))*100)+'%'; r.classList.add('on'); clearTimeout(to); to=setTimeout(()=>r.classList.remove('on'),900); };
  side.addEventListener('scroll',()=>{ if(!raf) raf=requestAnimationFrame(upd); },{passive:true});
  new MutationObserver(()=>{ if(!side.classList.contains('open')){ clearTimeout(to); r.classList.remove('on'); } }).observe(side,{attributes:true,attributeFilter:['class']}); })();
// Appearance (Auto / Light / Dark). Every chart is drawn in the theme's colours, so the page
// fades out, reloads in the new theme and comes back at the same place with the menu open.
(function(){ const seg=document.getElementById('apseg'); if(!seg) return; const ind=seg.querySelector('i'), bs=[...seg.querySelectorAll('button')];
  let cur='auto'; try{ cur=localStorage.getItem('pt-theme')||'auto'; }catch(e){}
  const mark=m=>bs.forEach((b,i)=>{ const on=b.dataset.m===m; b.setAttribute('aria-checked',on); b.tabIndex=on?0:-1; if(on) ind.style.transform=`translateX(${i*100}%)`; });
  mark(cur);
  const pick=m=>{ if(m===cur) return; mark(m); SFX('tab'); cur=m;
    try{ if(m==='auto') localStorage.removeItem('pt-theme'); else localStorage.setItem('pt-theme',m);
      sessionStorage.setItem('pt-resume',JSON.stringify({y:scrollY,side:true})); }catch(e){}
    const de=document.documentElement; setTimeout(()=>{ de.classList.add('pt-out'); setTimeout(()=>location.reload(),200); },260); };
  bs.forEach((b,i)=>{ b.onclick=()=>pick(b.dataset.m);
    b.onkeydown=e=>{ const d=e.key==='ArrowRight'||e.key==='ArrowDown'?1:e.key==='ArrowLeft'||e.key==='ArrowUp'?-1:0; if(!d) return; e.preventDefault(); const n=bs[(i+d+3)%3]; n.focus(); pick(n.dataset.m); }; });
  // back after the reload: same scroll position, menu open, then fade in
  let st=null; try{ st=JSON.parse(sessionStorage.getItem('pt-resume')||'null'); sessionStorage.removeItem('pt-resume'); }catch(e){}
  const de=document.documentElement;
  if(st){ if(st.side){ side.style.transition='none'; tog(true); requestAnimationFrame(()=>side.style.transition=''); }
    // the page opens at the top once loaded; go back to where it was, then fade in
    const back=()=>{ scrollTo(0,st.y||0); requestAnimationFrame(()=>{ de.classList.add('pt-fade'); de.classList.remove('pt-in'); setTimeout(()=>de.classList.remove('pt-fade'),400); }); };
    if(!de.classList.contains('is-loading')) back(); else addEventListener('pt:ready',back,{once:true}); setTimeout(()=>de.classList.remove('pt-in'),9000); }
  else de.classList.remove('pt-in'); })();

// ---------------- sparklines draw when their mover is reached ----------------
// A mover's chart is empty until the rail reaches it (its ticker turns solid); then the
// line draws across the day in 1.2 s with the time label counting up. Scrolling back
// above it (the ticker dims) clears it, so it draws again next time it is reached.
(function(){
 const wrap=document.querySelector('.prl_wrap'); if(!wrap) return;
 const steps=[...wrap.querySelectorAll('.prl_step')];
 const charts=steps.map((st,i)=>{ const el=st.querySelector('.spk'); if(!el) return null;
   return {i, st, el, pts:SPK[el.dataset.spk], rect:el.querySelector('.spk_clip'), dot:el.querySelector('.spk_dot'), t:el.querySelector('.spk_t'), shown:-1, raf:0}; }).filter(Boolean);
 if(!charts.length) return;
 const reduce=matchMedia('(prefers-reduced-motion: reduce)').matches, W=300, DUR=1200;
 const clock=f=>{ const m=Math.round(f*16*2)*30, h=4+Math.floor(m/60), mm=m%60; return `${h}:${String(mm).padStart(2,'0')} ET`; };
 function draw(c,f){ if(Math.abs(c.shown-f)<0.0005) return; c.shown=f; const n=c.pts.length-1, pos=f*n, k=Math.min(n-1,Math.floor(pos)), u=pos-k;
   const a=c.pts[k], b=c.pts[k+1], x=a[0]+(b[0]-a[0])*u, y=a[1]+(b[1]-a[1])*u;
   c.rect.setAttribute('width',Math.max(0,x).toFixed(1));
   c.dot.style.left=(x/W*100)+'%'; c.dot.style.top=(y/46*100)+'%'; c.dot.style.opacity=f>0?1:0;
   c.t.textContent=f>=0.999?'4:00–20:00 ET':(f>0?'4:00 → '+clock(f):''); }
 const ease=t=>1-Math.pow(1-t,3);
 function play(c){ cancelAnimationFrame(c.raf); if(reduce){ draw(c,1); return; }
   draw(c,0); const t0=performance.now();
   const step=now=>{ const k=Math.max(0,Math.min(1,(now-t0)/DUR)); draw(c,ease(k)); if(k<1) c.raf=requestAnimationFrame(step); };
   c.raf=requestAnimationFrame(step); }
 function clear(c){ cancelAnimationFrame(c.raf); draw(c,0); }
 charts.forEach(c=>{ draw(c,0); if(c.st.classList.contains('is-reached')) play(c);
   c.st.addEventListener('prl:reached',e=>{ if(e.target===c.st) play(c); });
   c.st.addEventListener('prl:unreached',e=>{ if(e.target===c.st) clear(c); }); });
})();
// ---------------- stock panel ----------------
// Clicking a Top movers card or an Everything else row grows a rounded panel out of it with
// the full breakdown: why, the split, the day's path, peers, options and headlines.
// A cmd/ctrl-click still opens the options page. Esc, ✕ or a click outside closes it,
// and it shrinks back into the card it came from.
(function(){ const byT={}; [...M.cards,...M.rest].forEach(r=>byT[r.t]=r);
 const RM=matchMedia('(prefers-reduced-motion: reduce)').matches, EASE='cubic-bezier(0.3,0.9,0.1,1)';
 const sgn=(v,d=2,u='%')=>v==null?'—':`${v>0?'+':v<0?'−':''}${Math.abs(v).toFixed(d)}${u}`;
 const cls=v=>v==null?'':v>=0?'pos':'neg';
 let open=null;
 // the day's path (4:00-20:00 New York) in % vs the previous close; derived from the spark when the robot sent no stats
 function stats(r){ const p=r.x.path||{}, sp=r.spark||[], n=sp.length; const S={...p};
   if(n>1&&!p.local){ const o=Math.round(5.5/16*(n-1)), c=Math.round(12/16*(n-1)), g=v=>1+v/100;
     if(S.premarket_move_pct==null) S.premarket_move_pct=sp[o];
     if(S.regular_move_from_open_pct==null) S.regular_move_from_open_pct=(g(sp[c])/g(sp[o])-1)*100;
     if(S.afterhours_move_pct==null) S.afterhours_move_pct=(g(sp[n-1])/g(sp[c])-1)*100;
     const hi=Math.max(...sp), lo=Math.min(...sp), t=i=>{ const m=240+i/(n-1)*960; return `${String(Math.floor(m/60)).padStart(2,'0')}:${String(Math.round(m%60)).padStart(2,'0')}`; };
     if(S.high_vs_prev_close_pct==null){ S.high_vs_prev_close_pct=hi; S.high_et=t(sp.indexOf(hi)); }
     if(S.low_vs_prev_close_pct==null){ S.low_vs_prev_close_pct=lo; S.low_et=t(sp.indexOf(lo)); } }
   return S; }
 function chart(r){ const d=r.spark; if(!d||d.length<2) return '<p class="xp-note">No intraday path for this session.</p>';
   // with an overnight session (9 pm the evening before to 4 am), it leads the line: 7 hours before the 16-hour day
   const on=(r.x&&r.x.path&&r.x.path.spark_on)||null, nn=on?on.length-1:0, p=on?on.slice(0,-1).concat(d):d, H0=on?7:0, T=16+H0;
   const W=700,H=150,lo=Math.min(0,...p),hi=Math.max(0,...p),k=(hi-lo)||1, x=i=>i/(p.length-1)*W, y=v=>H-8-(v-lo)/k*(H-16);
   const o=Math.round((H0+5.5)/T*(p.length-1)), c=Math.round((H0+12)/T*(p.length-1)), up=(r.mv??0)>=0, col=up?C.up:C.down;
   const pts=p.map((v,i)=>`${x(i).toFixed(1)},${y(v).toFixed(1)}`).join(' ');
   const nx=on?x(nn):0;
   const L=r.x&&r.x.path&&r.x.path.local;
   if(L) return `<svg class="xp-chart" viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" role="img" aria-label="${esc(r.t)} through the day">
    <line x1="0" x2="${W}" y1="${y(0)}" y2="${y(0)}" stroke="${C.muted}" stroke-dasharray="3 3" vector-effect="non-scaling-stroke"/>
    <polygon points="0,${y(0)} ${pts} ${W},${y(0)}" fill="${col}" opacity=".12"/>
    <polyline class="xp-line" points="${pts}" fill="none" stroke="${col}" stroke-width="2" vector-effect="non-scaling-stroke" stroke-linejoin="round"/></svg>
    <p class="xp-note">Its own session: ${esc(L.open)}–${esc(L.close)} ${esc(L.label)}, which ends before the US opens · dashed line: previous close</p>`;
   return `<svg class="xp-chart" viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" role="img" aria-label="${esc(r.t)} through the day">
    ${on?`<rect x="0" y="0" width="${nx}" height="${H}" fill="${C.blue}" opacity=".07"/>`:''}<rect x="${nx}" y="0" width="${x(o)-nx}" height="${H}" fill="${C.muted}" opacity=".07"/><rect x="${x(c)}" y="0" width="${W-x(c)}" height="${H}" fill="${C.muted}" opacity=".07"/>
    <line x1="0" x2="${W}" y1="${y(0)}" y2="${y(0)}" stroke="${C.muted}" stroke-dasharray="3 3" vector-effect="non-scaling-stroke"/>
    <polygon points="0,${y(0)} ${pts} ${W},${y(0)}" fill="${col}" opacity=".12"/>
    <polyline class="xp-line" points="${pts}" fill="none" stroke="${col}" stroke-width="2" vector-effect="non-scaling-stroke" stroke-linejoin="round"/></svg>
    <p class="xp-note">${on?`Blue: overnight session (21:00 the evening before to 4:00${r.x.path.on_thin?', thin trading':''}) · `:''}Shaded: before 9:30 and after 16:00 New York · dashed line: previous close</p>`; }
 function bars(a){ if(!a) return ''; if(a.na) return `<p class="xp-note">Split not available: ${esc(a.na)}.</p>`;
   const vals=[['Market',a.market,a.m],['Sector',a.sector,a.s],['Specific','',a.x]].filter(v=>v[2]!=null); if(!vals.length) return '';
   const mx=Math.max(1,...vals.map(v=>Math.abs(v[2])));
   return `<div class="xp-bars">${vals.map(([n,sym,v])=>{ const w=Math.abs(v)/mx*50;
     return `<span>${n}${sym?` <span style="color:var(--muted)">(${esc(sym)})</span>`:''}</span><div class="xp-bar"><i style="${v<0?`right:50%`:`left:50%`};width:${w}%;background:${v<0?'var(--down)':'var(--up)'}"></i></div><span class="v ${cls(v)}">${sgn(v,1,' pp')}</span>`; }).join('')}</div>
     <p class="xp-note">pp = percentage points of the day's move · beta to market ${a.bm??'—'}, to sector ${a.bs??'—'} · R² ${a.r2??'—'} over ${a.n??'—'} days</p>`; }

 // ---- the four gates: Price action, Positioning, Timeline (Breakdown) and Options pricing (Options tab) ----
 const ord=n=>{ n=Math.round(n); const t=n%100; return n+((t>=11&&t<=13)?'th':({1:'st',2:'nd',3:'rd'}[n%10]||'th')); };
 const fmtD=d=>new Date(d+'T12:00:00Z').toLocaleDateString(undefined,{day:'numeric',month:'short',timeZone:'UTC'});
 const GATES=[['story','Price action','b'],['pos','Positioning','b'],['cat','Timeline','b'],['opt','Options pricing','o']];
 // the strip: one pill per Breakdown section, in page order. The three checks keep their coloured state;
 // the other sections get plain pills. Pills whose section is empty for this asset are dropped once the panel opens
 const NAVS=[['day','Through the day'],['why','Why it moved'],['attr','Move sources'],['peers','Peers'],['story'],['cat'],['xo','Options'],['pos'],['news','Headlines']];
 // five colour groups for the labels (pills and section titles): the move · peers · price and calendar · options · headlines.
 // Only the labels take them; everything inside a section keeps its own colours
 const GRP={day:1,why:1,attr:1,peers:2,story:3,cat:3,xo:4,pos:4,news:5};
 const SID={'Why it moved':'why','Where the move came from':'attr','Through the day':'day','Peers':'peers','Options':'xo','Headlines':'news'};
 function gstrip(r){ const g=(r.x||{}).g||null;
   return `<nav class="xg-strip" aria-label="Sections"><div class="xg-pills">${NAVS.map(([k,n])=>{
     if(n) return `<button type="button" class="xg-pill s-nav" data-g="${k}" data-t="b" data-n="1" data-grp="${GRP[k]}" style="--gc:var(--g${GRP[k]})"><i></i><b>${n}</b></button>`;
     if(!g||!g[k]) return ''; const d=g[k], nm=GATES.find(x=>x[0]===k)[1];
     return `<button type="button" class="xg-pill s-${d.state||'calm'}" data-g="${k}" data-t="b" data-grp="${GRP[k]}" style="--gc:var(--g${GRP[k]})" title="${esc(d.lead||d.chip||d.text||'')}"><i></i><b>${nm}</b><em>${esc(d.word||'n/a')}</em></button>`; }).join('')}</div></nav>`; }
 const BULB='<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M9 18h6M10 21h4"/><path d="M12 3a6 6 0 0 0-3.6 10.8c.7.6 1.1 1.4 1.1 2.2h5c0-.8.4-1.6 1.1-2.2A6 6 0 0 0 12 3z"/></svg>';
 const TIPS={
  story:'Price action asks what price has already done. It compares today\u2019s close with the highest and lowest closes of the recent sessions: above the top is a breakout, below the bottom is a breakdown, in between is in range. It describes the past. The cards below ask what is still to come.',
  pos:'Positioning asks who is already leaning one way. For gold, copper, oil and the dollar it uses the weekly CFTC report of funds\u2019 net long or short bets, ranked against the last 3 years: the 90th percentile or higher is crowded long, the 10th or lower is crowded short. For stocks and ETFs it uses the options put/call ratio against its own history. Crowded positions can unwind quickly in either direction. This is context, not a signal.',
  cat:'Timeline asks what scheduled events could move price soon. It lists known dates (Fed meetings, US CPI, US jobs, ISM, China PMI) inside the next 28 days, or until your option expires if that is sooner. A move near an event may be about the event, not the chart.',
  opt:'Options pricing asks what the options market expects. Implied volatility is the yearly move that option prices assume. Realized volatility is how much price actually moved. The smile shows what puts and calls cost at each strike: puts costing more than calls is the usual pattern, because protection costs extra.'};
 const gcard=(g,k,title,inner)=>`<section class="xg-card s-${(g[k]||{}).state||'calm'}" id="xg-${k}"${GRP[k]?` style="--gc:var(--g${GRP[k]})"`:''} tabindex="-1" aria-labelledby="xg-${k}-h"><header class="xg-hd"><h3 class="xg-h" id="xg-${k}-h"><i></i>${title}</h3><span class="xg-r">${g.demo?'<span class="xg-ex">Example data</span>':''}<button type="button" class="xg-bulb" aria-label="What this shows" title="What this shows" aria-expanded="false" aria-controls="xg-${k}-tip">${BULB}</button></span></header><div class="xg-tip" id="xg-${k}-tip" hidden>${esc(TIPS[k]||'')}</div>${inner}</section>`;
 let gsN=0;
 function gstory(s){ if(!s.series||s.series.length<3) return '';
   // one clean line that turns green above the ceiling and red below the floor, so a break shows on the line itself;
   // the ceiling and floor are hairlines with their values beside them, and today's close is labelled in its colour
   const sm=innerWidth<560, W=sm?340:640,H=sm?170:190,l=2,rr=sm?96:104,t=10,b=22,p=s.series,n=p.length, lo0=Math.min(...p,s.lo), hi0=Math.max(...p,s.hi), c=p[n-1], rg=(hi0-lo0)||1;
   // only a little room above and below; a bit more on the side today broke out of, so the break is easy to see
   const hi=hi0+rg*(c>s.hi?.1:.04), lo=lo0-rg*(c<s.lo?.1:.04);
   const x=i=>l+i*(W-l-rr)/(n-1), y=v=>t+(hi-v)/(hi-lo)*(H-t-b), f=v=>v.toFixed(1), pf=v=>Math.abs(v)>=1000?Math.round(v).toLocaleString('en-US'):v.toFixed(2), id='gs'+(gsN++);
   const z=c>s.hi?'up':c<s.lo?'down':'mid', col=z==='up'?'var(--up)':z==='down'?'var(--down)':'var(--text)';
   const yh=(y(s.hi)/H).toFixed(4), yl=(y(s.lo)/H).toFixed(4), d=p.map((v,i)=>(i?'L':'M')+f(x(i))+' '+f(y(v))).join('');
   const labs=[{y:y(s.hi),t:'ceiling '+pf(s.hi)},{y:y(s.lo),t:'floor '+pf(s.lo)},{y:y(c),t:'today '+pf(c),b:1}].sort((a,z2)=>a.y-z2.y);
   for(let i=1;i<labs.length;i++) if(labs[i].y-labs[i-1].y<13) labs[i].y=labs[i-1].y+13;   // keep the right-hand labels apart
   return `<svg class="xg-band" viewBox="0 0 ${W} ${H}" role="img" aria-label="Closes over the last ${s.n} sessions: ceiling ${pf(s.hi)}, floor ${pf(s.lo)}, today ${pf(c)}">
    <defs><linearGradient id="${id}" gradientUnits="userSpaceOnUse" x1="0" y1="0" x2="0" y2="${H}">
      <stop offset="0" stop-color="var(--up)"/><stop offset="${yh}" stop-color="var(--up)"/><stop offset="${yh}" stop-color="var(--text)"/>
      <stop offset="${yl}" stop-color="var(--text)"/><stop offset="${yl}" stop-color="var(--down)"/><stop offset="1" stop-color="var(--down)"/></linearGradient>
     <linearGradient id="${id}a" gradientUnits="userSpaceOnUse" x1="0" y1="${f(y(Math.max(...p)))}" x2="0" y2="${H-b}"><stop offset="0" stop-color="var(--text)" stop-opacity=".12"/><stop offset="1" stop-color="var(--text)" stop-opacity="0"/></linearGradient></defs>
    <path d="${d} L${f(x(n-1))} ${H-b} L${f(x(0))} ${H-b}Z" fill="url(#${id}a)"/>
    <line x1="${l}" x2="${W-rr}" y1="${f(y(s.hi))}" y2="${f(y(s.hi))}" stroke="var(--up)" stroke-opacity=".5"/>
    <line x1="${l}" x2="${W-rr}" y1="${f(y(s.lo))}" y2="${f(y(s.lo))}" stroke="var(--down)" stroke-opacity=".5"/>
    <path d="${d}" fill="none" stroke="url(#${id})" stroke-width="2.4" stroke-linejoin="round" stroke-linecap="round"/>
    <circle cx="${f(x(n-1))}" cy="${f(y(c))}" r="5" fill="${col}" stroke="var(--panel2)" stroke-width="2"/>
    ${labs.map(o=>`<text class="${o.b?'xg-lb':'xg-ax'}" x="${W-rr+10}" y="${f(o.y+4)}"${o.b?` style="fill:${col}"`:''}>${o.t}</text>`).join('')}
    <text class="xg-ax" x="${l}" y="${H-4}">${s.n} sessions ago</text><text class="xg-ax" x="${W-rr}" y="${H-4}" text-anchor="end">today</text></svg>`; }
 // Positioning for options (stocks): today's puts per call as a big number beside the recent sessions as
 // neutral dots, the normal range shaded and only today's dot coloured (above / in / below the range).
 // The chart is drawn by drawPdots() once it is on screen, at its real width.
 function gposOpt(p){ const z=p.zone||'norm', h=(p.hist||[]).filter(v=>v!=null), word=p.word==='Building'?'Building a baseline':p.word;
   const data=esc(JSON.stringify({h,t:p.ratio,b:p.band||null,z}));
   return `<div class="xg-ps z-${z}"><div class="num"><div class="word">${esc(word)}</div><div class="big">${(+p.ratio).toFixed(2)}</div><div class="unit">puts traded per call today</div></div>
     ${h.length>=2?`<div class="viz"><svg class="xg-pdots" data-v="${data}" role="img" aria-label="Puts per call on the last ${h.length} sessions and today"></svg></div>`:''}</div>
     <p class="xg-note"><b>${esc(p.lead)}</b> ${esc(p.text)}</p>`; }
 function gpos(p){ if(p.kind==='na') return `<p class="xg-note">${esc(p.text)}</p>`;
   if(p.kind==='options') return gposOpt(p);
   const cot=p.kind==='cot', bar=p.pct==null?'':`<div class="xg-pbar"><div class="m" style="left:${Math.min(98,Math.max(2,p.pct))}%"><span>${ord(p.pct)}</span></div><span class="tk" style="left:0">${cot?'3-yr low':'Call-heavy'}</span><span class="tk mid">median</span><span class="tk" style="right:0">${cot?'3-yr high':'Put-heavy'}</span></div>`;
   return `${p.label?`<span class="xg-chip s-${p.state}">${esc(p.label)}</span>`:''}${bar}<p class="xg-note"><b>${esc(p.lead)}</b> ${esc(p.text)}</p>${cot?`<p class="xg-note xg-mut">From the CFTC Commitments of Traders report (${esc(p.market)}). Tuesday ${esc(fmtD(p.asof))} positions, published that Friday.</p>`:''}`; }
 // Timeline as a countdown: one row per event with a days-away badge, the event in plain words and its date,
 // led by how long the quiet stretch before the first event is
 const EVX={'US jobs':['US jobs report','Monthly hiring and unemployment numbers','amber'],'FOMC':['Fed rate decision (FOMC)','The Federal Reserve sets US interest rates','violet'],
   'US CPI':['US inflation (CPI)','How fast consumer prices are rising','amber'],'US ISM':['US factory survey (ISM)','Purchasing managers on US manufacturing activity','amber'],
   'China PMI':['China factory survey (PMI)','Purchasing managers on China’s manufacturing','amber'],'Earnings':['Earnings report','The company reports its quarterly results','teal']};
 const wdD=d=>new Date(d+'T12:00:00Z').toLocaleDateString('en-GB',{weekday:'short',day:'numeric',month:'short',timeZone:'UTC'});
 function gcat(c,o){ if(c.word==='n/a') return `<p class="xg-note">${esc(c.text)}</p>`;
   const it=c.items||[], inside=it.filter(e=>e.in), dte=o&&o.iv!=null&&o.dte?o.dte:null;
   const row=(n,sub,col,d,date,dim,exp)=>`<div class="xg-ev${dim?' dim':''}${exp?' exp':''}" style="--c:var(--${col})"><div class="cd" aria-label="${d} ${d===1?'day':'days'} away">${String(d).padStart(2,'0')}<small>d</small></div><div class="tx"><h4>${n}</h4><p>${sub}</p></div><div class="dt">${date}</div></div>`;
   let rows=it.map(e=>{ const x=EVX[e.n]||[e.n,'Scheduled event','amber']; return {d:e.d,h:row(esc(x[0])+(e.approx?' ≈':''),esc(x[1])+(e.in?'':' · after your options expire'),x[2],e.d,wdD(e.date),!e.in)}; });
   if(dte){ const ex=new Date(M.date+'T12:00:00Z'); ex.setUTCDate(ex.getUTCDate()+dte); const iso=ex.toISOString().slice(0,10);
     rows.push({d:dte,h:row('Your options expire',dte>(c.window||28)?'Just after the '+(c.window||28)+'-day window':'The options priced here run out','blue',dte,wdD(iso),false,true)}); }
   rows.sort((a,z)=>a.d-z.d);
   const first=inside[0], quiet=!first?`<div class="xg-quiet"><b>No scheduled events</b> in the next ${c.window||28} days, so moves are not about scheduled news.</div>`
     :first.d<=1?`<div class="xg-quiet warn"><b>An event is tomorrow</b>, so today’s move may already be positioning for it.</div>`
     :`<div class="xg-quiet"><b>${first.d-1} quiet day${first.d-1===1?'':'s'}</b> before the first event, so price moves until then are not about scheduled news.</div>`;
   return `${quiet}<div class="xg-evs">${rows.map(r=>r.h).join('')}</div>${c.has_approx?'<p class="xg-note xg-mut">≈ US ISM and China PMI dates follow a monthly rule and can shift by a day or two.</p>':''}`; }
 function gsmile(sm){ if(!sm||!sm.m||sm.m.length<5) return '';
   const W=340,H=204,l=14,rr=14,t=26,b=34, ms=sm.m, v=sm.iv, lo=Math.min(...v), hi=Math.max(...v), pd=(hi-lo)*.15||1;
   const x=m=>l+(m-ms[0])/(ms[ms.length-1]-ms[0])*(W-l-rr), y=q=>H-b-(q-(lo-pd))/(hi-lo+2*pd)*(H-t-b), f=q=>q.toFixed(1);
   const at=m=>{ for(let i=1;i<ms.length;i++) if(m<=ms[i]) return v[i-1]+(v[i]-v[i-1])*(m-ms[i-1])/(ms[i]-ms[i-1]); return v[v.length-1]; };
   const seg=(a,z)=>ms.map((m,i)=>[m,v[i]]).filter(([m])=>m>=a&&m<=z).map(([m,q],i)=>(i?'L':'M')+f(x(m))+' '+f(y(q))).join('');
   const mk=(m,lab,c)=>ms[0]<=m&&m<=ms[ms.length-1]?`<line x1="${f(x(m))}" x2="${f(x(m))}" y1="${f(y(at(m)))}" y2="${H-b}" stroke="var(--muted)" stroke-dasharray="3 3"/><circle cx="${f(x(m))}" cy="${f(y(at(m)))}" r="4.5" fill="${c}" stroke="var(--panel2)" stroke-width="2"/><text class="xg-lb" x="${f(x(m))}" y="${f(y(at(m))-10)}" text-anchor="middle">${lab} ${at(m).toFixed(1)}%</text>`:'';
   return `<svg viewBox="0 0 ${W} ${H}" role="img" aria-label="Implied volatility by strike, puts on the left and calls on the right">
    <line class="gl" x1="${l}" x2="${W-rr}" y1="${H-b}" y2="${H-b}"/>
    <path d="${seg(ms[0],100)}" fill="none" stroke="var(--muted)" stroke-width="2"/><path d="${seg(100,ms[ms.length-1])}" fill="none" stroke="var(--amber)" stroke-width="2"/>
    ${mk(95,'Put','var(--muted)')}${mk(105,'Call','var(--amber)')}
    <text class="xg-ax" x="${l}" y="${H-16}">Puts: price falls</text><text class="xg-ax" x="${W-rr}" y="${H-16}" text-anchor="end">Calls: price rises</text>
    <text class="xg-ax" x="${(l+W-rr)/2}" y="${H-3}" text-anchor="middle">Strike vs today's price (dots at 95% and 105%)</text></svg>`; }
 function gopt(o){ if(o.word==='n/a') return `<p class="xg-note">${esc(o.text)}</p>`;
   const mx=Math.max(o.iv,o.rv||0)*1.15, bar=(l,q,c)=>`<div class="xg-vb"><span>${l}</span><i style="--w:${(q/mx*100).toFixed(1)}%;--c:${c}"></i><span>${q}%</span></div>`;
   const sk=o.skew, skx=sk==null?'':`<div class="xg-sub">Calls vs puts</div><span class="xg-chip s-${o.skew_pct!=null&&(o.skew_pct>=80||o.skew_pct<=20)?'flag':'info'}">${sk>0?'Put':'Call'} skew +${Math.abs(sk).toFixed(1)} pts${o.skew_pct!=null?`, ${ord(o.skew_pct)} percentile of stored sessions`:''}</span>${gsmile(o.smile)}
     <p class="xg-note">${sk>0?'<b>Downside puts cost more than upside calls at the same distance.</b> This is the usual pattern for stocks: protection costs extra.':'<b>Upside calls cost more than downside puts at the same distance.</b> Traders are paying extra for a rise.'} The chip compares the 25-delta options; the dots mark strikes 5% either side of today&rsquo;s price.</p>`;
   return `<span class="xg-chip s-${o.state}">${esc(o.chip)}</span><div class="xg-sub">Priced for vs actually moved (yearly rate)</div>${bar('Priced for (implied vol)',o.iv,'var(--blue)')}${o.rv!=null?bar('Actually moved (realized)',o.rv,'var(--muted)'):''}
    <p class="xg-note"><b>Options price about ±${o.ivm}% by expiry, ${o.td} trading days away.</b> ${o.rvm!=null?`Over the last ${o.rv_n} sessions it moved about ±${o.rvm}% over the same span. `:''}Both are one-standard-deviation estimates.</p>${skx}
    ${o.proxy?`<p class="xg-note xg-mut">Options on ${esc(o.options_symbol||'a stand-in')} are used as a stand-in for this asset.</p>`:''}`; }
 const gc=(r,k)=>{ const g=(r.x||{}).g; if(!g||!g[k]) return ''; const t={story:['Price action'+(g.story.word&&g.story.word!=='n/a'?': '+g.story.word.toLowerCase():''),()=>`${g.story.series?gstory(g.story):''}<p class="xg-note"><b>${esc(g.story.lead||'')}</b> ${esc(g.story.text)}</p>`],
     pos:['Positioning',()=>gpos(g.pos)], cat:['Timeline',()=>gcat(g.cat,g.opt)], opt:['Options pricing',()=>gopt(g.opt)]}[k]; return gcard(g,k,t[0],t[1]()); };
 // Options in the Breakdown tab: mood on a five-step scale, the regime in words, then floor · today · ceiling
 const XMOODS=['Fearful','Cautious','Neutral','Optimistic','Greedy'];
 function xopt(o,r){ const mi=XMOODS.indexOf(o.mood), spot=o.spot??r.close, num=v=>v==null?'—':(+v).toLocaleString(undefined,{maximumFractionDigits:2}),
     dist=v=>v==null||!spot?'':((v>=spot?'+':'−')+Math.abs((v/spot-1)*100).toFixed(1)+'%');
   const mood=mi<0?'':`<div style="--mc:var(--m${mi})"><div class="xo-mood">${esc(o.mood)}</div><div class="xo-seg" role="img" aria-label="Options mood: ${esc(o.mood)}, on a scale from Fearful to Greedy">${XMOODS.map((m,i)=>`<div class="${i===mi?'on':''}"><i></i><span>${m}</span></div>`).join('')}</div></div>`;
   const pos=o.regime==='positive', reg=!o.regime||o.flip==null?'':`<div class="xo-reg${pos?'':' neg'}"><b>${pos?'Calm regime':'Jumpy regime'}</b><p>${pos?`Price is above the gamma flip at ${num(o.flip)}, so dealer hedging tends to lean against moves.`:`Price is below the gamma flip at ${num(o.flip)}, so dealer hedging tends to add to moves.`}</p></div>`;
   const tri=o.pw==null&&o.cw==null?'':`<div class="xo-tri"><div class="pw"><span>Put wall · floor</span><b>${num(o.pw)}</b><em>${dist(o.pw)}</em></div><div class="md"><span>Today</span><b>${num(spot)}</b><em>${o.exp==null?'':'±'+o.exp+'% expected'}</em></div><div class="cw"><span>Call wall · ceiling</span><b>${num(o.cw)}</b><em>${dist(o.cw)}</em></div></div>`;
   const sm=[o.iv==null?'':`<span>Implied vol <b>${o.iv}%</b></span>`,o.pc_oi==null?'':`<span>Puts per call, open positions <b>${o.pc_oi}</b></span>`].join('');
   return mood+reg+tri+(sm?`<div class="xo-sm">${sm}</div>`:''); }
 // neighbouring sections in the same colour group share one card, split inside by plain hairlines
 const grp=(g,...p)=>{ const h=p.filter(Boolean).join(''); return h?`<div class="xp-grp" style="--gc:var(--g${g})">${h}</div>`:''; };
 function body(r){ const x=r.x||{}, S=stats(r), o=x.opt, up=(r.mv??0)>=0;
   const sec=(h,inner,card)=>inner?`<section class="xp-sec${card||SID[h]?' xp-card':''}"${SID[h]?` id="xg-${SID[h]}" style="--gc:var(--g${GRP[SID[h]]})"`:''}><h3 class="xp-h">${SID[h]?'<i></i>':''}${h}</h3>${inner}</section>`:'';
   const st=(n,v,t)=>v==null?'':`<div class="xp-stat"><span>${n}${t?` · ${t}`:''}</span><b class="${cls(v)}">${sgn(v)}</b></div>`;
   const tags=[r.earn?'<span class="tag warn">earnings</span>':''].join('');
   const pd=x.prev?new Date(x.prev+'T12:00:00Z').toLocaleDateString(undefined,{day:'numeric',month:'short',timeZone:'UTC'}):'';
   return `<button class="xp-x" aria-label="Close">✕</button><div class="xp-in">
   <header class="xp-hd"><div><div class="xp-t">${esc(r.t)}</div><div class="xp-n">${esc(r.name)}</div></div>
    <div class="xp-mv"><b class="${up?'pos':'neg'}">${esc(r.move)}</b>${r.close==null?'':`<span>Close ${Number(r.close).toLocaleString(undefined,{maximumFractionDigits:2})}</span>`}${pd?`<span>vs ${esc(pd)} close</span>`:''}</div></header>
   <div class="xp-tabs" role="tablist" aria-label="${esc(r.t)} views"><i class="xp-ind" aria-hidden="true"></i>
    <button role="tab" id="xpt-b" aria-selected="true" aria-controls="xpp-b">Breakdown</button>
    <button role="tab" id="xpt-o" aria-selected="false" aria-controls="xpp-o"${r.page?'':' class="xpt-none"'}>Options</button></div>
   ${gstrip(r)}
   <div class="xp-tab" id="xpp-b" role="tabpanel" aria-labelledby="xpt-b">
   ${meter(r)}${tags?`<div class="tags">${tags}</div>`:''}
   ${grp(1,sec('Through the day',`${chart(r)}<div class="xp-stats">${S.local?`${st('Opening gap',S.open_gap_pct)}${st('Open to close',S.regular_move_from_open_pct)}${st('Day high',S.high_vs_prev_close_pct,S.high_et)}${st('Day low',S.low_vs_prev_close_pct,S.low_et)}`:`${st('Overnight',S.overnight_move_pct,S.on_thin?'thin trading':'')}${st('Pre-market',S.premarket_move_pct)}${st('Regular session',S.regular_move_from_open_pct)}${st('After-hours',S.afterhours_move_pct)}${st('Day high',S.high_vs_prev_close_pct,S.high_et)}${st('Day low',S.low_vs_prev_close_pct,S.low_et)}`}</div>`),
     sec('Why it moved',`<div class="xp-box">${r.full?fullWhy(r.full):`<p class="xp-why ${r.why?'':'pending'}">${r.why?esc(r.why):'No automatic split for this asset; the 9:45 digest in Claude explains it.'}</p>${r.auto?'<p class="xp-auto">Automatic, from the price split. The digest\'s full explanation replaces this soon after 9:45.</p>':''}`}</div>`),
     sec('Where the move came from',bars(x.attr)))}
   ${grp(2,sec('Peers',x.peers&&x.peers.length?`<div class="xp-chips">${x.peers.map(p=>`<span class="xp-chip">${esc(p.t)} <b class="${cls(p.m)}">${sgn(p.m)}</b></span>`).join('')}</div>`:'',1))}
   ${grp(3,gc(r,'story'),gc(r,'cat'))}
   ${grp(4,sec('Options',o?`${xopt(o,r)}${o.proxy||/SIMULATED/.test(o.src||'')?`<p class="xp-note">${esc(o.src||'')}${o.proxy?' · options from a proxy':''}</p>`:''}`:'',1),
     gc(r,'pos'))}
   ${grp(5,sec('Headlines',x.news&&x.news.length?`<ul class="xp-news">${x.news.map(n=>`<li class="xn"><button class="xn-h" aria-expanded="false"><span><span class="xn-m"><span class="xn-src">${esc(n.src||'News')}</span>${n.time?esc(newsTime(n.time)):''}${n.when?' · '+esc(n.when):''}</span><b>${esc(n.h)}</b></span><i aria-hidden="true">▾</i></button><div class="xn-b"><div><div class="xn-in">${n.s?`<p>${esc(n.s)}</p>`:`<p>No summary came with this story.</p>`}${n.w?`<div class="xn-why"><b>Why it might matter</b>${esc(n.w)}</div>`:''}${n.url?`<a class="xn-go" href="${esc(n.url)}" target="_blank" rel="noopener">Read full article${n.src?' on '+esc(n.src):''} ↗</a>`:''}</div></div></div></li>`).join('')}</ul><p class="xp-note">Leads from the news feeds (Finnhub, Google News), not confirmed causes.</p>`:'',1))}
   </div>
   ${r.page?`<div class="xp-tab" id="xpp-o" role="tabpanel" aria-labelledby="xpt-o" hidden>
     <iframe class="xp-frame" title="${esc(r.t)} options" loading="lazy"></iframe></div>`
     :`<div class="xp-tab" id="xpp-o" role="tabpanel" aria-labelledby="xpt-o" hidden><p class="xp-noopt">${esc(r.nopt||'No options page for this asset on this day.')}</p></div>`}</div>`; }
 function show(src,r){ if(open) return; SFX('open'); const de=document.documentElement;
   const scrim=document.createElement('div'); scrim.className='xp-scrim';
   const shell=document.createElement('div'); shell.className='xp-shell';
   const pane=document.createElement('div'); pane.className='xp'; pane.setAttribute('role','dialog'); pane.setAttribute('aria-modal','true'); pane.setAttribute('aria-label',r.t+' breakdown'); pane.tabIndex=-1;
   pane.innerHTML=body(r); document.body.append(scrim,shell,pane); de.classList.add('xp-open');
   const a=src.getBoundingClientRect(), b=pane.getBoundingClientRect(), box=q=>({left:q.left+'px',top:q.top+'px',width:q.width+'px',height:q.height+'px'});
   Object.assign(shell.style,box(b)); open={src,scrim,shell,pane};
   // when the through-the-day line is half uncovered (420 ms delay + half of its 1100 ms wipe); later animations wait for it
   const lineHalf=pane.querySelector('.xp-line')?performance.now()+420+550:0;
   const kids=[...pane.querySelector('.xp-in').children];
   if(!RM){ src.style.visibility='hidden'; requestAnimationFrame(()=>scrim.classList.add('on'));
     shell.animate([{...box(a),borderRadius:getComputedStyle(src).borderRadius||'14px'},{...box(b),borderRadius:XR()}],{duration:520,easing:EASE});
     kids.forEach((k,i)=>k.animate([{opacity:0,translate:'0 10px'},{opacity:1,translate:'0 0'}],{duration:420,delay:220+i*45,easing:EASE,fill:'backwards'}));
     // the line (and the shading under it) is uncovered left to right, from the start of the day to its end. A wipe
     // rather than a dash-drawn line: the chart stretches to fit, which makes dash lengths unreliable (extra stray segments)
     const ln=pane.querySelector('.xp-line'), ar=ln&&ln.previousElementSibling;
     if(ln){ [ln,ar&&ar.tagName==='polygon'?ar:null].filter(Boolean).forEach(el=>{ try{ el.animate([{clipPath:'inset(-6px 100% -6px -6px)'},{clipPath:'inset(-6px -6px -6px -6px)'}],{duration:1100,delay:420,easing:'cubic-bezier(.45,0,.25,1)',fill:'backwards'}); }catch(e){} }); } }
   else scrim.classList.add('on');
   scrim.onclick=close; pane.querySelector('.xp-x').onclick=close;
   // Breakdown / Options switch; the options page loads the first time its tab is opened
   const inner=pane.querySelector('.xp-in'), frame=pane.querySelector('.xp-frame');
   // scroll rail: a short rail centred on the panel's edge; the dot shows how far down you are. Visible only while scrolling
   const sb=document.createElement('div'); sb.className='xp-sb'; sb.setAttribute('aria-hidden','true'); sb.innerHTML='<i></i>'; pane.appendChild(sb); let sbT=0;
   const dot=sb.firstChild;
   inner.addEventListener('scroll',()=>{ const max=inner.scrollHeight-inner.clientHeight; if(max<2) return;
     sb.style.transform='translateY('+(inner.offsetTop+(inner.clientHeight-sb.offsetHeight)/2).toFixed(1)+'px)';
     dot.style.transform='translateY('+((sb.offsetHeight-dot.offsetHeight)*inner.scrollTop/max).toFixed(1)+'px)';
     sb.classList.add('on'); clearTimeout(sbT); sbT=setTimeout(()=>sb.classList.remove('on'),700); },{passive:true});
   // the background card follows the panel: the Options tab gets a wider panel on large screens
   const bx=q=>({left:q.left+'px',top:q.top+'px',width:q.width+'px',height:q.height+'px'});
   // the Breakdown/Options switch sits midway between the name above it and the pills below it, but always below the move,
   // close and 'vs … close' lines on the right, so scrolling it to the top edge leaves none of them peeking in above it
   const fitTabs=()=>{ const tb=pane.querySelector('.xp-tabs'), nm=pane.querySelector('.xp-n'), mv=pane.querySelector('.xp-mv'), pl=pane.querySelector('.xg-pills'); if(!tb||!nm) return;
     tb.style.marginTop=''; const t=tb.getBoundingClientRect(), n=nm.getBoundingClientRect(), m=mv&&mv.getBoundingClientRect();
     const below=pl?pl.getBoundingClientRect().top-t.bottom:10, room=!m;
     const lift=Math.min((t.top-n.bottom)-below, room?1e9:t.top-(m.bottom+8)); if(lift>0) tb.style.marginTop=(parseFloat(getComputedStyle(tb).marginTop)-lift)+'px'; };
   fitTabs();
   requestAnimationFrame(()=>{ fitTabs(); place(); requestAnimationFrame(()=>ind&&ind.classList.add('go')); }); addEventListener('resize',()=>{ fitTabs(); place(); });
   const syncShell=anim=>{ if(!open||open.closing) return; const a=shell.getBoundingClientRect(), b=pane.getBoundingClientRect();
     if(Math.abs(a.width-b.width)<1&&Math.abs(a.height-b.height)<1&&Math.abs(a.left-b.left)<1&&Math.abs(a.top-b.top)<1) return;
     Object.assign(shell.style,bx(b));
     if(anim&&!RM){ shell.animate([bx(a),bx(b)],{duration:380,easing:EASE});
       // keep the content hidden while the card resizes around it, then fade it in
       if(Math.abs(a.width-b.width)>=1||Math.abs(a.height-b.height)>=1) pane.animate([{opacity:0},{opacity:0,offset:0.68},{opacity:1}],{duration:560,easing:'ease-out'}); } };
   let onTab=null;
   const ind=pane.querySelector('.xp-ind');
   const place=()=>{ const sel=pane.querySelector('.xp-tabs [aria-selected="true"]'); if(!sel||!ind) return; const L=sel.offsetLeft, R=sel.parentElement.clientWidth-L-sel.offsetWidth; ind.classList.toggle('fwd',L>(+ind.dataset.l||0)); ind.classList.toggle('back',L<(+ind.dataset.l||0)); ind.dataset.l=L; ind.style.left=L+'px'; ind.style.right=R+'px'; };
   pane.querySelectorAll('svg.xg-pdots').forEach(drawPdots);
   // Timeline: the first time the card comes into view, each row slides in from below (one after another)
   // and its day count climbs from 00 to its value as it arrives
   const tlv=pane.querySelector('#xg-cat .xg-evs'), tsc=pane.querySelector('.xp-in');
   if(tlv&&tsc&&!RM&&'IntersectionObserver' in window&&'animate' in Element.prototype){ tlv.classList.add('wait');
     const io=new IntersectionObserver(es=>{ if(!es.some(e=>e.isIntersecting)) return; io.disconnect(); tlv.classList.remove('wait');
       [...tlv.querySelectorAll('.xg-ev')].forEach((r,i)=>{ const delay=i*120;
         r.animate([{opacity:0,transform:'translateY(12px)'},{transform:'none'}],{duration:520,delay,easing:'cubic-bezier(.2,.8,.2,1)',fill:'backwards'});
         const tn=r.querySelector('.cd').firstChild, v=parseInt(tn.nodeValue,10); if(!(v>0)) return;
         const t0=performance.now()+delay+80; tn.nodeValue='00';
         const step=now=>{ const t=Math.min(1,Math.max(0,(now-t0)/700)); tn.nodeValue=String(Math.round(v*(1-Math.pow(1-t,3)))).padStart(2,'0'); if(t<1) requestAnimationFrame(step); };
         requestAnimationFrame(step); }); },{root:tsc,threshold:.3});
     io.observe(tlv); }
   // Positioning: the first time it comes into view, a neutral dot appears in the middle of the normal range at
   // today's spot (the right-hand end), flies straight up or down to today's reading, takes on its colour, and "today" slides in beside it
   const pv=pane.querySelector('.xg-ps svg');
   if(pv&&tsc&&!RM&&'IntersectionObserver' in window){ pv.classList.add('wait');
     const io3=new IntersectionObserver(es=>{ if(!es.some(e=>e.isIntersecting)) return; io3.disconnect();
       setTimeout(()=>{ const c=pv.querySelector('.pd-t'), l=pv.querySelector('.pd-l'); if(!c){ pv.classList.remove('wait'); return; }
         const fx=+c.getAttribute('cx'), fy=+c.getAttribute('cy'), col=c.getAttribute('fill'), sx=fx, sy=+pv.dataset.my;   // straight up or down from the middle of the range, at today's spot
         c.style.transition='none'; c.setAttribute('fill','var(--muted)'); c.setAttribute('cx',sx); c.setAttribute('cy',sy); c.style.transformBox='fill-box'; c.style.transformOrigin='center';
         l.style.opacity='0'; pv.classList.remove('wait');
         c.animate([{opacity:0,transform:'scale(.3)'},{opacity:1,transform:'none'}],{duration:260,easing:'cubic-bezier(.3,1.4,.5,1)'});
         const t0=performance.now()+420, D=760, io=t=>t<.5?4*t*t*t:1-Math.pow(-2*t+2,3)/2;
         const fly=now=>{ if(!c.isConnected) return; const t=Math.min(1,Math.max(0,(now-t0)/D)), e=io(t);
           c.setAttribute('cx',(sx+(fx-sx)*e).toFixed(1)); c.setAttribute('cy',(sy+(fy-sy)*e).toFixed(1));
           if(t<1){ requestAnimationFrame(fly); return; }
           c.style.transition=''; c.setAttribute('fill',col); c.animate([{transform:'none'},{transform:'scale(1.3)'},{transform:'none'}],{duration:340,easing:'ease-out'});
           l.style.opacity=''; l.style.transformBox='fill-box';
           l.animate([{opacity:0,transform:'translateX(8px)'},{opacity:1,transform:'none'}],{duration:380,delay:160,easing:'cubic-bezier(.2,.8,.2,1)',fill:'backwards'}); };
         requestAnimationFrame(fly); },200); },{root:tsc,threshold:.5});
     io3.observe(pv); }
   // Options mood: the first time it comes into view, all five segments sit grey with no word; the reading's
   // segment flickers on like a neon tube with a brief glow, then the word types out while the label under
   // the segment lights up (the label does not flicker)
   const xm=pane.querySelector('#xg-xo .xo-mood'), xon=pane.querySelector('#xg-xo .xo-seg div.on');
   if(xm&&xon&&tsc&&!RM&&'IntersectionObserver' in window){ const box=xm.parentNode, word=xm.textContent; box.classList.add('xo-pre');
     const io2=new IntersectionObserver(es=>{ if(!es.some(e=>e.isIntersecting)) return; io2.disconnect();
       setTimeout(()=>{ [[0,1],[60,0],[150,1],[190,0],[260,1],[300,0],[340,1]].forEach(([t,v])=>setTimeout(()=>xon.classList.toggle('lit',!!v),t));
         xon.classList.add('glow'); setTimeout(()=>xon.classList.remove('glow'),700);
         const T=480, per=45, L=[...word].map(ch=>{ const x=document.createElement('span'); x.className='xo-ty'; x.textContent=ch; return x; });
         setTimeout(()=>{ xm.textContent=''; L.forEach(x=>xm.append(x)); box.classList.add('typing'); xon.style.setProperty('--lt',(L.length*per+150)+'ms'); xon.classList.add('lab');
           L.forEach((x,i)=>setTimeout(()=>x.classList.add('on'),i*per)); },T);
         setTimeout(()=>{ box.classList.remove('xo-pre','typing'); xon.classList.remove('lit','lab'); xm.textContent=word; },T+L.length*per+400); },250); },{root:tsc,threshold:.4});
     io2.observe(xm.closest('.xp-sec')||xm); }
   // where the move came from: the first time the bars come into view (and not before the through-the-day line
   // is half drawn), each grows out of the centre line from empty to its length, one after the other
   const ab=pane.querySelector('.xp-bars');
   if(ab&&tsc&&!RM&&'IntersectionObserver' in window){ const bi=[...ab.querySelectorAll('.xp-bar i')]; bi.forEach(i=>i.dataset.w=i.style.width); bi.forEach(i=>i.style.width='0%');
     const io5=new IntersectionObserver(es=>{ if(!es.some(e=>e.isIntersecting)) return; io5.disconnect();
       const d0=Math.max(150,lineHalf-performance.now()); bi.forEach((i,k)=>{ const w=i.dataset.w; i.style.width=w; i.animate([{width:'0%'},{width:w}],{duration:900,delay:d0+k*140,easing:EASE,fill:'backwards'}); }); },{root:tsc,threshold:.3});
     io5.observe(ab); }
   // headlines: the first time the list comes into view, each headline types itself out
   // (one letter a frame), each starting a moment after the one above; its source line fades in with it
   const nl=pane.querySelector('.xp-news');
   if(nl&&tsc&&!RM&&'IntersectionObserver' in window){ nl.classList.add('wait');
     const io4=new IntersectionObserver(es=>{ if(!es.some(e=>e.isIntersecting)) return; io4.disconnect();
       const items=[...nl.querySelectorAll('.xn')].map(li=>{ const b=li.querySelector('.xn-h b'), t=b.textContent;
         b.textContent=''; const L=[...t].map(ch=>{ const x=document.createElement('span'); x.className='xn-ty'; x.textContent=ch; b.append(x); return x; }); return {li,b,t,L}; });
       nl.classList.remove('wait');
       items.forEach(({li,b,t,L},i)=>{ const meta=[li.querySelector('.xn-m'),li.querySelector('.xn-h>i')].filter(Boolean);
         meta.forEach(m=>m.animate([{opacity:0},{opacity:1}],{duration:300,delay:i*260,fill:'backwards'}));
         setTimeout(()=>{ let j=0; const go=()=>{ L[j++].classList.add('on'); if(j<L.length) requestAnimationFrame(go); else b.textContent=t; }; go(); },i*260); }); },{root:tsc,threshold:.2});
     io4.observe(nl); }
   // headlines: one story card open at a time
   pane.querySelectorAll('.xn-h').forEach(b=>b.onclick=()=>{ const li=b.parentElement, open=!li.classList.contains('open');
     pane.querySelectorAll('.xn.open').forEach(x=>{ x.classList.remove('open'); x.firstElementChild.setAttribute('aria-expanded','false'); });
     if(open){ li.classList.add('open'); b.setAttribute('aria-expanded','true'); } SFX(open?'section':'sectionClose'); });
   const tab=k=>{ pane.querySelectorAll('.xp-tabs button').forEach(b=>b.setAttribute('aria-selected',b.id==='xpt-'+k)); place();
     pane.classList.toggle('wide',k==='o'&&!!r.page);
     pane.querySelectorAll('.xp-tab').forEach(t=>t.hidden=t.id!=='xpp-'+k);
     // start loading only once the card has finished resizing: the options page's charts would otherwise stall the resize
     if(k==='o'&&frame&&!frame.dataset.go){ frame.dataset.go=1; setTimeout(()=>{ const th=document.documentElement.getAttribute('data-theme'); const g3=((r.x||{}).g||{}), o3=g3.opt, s3=o3&&o3.word!=='n/a'&&o3.iv!=null?encodeURIComponent(o3.word)+(g3.demo?'&ex3':''):'-'; frame.src=r.page+(r.page.includes('?')?'&':'?')+'embed'+(th==='light'||th==='dark'?'&theme='+th:'')+'&s3='+s3; },0); }
     inner.scrollTop=0; syncShell(true); if(onTab) onTab(); };
   pane.querySelectorAll('.xp-tabs button').forEach(b=>b.onclick=()=>{ if(b.id==='xpt-o'||b.getAttribute('aria-selected')!=='true') SFX('tab'); tab(b.id.slice(4)); });
   // a slow eased glide (0.7 s) instead of the browser's quick smooth scroll; a wheel or touch takes over
   let gl=0; const stopGlide=()=>{ cancelAnimationFrame(gl); gl=0; };
   ['wheel','touchstart'].forEach(ev=>inner.addEventListener(ev,stopGlide,{passive:true}));
   const glide=to=>{ stopGlide(); const from=inner.scrollTop, d=to-from; if(Math.abs(d)<1) return; if(RM){ inner.scrollTop=to; return; }
     const dur=Math.min(900,Math.max(450,Math.abs(d)*0.6)), t0=performance.now(), ease=k=>k<.5?4*k*k*k:1-Math.pow(-2*k+2,3)/2;
     const step=now=>{ const k=Math.max(0,Math.min(1,(now-t0)/dur)); inner.scrollTop=from+d*ease(k); gl=k<1?requestAnimationFrame(step):0; };
     gl=requestAnimationFrame(step); };
   // four gates: a pinned strip of pills. A click glides to that card (switching tab first if needed);
   // while you scroll, the pill for the card on screen lights up.
   // lightbulbs open as on the options pages: the bulb flickers on with a warm glow while its explanation
   // eases open and fades in through a brief amber wash; closing eases it shut. Reduced motion: instant
   pane.querySelectorAll('.xg-bulb').forEach(bt=>bt.onclick=()=>{ const tip=pane.querySelector('#'+bt.getAttribute('aria-controls')), on=bt.getAttribute('aria-expanded')!=='true';
     if(RM||!('animate' in Element.prototype)){ bt.setAttribute('aria-expanded',String(on)); tip.hidden=!on; return; }
     if(tip.dataset.busy) return; tip.dataset.busy='1'; bt.setAttribute('aria-expanded',String(on));
     const E='cubic-bezier(.3,.7,.2,1)', EI='cubic-bezier(.5,0,.75,0)', AM='rgba(217,162,27,', done=()=>{ tip.style.overflow=''; tip.getAnimations().forEach(x=>x.cancel()); delete tip.dataset.busy; };
     const shut={height:'0px',paddingTop:'0px',paddingBottom:'0px',borderTopWidth:'0px',borderBottomWidth:'0px',marginTop:'-10px'};
     if(on){ tip.hidden=false; const cs=getComputedStyle(tip), full={height:tip.offsetHeight+'px',paddingTop:cs.paddingTop,paddingBottom:cs.paddingBottom,borderTopWidth:cs.borderTopWidth,borderBottomWidth:cs.borderBottomWidth,marginTop:'0px'};
       tip.style.overflow='hidden';
       bt.animate([{color:'var(--muted)'},{color:'#d9a21b',offset:.15},{color:'var(--muted)',offset:.3},{color:'#d9a21b',offset:.45},{color:'#d9a21b'}],{duration:420});
       bt.animate([{boxShadow:'0 0 0 0 '+AM+'0)'},{boxShadow:'0 0 18px 4px '+AM+'.45)',offset:.5},{boxShadow:'0 0 0 0 '+AM+'0)'}],{duration:900});
       tip.animate([{opacity:0,background:AM+'.22)',borderColor:'#d9a21b'},{opacity:1,background:AM+'.16)',borderColor:'#d9a21b',offset:.35},{opacity:1}],{duration:1100,delay:180,easing:'ease-out',fill:'backwards'});
       tip.animate([shut,full],{duration:420,easing:E}).finished.then(()=>{ tip.style.overflow=''; tip.getAnimations().forEach(x=>{ if(x.playState==='finished') x.cancel(); }); delete tip.dataset.busy; },done); }
     else { const cs=getComputedStyle(tip), full={height:tip.offsetHeight+'px',paddingTop:cs.paddingTop,paddingBottom:cs.paddingBottom,borderTopWidth:cs.borderTopWidth,borderBottomWidth:cs.borderBottomWidth,marginTop:'0px'};
       tip.style.overflow='hidden'; tip.animate([{opacity:1},{opacity:0}],{duration:200,fill:'forwards'});
       const fin=()=>{ tip.hidden=true; done(); };
       tip.animate([full,shut],{duration:320,easing:EI,fill:'forwards'}).finished.then(fin,fin); } });
   pane.querySelectorAll('.xg-pill').forEach(b=>{ if(!pane.querySelector('#xg-'+b.dataset.g)) b.remove(); });
   const gp=[...pane.querySelectorAll('.xg-pill')];
   if(gp.length){ let lock=0; const strip=pane.querySelector('.xg-strip'), row=pane.querySelector('.xg-pills');
     // the current pill is kept in view when the pills run in one swipeable row (phones)
     const reveal=b=>{ if(!b||row.scrollWidth<=row.clientWidth+2) return; const l=b.offsetLeft-row.offsetLeft, r2=l+b.offsetWidth;
       if(l<row.scrollLeft+8) row.scrollTo({left:Math.max(0,l-16),behavior:RM?'auto':'smooth'}); else if(r2>row.scrollLeft+row.clientWidth-64) row.scrollTo({left:r2-row.clientWidth+72,behavior:RM?'auto':'smooth'}); };
     // the pill of the section you're in is current; every pill in its colour group lights up with it
     const mark=id=>{ const me=gp.find(b=>b.dataset.g===id), grp=me&&me.dataset.grp;
       gp.forEach(b=>{ if(b===me){ if(b.getAttribute('aria-current')!=='true') reveal(b); b.setAttribute('aria-current','true'); } else b.removeAttribute('aria-current');
         b.classList.toggle('lit',!!grp&&b.dataset.grp===grp); }); };
     const curTab=()=>pane.querySelector('.xp-tabs [aria-selected="true"]').id.slice(4);
     const jump=b=>{ const el=b.dataset.g==='opt'?frame:pane.querySelector('#xg-'+b.dataset.g); if(!el||b.disabled) return;
       const go=()=>{ if(b.dataset.g==='opt'&&frame.contentWindow) frame.contentWindow.postMessage({type:'pt-open',id:'st-pricing'},'*'); setTimeout(()=>{ const top=el.getBoundingClientRect().top-inner.getBoundingClientRect().top+inner.scrollTop+(b.dataset.g==='opt'&&optY>0?optY:0)-strip.offsetHeight-28;
         glide(Math.max(0,Math.min(top,inner.scrollHeight-inner.clientHeight)));
         if(b.dataset.g!=='opt'){ el.classList.add('flash'); setTimeout(()=>el.classList.remove('flash'),1400); } },b.dataset.g==='opt'?200:0); };
       mark(b.dataset.g); lock=performance.now()+1500;
       if(curTab()!==b.dataset.t){ SFX('tab'); tab(b.dataset.t); setTimeout(go,RM?0:620); } else go(); };
     gp.forEach(b=>b.onclick=()=>jump(b));
     const spy=()=>{ if(performance.now()<lock) return; if(curTab()==='o'){ mark('opt'); return; }
       // a section is current once its title passes a reading line just under the pills. Near the bottom the last
       // sections can't scroll that high, so the line slides down (to half the panel at the very end): each short
       // section near the end still gets its turn, and Headlines lights up only once you're well into it
       const H=inner.clientHeight, rem=Math.max(0,inner.scrollHeight-H-inner.scrollTop);
       const line=inner.getBoundingClientRect().top+strip.offsetHeight+30+Math.max(0,H*0.5-rem); let cur=null;
       gp.forEach(b=>{ const e=pane.querySelector('#xg-'+b.dataset.g); if(e&&e.getBoundingClientRect().top<=line) cur=b.dataset.g; });
       if(rem<3) cur=gp[gp.length-1].dataset.g;   // at the very end, the last section
       mark(cur); };
     inner.addEventListener('scroll',spy,{passive:true});
     onTab=()=>{ lock=0; if(curTab()==='o') mark('opt'); else mark(null); }; }
   let optY=-1;
   if(frame) open.onmsg=e=>{ if(e.source===frame.contentWindow&&e.data&&e.data.type==='pt-sfx'){ SFX(e.data.k); return; }
     if(e.source===frame.contentWindow&&e.data&&e.data.type==='pt-need-gates'){ const gg=(r.x||{}).g||{}; frame.contentWindow.postMessage({type:'pt-gates',opt:gg.opt||null,demo:!!gg.demo},'*'); return; }
     if(e.source===frame.contentWindow&&e.data&&e.data.type==='pt-anchors'){ optY=+e.data.opt; return; }
     if(e.source===frame.contentWindow&&e.data&&e.data.type==='pt-center'){ const y=+e.data.y, h=+e.data.h; setTimeout(()=>{
       // a section was closed: back to the very top of the panel (name, price, switch and every section below)
       if(e.data.close){ inner.style.paddingBottom=''; glide(0); return; }
       const st=pane.querySelector('.xg-strip'), sh=st?st.offsetHeight:0, ft=frame.getBoundingClientRect().top-inner.getBoundingClientRect().top+inner.scrollTop;
       const avail=inner.clientHeight-sh, tb=pane.querySelector('.xp-tabs'), tabsEnd=tb?tb.getBoundingClientRect().bottom-inner.getBoundingClientRect().top+inner.scrollTop:0;
       // centred, but never so high that the Breakdown/Options switch peeks out above the pills
       const top=Math.max(tabsEnd+1, ft+y-sh-(h<avail-24?(avail-h)/2:12));
       if(frame.offsetHeight<(+e.data.doc||0)) frame.style.height=e.data.doc+'px';
       // a section that is still closing will shrink the frame: aim for the panel's final height
       const shrink=Math.max(0,frame.offsetHeight-Math.max(200,+e.data.doc||frame.offsetHeight));
       inner.style.paddingBottom=''; const pb=parseFloat(getComputedStyle(inner).paddingBottom)||0, over=top-(inner.scrollHeight-shrink-inner.clientHeight);
       if(over>0) inner.style.paddingBottom=(pb+over)+'px';
       glide(Math.max(0,Math.min(top,inner.scrollHeight-inner.clientHeight))); },60); return; }
     // an options section was opened: scroll the panel so it sits in the middle, or, if it is taller
     // than the panel, so its header sits near the top (wait a frame for the new frame height)
     if(e.source===frame.contentWindow&&e.data&&e.data.type==='pt-focus'){ const d=e.data;
       requestAnimationFrame(()=>{ const fr=frame.getBoundingClientRect(), ir=inner.getBoundingClientRect(), vh=inner.clientHeight, pad=12;
         const top=fr.top-ir.top+inner.scrollTop+(+d.top||0), h=+d.h||0;
         let t=h<=vh-2*pad ? top-(vh-h)/2 : top-pad; t=Math.max(0,Math.min(t,inner.scrollHeight-vh));
         glide(t); }); return; }
     if(e.source===frame.contentWindow&&e.data&&e.data.type==='pt-anchor'){ stopGlide(); inner.scrollTop+=(+e.data.dy||0); return; }
     if(e.source===frame.contentWindow&&e.data&&e.data.type==='pt-embed-height'){ frame.style.height=Math.max(200,+e.data.h||0)+'px'; requestAnimationFrame(()=>syncShell(false)); } };
   if(open.onmsg) addEventListener('message',open.onmsg);
   window.__ptAnchor=dy=>{ if(!open||open.closing) return; stopGlide(); inner.scrollTop+=(+dy||0); };

   pane.focus({preventScroll:true}); }
 function close(){ if(!open||open.closing) return; SFX('close'); const o=open; o.closing=true; const de=document.documentElement;
   if(o.onmsg) removeEventListener('message',o.onmsg);
   window.__ptAnchor=null;
   const done=()=>{ o.scrim.remove(); o.shell.remove(); o.pane.remove(); o.src.style.visibility=''; de.classList.remove('xp-open'); open=null; try{ o.src.focus({preventScroll:true}); }catch(e){} };
   if(RM){ done(); return; }
   const a=o.src.getBoundingClientRect(), b=o.shell.getBoundingClientRect(), box=q=>({left:q.left+'px',top:q.top+'px',width:q.width+'px',height:q.height+'px'});
   // crossfade: the box shrinks to the card, and over its last third the real card fades in underneath as the box fades out
   o.pane.animate([{opacity:1},{opacity:0}],{duration:180,easing:'ease-out',fill:'forwards'}); o.scrim.classList.remove('on');
   const rad=getComputedStyle(o.src).borderRadius||'14px';
   o.shell.animate([{...box(b),borderRadius:XR(),opacity:1,offset:0},{...box(a),borderRadius:rad,opacity:1,offset:.62},{...box(a),borderRadius:rad,opacity:0,offset:1}],{duration:620,easing:'cubic-bezier(.4,0,.2,1)',fill:'forwards'}).onfinish=done;
   o.src.style.visibility=''; o.src.animate([{opacity:0},{opacity:1}],{duration:300,delay:300,easing:'ease-out',fill:'backwards'}); }
 document.addEventListener('keydown',e=>{ if(e.key==='Escape'&&open){ e.stopPropagation(); close(); } },true);
 document.querySelectorAll('[data-x]').forEach(el=>{ const r=byT[el.dataset.x]; if(!r) return;
   if(el.tagName!=='A'){ el.tabIndex=0; el.setAttribute('role','button'); }
   el.setAttribute('aria-haspopup','dialog');
   el.addEventListener('click',e=>{ if(e.metaKey||e.ctrlKey||e.shiftKey||e.button===1) return; e.preventDefault(); show(el,r); });
   el.addEventListener('keydown',e=>{ if(el.tagName!=='A'&&(e.key==='Enter'||e.key===' ')){ e.preventDefault(); show(el,r); } }); });
})();
// ---------------- entrance ----------------
// When the page is ready the date's words rise into place first, then everything else
// fades and rises once, in page order, 90 ms apart; anything further down does the same
// as it scrolls into view. Only opacity and the separate `translate` property move, so
// nothing fights the navbar's or the timeline's own transforms. Reduced motion: no motion.
(function(){ const de=document.documentElement; if(!de.classList.contains('rv')) return;
 const EASE='cubic-bezier(.2,.7,.2,1)', STAGGER=90;
 const rise=(el,delay,dist,dur)=>{ try{ el.animate([{opacity:0,translate:`0 ${dist}`},{opacity:1,translate:'0 0'}],{duration:dur,delay,easing:EASE,fill:'backwards'}); }catch(e){} };
 const show=(el,delay)=>{ el.classList.add('rv-done');
   if(el.dataset.rv==='fade'){ try{ el.animate([{opacity:0},{opacity:1}],{duration:520,delay,easing:EASE,fill:'backwards'}); }catch(e){} }
   else rise(el,delay,'16px',720); };
 // the date: split into words, each rising a beat after the last
 function headline(){ const h=document.getElementById('h1'); if(!h) return 0; let n=0;
   h.querySelectorAll('.dl,.ds').forEach(part=>{ if(getComputedStyle(part).display==='none') return;
     const ws=part.textContent.split(' '); part.textContent='';
     ws.forEach((w,i)=>{ if(i) part.append(' '); const s=document.createElement('span'); s.className='w'; s.textContent=w; part.append(s); rise(s,n++*70,'0.45em',620); }); });
   h.classList.add('rv-done'); return n; }
 let started=false;
 function start(){ if(started) return; started=true;
   const words=headline(); let base=Math.min(320,120+words*45);   // the rest follows the headline
   const order=(a,b)=>a.compareDocumentPosition(b)&Node.DOCUMENT_POSITION_FOLLOWING?-1:1;
   const io=new IntersectionObserver(entries=>{
     let i=0;   // the top bar's controls fade in together; everything else takes its turn
     entries.filter(e=>e.isIntersecting).map(e=>e.target).sort(order).forEach(el=>{ io.unobserve(el); show(el,el.dataset.rv==='fade'?base:base+(i++)*STAGGER); });
     base=0; },{rootMargin:'0px 0px -6% 0px',threshold:0.12});
   document.querySelectorAll('[data-rv]:not(.rv-done)').forEach(el=>io.observe(el)); }
 const gated=()=>de.classList.contains('pt-gate');
 const begin=()=>{ if(gated()) addEventListener('pt:go',start,{once:true}); else start(); };
 if(!de.classList.contains('is-loading')) begin(); else addEventListener('pt:ready',begin,{once:true});
 // never leave anything invisible if the ready signal is lost
 setTimeout(()=>{ if(!started&&!gated()){ document.getElementById('h1').classList.add('rv-done'); document.querySelectorAll('[data-rv]').forEach(e=>e.classList.add('rv-done')); } },10000);
})();
// hide the navbar once the heatmap's bottom edge passes under it; show it again above that line
(function(){ const bar=document.querySelector('.fnb_wrap'), hm=document.getElementById('hm'); if(!bar||!hm) return;
  let ticking=false;
  const check=()=>{ ticking=false; const navBottom=bar.querySelector('.fnb_nav').getBoundingClientRect().height*0.9;
    const past=hm.getBoundingClientRect().bottom < navBottom;
    bar.classList.toggle('is-hidden', past && !side.classList.contains('open')); };
  window.addEventListener('scroll',()=>{ if(!ticking){ ticking=true; requestAnimationFrame(check); } },{passive:true});
  window.addEventListener('resize',check); check(); })();
</script>
<script>__FNB_JS__</script>
<script>__PRL_JS__</script>
<script>__DS_JS__</script>
<script>
// decode each step's moves when the rail's bead reaches it
document.addEventListener('prl:reached', e=>{ const st=e.target;
  const g=st.querySelector('[data-anm-dual-scramble-group]');
  if(g){ if(g.scrambleTrigger) g.scrambleTrigger(); return; }
  st.querySelectorAll('[data-anm-dual-scramble]').forEach(el=>{ if(el.scrambleTrigger) el.scrambleTrigger(); }); });
</script>
<script>
// ---------------- background: ASCII wake ----------------
// A sparse, faint scatter of characters sits behind the page. The pointer warms the cells
// it passes; a fast pass leaves a thin trail that fades quickly, a slow pass a thick one
// that lingers. Reduced motion: the still scatter only.
(function(){
 const RAMP=" .:-=+*#%@", CELL=12, canvas=document.getElementById('wake'); if(!canvas) return; const ctx=canvas.getContext('2d'); if(!ctx) return;
 const reduced=matchMedia('(prefers-reduced-motion: reduce)').matches, mono='ui-monospace, SFMono-Regular, Menlo, monospace';
 let fg=getComputedStyle(canvas).color, cols=0, rows=0, heat=new Float32Array(0), rate=new Float32Array(0), ambient=new Float32Array(0), last=0, live=0, raf=0;
 const pointer={x:-1,y:-1,t:0,has:false};
 const prng=seed=>{ let a=seed>>>0; return ()=>{ a|=0; a=(a+0x6d2b79f5)|0; let t=Math.imul(a^(a>>>15),1|a); t=(t+Math.imul(t^(t>>>7),61|t))^t; return ((t^(t>>>14))>>>0)/4294967296; }; };
 function resize(){ const dpr=Math.min(devicePixelRatio||1,2), W=innerWidth, H=innerHeight;
   canvas.width=Math.round(W*dpr); canvas.height=Math.round(H*dpr); ctx.setTransform(dpr,0,0,dpr,0,0);
   ctx.font=(CELL*0.85)+'px '+mono; ctx.textAlign='center'; ctx.textBaseline='middle';
   cols=Math.ceil(W/CELL); rows=Math.ceil(H/CELL); const n=cols*rows;
   heat=new Float32Array(n); rate=new Float32Array(n).fill(1.4); ambient=new Float32Array(n); live=0;
   const rand=prng(0xa53f9c1^(cols*71+rows)); for(let i=0;i<n;i++) if(rand()<0.035) ambient[i]=0.08+rand()*0.14; }
 function draw(){ ctx.clearRect(0,0,innerWidth,innerHeight); ctx.fillStyle=fg;
   for(let gy=0;gy<rows;gy++) for(let gx=0;gx<cols;gx++){ const i=gy*cols+gx, lum=Math.max(ambient[i],heat[i]); if(lum<=0.03) continue;
     const ch=RAMP[Math.min(RAMP.length-1,Math.floor(lum*(RAMP.length-1)))]; if(ch===' ') continue;
     ctx.globalAlpha=Math.min(1,0.15+lum*0.85); ctx.fillText(ch,gx*CELL+CELL/2,gy*CELL+CELL/2); }
   ctx.globalAlpha=1; }
 function stamp(px,py,rc,dr){ const cx=px/CELL, cy=py/CELL, r=Math.max(0.6,rc);
   for(let gy=Math.max(0,Math.floor(cy-r));gy<=Math.min(rows-1,Math.ceil(cy+r));gy++) for(let gx=Math.max(0,Math.floor(cx-r));gx<=Math.min(cols-1,Math.ceil(cx+r));gx++){
     const d=Math.hypot(gx+0.5-cx,gy+0.5-cy); if(d>r) continue; const f=1-d/r, i=gy*cols+gx; if(f>heat[i]){ if(!(heat[i]>0)) live++; heat[i]=f; rate[i]=dr; } } }
 // the loop only runs while some cell is still warm, so an idle page costs nothing
 function loop(now){ const dt=last?Math.min(64,now-last)/1000:1/60; last=now;
   for(let i=0;i<heat.length;i++) if(heat[i]>0){ heat[i]-=rate[i]*dt; if(heat[i]<=0){ heat[i]=0; live--; } }
   draw(); if(live>0) raf=requestAnimationFrame(loop); else { raf=0; last=0; } }
 const wake=()=>{ if(!raf) raf=requestAnimationFrame(loop); };
 if(!reduced) addEventListener('pointermove',e=>{ if(e.pointerType==='touch') return; const x=e.clientX, y=e.clientY, now=performance.now();
   if(pointer.has){ const dx=x-pointer.x, dy=y-pointer.y, dist=Math.hypot(dx,dy), speed=dist/Math.max(1,now-pointer.t);
     const rc=Math.max(1.8,Math.min(6.5,6/(1+speed*1.2))), dr=Math.max(0.8,Math.min(4.5,1+speed*3.2)), steps=Math.max(1,Math.ceil(dist/(CELL*0.5)));
     for(let k=1;k<=steps;k++){ const t=k/steps; stamp(pointer.x+dx*t,pointer.y+dy*t,rc,dr); } }
   else stamp(x,y,3.5,1.4);
   pointer.x=x; pointer.y=y; pointer.t=now; pointer.has=true; wake(); },{passive:true,capture:true});
 document.documentElement.addEventListener('pointerleave',()=>{ pointer.has=false; });
 resize(); draw();
 let rt=0; addEventListener('resize',()=>{ clearTimeout(rt); rt=setTimeout(()=>{ resize(); draw(); },150); });
 new MutationObserver(()=>{ fg=getComputedStyle(canvas).color; draw(); }).observe(document.documentElement,{attributes:true,attributeFilter:['data-theme']});
 matchMedia('(prefers-color-scheme: dark)').addEventListener('change',()=>{ fg=getComputedStyle(canvas).color; draw(); });
})();
</script>
<script>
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
 scan(); })('.card,.list,.hm,.tip,.xp-shell,.xp,.xp-box,.xg-card:not(.xp-grp>.xg-card),.xp-card:not(.xp-grp>.xp-card),.xp-grp,.xn,.xn-why,.xo-reg',{'.tip':'drop-shadow(0 6px 10px rgba(0,0,0,.22))','.xp-shell':'drop-shadow(0 18px 28px rgba(0,0,0,.3))'});
</script>
<script>
// The main address (the site's root page) always shows the newest session: it asks the small
// latest.json beside it whether a newer day has been published, when the page is opened again
// from the background and every 10 minutes, and reloads when one has. It waits while a mover
// panel is open, so it never pulls the page out from under you. Day pages (the archive) don't jump.
{ if (PREFIX === "") {
  // GitHub's servers can hand out the old page for up to ~10 minutes after a new one is published:
  // if this page was itself loaded for the newer date and is still old, only the 10-minute check
  // tries again, so it never reloads over and over.
  const tried = new URLSearchParams(location.search).get('v') || '';
  let want = null, again = false;
  const go = () => { if (!want || document.hidden || document.documentElement.classList.contains('xp-open')) return;
    if (tried.split('.')[0] === want && !again) return;
    location.replace(location.pathname + '?v=' + want + (again ? '.' + Date.now() : '')); };
  const check = later => { fetch('latest.json?t=' + Date.now(), {cache: 'no-store'})
    .then(r => r.ok ? r.json() : null)
    .then(j => { if (j && typeof j.date === 'string' && j.date > M.date) { want = j.date; again = !!later; go(); } })
    .catch(() => {}); };
  document.addEventListener('visibilitychange', () => { if (!document.hidden) { check(); go(); } });
  addEventListener('pageshow', e => { if (e.persisted) check(); });
  addEventListener('pointerup', () => setTimeout(go, 600), true);   // e.g. right after a panel closes
  setInterval(() => check(true), 10 * 60 * 1000);
  setTimeout(check, 4000);
} }
</script>
</body></html>
"""


FNB_FILE = HERE / "vendor" / "floating-navbar.js"
FNB_JS = FNB_FILE.read_text().replace("</", "<\\/") if FNB_FILE.exists() else ""
PRL_FILE = HERE / "vendor" / "process-rail.js"
PRL_JS = PRL_FILE.read_text().replace("</", "<\\/") if PRL_FILE.exists() else ""
DS_FILE = HERE / "vendor" / "dual-scramble.js"
DS_JS = DS_FILE.read_text().replace("</", "<\\/") if DS_FILE.exists() else ""


def render(model: dict, days: list, prefix: str, link_prefix: str, heat: str = "null") -> str:
    m = json.loads(json.dumps(model))
    for r in m["cards"] + m["rest"]:
        if r.get("page"):
            r["page"] = link_prefix + r["page"]
    data = json.dumps(m, separators=(",", ":"), allow_nan=False, default=str).replace("</", "<\\/")
    dt = datetime.strptime(model["date"], "%Y-%m-%d")   # loading screen: the session's day and date, a word at a time
    pre_words = [dt.strftime("%A"), str(dt.day), dt.strftime("%b"), str(dt.year)]
    pre = " ".join(f'<span class="hw">{w}</span>' for w in pre_words)
    return (PAGE.replace("__PRE_WORDS__", pre).replace("__PRE_LABEL__", f"{dt.strftime('%A')} {dt.day} {dt.strftime('%B')} {dt.year}")
            .replace("__DATE__", model["date"]).replace("__DATA__", data)
            .replace("__DAYS__", json.dumps(days)).replace("__PREFIX__", prefix)
            .replace("__HEATMAP__", heat).replace("__FNB_JS__", FNB_JS).replace("__PRL_JS__", PRL_JS).replace("__DS_JS__", DS_JS))


def clean_nan(x):
    if isinstance(x, dict):
        return {k: clean_nan(v) for k, v in x.items()}
    if isinstance(x, list):
        return [clean_nan(v) for v in x]
    if isinstance(x, float) and (math.isnan(x) or math.isinf(x)):
        return None
    return x


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--site", required=True)
    ap.add_argument("--data-dir", default=str(HERE / "data"))
    ap.add_argument("--analysis-dir", default=str(HERE / "analysis"))
    ap.add_argument("--heatmap-dir", default=str(HERE / "heatmap"),
                    help="where heatmap_data.py wrote heatmap-<date>.json")
    ap.add_argument("--demo", action="store_true")
    args = ap.parse_args()
    site, dd, ad = Path(args.site), Path(args.data_dir), Path(args.analysis_dir)
    site.mkdir(parents=True, exist_ok=True)
    watch = load_watch()
    files = sorted(f for f in dd.glob("*.json") if re.match(r"\d{4}-\d{2}-\d{2}\.json$", f.name))[-KEEP:]
    # the four gates compare today with earlier sessions, fund positioning and the event calendar
    raw = [clean_nan(json.loads(f.read_text())) for f in files]
    hist = gates.history(raw)
    cot = gates.load_json(dd / "cot.json") or (gates.demo_cot() if args.demo else None)
    events = gates.load_json(HERE / "events.json")
    models = []
    for f, d in zip(files, raw):
        af = ad / f.name
        an = json.loads(af.read_text()).get("assets", {}) if af.exists() else {}
        models.append(day_model(d, watch, an, args.demo, hist, cot, events))
    days = [{"date": m["date"], "n": m["triggered"],
             "spy": round(m["spy"], 2) if isinstance(m.get("spy"), (int, float)) else None} for m in reversed(models)]
    heats = {}
    for m in models:
        out = site / m["date"]
        out.mkdir(exist_ok=True)
        src = Path(args.heatmap_dir) / f"heatmap-{m['date']}.json"
        if src.exists():
            (out / "heatmap.json").write_text(src.read_text())
        hj = out / "heatmap.json"
        heats[m["date"]] = hj.read_text().replace("</", "<\\/") if hj.exists() else "null"
        (out / "index.html").write_text(render(m, days, "../", "", heats[m["date"]]))
    if models:
        latest = models[-1]
        (site / "index.html").write_text(render(latest, days, "", latest["date"] + "/", heats[latest["date"]]))
        # read by the main page to reload itself when a newer session is published
        (site / "latest.json").write_text(json.dumps({"date": latest["date"],
                                                     "generated_utc": f"{datetime.now(timezone.utc):%Y-%m-%d %H:%M}"}))
    (site / ".nojekyll").write_text("")
    # sound effects (and their credits) sit beside the pages
    sfx = site / "sfx"
    sfx.mkdir(exist_ok=True)
    for f in (HERE / "vendor" / "sfx").glob("*"):
        (sfx / f.name).write_bytes(f.read_bytes())
    print(f"Dashboard: {len(models)} session page(s); latest {models[-1]['date'] if models else 'none'}; "
          f"generated {datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC")


if __name__ == "__main__":
    main()
