#!/usr/bin/env python3
"""Boundary-flip isolation on a calibrated-vol filtered trade subset.

Reads data/replay_calibrated_vol.csv (or the file given as argv[1]).
If the column would_fire_new is present, filters to would_fire_new == TRUE;
otherwise processes all resolved trades.

For each row, recomputes the deterministic (no-flip) outcome:
    resolved_no_flip = YES if floor <= resolved_btc_price < ceiling

P&L is recomputed using the same fee formula as engine/simulator.py:
    trade_size = contracts * entry
    fees       = min(contracts * 0.07, trade_size * 0.07)
    gross      = trade_size * (1/entry - 1)  if YES
               = -trade_size                  if NO
    pnl        = gross - fees

Prints a side-by-side comparison (original with-flip vs no-flip).

Usage:
    python scripts/replay_boundary_check.py
    python scripts/replay_boundary_check.py data/some_filtered.csv
"""
from __future__ import annotations

import csv
import sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

KALSHI_FEE_PER_CONTRACT = 0.07
INPUT_CSV = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("data/replay_calibrated_vol.csv")


# ── P&L recomputation (matches engine/simulator.py and analyze_boundary_flip.py) ──

def _recompute_pnl(resolved_yes: bool, entry: float, contracts: float) -> float:
    trade_size = contracts * entry
    raw_fees   = contracts * KALSHI_FEE_PER_CONTRACT
    fee_cap    = trade_size * KALSHI_FEE_PER_CONTRACT
    fees       = min(raw_fees, fee_cap)
    gross      = trade_size * (1.0 / entry - 1.0) if resolved_yes else -trade_size
    return gross - fees


# ── formatting (matches analyze_segment.py / analyze_boundary_flip.py style) ──

LW = 34
CW = 14
DW = 10


def _sep(n: int = 72, c: str = "─") -> str:
    return c * n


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


# ── main ──────────────────────────────────────────────────────────────────────

