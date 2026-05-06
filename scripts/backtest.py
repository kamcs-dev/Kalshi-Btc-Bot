#!/usr/bin/env python3
"""Backtest different strategy configurations against existing trade data.

Filters the existing trades.csv rows by TTE, min ask, and max ask to simulate
what results would have looked like under alternative settings.  Does NOT
re-simulate P&L — uses the recorded simulated_pnl and simulated_entry values
directly.

Usage:
    python scripts/backtest.py data/trades.csv
"""
from __future__ import annotations

import csv
import re
import sys
from datetime import datetime, timezone
from itertools import product
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# ── ticker → expiry (duplicated from analyze_segment.py) ──────────────────────

_MONTH_MAP = {
    "JAN": 1, "FEB": 2, "MAR": 3, "APR": 4, "MAY": 5,  "JUN": 6,
    "JUL": 7, "AUG": 8, "SEP": 9, "OCT": 10, "NOV": 11, "DEC": 12,
}
_ET = ZoneInfo("America/New_York")


def _parse_expiry(market_id: str) -> Optional[datetime]:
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


def _tte_minutes(row: dict) -> Optional[float]:
    expiry = _parse_expiry(row["market_id"])
    if expiry is None:
        return None
    tte = (expiry.timestamp() - float(row["timestamp"])) / 60.0
    return tte if tte >= 0 else None


# ── data loading ──────────────────────────────────────────────────────────────

def load_csv(path: Path) -> list[dict]:
    if not path.exists():
        print(f"Error: file not found: {path}", file=sys.stderr)
        sys.exit(1)
    with path.open(newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    return [r for r in rows if r.get("resolved") in ("YES", "NO")]


# ── filtering + stats ─────────────────────────────────────────────────────────

def filter_rows(
    rows: list[dict],
    tte_max: Optional[float],  # None = no limit; minutes
    ask_min: float,            # 0.0 = no limit; fraction
    ask_max: float,            # 1.0 = no limit; fraction
) -> list[dict]:
    out = []
    for r in rows:
        ask = float(r["simulated_entry"])
        if ask < ask_min or ask > ask_max:
            continue
        if tte_max is not None:
            tte = _tte_minutes(r)
            if tte is None or tte > tte_max:
                continue
        out.append(r)
    return out


def compute_stats(rows: list[dict]) -> Optional[dict]:
    n = len(rows)
    if n == 0:
        return None
    wins     = sum(1 for r in rows if r["resolved"] == "YES")
    win_rate = wins / n
    avg_ask  = sum(float(r["simulated_entry"]) for r in rows) / n
    edge     = win_rate - avg_ask
    net_pnl  = sum(float(r["simulated_pnl"]) for r in rows)
    return {
        "n":        n,
        "wins":     wins,
        "win_rate": win_rate,
        "avg_ask":  avg_ask,
        "edge":     edge,
        "net_pnl":  net_pnl,
        "avg_pnl":  net_pnl / n,
    }


# ── parameter grid ─────────────────────────────────────────────────────────────

TTE_CONFIGS = [
    (None,  "any  "),
    (30.0,  "<30m "),
    (15.0,  "<15m "),
]

ASK_MIN_CONFIGS = [
    (0.00, "none"),
    (0.03, "3%  "),
    (0.06, "6%  "),
    (0.10, "10% "),
]

ASK_MAX_CONFIGS = [
    (1.00, "none"),
    (0.20, "20% "),
    (0.15, "15% "),
]


# ── table printing ────────────────────────────────────────────────────────────

_HDR = (
    f"  {'TTE':<6}  {'MinAsk':<6}  {'MaxAsk':<6}  "
    f"{'N':>4}  {'W':>4}  {'Win%':>7}  {'AvgAsk':>7}  "
    f"{'Edge':>8}  {'NetP&L':>8}  {'AvgP&L':>7}"
)
_SEP = "  " + "─" * (len(_HDR) - 2)


def _row(tte_lbl: str, min_lbl: str, max_lbl: str, s: Optional[dict]) -> str:
    if s is None:
        return (
            f"  {tte_lbl:<6}  {min_lbl:<6}  {max_lbl:<6}  "
            f"{'0':>4}  {'─':>4}  {'─':>7}  {'─':>7}  "
            f"{'─':>8}  {'─':>8}  {'─':>7}"
        )
    edge_s = f"{s['edge'] * 100:+.1f}pp"
    pnl_s  = f"{s['net_pnl']:+.2f}"
    apnl_s = f"{s['avg_pnl']:+.2f}"
    return (
        f"  {tte_lbl:<6}  {min_lbl:<6}  {max_lbl:<6}  "
        f"{s['n']:>4}  {s['wins']:>4}  {s['win_rate'] * 100:>6.1f}%  {s['avg_ask'] * 100:>6.1f}%  "
        f"{edge_s:>8}  {pnl_s:>8}  {apnl_s:>7}"
    )


def print_table(results: list[tuple]) -> None:
    # results: list of (tte_lbl, min_lbl, max_lbl, stats_dict_or_None)
    sorted_results = sorted(
        results,
        key=lambda x: x[3]["edge"] if x[3] else float("-inf"),
        reverse=True,
    )

    print()
    print(_SEP)
    print("  BACKTEST  —  strategy parameter grid  (sorted by edge)")
    print(_SEP)
    print(_HDR)
    print(_SEP)
    for tte_lbl, min_lbl, max_lbl, s in sorted_results:
        print(_row(tte_lbl.strip(), min_lbl.strip(), max_lbl.strip(), s))
    print(_SEP)
    print()

    # highlight best
    best = sorted_results[0]
    if best[3]:
        s = best[3]
        print(
            f"  Best config:  TTE {best[0].strip()}  MinAsk {best[1].strip()}  MaxAsk {best[2].strip()}"
            f"  →  edge {s['edge'] * 100:+.1f}pp  win {s['win_rate'] * 100:.1f}%  N={s['n']}  P&L ${s['net_pnl']:+.2f}"
        )
        print()


# ── main ──────────────────────────────────────────────────────────────────────

def main() -> None:
    path = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("data/trades.csv")
    rows = load_csv(path)
    print(f"\n  Loaded {len(rows)} resolved trades from {path}", file=sys.stderr)

    results = []
    for (tte_val, tte_lbl), (min_val, min_lbl), (max_val, max_lbl) in product(
        TTE_CONFIGS, ASK_MIN_CONFIGS, ASK_MAX_CONFIGS
    ):
        if min_val >= max_val:
            continue  # degenerate range — no valid asks
        filtered = filter_rows(rows, tte_val, min_val, max_val)
        results.append((tte_lbl, min_lbl, max_lbl, compute_stats(filtered)))

    print_table(results)


if __name__ == "__main__":
    main()
