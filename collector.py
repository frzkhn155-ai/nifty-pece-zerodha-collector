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
import os
import signal
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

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
    logging.Formatter.converter = lambda *a: dt.datetime.now(IST).timetuple()
    return logging.getLogger("pece-collector")


def hm(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def now_ist() -> dt.datetime:
    return dt.datetime.now(IST)


# ---------------------------------------------------------------------------
# Instrument discovery (cached for the session)
# ---------------------------------------------------------------------------
class ContractCache:
    def __init__(self, kite: KiteConnect, underlying: str = "NIFTY"):
        self.kite = kite
        self.underlying = underlying
        self.fut_token: int = 0
        self.fut_symbol: str = ""
        self.lot: int = 65
        self.expiry: str = ""
        self.option_tokens: List[int] = []
        self.type_map: Dict[int, str] = {}  # token -> "CE" | "PE"
        self._load()

    def _load(self):
        log = logging.getLogger("pece-collector")
        instruments = self.kite.instruments("NFO")
        today = now_ist().date()

        futs = []
        expiries = set()
        options = []

        for i in instruments:
            if i.get("name") != self.underlying:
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
                    options.append(i)

        if not futs:
            raise SystemExit(f"No live {self.underlying} futures found")

        futs.sort(key=lambda x: x["expiry"])
        fut = futs[0]
        if len(futs) > 1 and (fut["expiry"] - today).days <= 1:
            fut = futs[1]

        exp_list = sorted(e for e in expiries if e >= today)
        if not exp_list:
            raise SystemExit("No option expiry found")

        nearest = exp_list[0]
        self.fut_token = fut["token"]
        self.fut_symbol = fut["symbol"]
        self.lot = fut["lot"]
        self.expiry = nearest.isoformat()

        # Only keep options for the chosen expiry
        for i in options:
            if i["expiry"] == nearest:
                tok = i["instrument_token"]
                self.option_tokens.append(tok)
                self.type_map[tok] = i["instrument_type"]

        log.info(
            "Future: %s (token %s, lot %d, exp %s) | Chain expiry: %s | options: %d",
            self.fut_symbol, self.fut_token, self.lot, fut["expiry"],
            self.expiry, len(self.option_tokens),
        )


# ---------------------------------------------------------------------------
# Snapshot
# ---------------------------------------------------------------------------
def take_snapshot(kite: KiteConnect, cache: ContractCache) -> dict:
    """
    Returns:
      put_oi, call_oi, ltp, pcr, missing, n_options, timestamp
    """
    # --- Futures LTP ---
    ltp = 0.0
    try:
        data = kite.quote([cache.fut_token])
        for v in data.values():
            if v.get("instrument_token") == cache.fut_token or len(data) == 1:
                ltp = float(v.get("last_price") or 0)
                break
        if ltp <= 0:
            # fallback
            ltp_data = kite.ltp([cache.fut_token])
            # key can be token string or exchange:symbol
            for v in ltp_data.values():
                ltp = float(v.get("last_price") or 0)
                if ltp > 0:
                    break
    except Exception as e:
        raise RuntimeError(f"Failed to fetch futures LTP: {e}") from e

    if ltp <= 0:
        raise RuntimeError("Futures LTP is zero or missing")

    # --- Option OI (batched quotes) ---
    put_oi = call_oi = 0.0
    missing = 0
    batch_size = 400

    for start in range(0, len(cache.option_tokens), batch_size):
        batch = cache.option_tokens[start : start + batch_size]
        try:
            quotes = kite.quote(batch)
        except Exception as e:
            logging.getLogger("pece-collector").warning("Quote batch failed: %s", e)
            time.sleep(1.0)
            continue

        for key, qdata in quotes.items():
            tok = qdata.get("instrument_token")
            if tok is None:
                try:
                    tok = int(key)
                except (TypeError, ValueError):
                    continue
            oi = qdata.get("oi")
            if oi is None:
                missing += 1
                continue
            side = cache.type_map.get(tok)
            if side == "PE":
                put_oi += float(oi)
            elif side == "CE":
                call_oi += float(oi)

    return {
        "put_oi": put_oi,
        "call_oi": call_oi,
        "ltp": ltp,
        "pcr": (put_oi / call_oi) if call_oi else 0.0,
        "missing": missing,
        "n_options": len(cache.option_tokens),
        "timestamp": now_ist(),
    }


# ---------------------------------------------------------------------------
# CSV writer (exact format expected by nifty_pece_bot.py)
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

    def append(
        self,
        time_label: str,
        ltp: float,
        put_day: float,
        call_day: float,
        put_bar: float,
        call_bar: float,
    ):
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
# Main session loop
# ---------------------------------------------------------------------------
def run_session(kite: KiteConnect, args):
    log = logging.getLogger("pece-collector")
    cache = ContractCache(kite, args.underlying)

    today = now_ist().date()
    writer = CsvWriter(Path(args.data_dir), today)

    baseline_put: Optional[float] = None
    baseline_call: Optional[float] = None
    prev_put: Optional[float] = None
    prev_call: Optional[float] = None

    bm = args.bar_minutes
    delay = args.snapshot_delay
    open_m = 9 * 60 + 15
    close_m = 15 * 60 + 30

    stop = False

    def _stop(*_):
        nonlocal stop
        stop = True

    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)

    log.info(
        "Session start | future=%s | expiry=%s | CSV=%s",
        cache.fut_symbol, cache.expiry, writer.path,
    )

    while not stop:
        now = now_ist()
        minutes = now.hour * 60 + now.minute

        if minutes >= close_m:
            log.info("Market closed")
            break

        # Align to next 5-min boundary + delay
        # e.g. 09:15:04, 09:20:04, …
        if minutes < open_m:
            target = now.replace(hour=9, minute=15, second=int(delay), microsecond=0)
        else:
            slot = ((minutes - open_m) // bm) * bm + open_m
            if now.second < delay and (now.hour * 60 + now.minute) == slot:
                target = now.replace(second=int(delay), microsecond=0)
            else:
                next_slot = slot + bm
                h, m = divmod(next_slot, 60)
                target = now.replace(hour=h, minute=m, second=int(delay), microsecond=0)
                if target <= now:
                    target += dt.timedelta(minutes=bm)

        sleep_s = (target - now).total_seconds()
        if sleep_s > 0:
            end = time.time() + sleep_s
            while time.time() < end and not stop:
                time.sleep(min(1.0, end - time.time()))
            if stop:
                break

        # Snapshot
        try:
            snap = take_snapshot(kite, cache)
        except Exception as e:
            log.error("Snapshot failed: %s", e)
            time.sleep(5)
            continue

        put_oi = snap["put_oi"]
        call_oi = snap["call_oi"]
        ltp = snap["ltp"]

        if baseline_put is None:
            # First bar of the day becomes the zero baseline
            baseline_put = put_oi
            baseline_call = call_oi
            put_day = 0.0
            call_day = 0.0
            put_bar = 0.0
            call_bar = 0.0
        else:
            put_day = put_oi - baseline_put
            call_day = call_oi - baseline_call
            put_bar = put_oi - (prev_put if prev_put is not None else put_oi)
            call_bar = call_oi - (prev_call if prev_call is not None else call_oi)

        prev_put, prev_call = put_oi, call_oi

        # Label = bar START time (matches original bot convention)
        label_m = ((now.hour * 60 + now.minute - open_m) // bm) * bm + open_m
        if label_m < open_m:
            label_m = open_m

        writer.append(hm(label_m), ltp, put_day, call_day, put_bar, call_bar)

        log.info(
            "bar %s  ltp=%.1f  put_day=%+.0f  call_day=%+.0f  PE-CE(day)=%+.0f  "
            "bar PE-CE=%+.0f  PCR=%.2f  options=%d missing=%d",
            hm(label_m), ltp, put_day, call_day, put_day - call_day,
            put_bar - call_bar, snap["pcr"], snap["n_options"], snap["missing"],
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
    ap.add_argument(
        "--snapshot-delay",
        type=float,
        default=4.0,
        help="Seconds after the bar boundary to take the snapshot",
    )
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
        profile = kite.profile()
        log.info("Logged in as %s (%s)", profile.get("user_name"), profile.get("user_id"))
    except Exception as e:
        log.error("Auth failed: %s", e)
        sys.exit(1)

    run_session(kite, args)


if __name__ == "__main__":
    main()