def main() -> None:
    if not INPUT_CSV.exists():
        print(f"Error: {INPUT_CSV} not found", file=sys.stderr)
        sys.exit(1)

    with INPUT_CSV.open(newline="", encoding="utf-8") as f:
        all_rows = list(csv.DictReader(f))

    all_rows     = [r for r in all_rows if r.get("resolved") in ("YES", "NO")]
    total_before = len(all_rows)

    if total_before == 0:
        print(f"Error: no resolved trades in {INPUT_CSV}", file=sys.stderr)
        sys.exit(1)

    # Apply would_fire_new filter when the column is present
    has_fire_col = "would_fire_new" in all_rows[0]
    if has_fire_col:
        rows           = [r for r in all_rows if r.get("would_fire_new") == "TRUE"]
        subset_label   = "would_fire_new=TRUE"
    else:
        rows           = all_rows
        subset_label   = "all trades"

    total = len(rows)
    if total == 0:
        print(f"Error: no rows match filter ({subset_label}) in {INPUT_CSV}", file=sys.stderr)
        sys.exit(1)

    # ── enrich each row with deterministic no-flip outcome ────────────────────
    enriched = []
    for r in rows:
        floor_v   = float(r["floor"])
        ceiling_v = float(r["ceiling"])
        btc_res   = float(r["resolved_btc_price"])
        entry     = float(r["simulated_entry"])
        contracts = float(r["contracts"])

        no_flip_yes      = floor_v <= btc_res < ceiling_v
        resolved_no_flip = "YES" if no_flip_yes else "NO"
        pnl_no_flip      = _recompute_pnl(no_flip_yes, entry, contracts)
        enriched.append({**r,
                         "resolved_no_flip": resolved_no_flip,
                         "pnl_no_flip":      pnl_no_flip})

    # ── aggregate: original (with-flip) ──────────────────────────────────────
    orig_wins    = sum(1 for r in enriched if r["resolved"]        == "YES")
    orig_losses  = total - orig_wins
    orig_wr      = orig_wins / total
    avg_ask      = sum(float(r["simulated_entry"]) for r in enriched) / total
    orig_net_pnl = sum(float(r["simulated_pnl"])   for r in enriched)
    orig_avg_pnl = orig_net_pnl / total
    orig_edge    = orig_wr - avg_ask

    # ── aggregate: no-flip ────────────────────────────────────────────────────
    nf_wins      = sum(1 for r in enriched if r["resolved_no_flip"] == "YES")
    nf_losses    = total - nf_wins
    nf_wr        = nf_wins / total
    nf_net_pnl   = sum(r["pnl_no_flip"] for r in enriched)
    nf_avg_pnl   = nf_net_pnl / total
    nf_edge      = nf_wr - avg_ask   # avg_ask unchanged — entry didn't change

    # ── boundary + flip breakdown ─────────────────────────────────────────────
    b_count   = sum(1 for r in enriched if r["boundary"] == "YES")
    flipped   = [r for r in enriched if r["resolved"] != r["resolved_no_flip"]]
    n_flipped = len(flipped)
    no_to_yes = sum(1 for r in flipped
                    if r["resolved_no_flip"] == "NO"  and r["resolved"] == "YES")
    yes_to_no = sum(1 for r in flipped
                    if r["resolved_no_flip"] == "YES" and r["resolved"] == "NO")

    # ── surviving wins breakdown ──────────────────────────────────────────────
    wins_list    = [r for r in enriched if r["resolved"] == "YES"]
    natural_wins = sum(1 for r in wins_list if r["resolved_no_flip"] == "YES")
    flipped_wins = sum(1 for r in wins_list if r["resolved_no_flip"] == "NO")

    # ── print report ──────────────────────────────────────────────────────────
    W = LW + CW * 2 + DW + 8
    print()
    print(_sep(W))
    print("  BOUNDARY FLIP CHECK — CALIBRATED-VOL FILTERED TRADES")
    print(f"  Input:   {INPUT_CSV}  ({total_before} total → {total} {subset_label})")
    print(_sep(W))
    _row("", "ORIGINAL", "NO FLIP", "Delta")
    print(f"  {_sep(LW + CW * 2 + DW + 4)}")

    print("\n  OVERVIEW")
    _row("Total trades",
         str(total),             str(total),              "")
    _row("Wins",
         str(orig_wins),          str(nf_wins),            f"{nf_wins - orig_wins:+d}")
    _row("Losses",
         str(orig_losses),        str(nf_losses),          f"{nf_losses - orig_losses:+d}")
    _row("Win rate",
         _pct(orig_wr),           _pct(nf_wr),             _delta_pct(orig_wr, nf_wr))
    _row("Avg ask (entry)",
         _pct(avg_ask),           _pct(avg_ask),           "0.0pp")
    _row("Breakeven",
         _pct(avg_ask),           _pct(avg_ask),           "0.0pp")
    _row("Edge",
         _signed_pct(orig_edge),  _signed_pct(nf_edge),    _delta_pct(orig_edge, nf_edge))

    print("\n  P&L")
    _row("Net P&L",
         _usd(orig_net_pnl),      _usd(nf_net_pnl),        _delta_usd(orig_net_pnl, nf_net_pnl))
    _row("Avg P&L per trade",
         _usd(orig_avg_pnl),      _usd(nf_avg_pnl),        _delta_usd(orig_avg_pnl, nf_avg_pnl))

    print("\n  BOUNDARY TRADES")
    _row("Count",
         str(b_count),            str(b_count),            "")

    print("\n  FLIP ANALYSIS")
    _row("Outcomes changed by flip",            "",  str(n_flipped),  "")
    _row("  NO→YES (natural NO, recorded YES)", "",  str(no_to_yes),  "")
    _row("  YES→NO (natural YES, recorded NO)", "",  str(yes_to_no),  "")

    print("\n  SURVIVING WINS BREAKDOWN")
    _row("Total recorded wins (original)",      str(orig_wins),   "",  "")
    _row("  Natural  (no_flip=YES)",            str(natural_wins), "",  "")
    _row("  Flip-gifted  (no_flip=NO)",         str(flipped_wins), "",  "")

    print("\n  TRUE EDGE CHECK  (no-flip baseline)")
    _row("No-flip win rate",                    _pct(nf_wr),      "",  "")
    _row("Avg ask (breakeven)",                 _pct(avg_ask),    "",  "")
    _row("No-flip edge",                        _signed_pct(nf_edge), "", "")

    print("\n  VERDICT")
    edge_survives = nf_edge > 0 and orig_edge > 0
    if not edge_survives and orig_edge > 0:
        print(f"  Edge collapses: {_signed_pct(orig_edge)} → {_signed_pct(nf_edge)} once flips are removed.")
        if no_to_yes > 0:
            print(f"  The {no_to_yes} NO→YES boundary flip(s) inflate the original win rate;")
        print("  the deterministic strategy shows negative or zero edge at this sample size.")
    elif edge_survives:
        print(f"  Edge survives flip removal: {_signed_pct(orig_edge)} → {_signed_pct(nf_edge)}.")
        print("  Real predictive signal present independent of boundary randomisation.")
    else:
        print(f"  Both scenarios show negative or zero edge ({_signed_pct(orig_edge)} / {_signed_pct(nf_edge)}).")
        print("  No signal detected at this sample size.")

    print()
    print(_sep(W))
    print()


if __name__ == "__main__":
    main()
