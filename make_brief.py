#!/usr/bin/env python3
"""
Make the short "brief" the daily digest reads (schema 2), so Claude reads only what it
needs: the movers with ready-made lines, everything else in one line.

Reads   data/<date>.json (after daily_data.py and gex.py), watchlist.csv, events.json
Writes  data/brief.json (latest) and data/brief-<date>.json

A mover is an active asset with |sigma| >= its sigma_trigger, a Fed funds change, or
earnings on the session or the session before. Assets in the feed's errors list are
flagged web_check (no price from Yahoo: confirm on the web).

Ready-made lines are copied into the digest as they are, so every number in them comes
from the data files: split, full_day, options.sentiment, context.*, backdrop, sectors,
market_options.line and others.

Usage:  python make_brief.py [--date YYYY-MM-DD] [--data-dir data] [--site-url URL]
"""
from __future__ import annotations

import argparse
import csv
import json
import os
from pathlib import Path

import gates

HERE = Path(__file__).resolve().parent
MAX_HEADLINES = 6          # headlines per mover
SUMMARIES = 3              # the first few keep the feed's own short summary
BROAD_SHARE = 0.70         # market + sector explain at least this share of the move: "moved with the market"
_REPO = os.environ.get("GITHUB_REPOSITORY", "ansel-lau/project-ticker")      # set by GitHub Actions
SITE_URL = os.environ.get("SITE_URL", f"https://{_REPO.split('/')[0].lower()}.github.io/{_REPO.split('/')[1]}")


def r(x, n=2):
    return round(x, n) if isinstance(x, float) else x


def sgn(x, n=2, unit="%"):
    return "NA" if x is None else f"{x:+.{n}f}{unit}"


def load_watch() -> dict:
    with open(HERE / "watchlist.csv", newline="") as f:
        rows = [w for w in csv.DictReader(f) if (w.get("ticker") or "").strip()
                and not w["ticker"].startswith("#")]
    out = {}
    for w in rows:
        def num(k):
            try:
                return float(w.get(k) or "")
            except ValueError:
                return None
        out[w["ticker"]] = {
            "active": (w.get("active") or "yes").strip().lower() not in ("no", "n", "false", "0"),
            "sigma_trigger": num("sigma_trigger"),
            "threshold": num("threshold"),
            "threshold_unit": (w.get("threshold_unit") or "").strip(),
            "options": (w.get("options") or "").strip(),
        }
    return out


def move_text(a: dict) -> str:
    if a.get("move_bp") is not None:
        return f"{a['move_bp']:+.1f} bp"
    if a.get("move_pct") is not None:
        return f"{a['move_pct']:+.2f}%"
    return "NA"


# ------------------------------------------------------------- ready-made lines
def split_line(a: dict) -> tuple[str, bool]:
    """'market −1.1pp (SPY) · sector −1.9pp (SMH) · specific −4.5pp' and whether the move was broad."""
    at = a.get("attribution") or {}
    if at.get("na_reason") or at.get("specific_pp") is None:
        return f"NA ({at.get('na_reason') or 'no split for this asset'})", False
    m, s, x = at.get("market_pp"), at.get("sector_pp"), at.get("specific_pp")
    bits = []
    if m is not None:
        bits.append(f"market {m:+.2f}pp ({at.get('market')})")
    if at.get("sector_fit_poor"):
        bits.append(f"sector n/a ({at.get('sector')} fits poorly)")
        s = None
    elif s is not None:
        bits.append(f"sector {s:+.2f}pp ({at.get('sector')})")
    bits.append(f"specific {x:+.2f}pp")
    mv = a.get("move_pct") or 0
    shared = (m or 0) + (s or 0)
    broad = bool(mv) and shared * mv > 0 and abs(shared) >= BROAD_SHARE * abs(mv)
    return " · ".join(bits) + (f" (R² {at['r2']:.2f})" if at.get("r2") is not None else ""), broad


