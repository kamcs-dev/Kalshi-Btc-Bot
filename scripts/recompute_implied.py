#!/usr/bin/env python3
"""Retroactively recompute implied probabilities for trades_buggy.csv using
correct $100 bracket math and compare against the live market ask.

The original implied_prob and divergence columns were corrupted (computed
over a $250-wide range). This script uses:
  - floor column from the CSV  (correct — came from floor_strike in Kalshi API)
  - ceiling = floor + 100       (corrected bracket width for hourly series)
  - btc_price column            (correct — live Binance feed at signal time)
  - simulated_entry             (correct — live Kalshi ask at signal time)
  - TTE derived from market_id + timestamp (correct — both columns trustworthy)

Uses bracket_implied_prob from engine/arbitrage.py — not reimplemented.

Usage:
    python scripts/recompute_implied.py [path/to/trades_buggy.csv]
"""
from __future__ import annotations

import logging
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

logging.getLogger("engine.arbitrage").setLevel(logging.WARNING)

try:
    import pandas as pd
except ImportError:
    print("ERROR: pandas required.  pip install pandas", file=sys.stderr)
    sys.exit(1)

from engine.arbitrage import bracket_implied_prob

REQUIRED_COLS = {"floor", "btc_price", "simulated_entry", "timestamp", "market_id"}
CORRECT_WIDTH = 100.0

_MONTH_MAP = {
    "JAN": 1, "FEB": 2, "MAR": 3, "APR": 4, "MAY": 5,  "JUN": 6,
    "JUL": 7, "AUG": 8, "SEP": 9, "OCT": 10, "NOV": 11, "DEC": 12,
}
_ET = ZoneInfo("America/New_York")


class _MockMarket:
    """Duck-type for KalshiMarket satisfying bracket_implied_prob's interface."""
    def __init__(self, strike: float, ceiling: float, seconds: float, ticker: str = "") -> None:
        self.strike   = strike
        self.ceiling  = ceiling
        self._seconds = float(seconds)
        self.ticker   = ticker or f"RECALC-B{int(strike)}"

    @property
    def seconds_to_expiry(self) -> float:
        return self._seconds


def _parse_expiry(market_id: str) -> datetime | None:
    m = re.match(r"^KX[A-Z]+-(\d{2})([A-Z]{3})(\d{2,4})-B", market_id)
    if not m:
        return None
    yy, mon, rest = m.groups()
    month = _MONTH_MAP.get(mon.upper())
    if not month:
        return None
    year = 2000 + int(yy)
    try:
        if len(rest) == 4:
            day, hour = int(rest[:2]), int(rest[2:])
        else:
            day, hour = int(rest), 23
        return datetime(year, month, day, hour, 0, tzinfo=_ET).astimezone(timezone.utc)
    except ValueError:
        return None


