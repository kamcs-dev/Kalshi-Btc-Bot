#!/usr/bin/env python3
"""Segment analysis for paper-trade CSV logs.

Usage:
    python scripts/analyze_segment.py data/trades.csv
    python scripts/analyze_segment.py data/seg1.csv data/seg2.csv
"""
from __future__ import annotations

import csv
import re
import sys
from collections import defaultdict

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

MIN_BUCKET_SIZE = 5   # buckets with fewer trades show a "too small" warning


# ── ticker → expiry ───────────────────────────────────────────────────────────

_MONTH_MAP = {
    "JAN": 1, "FEB": 2, "MAR": 3, "APR": 4, "MAY": 5,  "JUN": 6,
    "JUL": 7, "AUG": 8, "SEP": 9, "OCT": 10, "NOV": 11, "DEC": 12,
}
_ET = ZoneInfo("America/New_York")

def _parse_expiry(market_id: str) -> Optional[datetime]:
    """Extract expiry from ticker, e.g. KXBTC-26MAY0415-B79850 → 2026-05-04 19:00 UTC.

    The hour component is US Eastern Time (ET); the returned datetime is UTC-aware.
    Format: KX{ASSET}-{YY}{MON}{DD}{HH}-B{floor}
    """
    m = re.match(r"^KX[A-Z]+-(\d{2})([A-Z]{3})(\d{2,4})-B", market_id)
    if not m:
        return None
    yy, mon, rest = m.groups()
    month = _MONTH_MAP.get(mon.upper())
    if not month:
        return None
    year = 2000 + int(yy)
    try:
        if len(rest) == 4:          # DDHH — intraday contract
            day, hour = int(rest[:2]), int(rest[2:])
        else:                        # DD — daily contract, closes at end of day ET
            day, hour = int(rest), 23
        dt_et = datetime(year, month, day, hour, 0, tzinfo=_ET)
        return dt_et.astimezone(timezone.utc)
    except ValueError:
        return None


# ── core computation ──────────────────────────────────────────────────────────