def full_day_line(p: dict | None) -> str:
    """When the move happened across the 23-hour day (New York time)."""
    if not p:
        return "NA (no intraday bars)"
    bits = []
    if p.get("local_session"):
        L = p["local_session"]
        bits.append(f"own session {L['open']}-{L['close']} {L['label']}, before the US open")
    if p.get("overnight_move_pct") is not None:
        bits.append(f"overnight {sgn(p['overnight_move_pct'])}" + (" (thin trading)" if p.get("overnight_thin") else ""))
    if p.get("premarket_move_pct") is not None:
        bits.append(f"pre-market {sgn(p['premarket_move_pct'])}")
    if p.get("regular_move_from_open_pct") is not None:
        bits.append(f"open to close {sgn(p['regular_move_from_open_pct'])}")
    if p.get("afterhours_move_pct") is not None:
        bits.append(f"after-hours {sgn(p['afterhours_move_pct'])}")
    if p.get("high_vs_prev_close_pct") is not None:
        bits.append(f"high {sgn(p['high_vs_prev_close_pct'])} at {p.get('high_et')}"
                    + (" (brief spike: confirm before quoting)" if p.get("high_spike") else ""))
    if p.get("low_vs_prev_close_pct") is not None:
        bits.append(f"low {sgn(p['low_vs_prev_close_pct'])} at {p.get('low_et')}"
                    + (" (brief spike: confirm before quoting)" if p.get("low_spike") else ""))
    return " · ".join(bits) if bits else "NA (no intraday bars)"


def options_block(g: dict | None) -> dict | None:
    """The options lines for one mover, from gex.py's summary."""
    if not g:
        return None
    role = g.get("options_role") or {}
    into, after = g.get("into_session") or {}, g.get("after_close") or {}
    facts = g.get("session_vs_levels") or {}
    sent = g.get("sentiment") or {}
    mood = (g.get("mood") or {}).get("label")
    flip_today = None
    if facts.get("crossed_flip"):
        flip_today = (f"crossed the gamma flip ({r(into.get('flip'))})"
                      + (f" at {facts['first_cross_flip_et']} ET" if facts.get("first_cross_flip_et") else ""))
    watch = []
    if after.get("call_wall"):
        watch.append(f"call wall {after['call_wall']:g}")
    if after.get("put_wall"):
        watch.append(f"put wall {after['put_wall']:g}")
    if after.get("flip"):
        watch.append(f"gamma flip {after['flip']:.2f} ({after.get('regime')} gamma after the close)")
    out = {
        "role": role.get("role"),
        "sentiment": (f"{mood}. " if mood else "") + (g.get("takeaway") or "").removeprefix(f"{mood}. "),
        "page": g.get("page"),
        "signals": role.get("signals") or [],
        "flip_today": flip_today,
        "watch": ", ".join(watch) if watch else None,
        "options_note_wanted": role.get("role") in ("possible driver", "amplifier", "damper"),
    }
    if g.get("proxy"):
        out["stand_in"] = (f"{g.get('options_symbol')} options stand in for this asset; its levels are in "
                           f"{g.get('options_symbol')}'s price")
    if sent.get("expected_move_1d_pct") is not None:
        out["priced_in_1d"] = f"±{sent['expected_move_1d_pct']:.2f}%"
    return out


def market_options_line(g: dict | None) -> dict | None:
    if not g:
        return None
    into = g.get("into_session") or {}
    mood = (g.get("mood") or {}).get("label")
    bits = [mood] if mood else []
    if into.get("regime"):
        bits.append(f"{into['regime']} gamma into the session (flip {r(into.get('flip'))})")
    if into.get("call_wall") and into.get("put_wall"):
        bits.append(f"walls {into['put_wall']:g} / {into['call_wall']:g}")
    return {"line": " · ".join(bits), "page": g.get("page")}


def backdrop_line(day: dict) -> str:
    out = []
    for b in day.get("backdrop") or []:
        mv = f"{b['move_bp']:+.1f} bp" if b.get("move_bp") is not None else sgn(b.get("move_pct"))
        out.append(f"{b['name'].split(' (')[0]} {mv}")
    return " · ".join(out) or "NA"


