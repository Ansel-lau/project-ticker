# Project Ticker — data robot

A free data robot for the **market-move-explainer** Claude skill and the
Project Ticker dashboard.

Every US trading day, after New York's after-hours session ends at 8 pm (about
9:10 am Singapore time, started by cron-job.org), GitHub Actions runs:

| Step | Script | What it makes |
| --- | --- | --- |
| 1 | `daily_data.py` | `data/<date>.json` and `data/latest.json`: every asset in `watchlist.csv` with its close, move, sigma, the market / sector / specific split, peers, headlines, earnings and its 4:00-20:00 path |
| 2 | `heatmap_data.py` | the S&P 500 heatmap for the dashboard (every stock's move hour by hour, 4 am to 8 pm) and 5-minute SPY and sector-fund bars for the candle chart |
| 3 | `gex.py` | one options page per asset (gamma exposure, walls, flip, sentiment) and a `gex` block in the data file |
| 4 | `make_brief.py` | `data/brief.json`: the short file the daily digest reads (movers in full, the rest in one line) |
| 5 | `build_site.py` | the dashboard: heatmap, candle chart, top-mover cards, everything else, the session dial and the last 30 sessions |

The data files are saved to `main`. The website (dashboard and options pages)
is published to the `gex-pages` branch, which is replaced every run, and
served by GitHub Pages at `https://<your-username>.github.io/<repo>/`.

| File | What it holds |
| --- | --- |
| `data/latest.json` | The most recent US session |
| `data/YYYY-MM-DD.json` | One file per session (the archive) |
| `data/index.json` | The list of sessions available |
| `data/brief.json` | The digest's short version of the latest session |
| `data/sp500_meta.csv` | S&P 500 members, sectors and shares outstanding (refreshed weekly) |

Sigma and the split use regular-session closes; the 4:00-20:00 path is context
for when the move happened.

Accuracy checks the robot applies (added 7 Dec 2026):
- **16:00 New York pricing:** crypto, futures and currencies are taken at 16:00 New York
  from hourly bars, so they cover the same hours as SPY and QQQ (Yahoo's daily bitcoin bar
  ends at midnight UTC).
- **Futures contract rolls:** gold, silver, copper, Brent, WTI and natural gas are checked
  against GLD, SLV, CPER, BNO, USO and UNG. On a roll day the fund's move is used and the
  asset's notes say so.
- **2-year yield:** when the Treasury hasn't published the day (or shows an exact zero while
  the 5-year moved), the move is estimated from SHY and marked `estimated`.
- **Own move:** `attribution.specific_sigma` is the stock's own part (market and sector taken
  out) against its usual size. The brief labels movers `own news` or `moved with the market`,
  and an unusual own move counts as a mover even when the whole move doesn't.
- **Headlines:** each is tagged `when` (before the open, during the session, after the close,
  earlier); stories that never mention the company are dropped.
- **Earnings days:** a stock's earnings reactions are left out of its 60-day sigma range.

## Sources (all free)
- Prices: Yahoo Finance via `yfinance` (unofficial; update the library if it breaks)
- Rates: US Treasury daily yield curves and the New York Fed (FRED as a fallback).
  The 2-year yield uses the Treasury curve (`fred:DGS2`), not Yahoo's `2YY=F`,
  which is rarely updated; until the Treasury publishes, it is estimated from SHY.
- Headlines: Finnhub for stocks; Google News RSS (no key) for every other watchlist item and to
  top up stocks with fewer than 3 Finnhub stories that name them. Searches in `NEWS_QUERIES`;
  a Google story must come from a publisher in `NEWS_TRUSTED` and (non-stocks) have a word from
  `NEWS_KEYWORDS` in its headline; Finnhub stories from `NEWS_UNRELIABLE` (opinion/promotion
  sites) are dropped.
- Options chains: Cboe delayed quotes, then Yahoo, then Nasdaq (IV worked out from prices).
  ES3 has no listed options; EWS (US-listed Singapore fund) is its stand-in.
- Headlines and earnings dates: Finnhub (free key, stored as the
  `FINNHUB_API_KEY` repository secret, never in a file)
- Option chains: Cboe delayed quotes (Yahoo as the fallback)

