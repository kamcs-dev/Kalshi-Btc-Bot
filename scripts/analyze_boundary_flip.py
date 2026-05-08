#!/usr/bin/env python3
"""Boundary-flip isolation analysis.

Reads data/trades.csv (read-only), recomputes each trade outcome assuming
the 20% boundary-flip randomisation in simulator.py never occurred, then
prints a side-by-side comparison of the original results vs the deterministic
no-flip baseline.

Writes data/trades_no_flip.csv with all original columns plus:
  resolved_no_flip  (YES/NO)
  pnl_no_flip       (float, 4 decimals)

Usage:
    python scripts/analyze_boundary_flip.py
    python scripts/analyze_boundary_flip.py data/trades.csv
"""
from __future__ import annotations

import csv
import sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

KALSHI_FEE_PER_CONTRACT = 0.07
INPUT_CSV  = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("data/trades.csv")
OUTPUT_CSV = INPUT_CSV.parent / "trades_no_flip.csv"


# ── P&L recomputation ─────────────────────────────────────────────────────────

def _recompute(resolved_yes: bool, entry: float, contracts: float) -> tuple[float, float]:
    """Return (pnl, fees) for the given outcome, using simulator's fee formula."""
    trade_size = contracts * entry
    raw_fees   = contracts * KALSHI_FEE_PER_CONTRACT
    fee_cap    = trade_size * KALSHI_FEE_PER_CONTRACT
    fees       = min(raw_fees, fee_cap)
    gross      = trade_size * (1.0 / entry - 1.0) if resolved_yes else -trade_size
    return gross - fees, fees


# ── formatting helpers (style matches analyze_segment.py) ─────────────────────

def _sep(n: int = 72, c: str = "─") -> str:
    return c * n

LW = 34   # label width
CW = 14   # each column width
DW = 10   # delta width

def _row(label: str, v1: str, v2: str = "", delta: str = "") -> None:
    if v2 == "" and delta == "":
        print(f"  {label:<{LW}} {v1:>{CW}}")
    else:
        print(f"  {label:<{LW}} {v1:>{CW}} {v2:>{CW}} {delta:>{DW}}")

def _pct(v: float) -> str:
    return f"{v * 100:.1f}%"

def _signed_pct(v: float) -> str:
    return f"{'+' if v >= 0 else ''}{v * 100:.1f}%"

def _usd(v: float) -> str:
    return f"+${v:.2f}" if v >= 0 else f"-${abs(v):.2f}"

def _delta_pct(a: float, b: float) -> str:
    d = (b - a) * 100
    return f"{'+' if d >= 0 else ''}{d:.1f}pp"

def _delta_usd(a: float, b: float) -> str:
    d = b - a
    return f"+${d:.2f}" if d >= 0 else f"-${abs(d):.2f}"


# ── main ─────────────────────────────────────────────────────────────────────