def sectors_line(day: dict) -> str:
    s = day.get("sectors") or []
    if not s:
        return "NA"
    top, bot = s[:2], s[-2:]
    return ("best " + ", ".join(f"{x['sector']} {sgn(x['move_pct'])}" for x in top)
            + " · worst " + ", ".join(f"{x['sector']} {sgn(x['move_pct'])}" for x in reversed(bot)))


def one_line(a: dict) -> str:
    s = a.get("sigma")
    return (f"{a['ticker']} {'about ' if a.get('estimated') else ''}{move_text(a)}"
            + (f" ({s:+.1f}σ)" if s is not None else "") + (" (estimated)" if a.get("estimated") else ""))


def news_lines(items: list, n: int = MAX_HEADLINES) -> list:
    """Headlines without links (the digest finds its own sources), duplicates dropped."""
    seen, out = set(), []
    for h in items or []:
        key = " ".join((h.get("headline") or "").lower().split())[:80]
        if not key or key in seen:
            continue
        seen.add(key)
        row = {"time_utc": h.get("time_utc"), "source": h.get("source"), "headline": h.get("headline")}
        if h.get("when"):
            row["when"] = h["when"]
        if len(out) < SUMMARIES and h.get("summary"):
            row["summary"] = h["summary"]
        out.append(row)
        if len(out) >= n:
            break
    return out


def own_sigma(a: dict):
    at = a.get("attribution") or {}
    return None if at.get("na_reason") else at.get("specific_sigma")


def driver(a: dict, w: dict) -> str | None:
    """'own news' when the asset's own part (market and sector taken out) crossed the trigger;
    'moved with the market' when it didn't and the market and sector account for at least half
    of the move; 'mixed' otherwise (own part within its normal range but most of the move its
    own, e.g. bitcoin on 4 Dec 2026: research it normally). None when there is no split."""
    own, trig = own_sigma(a), w.get("sigma_trigger")
    if own is None or trig is None:
        return None
    if abs(own) >= trig:
        return "own news"
    at = a.get("attribution") or {}
    mv = a.get("move_pct") or 0.0
    shared = (at.get("market_pp") or 0.0) + (at.get("sector_pp") or 0.0)
    return "moved with the market" if mv and shared * mv > 0 and abs(shared) >= 0.5 * abs(mv) else "mixed"


def is_mover(a: dict, w: dict, session: str) -> list[str]:
    why = []
    s, trig = a.get("sigma"), w.get("sigma_trigger")
    own = own_sigma(a)
    if s is not None and trig is not None and abs(s) >= trig:
        why.append(f"|sigma| {abs(s):.2f} >= {trig:g}")
    elif own is not None and trig is not None and abs(own) >= trig:
        # an ordinary-looking total that hides an unusual own move (e.g. flat on a day its sector fell hard)
        why.append(f"own move |sigma| {abs(own):.2f} >= {trig:g} (market and sector taken out)")
    if w.get("threshold_unit") == "fomc" and (a.get("move_bp") or 0) != 0:
        why.append("Fed funds changed")
    for e in a.get("earnings") or []:
        if e.get("date") in (session, a.get("prev_date")):
            why.append(f"earnings {e['date']} ({e.get('time', '')})".strip())
            break
    return why