def main() -> None:
    path = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "data" / "trades_buggy.csv"
    if not path.exists():
        print(f"ERROR: file not found: {path}", file=sys.stderr)
        sys.exit(1)

    df_raw = pd.read_csv(path)
    cols   = set(df_raw.columns)

    # ── 1. Column inventory ───────────────────────────────────────────────────
    print(f"\nColumns in {path.name}:")
    for c in df_raw.columns:
        trust = " [CORRUPTED — recomputing]" if c in ("implied_prob", "divergence", "ceiling") else ""
        print(f"  {c}{trust}")

    missing = REQUIRED_COLS - cols
    if missing:
        print(f"\nERROR: missing required columns: {sorted(missing)}", file=sys.stderr)
        sys.exit(1)

    # ── 2. Cast types ─────────────────────────────────────────────────────────
    for c in ("floor", "btc_price", "simulated_entry", "timestamp"):
        df_raw[c] = pd.to_numeric(df_raw[c], errors="coerce")

    df = df_raw.dropna(subset=list(REQUIRED_COLS - {"market_id"})).copy()
    n_total = len(df_raw)
    n_clean = len(df)
    if n_clean < n_total:
        print(f"\nDropped {n_total - n_clean} rows with missing numeric fields.")

    # ── 3. Recompute implied prob ─────────────────────────────────────────────
    print(f"\nRecomputing implied probabilities for {n_clean} rows...")
    print(f"  Bracket: [floor, floor + {CORRECT_WIDTH:.0f})  (corrected from stored ceiling = floor + 250)")

    corr_implied = []
    tte_used     = []
    skipped_tte  = 0

    for _, row in df.iterrows():
        floor   = float(row["floor"])
        ceiling = floor + CORRECT_WIDTH
        ts      = float(row["timestamp"])
        mid     = str(row["market_id"])

        expiry = _parse_expiry(mid)
        if expiry is None:
            tte_s = 15 * 60          # fallback: 15-min window
            skipped_tte += 1
        else:
            tte_s = max(0.0, expiry.timestamp() - ts)
            if tte_s == 0:
                tte_s = 60.0         # avoid zero-second TTE

        mock = _MockMarket(floor, ceiling, tte_s, ticker=mid)
        prob = bracket_implied_prob(mock, float(row["btc_price"]))
        corr_implied.append(prob if prob is not None else 0.0)
        tte_used.append(tte_s / 60.0)

    if skipped_tte:
        print(f"  Note: {skipped_tte} rows used 15-min TTE fallback (market_id parse failed)")

    df = df.copy()
    df["corrected_implied"]    = corr_implied
    df["corrected_divergence"] = df["corrected_implied"] - df["simulated_entry"]
    df["tte_min"]              = tte_used

    # ── 4. Stats ──────────────────────────────────────────────────────────────
    print(f"\n--- Corrected implied probability ---")
    print(f"  mean:    {df['corrected_implied'].mean()*100:.3f}%")
    print(f"  median:  {df['corrected_implied'].median()*100:.3f}%")
    print(f"  min:     {df['corrected_implied'].min()*100:.3f}%")
    print(f"  max:     {df['corrected_implied'].max()*100:.3f}%")

    print(f"\n--- Corrected divergence (implied - ask) ---")
    print(f"  mean:    {df['corrected_divergence'].mean()*100:+.3f}%")
    print(f"  median:  {df['corrected_divergence'].median()*100:+.3f}%")
    print(f"  min:     {df['corrected_divergence'].min()*100:+.3f}%")
    print(f"  max:     {df['corrected_divergence'].max()*100:+.3f}%")

    underpriced = (df["corrected_divergence"] > 0).sum()
    overpriced  = (df["corrected_divergence"] <= 0).sum()
    n           = len(df)

    print(f"\n--- Direction (corrected implied vs live ask) ---")
    print(f"  Corrected implied > ask  (buy YES): {underpriced:>4}  ({underpriced/n*100:.1f}%)")
    print(f"  Corrected implied < ask  (buy NO):  {overpriced:>4}  ({overpriced/n*100:.1f}%)")

    # Split by direction
    over_mask  = df["corrected_divergence"] <= 0
    under_mask = df["corrected_divergence"] > 0

    if overpriced > 0:
        mag_over  = df.loc[over_mask,  "corrected_divergence"].abs().mean() * 100
        print(f"\n  Overpriced signals:  mean |divergence| = {mag_over:.3f}%")
    if underpriced > 0:
        mag_under = df.loc[under_mask, "corrected_divergence"].abs().mean() * 100
        print(f"  Underpriced signals: mean |divergence| = {mag_under:.3f}%")

    print(f"\n--- Reference: original (buggy) vs corrected ---")
    if "implied_prob" in df_raw.columns:
        orig_imp = pd.to_numeric(df_raw["implied_prob"], errors="coerce").mean()
        print(f"  Original implied (wrong $250 bracket):  {orig_imp*100:.3f}%  mean")
    print(f"  Corrected implied ($100 bracket):       {df['corrected_implied'].mean()*100:.3f}%  mean")
    print(f"  Live market ask (unchanged):            {df['simulated_entry'].mean()*100:.3f}%  mean")

    # ── 5. Conclusion ─────────────────────────────────────────────────────────
    pct_over = overpriced / n
    if pct_over > 0.70:
        verdict = f"OVERPRICED — {pct_over*100:.1f}% of signals: corrected implied < ask (consistent with buying NO)"
    elif pct_over < 0.30:
        verdict = f"UNDERPRICED — {(1-pct_over)*100:.1f}% of signals: corrected implied > ask (buy YES still has edge)"
    else:
        verdict = f"MIXED — {pct_over*100:.1f}% overpriced / {(1-pct_over)*100:.1f}% underpriced (no consistent edge)"

    print(f"\nCONCLUSION: After correcting bracket bug, markets are {verdict}")
    print(f"  (vs direction_analysis.py which showed 100% underpriced using wrong implied)\n")


if __name__ == "__main__":
    main()
