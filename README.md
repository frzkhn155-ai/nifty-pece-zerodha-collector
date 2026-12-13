# nifty-pece-zerodha-collector

**Live Zerodha option-chain PE-CE OI snapshot collector for Nifty.**

Every 5 minutes during market hours it:

1. Fetches the full Nifty option chain (nearest expiry) via Kite Connect
2. Sums Put OI change (day) and Call OI change (day)
3. Records Nifty futures LTP
4. Writes a CSV that is **drop-in compatible** with `nifty_pece_bot.py replay`

The resulting CSVs can be used the next day (or later) for offline backtesting / paper validation of the PE-CE flow & slope rulesets.

## Why this exists

The original `nifty_pece_bot.py` (Upstox) already has a perfect pure-Python signal engine + replay mode.  
The missing piece was a reliable way to **generate the same 5-min PE-CE CSVs from Zerodha** so you can:

- Collect live data during the day
- Replay the exact same bars the next morning
- Compare live vs backtest fills
- Tune thresholds without touching the live bot

## CSV format (exact match for the bot)

```csv
Time,Future LTP,Put OI Change (Day),Call OI Change (Day),Put OI Change,Call OI Change
09:15,23512.50,1234567,-987654,1234567,-987654
09:20,23518.00,1456789,-1123456,222222,-135802
...
```

- `Time` = bar **start** label (09:15, 09:20, …)
- Day columns are cumulative from previous close / session start
- Bar columns are the delta of that 5-min window
- Files are named `data/PE_CE_NIFTY_YYYY-MM-DD.csv`

## Quick start

```bash
git clone https://github.com/frzkhn155-ai/nifty-pece-zerodha-collector.git
cd nifty-pece-zerodha-collector
python -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt

# Put your credentials in .env or export them
export KITE_API_KEY=your_api_key
export KITE_API_SECRET=your_api_secret
export KITE_ACCESS_TOKEN=your_daily_access_token

# One-shot test (takes one snapshot and exits)
python collector.py --once

# Full session (runs until 15:30 IST or Ctrl-C)
python collector.py
```

After the day ends you will have:

```
data/PE_CE_NIFTY_2026-12-12.csv
```

Replay with the original bot:

```bash
python /path/to/nifty_pece_bot.py replay "data/PE_CE_NIFTY_*.csv" --set ruleset=flow lots=1
```

## How the collector works

- Uses Kite Connect `instruments("NFO")` once at start to find the current Nifty futures + nearest option expiry.
- Every 5 minutes (aligned to 09:15, 09:20 … + 4 s delay) it calls the option-chain endpoint and futures quote.
- Maintains previous OI totals so it can compute both **day** and **bar** deltas.
- First bar of the day is marked as warm-up (bar deltas = day totals).
- Writes / appends the CSV atomically.
- Creates a `STOP` file or sends SIGINT/SIGTERM to exit cleanly.

## Configuration

| Env / flag | Default | Meaning |
|------------|---------|---------|
| `KITE_API_KEY` | required | Kite API key |
| `KITE_ACCESS_TOKEN` | required | Daily access token |
| `--data-dir` | `data` | Where CSVs are written |
| `--underlying` | `NIFTY` | Underlying symbol |
| `--bar-minutes` | `5` | Snapshot interval |
| `--snapshot-delay` | `4` | Seconds after bar close |
| `--once` | false | Take one snapshot and exit |

## Important notes

- **Access tokens expire daily** (~06:00 IST). Refresh before the session.
- Zerodha rate limits exist. The collector spaces calls safely.
- Option-chain coverage can differ slightly from other data vendors (strike range, missing legs). The absolute PE-CE numbers may not match an Upstox or vendor CSV 1:1. Always compare a few bars before trusting thresholds.
- This collector only **records** data. It does **not** place orders.

## License

MIT
