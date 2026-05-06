#!/usr/bin/env python3
"""Directional bias analysis of signal-time data from trades_buggy.csv.

Win/loss columns (resolved, simulated_pnl, boundary) are IGNORED — they contain
corrupted outcomes due to the bracket-width bug. Only signal-time fields are used.

Usage:
    python scripts/direction_analysis.py [path/to/trades.csv]
"""
from __future__ import annotations

import sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

try:
    import pandas as pd
except ImportError:
    print("ERROR: pandas is required. Run: pip install pandas", file=sys.stderr)
    sys.exit(1)

REQUIRED_COLS = {"implied_prob", "market_odds", "simulated_entry", "divergence"}
CORRUPTED_COLS = {"resolved", "boundary", "resolved_btc_price", "simulated_pnl", "fees"}

DIVERG_BUCKETS = [
    (float("-inf"), -0.15, "< -15%  "),
    (-0.15,         -0.05, "-15% to -5%"),
    (-0.05,          0.05, " -5% to +5%"),
    ( 0.05,          0.15, " +5% to+15%"),
    ( 0.15,  float("inf"), "> +15%  "),
]


def main() -> None:
    path = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("data/trades_buggy.csv")
    if not path.exists():
        print(f"ERROR: file not found: {path}", file=sys.stderr)
        sys.exit(1)

    df_raw = pd.read_csv(path)
    cols = set(df_raw.columns)

    # ── 1. Column inventory ───────────────────────────────────────────────────
    print(f"\nColumns in {path.name} ({len(cols)} total):")
    for c in df_raw.columns:
        tag = " [CORRUPTED — skipped]" if c in CORRUPTED_COLS else ""
        print(f"  {c}{tag}")

    missing = REQUIRED_COLS - cols
    if missing:
        print(f"\nERROR: required columns missing: {sorted(missing)}", file=sys.stderr)
        sys.exit(1)

    # ── 2. Load clean signal-time rows ────────────────────────────────────────
    # Drop corrupted columns entirely so nothing downstream can accidentally use them.
    drop = [c for c in CORRUPTED_COLS if c in cols]
    df = df_raw.drop(columns=drop)

    # Cast numeric columns
    for col in ("implied_prob", "market_odds", "simulated_entry", "divergence",
                "signal_strength", "btc_price", "momentum_pct"):
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")

    n = len(df)
    print(f"\nTotal signals loaded: {n}")

    # ── 3. Ask-adjusted direction ─────────────────────────────────────────────
    # divergence column = implied_prob - market_odds (midpoint, pre-computed at signal time)
    # ask-adjusted edge = implied_prob - simulated_entry (the price you actually pay)
    # All signals by definition have implied > midpoint (threshold filter), so the
    # interesting question is whether implied > ASK.
    df["ask_edge"] = df["implied_prob"] - df["simulated_entry"]

    underpriced = (df["ask_edge"] > 0).sum()   # model says buy YES is +EV
    overpriced  = (df["ask_edge"] <= 0).sum()  # model says ask is too high

    print(f"\n--- Direction vs market ASK (implied_prob - simulated_entry) ---")
    print(f"  Implied > ask  (model: underpriced, buy YES):  {underpriced:>4}  ({underpriced/n*100:.1f}%)")
    print(f"  Implied <= ask (model: overpriced,  sell YES): {overpriced:>4}  ({overpriced/n*100:.1f}%)")

    print(f"\n  Ask-edge stats (implied - ask):")
    print(f"    mean:   {df['ask_edge'].mean()*100:+.2f}%")
    print(f"    median: {df['ask_edge'].median()*100:+.2f}%")
    print(f"    min:    {df['ask_edge'].min()*100:+.2f}%")
    print(f"    max:    {df['ask_edge'].max()*100:+.2f}%")

    # ── 4. Divergence distribution (vs midpoint, as stored) ───────────────────
    print(f"\n--- Divergence distribution (implied - midpoint, as stored) ---")
    for lo, hi, label in DIVERG_BUCKETS:
        mask = (df["divergence"] >= lo) & (df["divergence"] < hi)
        count = mask.sum()
        bar = "#" * int(count / n * 40)
        print(f"  {label}  {count:>4}  ({count/n*100:5.1f}%)  {bar}")

    # ── 5. Key signal-time averages ───────────────────────────────────────────
    print(f"\n--- Signal-time averages ---")
    print(f"  Mean implied probability:  {df['implied_prob'].mean()*100:.2f}%")
    print(f"  Mean market ask (entry):   {df['simulated_entry'].mean()*100:.2f}%")
    print(f"  Mean market midpoint:      {df['market_odds'].mean()*100:.2f}%")
    print(f"  Mean divergence (vs mid):  {df['divergence'].mean()*100:+.2f}%")
    print(f"  Mean signal strength:      {df['signal_strength'].mean():.3f}")

    mid_div_pos = (df["divergence"] > 0).sum()
    print(f"\n  Implied > midpoint:  {mid_div_pos}/{n}  ({mid_div_pos/n*100:.1f}%)")
    print(f"  Implied > ask:       {underpriced}/{n}  ({underpriced/n*100:.1f}%)")

    # ── 6. Conclusion ─────────────────────────────────────────────────────────
    pct_under = underpriced / n
    if pct_under > 0.70:
        verdict = "UNDERPRICED"
    elif pct_under < 0.30:
        verdict = "OVERPRICED"
    else:
        verdict = "MIXED"

    print(f"\nCONCLUSION: Model systematically says markets are {verdict}")
    print(f"  ({underpriced}/{n} = {pct_under*100:.1f}% of signals: implied > ask)\n")


if __name__ == "__main__":
    main()
