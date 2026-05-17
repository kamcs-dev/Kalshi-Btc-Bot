"""
analyze_shadow.py - Analyze the shadow signal CSV.

Reports edge per pre-committed bucket. Respects the n>=5 gating rule (per
CATCHUP.md "small n caveat" discipline) and tags out any bucket below that.

Pre-committed analyses (do NOT add new ones without updating CATCHUP.md):
  1. HIGH vs MID vs LOW vol terciles
  2. ABOVE vs STRADDLE vs BELOW bracket positions
  3. ASK 10-25% vs 25-40% vs 40-55% vs 55%+
  4. TTE 0-15m vs 15-30m vs 30-60m vs 60+m
  5. Divergence 3-6pp vs 6-9pp vs 9pp+
  6. live_filter_passed TRUE vs FALSE (overall split — sanity check)

Plus product-of-pre-committed buckets that the live filter actively cuts:
  7. HIGH vol shadow signals: would they have won?
  8. ABOVE bracket shadow signals: would they have won?
  9. ASK<25 shadow signals: would they have won?

Output is a single segment report similar to analyze_segment.py.
"""

from __future__ import annotations

import csv
import sys
from collections import defaultdict
from pathlib import Path
from typing import Optional


MIN_BUCKET_N = 5  # below this, "too small to interpret" (matches gating rule)


def parse_row(row: dict) -> Optional[dict]:
    """Parse a row, returning a normalized dict or None if unsettled."""
    result = (row.get("kalshi_result") or "").strip().upper()
    if result not in ("YES", "NO", "VOID"):
        return None  # not yet settled

    try:
        # v2 fields use .get() with defaults so v1 data still parses cleanly.
        bracket_depth_raw = row.get("bracket_depth", "").strip()
        spread_pp_raw     = row.get("spread_pp", "").strip()
        hour_raw          = row.get("hour_of_day_utc", "").strip()
        dow_raw           = row.get("day_of_week", "").strip()
        return {
            "would_have_won":  row["would_have_won"].strip().upper() == "TRUE",
            "would_have_pnl":  float(row["would_have_pnl"]),
            "simulated_entry": float(row["simulated_entry"]),
            "divergence":      float(row["divergence"]),
            "vol_15m_pct":     float(row["vol_15m_pct"]),
            "minutes_to_expiry": float(row["minutes_to_expiry"]),
            "bracket_position": row["bracket_position"].strip(),
            "live_filter_passed": row["live_filter_passed"].strip().upper() == "TRUE",
            "filter_rejection_reasons": row["filter_rejection_reasons"],
            "result": result,
            # v2 dimensions (default to None / False if missing)
            "bracket_depth":    float(bracket_depth_raw) if bracket_depth_raw else None,
            "spread_pp":        float(spread_pp_raw) if spread_pp_raw else None,
            "momentum_bucket":  row.get("momentum_bucket", "").strip() or None,
            "hour_of_day_utc":  int(hour_raw) if hour_raw else None,
            "day_of_week":      int(dow_raw) if dow_raw else None,
            "is_closest_expiry": row.get("is_closest_expiry", "").strip().upper() == "TRUE",
            "passed_current":             row.get("passed_current", "").strip().upper() == "TRUE",
            "passed_tight_ask":           row.get("passed_tight_ask", "").strip().upper() == "TRUE",
            "passed_straddle_only":       row.get("passed_straddle_only", "").strip().upper() == "TRUE",
            "passed_straddle_lowvol":     row.get("passed_straddle_lowvol", "").strip().upper() == "TRUE",
            "passed_current_plus_ask40":  row.get("passed_current_plus_ask40",  "").strip().upper() == "TRUE",
            "passed_current_optimal":     row.get("passed_current_optimal",     "").strip().upper() == "TRUE",
            "passed_max_filter":          row.get("passed_max_filter",          "").strip().upper() == "TRUE",
            "passed_current_optimal_tte": row.get("passed_current_optimal_tte", "").strip().upper() == "TRUE",
        }
    except (KeyError, ValueError):
        return None


