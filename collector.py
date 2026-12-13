#!/usr/bin/env python3
"""
nifty-pece-zerodha-collector
============================

Live Zerodha option-chain PE-CE OI snapshot collector.

Writes 5-min CSVs in the exact format expected by nifty_pece_bot.py replay:

    Time,Future LTP,Put OI Change (Day),Call OI Change (Day),Put OI Change,Call OI Change

Usage
-----
  python collector.py              # full session until 15:30 IST
  python collector.py --once       # single snapshot (test)
  python collector.py --data-dir /path/to/data

Requires KITE_API_KEY + KITE_ACCESS_TOKEN (or .env file).
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import logging
import math
import os
import signal
import sys
import time
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv
from kiteconnect import KiteConnect

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
def setup_logging() -> logging.Logger:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-8s %(message)s",
        datefmt="%H:%M:%S",
    )
    # Force IST timestamps
    logging.Formatter.converter = lambda *a: dt.datetime.now(IST).timetuple()
    return logging.getLogger("pece-collector")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def hm(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def now_ist() -> dt.datetime:
    return dt.datetime.now(IST)


# ---------------------------------------------------------------------------
# Instrument discovery
# ---------------------------------------------------------------------------
def find_contracts(kite: KiteConnect, underlying: str = "NIFTY"):
    """Return (fut_token, fut_symbol, lot_size, option_expiry_str)."""
    log = logging.getLogger("pece-collector")
    instruments = kite.instruments("NFO")
    today = now_ist().date()

    futs = []
    expiries = set()

    for i in instruments:
        if i.get("name") != underlying:
            continue
        if i["instrument_type"] == "FUT":
            exp = i["expiry"]
            if exp >= today:
                futs.append({
                    "token": i["instrument_token"],
                    "symbol": i["tradingsymbol"],
                    "expiry": exp,
                    "lot": int(i.get("lot_size") or 65),
                })
        elif i["instrument_type"] in ("CE", "PE"):
            exp = i["expiry"]
            if exp >= today:
                expiries.add(exp)

    if not futs:
        raise SystemExit(f"No live {underlying} futures found")

    futs.sort(key=lambda x: x["expiry"])
    fut = futs[0]

    # Roll to next month if front expires very soon (optional safety)
    if len(futs) > 1 and (fut["expiry"] - today).days <= 1:
        fut = futs[1]

    exp_list = sorted(e for e in expiries if e >= today)
    if not exp_list:
        raise SystemExit("No option expiry found")

    nearest_exp = exp_list[0]
    log.info(
        "Future: %s (token %s, lot %d, exp %s) | Chain expiry: %s",
        fut["symbol"], fut["token"], fut["lot"], fut["expiry"], nearest_exp
    )
    return fut["token"], fut["symbol"], fut["lot"], nearest_exp.isoformat()


# ---------------------------------------------------------------------------
# Snapshot
# ---------------------------------------------------------------------------
def take_snapshot(kite: KiteConnect, fut_token: int, expiry: str, underlying: str = "NIFTY"):
    """
    Returns dict:
      put_day, call_day, put_oi, call_oi, ltp, pcr, timestamp
    """
    # Futures LTP
    q = kite.quote([f"NFO:{kite.instruments('NFO')[0]['tradingsymbol']}"])  # fallback path below
    # Better: use instrument token directly
    fut_quote = kite.quote([fut_token])
    # kite.quote accepts either token or exchange:symbol
    # Prefer exchange:symbol for clarity, but token works in recent kiteconnect
    try:
        # Try token first
        data = kite.quote([fut_token])
        # response keys are usually "NFO:SYMBOL"
        ltp = None
        for v in data.values():
            if v.get("instrument_token") == fut_token or len(data) == 1:
                ltp = float(v["last_price"])
                break
        if ltp is None or ltp <= 0:
            raise ValueError("no LTP")
    except Exception:
        # Fallback – fetch instruments again is expensive; use ltp endpoint
        ltp = float(kite.ltp([fut_token])[str(fut_token)]["last_price"])

    # Option chain via Kite (uses underlying + expiry)
    # Note: kiteconnect does not have a high-level option_chain helper in all versions.
    # We use the instruments we already have + quote in batches, OR the official
    # option-chain style endpoint if available.
    # Practical approach used here: use kite.instruments + selective quotes for
    # near ATM strikes is incomplete. For full PE-CE we need full chain OI.

    # Zerodha Kite Connect does expose option chain data through the quote API
    # when you request many instruments. For production we paginate strikes.

    # Simpler reliable method for this collector:
    # Use the official "option chain" style by fetching all CE/PE for the expiry
    # from instruments list (already loaded) and quote them in chunks of 500.

    instruments = kite.instruments("NFO")
    ce_pe = [
        i for i in instruments
        if i.get("name") == underlying
        and i["instrument_type"] in ("CE", "PE")
        and i["expiry"].isoformat() == expiry
    ]

    if not ce_pe:
        raise RuntimeError(f"No options found for {underlying} {expiry}")

    put_day = call_day = put_oi = call_oi = 0.0
    missing = 0

    # Quote in batches of 400 (safe under 500 limit)
    tokens = [i["instrument_token"] for i in ce_pe]
    batch_size = 400

    for start in range(0, len(tokens), batch_size):
        batch = tokens[start:start + batch_size]
        quotes = kite.quote(batch)
        for tok, qdata in quotes.items():
            # qdata may be keyed by "NFO:SYMBOL" or by token string
            oi = qdata.get("oi")
            # prev_oi is not always present in quote; for day change we need
            # either previous snapshot or use oi - oi_day (not available).
            # Kite quote returns current OI. We compute day change ourselves
            # by subtracting the first snapshot of the day (or previous close).
            # For bar deltas we keep previous total.
            if oi is None:
                missing += 1
                continue
            # We need instrument_type
            # Reverse lookup is expensive; better to keep a map
            # For simplicity we re-query the type from the original list
            # (small N)

    # Rebuild with type map for correctness
    type_map = {i["instrument_token"]: i["instrument_type"] for i in ce_pe}
    oi_map = {}

    for start in range(0, len(tokens), batch_size):
        batch = tokens[start:start + batch_size]
        quotes = kite.quote(batch)
        for key, qdata in quotes.items():
            tok = qdata.get("instrument_token")
            if tok is None:
                # try parse key
                try:
                    tok = int(key)
                except Exception:
                    continue
            oi = qdata.get("oi")
            if oi is None:
                missing += 1
                continue
            oi_map[tok] = float(oi)

    for tok, oi in oi_map.items():
        side = type_map.get(tok)
        if side == "PE":
            put_oi += oi
        elif side == "CE":
            call_oi += oi

    # Day change = current total OI minus previous close total OI.
    # We do not have prev_close OI from Kite easily for every strike.
    # Practical solution used by most collectors:
    # treat the first snapshot of the day as the zero baseline,
    # subsequent snapshots give cumulative day change from that baseline.
    # This matches the "day" column semantics used by the original bot
    # when the CSV starts at 09:15.

    return {
        "put_oi": put_oi,
        "call_oi": call_oi,
        "ltp": ltp,
        "pcr": (put_oi / call_oi) if call_oi else 0.0,
        "missing": missing,
        "n_options": len(ce_pe),
        "timestamp": now_ist(),
    }


# ---------------------------------------------------------------------------
# CSV writer (exact format)
# ---------------------------------------------------------------------------
class CsvWriter:
    HEADER = [
        "Time",
        "Future LTP",
        "Put OI Change (Day)",
        "Call OI Change (Day)",
        "Put OI Change",
        "Call OI Change",
    ]

    def __init__(self, data_dir: Path, date: dt.date):
        self.path = data_dir / f"PE_CE_NIFTY_{date.isoformat()}.csv"
        data_dir.mkdir(parents=True, exist_ok=True)
        self._ensure_header()

    def _ensure_header(self):
        if not self.path.exists():
            with open(self.path, "w", newline="") as f:
                csv.writer(f).writerow(self.HEADER)

    def append(self, time_label: str, ltp: float,
               put_day: float, call_day: float,
               put_bar: float, call_bar: float):
        row = [
            time_label,
            f"{ltp:.2f}",
            f"{put_day:.0f}",
            f"{call_day:.0f}",
            f"{put_bar:.0f}",
            f"{call_bar:.0f}",
        ]
        with open(self.path, "a", newline="") as f:
            csv.writer(f).writerow(row)


# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------
def run_session(kite: KiteConnect, args):
    log = logging.getLogger("pece-collector")
    fut_token, fut_symbol, lot, expiry = find_contracts(kite, args.underlying)

    today = now_ist().date()
    writer = CsvWriter(Path(args.data_dir), today)

    # State for day / bar deltas
    baseline_put = baseline_call = None          # first snapshot of day
    prev_put = prev_call = None                  # previous bar totals

    bm = args.bar_minutes
    delay = args.snapshot_delay
    open_m = 9 * 60 + 15
    close_m = 15 * 60 + 30
    sq_m = 15 * 60 + 15

    stop = False

    def _stop(*_):
        nonlocal stop
        stop = True

    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)

    log.info("Session start | future=%s | expiry=%s | CSV=%s",
             fut_symbol, expiry, writer.path)

    while not stop:
        now = now_ist()
        minutes = now.hour * 60 + now.minute

        if minutes >= close_m:
            log.info("Market closed")
            break

        # Align to next 5-min boundary + delay
        # e.g. 09:15:00 + 4s, 09:20:00 + 4s …
        slot = ((minutes - open_m) // bm) * bm + open_m
        if minutes < open_m:
            target = now.replace(hour=9, minute=15, second=delay, microsecond=0)
        else:
            next_slot = slot + bm
            if now.second < delay and minutes == slot:
                # still inside the delay window of current slot
                target = now.replace(second=delay, microsecond=0)
            else:
                h, m = divmod(next_slot, 60)
                target = now.replace(hour=h, minute=m, second=delay, microsecond=0)
                if target <= now:
                    target += dt.timedelta(minutes=bm)

        sleep_s = (target - now).total_seconds()
        if sleep_s > 0:
            log.debug("Sleep %.1fs until %s", sleep_s, target.strftime("%H:%M:%S"))
            # sleep in small chunks so we can react to STOP / signal
            end = time.time() + sleep_s
            while time.time() < end and not stop:
                time.sleep(min(1.0, end - time.time()))
            if stop:
                break

        # Take snapshot
        try:
            snap = take_snapshot(kite, fut_token, expiry, args.underlying)
        except Exception as e:
            log.error("Snapshot failed: %s", e)
            time.sleep(5)
            continue

        put_oi = snap["put_oi"]
        call_oi = snap["call_oi"]
        ltp = snap["ltp"]

        if baseline_put is None:
            baseline_put = put_oi
            baseline_call = call_oi
            put_day = put_oi - baseline_put          # 0 on first bar
            call_day = call_oi - baseline_call
            put_bar = put_day
            call_bar = call_day
            valid = True
        else:
            put_day = put_oi - baseline_put
            call_day = call_oi - baseline_call
            put_bar = put_oi - (prev_put or put_oi)
            call_bar = call_oi - (prev_call or call_oi)
            valid = True

        prev_put, prev_call = put_oi, call_oi

        # Label is the START of the bar (09:15 for the 09:15-09:20 window)
        label_m = ((now.hour * 60 + now.minute - open_m) // bm) * bm + open_m
        if label_m < open_m:
            label_m = open_m

        writer.append(
            hm(label_m),
            ltp,
            put_day,
            call_day,
            put_bar,
            call_bar,
        )

        log.info(
            "bar %s  ltp=%.1f  put_day=%+.0f  call_day=%+.0f  PE-CE(day)=%+.0f  "
            "bar PE-CE=%+.0f  PCR=%.2f  options=%d missing=%d",
            hm(label_m), ltp, put_day, call_day, put_day - call_day,
            put_bar - call_bar, snap["pcr"], snap["n_options"], snap["missing"]
        )

        if args.once:
            log.info("--once flag set, exiting")
            break

    log.info("Collector finished. CSV written to %s", writer.path)


def main():
    load_dotenv()
    ap = argparse.ArgumentParser(description="Zerodha Nifty PE-CE option-chain collector")
    ap.add_argument("--data-dir", default="data", help="Directory for CSV output")
    ap.add_argument("--underlying", default="NIFTY")
    ap.add_argument("--bar-minutes", type=int, default=5)
    ap.add_argument("--snapshot-delay", type=float, default=4.0,
                    help="Seconds after the bar boundary to take the snapshot")
    ap.add_argument("--once", action="store_true", help="Take one snapshot and exit")
    args = ap.parse_args()

    api_key = os.environ.get("KITE_API_KEY")
    access_token = os.environ.get("KITE_ACCESS_TOKEN")
    if not api_key or not access_token:
        sys.exit("Set KITE_API_KEY and KITE_ACCESS_TOKEN (or use a .env file)")

    kite = KiteConnect(api_key=api_key)
    kite.set_access_token(access_token)

    log = setup_logging()
    try:
        # Quick auth check
        profile = kite.profile()
        log.info("Logged in as %s (%s)", profile.get("user_name"), profile.get("user_id"))
    except Exception as e:
        log.error("Auth failed: %s", e)
        sys.exit(1)

    run_session(kite, args)


if __name__ == "__main__":
    main()