def analyze(rows: list[dict]) -> dict:
    total = len(rows)
    if total == 0:
        return {"total": 0, "empty": True}

    wins     = sum(1 for r in rows if r["resolved"] == "YES")
    losses   = total - wins
    win_rate = wins / total

    entries    = [float(r["simulated_entry"]) for r in rows]
    avg_ask    = sum(entries) / total
    breakeven  = avg_ask
    edge       = win_rate - breakeven

    pnls       = [float(r["simulated_pnl"]) for r in rows]
    fee_vals   = [float(r["fees"])          for r in rows]
    net_pnl    = sum(pnls)
    total_fees = sum(fee_vals)
    gross_pnl  = net_pnl + total_fees
    avg_pnl    = net_pnl / total
    best_win   = max(pnls)
    worst_loss = min(pnls)

    # ── by asset ──────────────────────────────────────────────────────────────
    asset_rows: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        mid   = r["market_id"]
        asset = "KXBTC" if mid.startswith("KXBTC") else ("KXETH" if mid.startswith("KXETH") else "OTHER")
        asset_rows[asset].append(r)
    by_asset = {
        a: {"total": len(g), "wins": sum(1 for r in g if r["resolved"] == "YES")}
        for a, g in asset_rows.items()
    }

    # ── by time-to-expiry bucket (calibrated-vol regime: ≤15m window) ─────────
    tte_wins:  dict[str, int] = defaultdict(int)
    tte_total: dict[str, int] = defaultdict(int)
    for r in rows:
        expiry = _parse_expiry(r["market_id"])
        if expiry is None:
            bucket = "unknown"
        else:
            tte_min = (expiry.timestamp() - float(r["timestamp"])) / 60.0
            if tte_min < 0:
                bucket = "unknown"
            elif tte_min < 3:
                bucket = "0-3m"
            elif tte_min < 7:
                bucket = "3-7m"
            elif tte_min < 12:
                bucket = "7-12m"
            else:
                bucket = "12-15m"
        tte_total[bucket] += 1
        if r["resolved"] == "YES":
            tte_wins[bucket] += 1
    by_tte = {b: {"total": tte_total[b], "wins": tte_wins[b]} for b in tte_total}

    # ── by ask price bucket (calibrated-vol regime: high-ask contracts) ────────
    ask_wins:  dict[str, int] = defaultdict(int)
    ask_total: dict[str, int] = defaultdict(int)
    for r in rows:
        ask = float(r["simulated_entry"])
        if ask < 0.25:
            bucket = "10-25%"
        elif ask < 0.40:
            bucket = "25-40%"
        elif ask < 0.55:
            bucket = "40-55%"
        elif ask < 0.70:
            bucket = "55-70%"
        else:
            bucket = "70%+"
        ask_total[bucket] += 1
        if r["resolved"] == "YES":
            ask_wins[bucket] += 1
    by_ask = {b: {"total": ask_total[b], "wins": ask_wins[b]} for b in ask_total}

    # ── by bracket position relative to BTC at signal time ────────────────────
    # BELOW:    ceiling <= btc_price  (bracket entirely below price)
    # ABOVE:    floor > btc_price     (bracket entirely above price)
    # STRADDLE: floor <= btc_price < ceiling  (BTC is inside the bracket)
    pos_wins:  dict[str, int] = defaultdict(int)
    pos_total: dict[str, int] = defaultdict(int)
    for r in rows:
        try:
            btc     = float(r["btc_price"])
            floor_v = float(r["floor"])
            ceil_v  = float(r["ceiling"])
        except (KeyError, ValueError, TypeError):
            continue
        if ceil_v <= btc:
            bucket = "BELOW"
        elif floor_v > btc:
            bucket = "ABOVE"
        else:
            bucket = "STRADDLE"
        pos_total[bucket] += 1
        if r["resolved"] == "YES":
            pos_wins[bucket] += 1
    by_position = {b: {"total": pos_total[b], "wins": pos_wins[b]} for b in pos_total}

    # ── by realized vol tercile ────────────────────────────────────────────────
    vol_pairs: list[tuple[int, float]] = []
    for i, r in enumerate(rows):
        raw = r.get("vol_15m_pct", "")
        if raw not in (None, ""):
            try:
                vol_pairs.append((i, float(raw)))
            except ValueError:
                pass
    by_vol_tercile: dict[str, dict] = {}
    if len(vol_pairs) >= 3:
        sorted_vols = sorted(vol_pairs, key=lambda x: x[1])
        n_v    = len(sorted_vols)
        lo_cut = n_v // 3
        hi_cut = 2 * n_v // 3
        t_map: dict[int, str] = {}
        for rank, (idx, _) in enumerate(sorted_vols):
            t_map[idx] = "LOW" if rank < lo_cut else ("MID" if rank < hi_cut else "HIGH")
        vt_wins:  dict[str, int] = defaultdict(int)
        vt_total: dict[str, int] = defaultdict(int)
        for i, r in enumerate(rows):
            if i not in t_map:
                continue
            t = t_map[i]
            vt_total[t] += 1
            if r["resolved"] == "YES":
                vt_wins[t] += 1
        by_vol_tercile = {t: {"total": vt_total[t], "wins": vt_wins[t]} for t in vt_total}

    # ── boundary ──────────────────────────────────────────────────────────────
    boundary_rows = [r for r in rows if r["boundary"] == "YES"]
    b_total = len(boundary_rows)
    b_wins  = sum(1 for r in boundary_rows if r["resolved"] == "YES")

    # ── signals by hour of day (UTC) ─────────────────────────────────────────
    by_hour: dict[int, int] = defaultdict(int)
    for r in rows:
        h = datetime.fromtimestamp(float(r["timestamp"]), tz=timezone.utc).hour
        by_hour[h] += 1

    return {
        "total":          total,
        "wins":           wins,
        "losses":         losses,
        "win_rate":       win_rate,
        "avg_ask":        avg_ask,
        "breakeven":      breakeven,
        "edge":           edge,
        "net_pnl":        net_pnl,
        "total_fees":     total_fees,
        "gross_pnl":      gross_pnl,
        "avg_pnl":        avg_pnl,
        "best_win":       best_win,
        "worst_loss":     worst_loss,
        "by_asset":       by_asset,
        "by_tte":         by_tte,
        "by_ask":         by_ask,
        "by_position":    by_position,
        "by_vol_tercile": by_vol_tercile,
        "b_total":        b_total,
        "b_wins":         b_wins,
        "by_hour":        by_hour,
    }