def health_missing(d: Path, date: str) -> list:
    try:
        h = json.loads((d / "health.json").read_text())
        return h.get("missing") or [] if h.get("session_date") == date else []
    except Exception:
        return []


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date")
    ap.add_argument("--data-dir", default=str(HERE / "data"))
    ap.add_argument("--site-url", default=SITE_URL, help="the dashboard's address")
    args = ap.parse_args()
    d = Path(args.data_dir)
    latest = json.loads((d / "latest.json").read_text())
    date = args.date or latest["session_date"]
    day = json.loads((d / f"{date}.json").read_text()) if (d / f"{date}.json").exists() else latest
    watch = load_watch()
    gex = day.get("gex") or {}
    gassets = gex.get("assets") or {}
    err_text = " ".join(day.get("errors") or [])

    # the context checks need each asset's earlier sessions
    files = sorted(p for p in d.glob("20??-??-??.json") if p.stem <= date)[-64:]
    hist = gates.history([json.loads(p.read_text()) for p in files])
    cot = gates.load_json(d / "cot.json")
    events = gates.load_json(HERE / "events.json")

    movers, others, web_check = [], [], []
    for a in day["assets"]:
        w = watch.get(a["ticker"], {})
        if not w.get("active", True):
            continue
        if a["ticker"] in err_text or a.get("close") is None:
            web_check.append({"ticker": a["ticker"], "threshold": w.get("threshold"),
                              "threshold_unit": w.get("threshold_unit")})
            continue
        why = is_mover(a, w, date)
        if not why:
            others.append((abs(a.get("sigma") or 0), one_line(a)))
            continue
        g = gassets.get(a["ticker"])
        split, broad = split_line(a)
        gt = gates.build(a, g or {}, hist.get(a["ticker"], []), date, cot, events)
        m = {"ticker": a["ticker"], "name": a.get("name"), "class": a.get("class"),
             "move": move_text(a), "sigma": r(a.get("sigma")), "sigma_trigger": w.get("sigma_trigger"),
             "close": a.get("close"), "why_included": "; ".join(why),
             "own_sigma": r(own_sigma(a)), "driver": driver(a, w),
             "split": split, "broad_move": broad, "full_day": full_day_line(a.get("session_path")),
             "options": options_block(g), "context": gates.digest_lines(gt),
             "peers": {k: r(v.get("move_pct", v.get("move_bp"))) for k, v in (a.get("peers") or {}).items()},
             "earnings": a.get("earnings") or [], "headlines": news_lines(a.get("headlines")),
             "notes": a.get("notes") or []}
        if m["options"] is None and w.get("options"):
            errs = [e for e in gex.get("errors", []) if e.startswith(f"GEX {a['ticker']} ")]
            m["options_na"] = errs[0] if errs else "no options snapshot"
        elif m["options"] is None:
            m["options_na"] = "no listed options for this asset"
        movers.append(m)
    movers.sort(key=lambda m: -abs(m["sigma"] or 0))

    brief = {
        "schema": 2,
        "session_date": date,
        "generated_at_utc": day.get("generated_at_utc"),
        "read_me": "Copy the ready-made lines and numbers as they are. Movers are in full; others are one line. "
                   "web_check assets had no Yahoo price: confirm their close on the web. "
                   "driver: 'own news' = the stock's own part (market and sector taken out, own_sigma) was unusual, "
                   "so research company news; 'moved with the market' = its own part was normal and the market/sector "
                   "made up at least half the move, so say so, confirm with one search and don't hunt for a company "
                   "story; 'mixed' = own part normal but most of the move its own: research normally. "
                   "headlines[].when: only stories 'before the open' or 'during the session' can have caused the "
                   "move; 'after the close' stories may explain it but anything they report happened later; "
                   "'earlier' stories are background. A mover's notes say when a figure is estimated "
                   "(estimated yields: say 'about') or adjusted for a futures contract roll. "
                   "robot_missing: pieces the robot couldn't build (say so in one line; don't guess them).",
        "dashboard": f"{args.site_url}/{date}/",
        "backdrop": backdrop_line(day),
        "sectors": sectors_line(day),
        "market_options": market_options_line(gassets.get("SPY")),
        "movers": movers,
        "others": [x for _, x in sorted(others, key=lambda t: -t[0])],
        "web_check": web_check,
        "market_news": news_lines(day.get("market_news"), 8),
        "errors": (day.get("errors") or []) + (gex.get("errors") or []),
        # pieces of the website still missing after the robot's own retries (check_run.py)
        "robot_missing": health_missing(d, date),
    }
    txt = json.dumps(brief, separators=(",", ":"), ensure_ascii=False)
    (d / f"brief-{date}.json").write_text(txt)
    if latest.get("session_date") == date:
        (d / "brief.json").write_text(txt)
    print(f"Brief for {date}: {len(movers)} mover(s), {len(others)} other(s), "
          f"{len(web_check)} to check on the web; {len(txt) / 1024:.1f} KB "
          f"(full file {len(json.dumps(day)) / 1024:.1f} KB)")


if __name__ == "__main__":
    main()