## Common jobs
- **Add an asset or change a trigger:** edit `watchlist.csv` (Yahoo symbol in `symbol`; `options`, `threshold`, `sigma_trigger` and `active` set how it is reported).
- **Rebuild a past day:** Actions > Project Ticker Daily > Run workflow, type the date.
- **Fill history:** Run workflow with `backfill` = 20.
- **Test on your Mac:** `pip install -r requirements.txt` then `python daily_data.py`.
- **Test without real prices:**
  `python gex.py --demo --site /tmp/site`,
  `python heatmap_data.py --demo --out-dir /tmp/heatmap`, then
  `python build_site.py --site /tmp/site --heatmap-dir /tmp/heatmap --demo`.

## The 23-hour day
US exchanges trade almost round the clock: an overnight session (9 pm the evening
before to 4 am New York), pre-market (4:00-9:30), the regular session (9:30-16:00)
and after-hours (16:00-20:00). A trade after 9 pm counts for the next trade date.
`daily_data.py` stores each asset's path through the day in `session_path`:
pre-market, open gap, open-to-close, after-hours, the day's high and low with their
times, a 4:00-20:00 sparkline (`spark`, every 30 minutes) and, when there was real
overnight trading (at least 4 half-hour bars), the overnight move and its own
sparkline (`spark_on`; fewer than 14 bars is marked thin trading). Sigma, triggers
and the market/sector/specific split still use the official 4 pm closes.

## Watchlist columns
`ticker, name, class, symbol, market, sector, peers, news, options, threshold,
threshold_unit, sigma_trigger, active`. `options` is the symbol whose option chain
is read (a stand-in such as GLD for gold or TLT for the 10-year yield, or blank for
none); `sigma_trigger` makes an asset a mover; `threshold` is the fixed move used
only when the digest has to work from the web; `active` = no hides an asset.

## Headline notes
The dashboard opens each headline in place: the feed's own short summary
(`summary`, cut near 320 characters) and, when the digest wrote one, a note on why
the story matters. Notes come from `analysis/<date>.json`:
`{"assets": {"NBIS": {"why": "...", "news": ["note for headline 1", null, ...]}}}`
(a list in headline order, or a map keyed by the story's link or headline).

## Why it moved
The 9:45 digest pushes `analysis/<date>.json` for each mover it researched, and the
"Rebuild the website after the digest" workflow republishes the dashboard a few minutes later:

```
{"session_date": "2026-12-04", "assets": {"NBIS": {
  "why": "One-sentence summary of the main driver (shown on the mover card)",
  "drivers": [{"rank": "Primary", "label": "Earnings/guidance", "text": "...",
               "sources": [{"name": "Motley Fool", "url": "https://..."}]},
              {"rank": "Secondary", "label": "Spending", "text": "...", "sources": [...]}],
  "context": "...", "confidence": {"level": "High", "reason": "..."}}}}
```

The Breakdown tab shows the drivers (with source links), context and confidence. A mover
not written up yet shows the automatic split line; a non-mover shows "Within its normal
range today … Not researched."

## The digest brief (`data/brief.json`, schema 2)
Compact JSON with ready-made lines the digest copies as they are: `backdrop`,
`sectors`, `market_options.line`, and per mover `split`, `full_day`,
`options.sentiment`, `options.watch`, `context.positioning / options / catalysts`.
`broad_move` is true when market + sector explain at least 70% of the move.
Headlines come without links (the digest finds its own sources), duplicates
removed, the first three with their summaries.

The method is explained in the skill's `reference/attribution-method.md`.

## When Yahoo is late (added 8 Dec 2026)

At ~20:10 New York Yahoo often hasn't posted the day's daily closes. Safeguards:
- **`closes.py`**: the one rule every step uses for a day's 4 pm close (daily row if posted,
  else the last regular-session 5-minute bar). Prices, options pages and the heatmap all use it.
- **`check_run.py`**: after each run, checks the data file, heatmap, options pages and movers'
  day charts; rebuilds missing pieces (and again 20 minutes later); writes `data/health.json`,
  which the brief passes to the digest as `robot_missing`. The run is marked failed at the end
  (after publishing) if anything is still missing, so GitHub emails.
- **`catchup.yml`**: 12:00 UTC Tue-Sat (7-8 am New York), fills in anything still missing before
  the open. Options pages are only rebuilt before 9:25 New York.
- **`tests/`** (run by `tests.yml` on every code change): each step against data with the day's
  row missing.