# ── formatting helpers ────────────────────────────────────────────────────────

def _pct(v: float) -> str:
    return f"{v * 100:.1f}%"

def _signed_pct(v: float) -> str:
    return f"{'+' if v >= 0 else ''}{v * 100:.1f}%"

def _usd(v: float) -> str:
    return f"+${v:.2f}" if v >= 0 else f"-${abs(v):.2f}"

def _winrate(wins: int, total: int) -> str:
    if total == 0:
        return "--"
    return f"{wins}/{total} ({wins/total*100:.1f}%)"

def _gated_winrate(wins: int, total: int) -> str:
    """Win rate with a guard: buckets smaller than MIN_BUCKET_SIZE get a warning."""
    if total == 0:
        return "--"
    if total < MIN_BUCKET_SIZE:
        return f"(n={total} — too small)"
    return f"{wins}/{total} ({wins/total*100:.1f}%)"

def _sep(n: int = 72, c: str = "─") -> str:
    return c * n


# ── single report ─────────────────────────────────────────────────────────────

LW = 26   # label width
VW = 16   # value width

def _row(label: str, value: str) -> None:
    print(f"  {label:<{LW}} {value:>{VW}}")

def print_report(s: dict, label: str = "") -> None:
    if s.get("empty"):
        print(f"\n  [{label}]  (no trades)\n")
        return

    title = f"  SEGMENT REPORT  [{label}]" if label else "  SEGMENT REPORT"
    print()
    print(_sep())
    print(title)
    print(_sep())

    print("\n  OVERVIEW")
    _row("Total trades",        str(s["total"]))
    _row("Wins / Losses",       f"{s['wins']} / {s['losses']}")
    _row("Win rate",            _pct(s["win_rate"]))
    _row("Avg ask (entry)",     _pct(s["avg_ask"]))
    _row("Breakeven win rate",  _pct(s["breakeven"]))
    _row("Edge",                _signed_pct(s["edge"]))

    print("\n  P&L")
    _row("Net P&L",             _usd(s["net_pnl"]))
    _row("Fees paid",           f"${s['total_fees']:.2f}")
    _row("Gross P&L (pre-fee)", _usd(s["gross_pnl"]))
    _row("Avg P&L per trade",   _usd(s["avg_pnl"]))
    _row("Best win",            _usd(s["best_win"]))
    _row("Worst loss",          _usd(s["worst_loss"]))

    print("\n  BY ASSET")
    for asset in ("KXBTC", "KXETH", "OTHER"):
        d = s["by_asset"].get(asset)
        if d:
            _row(asset, _gated_winrate(d["wins"], d["total"]))

    print("\n  BY TIME TO EXPIRY")
    for bucket in ("0-3m", "3-7m", "7-12m", "12-15m", "unknown"):
        d = s["by_tte"].get(bucket)
        if d:
            _row(bucket, _gated_winrate(d["wins"], d["total"]))

    print("\n  BY ENTRY PRICE (ASK)")
    for bucket in ("10-25%", "25-40%", "40-55%", "55-70%", "70%+"):
        d = s["by_ask"].get(bucket)
        if d:
            _row(bucket, _gated_winrate(d["wins"], d["total"]))

    print("\n  BY BRACKET POSITION")
    for bucket in ("STRADDLE", "ABOVE", "BELOW"):
        d = s["by_position"].get(bucket)
        if d:
            _row(bucket, _gated_winrate(d["wins"], d["total"]))

    print("\n  BY REALIZED VOL TERCILE")
    if s["by_vol_tercile"]:
        for bucket in ("LOW", "MID", "HIGH"):
            d = s["by_vol_tercile"].get(bucket)
            if d:
                _row(bucket, _gated_winrate(d["wins"], d["total"]))
    else:
        _row("(no vol data)", "--")

    print("\n  BOUNDARY TRADES")
    _row("Count", str(s["b_total"]))
    if s["b_total"] > 0:
        _row("Win rate", _gated_winrate(s["b_wins"], s["b_total"]))

    print("\n  SIGNALS BY HOUR (UTC)")
    max_count = max(s["by_hour"].values(), default=1) or 1
    for h in range(24):
        n = s["by_hour"].get(h, 0)
        if n == 0:
            continue
        bar = "█" * round(20 * n / max_count)
        print(f"  {h:02d}:00  {bar:<20}  {n}")

    print()
    print(_sep())
    print()


