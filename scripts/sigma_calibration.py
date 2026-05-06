#!/usr/bin/env python3
"""Sigma calibration: model-predicted vs empirical ATM $100-bracket hit rate.

Fetches 30 days of 1-min BTC/USD OHLC from Bitstamp (cached to
data/btc_historical.csv). For every 1-min window with a valid 15-min-ahead
candle, records whether BTC stayed inside the ATM $100 bracket and compares
against the model's predicted probability using the same formula as
engine/arbitrage.bracket_implied_prob.

Usage:
    python scripts/sigma_calibration.py
"""
from __future__ import annotations

import logging
import statistics
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# Silence the engine's debug logger so it doesn't flood stdout
logging.getLogger("engine.arbitrage").setLevel(logging.WARNING)

try:
    import pandas as pd
except ImportError:
    print("ERROR: pandas required.  pip install pandas", file=sys.stderr)
    sys.exit(1)

try:
    import requests
except ImportError:
    print("ERROR: requests required.  pip install requests", file=sys.stderr)
    sys.exit(1)

# Pull the actual function and constants — do not reimplement the formula.
from engine.arbitrage import bracket_implied_prob, HOURLY_VOL, MIN_HOURS

CACHE_PATH      = ROOT / "data" / "btc_historical.csv"
CACHE_MAX_AGE_H = 24
HORIZON_MIN     = 15
BRACKET_WIDTH   = 100.0


# ---------------------------------------------------------------------------
# Minimal duck-type for KalshiMarket that satisfies bracket_implied_prob's
# interface (strike, ceiling, seconds_to_expiry, ticker).
# ---------------------------------------------------------------------------
class _MockMarket:
    def __init__(self, strike: float, ceiling: float, seconds: float) -> None:
        self.strike   = strike
        self.ceiling  = ceiling
        self._seconds = float(seconds)
        self.ticker   = f"CALIB-B{int(strike)}"   # needed for log.debug in bracket_implied_prob

    @property
    def seconds_to_expiry(self) -> float:
        return self._seconds


# ---------------------------------------------------------------------------
# Data fetching
# ---------------------------------------------------------------------------

def _cache_fresh() -> bool:
    if not CACHE_PATH.exists():
        return False
    age_h = (time.time() - CACHE_PATH.stat().st_mtime) / 3600
    return age_h < CACHE_MAX_AGE_H


def _fetch_bitstamp() -> pd.DataFrame:
    now      = datetime.now(timezone.utc)
    start_ts = int((now - timedelta(days=30)).timestamp())
    end_ts   = int(now.timestamp())

    print("Fetching 1-min OHLC from Bitstamp (~44 pages)...", flush=True)
    candles: list[dict] = []
    cursor = start_ts
    page   = 0

    while cursor < end_ts:
        resp = requests.get(
            "https://www.bitstamp.net/api/v2/ohlc/btcusd/",
            params={"step": 60, "limit": 1000, "start": cursor},
            timeout=20,
        )
        resp.raise_for_status()
        batch = resp.json().get("data", {}).get("ohlc", [])
        if not batch:
            break
        candles.extend(batch)
        last_ts = int(batch[-1]["timestamp"])
        if last_ts <= cursor:
            break
        cursor = last_ts + 60
        page  += 1
        if page % 10 == 0:
            print(f"  page {page:>3} — {len(candles):,} candles", flush=True)
        time.sleep(0.15)

    if not candles:
        raise RuntimeError("Bitstamp returned 0 candles")

    df = pd.DataFrame(candles)
    for col in ("timestamp", "open", "high", "low", "close", "volume"):
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")
    df = (
        df[["timestamp", "close"]]
        .dropna()
        .drop_duplicates("timestamp")
        .sort_values("timestamp")
        .reset_index(drop=True)
    )
    d0 = datetime.utcfromtimestamp(df["timestamp"].iloc[0]).date()
    d1 = datetime.utcfromtimestamp(df["timestamp"].iloc[-1]).date()
    print(f"  {len(df):,} candles: {d0} → {d1}")
    return df