def bucket_stats(rows: list[dict]) -> tuple[int, int, float, float]:
    """Return (n, wins, win_rate, edge_pp).

    edge_pp = win_rate - avg_entry (breakeven win rate is the avg entry price).
    """
    n = len(rows)
    if n == 0:
        return 0, 0, 0.0, 0.0
    wins = sum(1 for r in rows if r["would_have_won"])
    win_rate = wins / n
    avg_entry = sum(r["simulated_entry"] for r in rows) / n
    edge_pp = (win_rate - avg_entry) * 100
    return n, wins, win_rate * 100, edge_pp


def print_bucket(label: str, rows: list[dict]) -> None:
    n, wins, wr, edge = bucket_stats(rows)
    if n < MIN_BUCKET_N:
        print(f"  {label:<22}  (n={n} - too small)")
    else:
        print(f"  {label:<22}  {wins}/{n} ({wr:.1f}%)  edge={edge:+.1f}pp")


def main() -> None:
    path = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("data/shadow_signals.csv")
    if not path.exists():
        print(f"File not found: {path}")
        sys.exit(1)

    rows_all: list[dict] = []
    rows_unsettled = 0
    with path.open(newline="") as f:
        reader = csv.DictReader(f)
        for raw in reader:
            parsed = parse_row(raw)
            if parsed is None:
                rows_unsettled += 1
            else:
                rows_all.append(parsed)

    if not rows_all:
        print(f"No settled shadow signals yet ({rows_unsettled} unsettled rows in file)")
        return

    sep = "─" * 72
    print(sep)
    print(f"  SHADOW REPORT  [{path.name}]")
    print(sep)
    print()

    # ──────── OVERVIEW ────────
    n, wins, wr, edge = bucket_stats(rows_all)
    print("  OVERVIEW")
    print(f"  Total settled                  {n}")
    print(f"  Unsettled (no result yet)      {rows_unsettled}")
    print(f"  Wins / Losses                  {wins} / {n - wins}")
    print(f"  Win rate                       {wr:.1f}%")
    avg_entry = sum(r['simulated_entry'] for r in rows_all) / n * 100
    print(f"  Avg ask (entry)                {avg_entry:.1f}%")
    print(f"  Breakeven win rate             {avg_entry:.1f}%")
    print(f"  Edge                           {edge:+.1f}pp")
    print()

    # ──────── live filter passed vs rejected ────────
    print("  BY LIVE FILTER STATUS")
    passed = [r for r in rows_all if r["live_filter_passed"]]
    rejected = [r for r in rows_all if not r["live_filter_passed"]]
    print_bucket("Live filter passed", passed)
    print_bucket("Live filter rejected", rejected)
    print()

    # ──────── 1. Vol terciles ────────
    # Compute terciles from the actual data, not hardcoded
    vols = sorted(r["vol_15m_pct"] for r in rows_all)
    p33 = vols[len(vols) // 3] if len(vols) >= 3 else 0.02
    p66 = vols[2 * len(vols) // 3] if len(vols) >= 3 else 0.04
    print(f"  BY VOL TERCILE  (p33={p33*100:.2f}%  p66={p66*100:.2f}%)")
    low_vol  = [r for r in rows_all if r["vol_15m_pct"] <  p33]
    mid_vol  = [r for r in rows_all if p33 <= r["vol_15m_pct"] < p66]
    high_vol = [r for r in rows_all if r["vol_15m_pct"] >= p66]
    print_bucket("LOW vol", low_vol)
    print_bucket("MID vol", mid_vol)
    print_bucket("HIGH vol", high_vol)
    print()

    # ──────── 2. Bracket position ────────
    print("  BY BRACKET POSITION")
    pos_groups = defaultdict(list)
    for r in rows_all:
        pos_groups[r["bracket_position"]].append(r)
    for pos in ["STRADDLE", "BELOW", "ABOVE"]:
        print_bucket(pos, pos_groups.get(pos, []))
    print()

    # ──────── 3. Ask buckets ────────
    print("  BY ENTRY ASK")
    ask_buckets = [
        ("3-10%",   lambda x: 0.03 <= x < 0.10),
        ("10-25%",  lambda x: 0.10 <= x < 0.25),
        ("25-40%",  lambda x: 0.25 <= x < 0.40),
        ("40-55%",  lambda x: 0.40 <= x < 0.55),
        ("55-70%",  lambda x: 0.55 <= x < 0.70),
        ("70%+",    lambda x: x >= 0.70),
    ]
    for label, pred in ask_buckets:
        bucket = [r for r in rows_all if pred(r["simulated_entry"])]
        print_bucket(label, bucket)
    print()

    # ──────── 4. TTE buckets ────────
    print("  BY TIME TO EXPIRY")
    tte_buckets = [
        ("0-15m",  lambda x: x < 15),
        ("15-30m", lambda x: 15 <= x < 30),
        ("30-60m", lambda x: 30 <= x < 60),
        ("60m+",   lambda x: x >= 60),
    ]
    for label, pred in tte_buckets:
        bucket = [r for r in rows_all if pred(r["minutes_to_expiry"])]
        print_bucket(label, bucket)
    print()

    # ──────── 5. Divergence buckets ────────
    print("  BY DIVERGENCE")
    div_buckets = [
        ("3-6pp",  lambda x: 0.03 <= x < 0.06),
        ("6-9pp",  lambda x: 0.06 <= x < 0.09),
        ("9pp+",   lambda x: x >= 0.09),
    ]
    for label, pred in div_buckets:
        bucket = [r for r in rows_all if pred(r["divergence"])]
        print_bucket(label, bucket)
    print()

    # ──────── 7-9. Filter cut validation ────────
    print("  FILTER CUT VALIDATION (would the rejected trades have lost?)")
    hv = [r for r in rows_all if "HIGH_VOL" in r["filter_rejection_reasons"]]
    above = [r for r in rows_all if "ABOVE" in r["filter_rejection_reasons"]]
    ask_lt_25 = [r for r in rows_all if "ASK_LT_25" in r["filter_rejection_reasons"]]
    print_bucket("HIGH_VOL rejects", hv)
    print_bucket("ABOVE rejects", above)
    print_bucket("ASK_LT_25 rejects", ask_lt_25)
    print()

    # ──────── v2: bracket depth buckets ────────
    rows_with_depth = [r for r in rows_all if r.get("bracket_depth") is not None]
    if rows_with_depth:
        print("  BY BRACKET DEPTH ($ from BTC to nearest edge)")
        depth_buckets = [
            ("0-25",   lambda x: x < 25),
            ("25-50",  lambda x: 25 <= x < 50),
            ("50-100", lambda x: 50 <= x < 100),
            ("100+",   lambda x: x >= 100),
        ]
        for label, pred in depth_buckets:
            bucket = [r for r in rows_with_depth if pred(r["bracket_depth"])]
            print_bucket(label, bucket)
        print()

    # ──────── v2: momentum bucket ────────
    rows_with_mom = [r for r in rows_all if r.get("momentum_bucket")]
    if rows_with_mom:
        print("  BY MOMENTUM BUCKET")
        for mb in ("UP", "FLAT", "DOWN"):
            bucket = [r for r in rows_with_mom if r["momentum_bucket"] == mb]
            print_bucket(mb, bucket)
        print()

    # ──────── v2: filter variant comparison ────────
    _all_variant_fields = [
        "passed_current", "passed_tight_ask",
        "passed_straddle_only", "passed_straddle_lowvol",
        "passed_current_plus_ask40", "passed_current_optimal",
        "passed_max_filter", "passed_current_optimal_tte",
    ]
    any_variant_data = any(
        any(r.get(f) for f in _all_variant_fields)
        for r in rows_all
    )
    if any_variant_data:
        print("  BY FILTER VARIANT (forward-test parallel configurations)")
        _new_fields = {
            "passed_current_plus_ask40", "passed_current_optimal",
            "passed_max_filter", "passed_current_optimal_tte",
        }
        variant_buckets = [
            ("current",              "passed_current"),
            ("tight_ask",            "passed_tight_ask"),
            ("straddle_only",        "passed_straddle_only"),
            ("straddle_lowvol",      "passed_straddle_lowvol"),
            ("current_plus_ask40",   "passed_current_plus_ask40"),
            ("current_optimal",      "passed_current_optimal"),
            ("max_filter",           "passed_max_filter"),
            ("current_optimal_tte",  "passed_current_optimal_tte"),
        ]
        for label, field in variant_buckets:
            bucket = [r for r in rows_all if r.get(field)]
            if len(bucket) == 0 and field in _new_fields:
                print(f"  {label:<22}  (n=0 - newly added variant, sample grows forward)")
            else:
                print_bucket(label, bucket)
        print()

    print(sep)


if __name__ == "__main__":
    main()
