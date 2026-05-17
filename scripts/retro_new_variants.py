"""
Retrospectively evaluate proposed new shadow variants against existing shadow data.

Retrospectively applies all 8 variant filter configs to settled shadow rows.

CAVEAT: This is retrospective optimization on already-observed data. Forward
performance will likely be 2-4pp lower than retrospective edge. Use this to
decide whether forward-testing the new variants is worth the engineering cost,
not as evidence that the new variants are actually better.

Filter definitions (must match what we'd ship in code):

  current:             div>=6%, ask>=25%, TTE<=15m, skip_high_vol, skip_above
  tight_ask:           div>=6%, ask>=35%, TTE<=15m, skip_high_vol, skip_above
  straddle_only:       div>=6%, ask>=25%, TTE<=15m, skip_high_vol, skip_above, STRADDLE
  straddle_lowvol:     div>=6%, ask>=25%, TTE<=15m, skip_high_vol, skip_above, STRADDLE, vol<2.5%
  current_plus_ask40:  div>=6%, ask>=40%, TTE<=15m, skip_high_vol, skip_above
  current_optimal:     div>=6%, ask>=40%, TTE<=15m, skip_high_vol, skip_above, STRADDLE
  max_filter:          div>=6%, ask>=40%, TTE<=15m, skip_high_vol, skip_above, STRADDLE, vol<2.5%
  current_optimal_tte: div>=6%, ask>=40%, TTE<=7m,  skip_high_vol, skip_above, STRADDLE

Shared constants (match arbitrage.py):
  DIVERGENCE_THRESHOLD = 0.06
  HIGH_VOL_THRESHOLD   = 0.04
  LOW_VOL_THRESHOLD    = 0.025
  MAX_MINUTES          = 15
"""

import csv
import sys
from pathlib import Path

DIV_THRESHOLD     = 0.06
HIGH_VOL_THRESH   = 0.04
LOW_VOL_THRESH    = 0.025
MAX_MINUTES       = 15

# Each variant: (min_ask, require_straddle, require_low_vol, max_tte_minutes)
VARIANTS = {
    "current":             (0.25, False, False, None),
    "tight_ask":           (0.35, False, False, None),
    "straddle_only":       (0.25, True,  False, None),
    "straddle_lowvol":     (0.25, True,  True,  None),
    "current_plus_ask40":  (0.40, False, False, None),
    "current_optimal":     (0.40, True,  False, None),
    "max_filter":          (0.40, True,  True,  None),
    "current_optimal_tte": (0.40, True,  False, 7.0),
}


def parse_row(raw):
    """Parse a CSV row, returning a normalized dict or None if not settled."""
    result = (raw.get("kalshi_result") or "").strip().upper()
    if result not in ("YES", "NO"):
        return None
    try:
        return {
            "divergence":        float(raw["divergence"]),
            "ask":               float(raw["simulated_entry"]),
            "vol_15m":           float(raw["vol_15m_pct"]),
            "tte":               float(raw["minutes_to_expiry"]),
            "bracket_position":  raw["bracket_position"].strip(),
            "would_have_won":    (raw["would_have_won"] or "").strip().upper() == "TRUE",
            "would_have_pnl":    float(raw.get("would_have_pnl") or 0.0),
        }
    except (KeyError, ValueError):
        return None


def passes_variant(row, min_ask, require_straddle, require_low_vol, max_tte=None):
    """Return True if `row` would have passed a variant with these cuts."""
    # Shared gates
    if row["divergence"] < DIV_THRESHOLD:
        return False
    if row["tte"] > MAX_MINUTES:
        return False
    # Variant-specific TTE cap (tighter than engine-wide cap when set)
    if max_tte is not None and row["tte"] > max_tte:
        return False
    # HIGH vol skip (always on)
    if row["vol_15m"] >= HIGH_VOL_THRESH:
        return False
    # ABOVE skip (always on for these variants)
    if row["bracket_position"] == "ABOVE":
        return False
    # Variant-specific cuts
    if row["ask"] < min_ask:
        return False
    if require_straddle and row["bracket_position"] != "STRADDLE":
        return False
    if require_low_vol and row["vol_15m"] >= LOW_VOL_THRESH:
        return False
    return True


def stats(rows, label):
    n = len(rows)
    if n == 0:
        print(f"  {label:<24}  empty")
        return
    wins  = sum(1 for r in rows if r["would_have_won"])
    avg   = sum(r["ask"] for r in rows) / n
    wr    = wins / n
    edge  = (wr - avg) * 100
    pnl   = sum(r["would_have_pnl"] for r in rows)
    print(f"  {label:<24}  n={n:<4}  W={wins:<3}  WR={wr*100:5.1f}%  "
          f"ask={avg*100:5.1f}%  edge={edge:+5.1f}pp  pnl=${pnl:+7.2f}")


def main():
    path = Path(sys.argv[1] if len(sys.argv) > 1 else "data/shadow_signals.csv")
    if not path.exists():
        print(f"File not found: {path}")
        sys.exit(1)

    rows = []
    skipped = 0
    with path.open(newline="") as f:
        for raw in csv.DictReader(f):
            r = parse_row(raw)
            if r is None:
                skipped += 1
            else:
                rows.append(r)

    print(f"Loaded {len(rows)} settled rows ({skipped} unsettled/invalid)")
    print()
    print("=" * 78)
    print("RETROSPECTIVE EVALUATION OF SHADOW VARIANTS")
    print("=" * 78)
    print("(applies each variant's filter logic to ALL settled shadow rows)")
    print()

    print(f"  {'variant':<24}  {'n':<6}  {'wins':<5}  win%   ask%   edge      pnl")
    print("  " + "-" * 76)
    for name, (min_ask, req_straddle, req_low_vol, max_tte) in VARIANTS.items():
        survivors = [r for r in rows if passes_variant(r, min_ask, req_straddle, req_low_vol, max_tte)]
        stats(survivors, name)

    print()
    print("=" * 78)
    print("INTERPRETATION GUIDE")
    print("=" * 78)
    print("""
  Edge column = win_rate - avg_entry_price. Above breakeven = strategy has edge.
  pnl column  = sum of would_have_pnl for surviving rows (raw, no risk sizing).

  CAVEAT: These numbers are RETROSPECTIVE. They apply filters to data already
  observed. Forward-tested edge is typically 2-4pp lower because retrospective
  filters benefit from variance in the specific sample. Treat these as
  hypothesis-generating, not decisive.

  Compare:
    - current vs the new variants: do current_plus_ask40 or current_optimal
      meaningfully beat current on this dataset?
    - current_optimal vs straddle_only: does adding the ask>=40 cut on top of
      STRADDLE-only add anything, or is STRADDLE alone the dominant signal?
    - current_plus_ask40 vs tight_ask: does ask>=40 beat ask>=35? By how much?
""")


if __name__ == "__main__":
    main()
