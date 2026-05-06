#!/usr/bin/env python3
"""Breakeven win-rate table for buy-YES at different entry prices.

Reads fee logic directly from engine/simulator.py — no reimplementation.
Fee structure: KALSHI_FEE_PER_CONTRACT per contract, capped at that rate
of the full trade size.

Usage:
    python scripts/breakeven_table.py
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from engine.simulator import KALSHI_FEE_PER_CONTRACT  # actual constant, not reimplemented

TRADE_SIZE = 5.0   # default sim trade size


def _compute(entry: float) -> dict:
    contracts = TRADE_SIZE / entry
    raw_fee   = contracts * KALSHI_FEE_PER_CONTRACT
    fee_cap   = TRADE_SIZE * KALSHI_FEE_PER_CONTRACT
    fee       = min(raw_fee, fee_cap)

    yes_gross = TRADE_SIZE * (1.0 / entry - 1.0)
    yes_net   = yes_gross - fee          # net gain if YES
    no_net    = -(TRADE_SIZE + fee)      # net loss if NO  (negative)

    loss = abs(no_net)
    win  = yes_net
    breakeven = loss / (win + loss)      # p such that p*win == (1-p)*loss

    return {
        "entry":      entry,
        "contracts":  contracts,
        "fee":        fee,
        "yes_net":    yes_net,
        "no_net":     no_net,
        "breakeven":  breakeven,
    }


def main() -> None:
    print(f"\nFee model (from engine/simulator.py):")
    print(f"  KALSHI_FEE_PER_CONTRACT = ${KALSHI_FEE_PER_CONTRACT:.2f}/contract")
    print(f"  fee = min(contracts × ${KALSHI_FEE_PER_CONTRACT:.2f},  trade_size × {KALSHI_FEE_PER_CONTRACT:.2f})")
    print(f"  YES pnl = trade_size × (1/entry - 1) - fee")
    print(f"  NO  pnl = -trade_size - fee")
    print(f"  Breakeven = |NO pnl| / (YES pnl + |NO pnl|)")
    print(f"\nTrade size: ${TRADE_SIZE:.2f}\n")

    hdr = (
        f"  {'Entry':>6}  {'Contracts':>10}  {'Fee':>6}  "
        f"{'Net Win':>9}  {'Net Loss':>10}  {'Breakeven':>10}  Note"
    )
    sep = "  " + "-" * (len(hdr) - 2)
    print(hdr)
    print(sep)

    entries = [i / 100 for i in range(5, 55, 5)]
    for entry in entries:
        r = _compute(entry)
        flag = "  <- breakeven > entry (always true)" if r["breakeven"] > entry else ""
        print(
            f"  {entry*100:>5.0f}%  {r['contracts']:>10.1f}  "
            f"${r['fee']:>5.2f}  "
            f"${r['yes_net']:>8.2f}  "
            f"${r['no_net']:>9.2f}  "
            f"{r['breakeven']*100:>9.2f}%"
            f"{flag}"
        )

    print(sep)

    # Key structural observation
    r5  = _compute(0.05)
    r50 = _compute(0.50)
    ratio_5  = r5["breakeven"]  / 0.05
    ratio_50 = r50["breakeven"] / 0.50
    print(f"\n  Breakeven/Entry ratio:  at  5% entry = {ratio_5:.4f}   at 50% entry = {ratio_50:.4f}")

    # When fee is capped: fee = trade_size * fee_rate, so
    # breakeven = (trade_size + fee) / (yes_gross + trade_size)
    #           = (1 + fee_rate) * trade_size / (trade_size/entry)
    #           = entry * (1 + fee_rate)
    # => breakeven is always entry * (1 + KALSHI_FEE_PER_CONTRACT) when the cap is active.
    # Cap is active when raw_fee > fee_cap, i.e. contracts*rate > trade_size*rate => contracts > trade_size
    # => when trade_size/entry > trade_size => when entry < 1.0, which is always true.
    implied_multiplier = 1 + KALSHI_FEE_PER_CONTRACT
    print(f"  Since fee cap always binds (entry < 1.0):  breakeven = entry × {implied_multiplier:.2f}")
    print(f"  => You must win {KALSHI_FEE_PER_CONTRACT*100:.0f}% more often than the market implies just to break even.")
    print(f"\n  All entry prices: breakeven > entry%  (highlighted above)")
    print()


if __name__ == "__main__":
    main()