def _fetch_cryptocompare() -> pd.DataFrame:
    """Fallback: CryptoCompare histominute (free, no auth)."""
    print("Bitstamp failed — falling back to CryptoCompare histominute...", flush=True)
    now     = int(datetime.now(timezone.utc).timestamp())
    candles = []
    cursor  = now

    for page in range(22):                   # 22 × 2000 min ≈ 30.5 days
        resp = requests.get(
            "https://min-api.cryptocompare.com/data/v2/histominute",
            params={"fsym": "BTC", "tsym": "USD", "limit": 2000, "toTs": cursor},
            timeout=20,
        )
        resp.raise_for_status()
        body = resp.json()
        if body.get("Response") != "Success":
            raise RuntimeError(f"CryptoCompare error: {body.get('Message')}")
        batch = body["Data"]["Data"]
        if not batch:
            break
        candles.extend(batch)
        cursor = int(batch[0]["time"]) - 60
        time.sleep(0.3)

    if not candles:
        raise RuntimeError("CryptoCompare returned 0 candles")

    df = pd.DataFrame(candles)
    df = df.rename(columns={"time": "timestamp"})
    df["timestamp"] = pd.to_numeric(df["timestamp"], errors="coerce")
    df["close"]     = pd.to_numeric(df["close"],     errors="coerce")
    df = (
        df[["timestamp", "close"]]
        .dropna()
        .drop_duplicates("timestamp")
        .sort_values("timestamp")
        .reset_index(drop=True)
    )
    d0 = datetime.utcfromtimestamp(df["timestamp"].iloc[0]).date()
    d1 = datetime.utcfromtimestamp(df["timestamp"].iloc[-1]).date()
    print(f"  {len(df):,} candles: {d0} → {d1}")
    return df


def load_candles() -> pd.DataFrame:
    if _cache_fresh():
        print(f"Loading cached data from {CACHE_PATH.name}...", flush=True)
        df = pd.read_csv(CACHE_PATH)
        d0 = datetime.utcfromtimestamp(df["timestamp"].iloc[0]).date()
        d1 = datetime.utcfromtimestamp(df["timestamp"].iloc[-1]).date()
        print(f"  {len(df):,} candles: {d0} → {d1}")
        return df

    try:
        df = _fetch_bitstamp()
    except Exception as exc:
        print(f"Bitstamp failed: {exc}", file=sys.stderr)
        df = _fetch_cryptocompare()

    CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
    df.to_csv(CACHE_PATH, index=False)
    print(f"  Cached to {CACHE_PATH}")
    return df


# ---------------------------------------------------------------------------
# Empirical test
# ---------------------------------------------------------------------------

