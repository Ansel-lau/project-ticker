"""After a run: is every piece of the day there? If not, try again, and say what's still missing.

    python check_run.py --date 2026-12-07 --site site            # check only; writes data/health.json
    python check_run.py --date 2026-12-07 --site site --fix      # also rebuild the missing pieces

Pieces checked for the session:
- the day's data file, with a price for every active watchlist asset;
- the S&P 500 heatmap (site/<date>/heatmap.json);
- an options page for every asset with listed options (site/<date>/<TICKER>.html), unless the
  options data says it has none to read (no expiries / no open interest);
- a day chart for every mover.

--fix reruns heatmap_data.py and gex.py --only <missing> for the day, then rebuilds the dashboard.
Options pages are only rebuilt before 9:25 New York on the next weekday (after the open the option
chains describe a new day) and only for the newest session.

data/health.json: {"session_date", "checked_at_utc", "ok", "missing": [...], "fixable": [...]}.
make_brief.py copies "missing" into the brief so the digest can say what's absent, and the
workflow fails at the very end (after publishing) when anything is still missing, so GitHub emails.
Exit code: 0 always for the check itself; with --strict, 1 when something is missing.
"""
from __future__ import annotations

import argparse
import csv
import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
PERMANENT_NO_OPTIONS = ("no expiries", "no open interest", "no 'options'")


def log(msg: str) -> None:
    print(f"[check] {msg}", file=sys.stderr, flush=True)


def watchlist() -> list[dict]:
    with open(HERE / "watchlist.csv", newline="") as f:
        return [r for r in csv.DictReader(f) if (r.get("active") or "yes").strip().lower() != "no"]


def check(date: str, site: Path, data_dir: Path) -> dict:
    missing, fixable = [], []
    f = data_dir / f"{date}.json"
    if not f.exists():
        return {"missing": [f"the data file for {date}"], "fixable": ["data"]}
    d = json.loads(f.read_text())
    if d.get("session_date") != date:
        return {"missing": [f"the data file for {date}"], "fixable": ["data"]}
    assets = {a["ticker"]: a for a in d.get("assets", [])}
    watch = watchlist()

    no_price = [w["ticker"] for w in watch if w["ticker"] in assets
                and assets[w["ticker"]].get("move_pct") is None and assets[w["ticker"]].get("move_bp") is None
                and not w["symbol"].startswith("fred:") and "." not in w["symbol"]]   # ES3.SI: own holidays
    if no_price:
        missing.append("price: " + ", ".join(no_price))

    if not (site / date / "heatmap.json").exists():
        missing.append("heatmap")
        fixable.append("heatmap")

    g = d.get("gex") or {}
    errs = g.get("errors") or []
    no_opt = []
    for w in watch:
        tk, opt = w["ticker"], (w.get("options") or "").strip()
        if not opt or (site / date / f"{tk}.html").exists():
            continue
        err = next((e for e in errs if e.startswith(f"GEX {tk} (")), "")
        if any(p in err for p in PERMANENT_NO_OPTIONS):
            continue
        no_opt.append(tk)
    if no_opt:
        missing.append("options: " + ", ".join(no_opt))
        fixable.append("options:" + ",".join(no_opt))

    trig = {w["ticker"]: float(w["sigma_trigger"]) for w in watch if (w.get("sigma_trigger") or "").strip()}
    no_path = []
    for tk, a in assets.items():
        s = a.get("sigma")
        if s is None or tk not in trig or abs(s) < trig[tk]:
            continue
        if not (a.get("session_path") or {}).get("spark"):
            no_path.append(tk)
    if no_path:
        missing.append("day chart: " + ", ".join(no_path))
    return {"missing": missing, "fixable": fixable}


def options_window_open(date: str, data_dir: Path) -> bool:
    """Options pages describe the chains at the session's close: rebuild them only for the newest
    session and before the next open (9:25 New York on the next weekday)."""
    from zoneinfo import ZoneInfo
    import pandas as pd
    ny = datetime.now(ZoneInfo("America/New_York"))
    latest = json.loads((data_dir / "latest.json").read_text()).get("session_date")
    if latest != date:
        return False
    today = pd.Timestamp(ny.date())
    if pd.Timestamp(date) == today:
        return True                                         # same evening
    nxt = pd.Timestamp(date) + pd.offsets.BDay(1)
    return today <= nxt and (today < nxt or (ny.hour, ny.minute) < (9, 25))


def run(cmd: list[str]) -> bool:
    log("running " + " ".join(cmd))
    return subprocess.run([sys.executable] + cmd, cwd=HERE).returncode == 0


def fix(date: str, site: Path, data_dir: Path, fixable: list[str]) -> bool:
    changed = False
    for item in fixable:
        if item == "heatmap":
            changed |= run(["heatmap_data.py", "--date", date])
        elif item.startswith("options:"):
            if options_window_open(date, data_dir):
                changed |= run(["gex.py", "--date", date, "--site", str(site), "--only", item.split(":", 1)[1]])
            else:
                log("options pages not rebuilt: the next session has opened (chains have moved on)")
    if changed:
        run(["build_site.py", "--site", str(site), "--data-dir", str(data_dir)])
    return changed


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--date", help="session YYYY-MM-DD (default: data/latest.json's)")
    ap.add_argument("--site", default=str(HERE / "site"))
    ap.add_argument("--data-dir", default=str(HERE / "data"))
    ap.add_argument("--fix", action="store_true", help="rebuild missing pieces, then check again")
    ap.add_argument("--strict", action="store_true", help="exit 1 when anything is still missing")
    args = ap.parse_args()
    site, data_dir = Path(args.site), Path(args.data_dir)
    date = args.date or json.loads((data_dir / "latest.json").read_text())["session_date"]

    res = check(date, site, data_dir)
    if res["missing"]:
        log(f"{date}: missing " + "; ".join(res["missing"]))
        if args.fix and res["fixable"]:
            if fix(date, site, data_dir, [x for x in res["fixable"] if x != "data"]):
                res = check(date, site, data_dir)
    out = {"session_date": date, "checked_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M"),
           "ok": not res["missing"], "missing": res["missing"], "fixable": res["fixable"]}
    (data_dir / "health.json").write_text(json.dumps(out, indent=1))
    log(f"{date}: " + ("everything is there" if out["ok"] else "still missing " + "; ".join(out["missing"])))
    if args.strict and not out["ok"]:
        sys.exit(1)


if __name__ == "__main__":
    main()
