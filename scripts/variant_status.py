"""
Focused shadow variant performance table.

Usage: python scripts/variant_status.py [shadow_signals.csv]

Reads shadow_signals.csv and prints a single table of variant edge vs the
current baseline, sorted by edge descending. Variant status is flagged against
the swap-candidate rule (must beat current by +5pp at n>=30).
"""
from __future__ import annotations

import csv
import sys
from pathlib import Path

# Reconfigure stdout for UTF-8 so emoji status labels render on Windows.
try:
    sys.stdout.reconfigure(encoding="utf-8")
except (AttributeError, Exception):
    pass

VARIANTS = [
    "current",
    "tight_ask",
    "straddle_only",
    "straddle_lowvol",
    "current_plus_ask40",
    "current_optimal",
    "max_filter",
    "current_optimal_tte",
    "live_v2_ask55_tte7",
    "live_v2_ask70_tte7",
    "live_v2_tte3",
    "live_v2_ask70",
]

SWAP_GAP      =  5.0
PROMISING_GAP =  3.0
DROP_GAP      = -3.0
MIN_N         = 30


def compute_stats(rows: list[dict], variant: str) -> tuple[int, int, float, float, float]:
    """Return (n, wins, win_rate, avg_ask, edge_pp) for settled rows passing variant."""
    field = f"passed_{variant}"
    subset = [
        r for r in rows
        if r.get(field, "").strip().upper() == "TRUE"
        and r.get("kalshi_result", "").strip().lower() in ("yes", "no")
    ]
    n = len(subset)
    if n == 0:
        return 0, 0, 0.0, 0.0, 0.0
    wins = sum(1 for r in subset if r.get("kalshi_result", "").strip().lower() == "yes")
    win_rate = wins / n
    asks = []
    for r in subset:
        raw = r.get("entry_ask") or r.get("simulated_entry", "")
        try:
            asks.append(float(raw))
        except (ValueError, TypeError):
            pass
    avg_ask = sum(asks) / len(asks) if asks else 0.0
    edge_pp = (win_rate - avg_ask) * 100
    return n, wins, win_rate, avg_ask, edge_pp


def status_label(n: int, gap_pp: float) -> str:
    if n < MIN_N:
        return "🟡 NEED DATA"
    if gap_pp >= SWAP_GAP:
        return "✅ SWAP CANDIDATE"
    if gap_pp >= PROMISING_GAP:
        return "🎯 PROMISING"
    if gap_pp <= DROP_GAP:
        return "❌ DROP"
    return "⚪ MARGINAL"


def main() -> None:
    path = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("data/shadow_signals.csv")
    if not path.exists():
        print(f"File not found: {path}", file=sys.stderr)
        sys.exit(1)

    rows: list[dict] = []
    total_settled = 0
    with path.open(newline="", encoding="utf-8", errors="replace") as f:
        for raw in csv.DictReader(f):
            rows.append(raw)
            if raw.get("kalshi_result", "").strip().lower() in ("yes", "no"):
                total_settled += 1

    # Compute stats for all variants
    raw_stats: dict[str, tuple[int, int, float, float, float]] = {}
    for v in VARIANTS:
        raw_stats[v] = compute_stats(rows, v)

    current_edge = raw_stats["current"][4]

    # Build table rows
    table = []
    for v in VARIANTS:
        n, wins, wr, avg_ask, edge_pp = raw_stats[v]
        gap_pp = edge_pp - current_edge
        status = status_label(n, gap_pp)
        table.append((v, n, wr, avg_ask, edge_pp, gap_pp, status))

    # Sort by edge_pp descending
    table.sort(key=lambda r: r[4], reverse=True)

    sep = "─" * 82
    print(f"VARIANT STATUS  [{path.name}]  total_settled={total_settled}")
    print(sep)
    print(f"  {'VARIANT':<22}  {'n':>4}  {'WR':>6}  {'AVG_ASK':>7}  {'EDGE':>8}  {'GAP':>8}  STATUS")
    print(sep)
    for v, n, wr, avg_ask, edge_pp, gap_pp, status in table:
        print(
            f"  {v:<22}  {n:>4}  {wr*100:>5.1f}%  {avg_ask*100:>6.1f}%"
            f"  {edge_pp:>+7.1f}pp  {gap_pp:>+7.1f}pp  {status}"
        )
    print(sep)
    print("  Rule: variant must beat current edge by +5pp at n>=30 to qualify as swap candidate.")


if __name__ == "__main__":
    main()