def run_test(df: pd.DataFrame) -> tuple[list[int], list[float], list[float]]:
    """Return (hits, model_probs, realized_moves) aligned by sample."""
    horizon_s  = HORIZON_MIN * 60
    price_map: dict[int, float] = dict(
        zip(df["timestamp"].astype(int), df["close"].astype(float))
    )
    ts_sorted = sorted(price_map)

    hits:           list[int]   = []
    model_probs:    list[float] = []
    realized_moves: list[float] = []

    for ts in ts_sorted:
        future_ts = ts + horizon_s
        if future_ts not in price_map:
            continue

        p_now = price_map[ts]
        p_fut = price_map[future_ts]

        atm_floor = int(p_now / BRACKET_WIDTH) * BRACKET_WIDTH
        atm_ceil  = atm_floor + BRACKET_WIDTH

        hits.append(1 if atm_floor <= p_fut < atm_ceil else 0)

        mock = _MockMarket(atm_floor, atm_ceil, horizon_s)
        prob = bracket_implied_prob(mock, p_now)
        model_probs.append(prob if prob is not None else 0.0)

        realized_moves.append(abs(p_fut - p_now) / p_now)

    return hits, model_probs, realized_moves


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> None:
    print(f"\n=== Sigma calibration: ATM ${BRACKET_WIDTH:.0f} bracket, {HORIZON_MIN}-min horizon ===")
    print(f"\nModel formula (from engine/arbitrage.py):")
    print(f"  HOURLY_VOL = {HOURLY_VOL}  ({HOURLY_VOL*100:.0f}% per hour)")
    print(f"  MIN_HOURS  = {MIN_HOURS:.5f}  ({MIN_HOURS*60:.1f}-min floor)")
    print(f"  sigma = HOURLY_VOL × btc_price × sqrt(max(MIN_HOURS, hours))")
    ex_sigma = HOURLY_VOL * 90_000 * ((HORIZON_MIN / 60) ** 0.5)
    ex_prob  = bracket_implied_prob(
        _MockMarket(89_950, 90_050, HORIZON_MIN * 60), 90_000
    )
    print(f"  Example at BTC=$90,000, TTE=15min:  sigma=${ex_sigma:.0f}  ATM prob={ex_prob*100:.2f}%")
    print()

    df = load_candles()
    if "close" not in df.columns:
        print("ERROR: cache missing 'close' column. Delete data/btc_historical.csv and retry.", file=sys.stderr)
        sys.exit(1)

    print(f"Running empirical test ({len(df):,} candles)...", flush=True)
    hits, model_probs, realized_moves = run_test(df)
    n = len(hits)

    if n == 0:
        print("ERROR: no matched pairs found — need consecutive 15-min candles.", file=sys.stderr)
        sys.exit(1)

    empirical = sum(hits) / n
    model_avg = sum(model_probs) / n
    ratio     = empirical / model_avg if model_avg > 0 else float("nan")

    print(f"\n--- Overall calibration ({n:,} samples) ---")
    print(f"  Empirical ATM hit rate:   {empirical*100:.3f}%")
    print(f"  Model mean prediction:    {model_avg*100:.3f}%")
    print(f"  Ratio (empirical/model):  {ratio:.4f}")

    cal_flag = "✓ well-calibrated" if 0.8 <= ratio <= 1.2 else f"{'OVER' if ratio < 1 else 'UNDER'}ESTIMATES reality"
    print(f"  Calibration:  {cal_flag}")

    # ── Volatility regime buckets ─────────────────────────────────────────────
    order      = sorted(range(n), key=lambda i: realized_moves[i])
    tercile    = n // 3
    buckets    = [
        ("Low vol  (bot 33%)",  order[:tercile]),
        ("Mid vol  (mid 33%)",  order[tercile : 2 * tercile]),
        ("High vol (top 33%)",  order[2 * tercile :]),
    ]

    print(f"\n--- By realized {HORIZON_MIN}-min move (volatility regime) ---")
    print(f"  {'Regime':<22}  {'N':>6}  {'AvgMove':>8}  {'Empirical':>10}  {'Model':>8}  {'Ratio':>7}")
    print("  " + "-" * 66)
    for label, idxs in buckets:
        if not idxs:
            continue
        nb      = len(idxs)
        avg_mv  = statistics.mean(realized_moves[i] for i in idxs) * 100
        emp_b   = sum(hits[i] for i in idxs) / nb * 100
        mod_b   = sum(model_probs[i] for i in idxs) / nb * 100
        r_b     = emp_b / mod_b if mod_b > 0 else float("nan")
        print(f"  {label:<22}  {nb:>6,}  {avg_mv:>7.3f}%  {emp_b:>9.3f}%  {mod_b:>7.3f}%  {r_b:>7.3f}")

    # ── Conclusion ────────────────────────────────────────────────────────────
    print()
    # ratio > 1: empirical > model → BTC stays in bracket MORE than predicted
    #            → model assumes too much volatility → sigma is too LARGE
    # ratio < 1: empirical < model → BTC leaves bracket MORE than predicted
    #            → model assumes too little volatility → sigma is too SMALL
    if ratio > 1.2:
        verdict = "Model OVERESTIMATES volatility (sigma too wide) — BTC moves LESS than modeled; model under-predicts bracket hit rate"
    elif ratio < 0.8:
        verdict = "Model UNDERESTIMATES volatility (sigma too tight) — BTC moves MORE than modeled; model over-predicts bracket hit rate"
    else:
        verdict = "Model is well-calibrated (ratio within 0.8–1.2)"

    print(f"CONCLUSION: {verdict}")
    print(f"  empirical {empirical*100:.3f}%  /  model {model_avg*100:.3f}%  =  ratio {ratio:.4f}\n")


if __name__ == "__main__":
    main()