def main() -> None:
    if not INPUT_CSV.exists():
        print(f"Error: {INPUT_CSV} not found", file=sys.stderr)
        sys.exit(1)

    with INPUT_CSV.open(newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    rows = [r for r in rows if r.get("resolved") in ("YES", "NO")]

    # ── enrich each row with no-flip outcome ──────────────────────────────────
    enriched = []
    for r in rows:
        floor_v   = float(r["floor"])
        ceiling_v = float(r["ceiling"])
        btc_res   = float(r["resolved_btc_price"])
        entry     = float(r["simulated_entry"])
        contracts = float(r["contracts"])

        no_flip_yes      = floor_v <= btc_res < ceiling_v
        resolved_no_flip = "YES" if no_flip_yes else "NO"
        pnl_no_flip, _   = _recompute(no_flip_yes, entry, contracts)
        enriched.append({**r,
                         "resolved_no_flip": resolved_no_flip,
                         "pnl_no_flip":      f"{pnl_no_flip:.4f}"})

    # ── write output CSV ──────────────────────────────────────────────────────
    if enriched:
        fieldnames = list(enriched[0].keys())
        with OUTPUT_CSV.open("w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=fieldnames)
            w.writeheader()
            w.writerows(enriched)

    # ── aggregate: original ───────────────────────────────────────────────────
    total       = len(enriched)
    orig_wins   = sum(1 for r in enriched if r["resolved"]        == "YES")
    orig_losses = total - orig_wins
    orig_wr     = orig_wins / total if total else 0.0
    orig_entries = [float(r["simulated_entry"]) for r in enriched]
    orig_avg_ask = sum(orig_entries) / total if total else 0.0
    orig_pnls    = [float(r["simulated_pnl"]) for r in enriched]
    orig_net_pnl = sum(orig_pnls)
    orig_avg_pnl = orig_net_pnl / total if total else 0.0
    orig_edge    = orig_wr - orig_avg_ask

    # ── aggregate: no-flip ────────────────────────────────────────────────────
    nf_wins   = sum(1 for r in enriched if r["resolved_no_flip"] == "YES")
    nf_losses = total - nf_wins
    nf_wr     = nf_wins / total if total else 0.0
    nf_pnls   = [float(r["pnl_no_flip"]) for r in enriched]
    nf_net_pnl = sum(nf_pnls)
    nf_avg_pnl = nf_net_pnl / total if total else 0.0
    nf_edge    = nf_wr - orig_avg_ask   # ask is the same — entry didn't change

    # ── boundary + flip breakdown ─────────────────────────────────────────────
    b_count   = sum(1 for r in enriched if r["boundary"] == "YES")
    flipped   = [r for r in enriched if r["resolved"] != r["resolved_no_flip"]]
    n_flipped = len(flipped)
    # NO→YES: natural outcome was NO (no_flip=NO), simulator flipped it to YES
    no_to_yes = sum(1 for r in flipped
                    if r["resolved_no_flip"] == "NO" and r["resolved"] == "YES")
    # YES→NO: natural outcome was YES (no_flip=YES), simulator flipped it to NO
    yes_to_no = sum(1 for r in flipped
                    if r["resolved_no_flip"] == "YES" and r["resolved"] == "NO")

    # ── print report ──────────────────────────────────────────────────────────
    W = LW + CW * 2 + DW + 8
    print()
    print(_sep(W))
    print("  BOUNDARY FLIP ISOLATION ANALYSIS")
    print(f"  Input:  {INPUT_CSV}   ({total} resolved trades)")
    print(f"  Output: {OUTPUT_CSV}")
    print(_sep(W))
    _row("", "ORIGINAL", "NO FLIP", "Delta")
    print(f"  {_sep(LW + CW * 2 + DW + 4)}")

    print("\n  OVERVIEW")
    _row("Total trades",
         str(total),                     str(total),          "")
    _row("Wins",
         str(orig_wins),                 str(nf_wins),        f"{nf_wins - orig_wins:+d}")
    _row("Losses",
         str(orig_losses),               str(nf_losses),      f"{nf_losses - orig_losses:+d}")
    _row("Win rate",
         _pct(orig_wr),                  _pct(nf_wr),         _delta_pct(orig_wr, nf_wr))
    _row("Avg ask (entry)",
         _pct(orig_avg_ask),             _pct(orig_avg_ask),  "0.0pp")
    _row("Breakeven",
         _pct(orig_avg_ask),             _pct(orig_avg_ask),  "0.0pp")
    _row("Edge",
         _signed_pct(orig_edge),         _signed_pct(nf_edge), _delta_pct(orig_edge, nf_edge))

    print("\n  P&L")
    _row("Net P&L",
         _usd(orig_net_pnl),             _usd(nf_net_pnl),    _delta_usd(orig_net_pnl, nf_net_pnl))
    _row("Avg P&L per trade",
         _usd(orig_avg_pnl),             _usd(nf_avg_pnl),    _delta_usd(orig_avg_pnl, nf_avg_pnl))

    print("\n  BOUNDARY TRADES")
    _row("Count",                        str(b_count),         str(b_count),        "")

    print("\n  FLIP ANALYSIS")
    _row("Outcomes changed by flip",     "",                   str(n_flipped),       "")
    _row("  NO→YES (natural NO, recorded YES)", "",       str(no_to_yes),       "")
    _row("  YES→NO (natural YES, recorded NO)", "",       str(yes_to_no),       "")

    print("\n  VERDICT")
    edge_survives = nf_edge > 0 and orig_edge > 0
    if not edge_survives and orig_edge > 0:
        print(f"  Edge collapses: {_signed_pct(orig_edge)} → {_signed_pct(nf_edge)} once flips are removed.")
        print(f"  The {no_to_yes} NO→YES boundary flips account for the apparent outperformance;")
        print("  the deterministic strategy has negative edge at this sample size.")
    elif edge_survives:
        print(f"  Edge survives flip removal: {_signed_pct(orig_edge)} → {_signed_pct(nf_edge)}.")
        print("  Real predictive signal present independent of boundary randomisation.")
    else:
        print(f"  Both scenarios show negative or zero edge ({_signed_pct(orig_edge)} / {_signed_pct(nf_edge)}).")
        print("  No signal detected.")

    print()
    print(_sep(W))
    print()


if __name__ == "__main__":
    main()