# ── comparison report ─────────────────────────────────────────────────────────

CLW = 28   # label
CCW = 18   # each column
CDW = 10   # delta

def _crow(label: str, v1: str, v2: str, delta: str = "") -> None:
    print(f"  {label:<{CLW}} {v1:>{CCW}} {v2:>{CCW}} {delta:>{CDW}}")

def _delta_pct(a: float, b: float) -> str:
    d = (b - a) * 100
    return f"{'+' if d >= 0 else ''}{d:.1f}pp"

def _delta_usd(a: float, b: float) -> str:
    d = b - a
    return f"+${d:.2f}" if d >= 0 else f"-${abs(d):.2f}"

def _delta_n(a: float, b: float) -> str:
    d = b - a
    return f"{'+' if d >= 0 else ''}{d:.0f}"

def _safe_wr(d: dict) -> Optional[float]:
    """Return win rate as float only if bucket meets MIN_BUCKET_SIZE; else None."""
    total = d.get("total", 0)
    if total < MIN_BUCKET_SIZE:
        return None
    return d["wins"] / total if total else None

def print_comparison(s1: dict, s2: dict, label1: str, label2: str) -> None:
    print()
    print(_sep(CLW + CCW * 2 + CDW + 8))
    print("  SEGMENT COMPARISON")
    print(_sep(CLW + CCW * 2 + CDW + 8))
    _crow("", label1, label2, "Delta")
    print(f"  {_sep(CLW + CCW * 2 + CDW + 4, '─')}")

    if s1.get("empty") or s2.get("empty"):
        if s1.get("empty"):
            print(f"\n  {label1}: no trades")
        if s2.get("empty"):
            print(f"\n  {label2}: no trades")
        print()
        return

    print("\n  OVERVIEW")
    _crow("Trades",      str(s1["total"]),         str(s2["total"]),         _delta_n(s1["total"], s2["total"]))
    _crow("Wins",        str(s1["wins"]),           str(s2["wins"]),           _delta_n(s1["wins"], s2["wins"]))
    _crow("Losses",      str(s1["losses"]),         str(s2["losses"]),         _delta_n(s1["losses"], s2["losses"]))
    _crow("Win rate",    _pct(s1["win_rate"]),      _pct(s2["win_rate"]),      _delta_pct(s1["win_rate"], s2["win_rate"]))
    _crow("Avg ask",     _pct(s1["avg_ask"]),       _pct(s2["avg_ask"]),       _delta_pct(s1["avg_ask"], s2["avg_ask"]))
    _crow("Breakeven",   _pct(s1["breakeven"]),     _pct(s2["breakeven"]),     _delta_pct(s1["breakeven"], s2["breakeven"]))
    _crow("Edge",        _signed_pct(s1["edge"]),   _signed_pct(s2["edge"]),   _delta_pct(s1["edge"], s2["edge"]))

    print("\n  P&L")
    _crow("Net P&L",     _usd(s1["net_pnl"]),       _usd(s2["net_pnl"]),       _delta_usd(s1["net_pnl"], s2["net_pnl"]))
    _crow("Fees paid",   f"${s1['total_fees']:.2f}", f"${s2['total_fees']:.2f}", _delta_usd(s1["total_fees"], s2["total_fees"]))
    _crow("Gross P&L",   _usd(s1["gross_pnl"]),     _usd(s2["gross_pnl"]),     _delta_usd(s1["gross_pnl"], s2["gross_pnl"]))
    _crow("Avg P&L/trade", _usd(s1["avg_pnl"]),     _usd(s2["avg_pnl"]),       _delta_usd(s1["avg_pnl"], s2["avg_pnl"]))
    _crow("Best win",    _usd(s1["best_win"]),       _usd(s2["best_win"]),      _delta_usd(s1["best_win"], s2["best_win"]))
    _crow("Worst loss",  _usd(s1["worst_loss"]),     _usd(s2["worst_loss"]),    _delta_usd(s1["worst_loss"], s2["worst_loss"]))

    print("\n  BY ASSET")
    for asset in sorted(set(s1["by_asset"]) | set(s2["by_asset"])):
        d1 = s1["by_asset"].get(asset, {"wins": 0, "total": 0})
        d2 = s2["by_asset"].get(asset, {"wins": 0, "total": 0})
        wr1, wr2 = _safe_wr(d1), _safe_wr(d2)
        delta = _delta_pct(wr1, wr2) if wr1 is not None and wr2 is not None else ""
        _crow(asset, _gated_winrate(d1["wins"], d1["total"]), _gated_winrate(d2["wins"], d2["total"]), delta)

    print("\n  BY TIME TO EXPIRY")
    for bucket in ("0-3m", "3-7m", "7-12m", "12-15m", "unknown"):
        d1 = s1["by_tte"].get(bucket, {"wins": 0, "total": 0})
        d2 = s2["by_tte"].get(bucket, {"wins": 0, "total": 0})
        if not d1["total"] and not d2["total"]:
            continue
        wr1, wr2 = _safe_wr(d1), _safe_wr(d2)
        delta = _delta_pct(wr1, wr2) if wr1 is not None and wr2 is not None else ""
        _crow(bucket, _gated_winrate(d1["wins"], d1["total"]), _gated_winrate(d2["wins"], d2["total"]), delta)

    print("\n  BY ENTRY PRICE (ASK)")
    for bucket in ("10-25%", "25-40%", "40-55%", "55-70%", "70%+"):
        d1 = s1["by_ask"].get(bucket, {"wins": 0, "total": 0})
        d2 = s2["by_ask"].get(bucket, {"wins": 0, "total": 0})
        if not d1["total"] and not d2["total"]:
            continue
        wr1, wr2 = _safe_wr(d1), _safe_wr(d2)
        delta = _delta_pct(wr1, wr2) if wr1 is not None and wr2 is not None else ""
        _crow(bucket, _gated_winrate(d1["wins"], d1["total"]), _gated_winrate(d2["wins"], d2["total"]), delta)

    print("\n  BY BRACKET POSITION")
    for bucket in ("STRADDLE", "ABOVE", "BELOW"):
        d1 = s1["by_position"].get(bucket, {"wins": 0, "total": 0})
        d2 = s2["by_position"].get(bucket, {"wins": 0, "total": 0})
        if not d1["total"] and not d2["total"]:
            continue
        wr1, wr2 = _safe_wr(d1), _safe_wr(d2)
        delta = _delta_pct(wr1, wr2) if wr1 is not None and wr2 is not None else ""
        _crow(bucket, _gated_winrate(d1["wins"], d1["total"]), _gated_winrate(d2["wins"], d2["total"]), delta)

    print("\n  BY REALIZED VOL TERCILE")
    any_vol = False
    for bucket in ("LOW", "MID", "HIGH"):
        d1 = s1["by_vol_tercile"].get(bucket, {"wins": 0, "total": 0})
        d2 = s2["by_vol_tercile"].get(bucket, {"wins": 0, "total": 0})
        if not d1["total"] and not d2["total"]:
            continue
        any_vol = True
        wr1, wr2 = _safe_wr(d1), _safe_wr(d2)
        delta = _delta_pct(wr1, wr2) if wr1 is not None and wr2 is not None else ""
        _crow(bucket, _gated_winrate(d1["wins"], d1["total"]), _gated_winrate(d2["wins"], d2["total"]), delta)
    if not any_vol:
        print("  (no vol data in either file)")

    print("\n  BOUNDARY TRADES")
    _crow("Count", str(s1["b_total"]), str(s2["b_total"]), _delta_n(s1["b_total"], s2["b_total"]))
    bwr1 = s1["b_wins"] / s1["b_total"] if s1["b_total"] >= MIN_BUCKET_SIZE else None
    bwr2 = s2["b_wins"] / s2["b_total"] if s2["b_total"] >= MIN_BUCKET_SIZE else None
    if s1["b_total"] > 0 or s2["b_total"] > 0:
        _crow(
            "Win rate",
            _gated_winrate(s1["b_wins"], s1["b_total"]) if s1["b_total"] else "--",
            _gated_winrate(s2["b_wins"], s2["b_total"]) if s2["b_total"] else "--",
            _delta_pct(bwr1, bwr2) if bwr1 is not None and bwr2 is not None else "",
        )

    print("\n  SIGNALS BY HOUR (UTC)")
    all_counts = list(s1["by_hour"].values()) + list(s2["by_hour"].values())
    max_count  = max(all_counts, default=1) or 1
    print(f"  {'':>{CLW}} {'[ ' + label1 + ' ]':>{CCW}} {'[ ' + label2 + ' ]':>{CCW}} {'Δ':>{CDW}}")
    for h in range(24):
        c1 = s1["by_hour"].get(h, 0)
        c2 = s2["by_hour"].get(h, 0)
        if c1 == 0 and c2 == 0:
            continue
        b1 = "█" * round(10 * c1 / max_count)
        b2 = "█" * round(10 * c2 / max_count)
        d  = c2 - c1
        print(f"  {h:02d}:00  {b1:<10} {c1:>4}    {b2:<10} {c2:>4}    {'+' if d >= 0 else ''}{d:>4}")

    print()
    print(_sep(CLW + CCW * 2 + CDW + 8))
    print()


# ── I/O ───────────────────────────────────────────────────────────────────────

def load_csv(path: Path) -> list[dict]:
    if not path.exists():
        print(f"Error: file not found: {path}", file=sys.stderr)
        sys.exit(1)
    with path.open(newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    # Skip header-only or completely empty files; exclude VOIDED trades
    return [r for r in rows if r.get("resolved") in ("YES", "NO")]


def main() -> None:
    if len(sys.argv) < 2:
        print("Usage: analyze_segment.py <trades.csv> [trades2.csv]", file=sys.stderr)
        sys.exit(1)

    path1 = Path(sys.argv[1])
    rows1 = load_csv(path1)
    stats1 = analyze(rows1)

    if len(sys.argv) >= 3:
        path2 = Path(sys.argv[2])
        rows2 = load_csv(path2)
        stats2 = analyze(rows2)
        print_comparison(stats1, stats2, label1=path1.name, label2=path2.name)
    else:
        print_report(stats1, label=path1.name)


if __name__ == "__main__":
    main()
