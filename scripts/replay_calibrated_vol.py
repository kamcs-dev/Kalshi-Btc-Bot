#!/usr/bin/env python3
"""Offline replay: recompute implied probability with the calibrated-vol model.

Reads data/trades_pre_calibrated_vol.csv (signals logged under the old
static-vol + MIN_HOURS-clamp model), recomputes implied probability using:
    dynamic_hourly_vol = (vol_15m_pct / 100) * sqrt(60)
    sigma = dynamic_hourly_vol * btc_price * sqrt(raw_hours)   [no floor clamp]

Writes data/replay_calibrated_vol.csv with all original columns plus:
    implied_new, divergence_new, dynamic_hourly_vol, would_fire_new, would_fire_old

Usage:
    python scripts/replay_calibrated_vol.py
"""
from __future__ import annotations

import csv
import re
import sys
from math import sqrt
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

from scipy.stats import norm

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# ── paths / thresholds ────────────────────────────────────────────────────────

INPUT_CSV  = Path("data/trades_pre_calibrated_vol.csv")
OUTPUT_CSV = Path("data/replay_calibrated_vol.csv")

DIVERGENCE_THRESHOLD = 0.06   # matches current config
MIN_ENTRY_PRICE      = 0.10   # simulated_entry used as ask proxy

# ── ticker → expiry (copied from scripts/analyze_segment.py) ─────────────────

_MONTH_MAP = {
    "JAN": 1, "FEB": 2, "MAR": 3, "APR": 4, "MAY": 5, "JUN": 6,
    "JUL": 7, "AUG": 8, "SEP": 9, "OCT": 10, "NOV": 11, "DEC": 12,
}
_ET = ZoneInfo("America/New_York")


def _parse_expiry(market_id: str) -> Optional[datetime]:
    """Extract expiry from ticker, e.g. KXBTC-26MAY0415-B79850 → 2026-05-04 19:00 UTC."""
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
        dt_et = datetime(year, month, day, hour, 0, tzinfo=_ET)
        return dt_et.astimezone(timezone.utc)
    except ValueError:
        return None


# ── formatting ────────────────────────────────────────────────────────────────

LW = 34
VW = 16


def _sep(n: int = 72, c: str = "─") -> str:
    return c * n


def _row(label: str, value: str) -> None:
    print(f"  {label:<{LW}} {value:>{VW}}")


def _pct(v: float) -> str:
    return f"{v * 100:.1f}%"


def _signed_pct(v: float) -> str:
    return f"{'+' if v >= 0 else ''}{v * 100:.1f}%"


def _usd(v: float) -> str:
    return f"+${v:.2f}" if v >= 0 else f"-${abs(v):.2f}"


def _winrate(wins: int, total: int) -> str:
    if total == 0:
        return "--"
    return f"{wins / total * 100:.1f}%  ({wins}/{total})"


# ── per-row recomputation ─────────────────────────────────────────────────────

def _recompute(row: dict) -> dict:
    """Return new-model fields for one row; implied_new=None on any failure."""
    result: dict = {
        "implied_new":        None,
        "divergence_new":     None,
        "dynamic_hourly_vol": None,
        "would_fire_new":     "FALSE",
        "would_fire_old":     "TRUE",
        "_skip_reason":       "",
    }
    try:
        ts          = float(row["timestamp"])
        btc_price   = float(row["btc_price"])
        floor_      = float(row["floor"])
        ceiling_    = float(row["ceiling"])
        market_odds = float(row["market_odds"])
        vol_15m     = float(row["vol_15m_pct"])
        entry       = float(row["simulated_entry"])
    except (KeyError, ValueError) as exc:
        result["_skip_reason"] = f"parse_error:{exc}"
        return result

    if vol_15m <= 0:
        result["_skip_reason"] = "no_realized_vol"
        return result

    expiry = _parse_expiry(row["market_id"])
    if expiry is None:
        result["_skip_reason"] = "no_expiry"
        return result

    secs = expiry.timestamp() - ts
    if secs <= 0:
        result["_skip_reason"] = "expired_at_signal"
        return result

    raw_hours          = secs / 3600.0
    dynamic_hourly_vol = (vol_15m / 100.0) * sqrt(60.0)
    sigma              = dynamic_hourly_vol * btc_price * sqrt(raw_hours)

    lo = (floor_   - btc_price) / sigma
    hi = (ceiling_ - btc_price) / sigma
    implied_new    = float(norm.cdf(hi)) - float(norm.cdf(lo))
    divergence_new = implied_new - market_odds

    would_fire = (divergence_new >= DIVERGENCE_THRESHOLD) and (entry >= MIN_ENTRY_PRICE)

    result["implied_new"]        = implied_new
    result["divergence_new"]     = divergence_new
    result["dynamic_hourly_vol"] = dynamic_hourly_vol
    result["would_fire_new"]     = "TRUE" if would_fire else "FALSE"
    return result


# ── output CSV extra columns ──────────────────────────────────────────────────

NEW_FIELDS = [
    "implied_new", "divergence_new", "dynamic_hourly_vol",
    "would_fire_new", "would_fire_old",
]


def main() -> None:
    if not INPUT_CSV.exists():
        print(f"Error: {INPUT_CSV} not found", file=sys.stderr)
        sys.exit(1)

    with INPUT_CSV.open(newline="", encoding="utf-8") as f:
        orig_rows = list(csv.DictReader(f))

    rows = [r for r in orig_rows if r.get("resolved") in ("YES", "NO")]
    total = len(rows)
    if total == 0:
        print("Error: no resolved trades in input CSV", file=sys.stderr)
        sys.exit(1)

    # Augment each row with new-model fields
    augmented = []
    for r in rows:
        extra = _recompute(r)
        merged = {**r, **extra}
        augmented.append(merged)

    # ── write output CSV ──────────────────────────────────────────────────────
    orig_fields = list(rows[0].keys())
    out_fields  = orig_fields + NEW_FIELDS
    OUTPUT_CSV.parent.mkdir(parents=True, exist_ok=True)
    with OUTPUT_CSV.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=out_fields, extrasaction="ignore")
        writer.writeheader()
        for r in augmented:
            row_out: dict = {}
            for k in out_fields:
                v = r.get(k)
                row_out[k] = "" if v is None else v
            for field in ("implied_new", "divergence_new", "dynamic_hourly_vol"):
                v = r.get(field)
                if v is not None:
                    row_out[field] = f"{v:.4f}"
            writer.writerow(row_out)

    # ── partition rows ────────────────────────────────────────────────────────
    valid    = [r for r in augmented if r["implied_new"] is not None]
    skipped  = [r for r in augmented if r["implied_new"] is None]
    fire_new = [r for r in valid     if r["would_fire_new"] == "TRUE"]
    no_fire  = [r for r in valid     if r["would_fire_new"] == "FALSE"]

    # ── aggregate stats ───────────────────────────────────────────────────────
    def _mean(xs: list) -> float:
        return sum(xs) / len(xs) if xs else 0.0

    def _median(xs: list) -> float:
        s = sorted(xs)
        n = len(s)
        if n == 0:
            return 0.0
        return (s[n // 2 - 1] + s[n // 2]) / 2.0 if n % 2 == 0 else s[n // 2]

    def _win_pnl(group: list) -> tuple[Optional[float], float, int, int]:
        resolved = [r for r in group if r.get("resolved") in ("YES", "NO")]
        if not resolved:
            return None, 0.0, 0, 0
        wins = sum(1 for r in resolved if r["resolved"] == "YES")
        pnl  = sum(float(r["simulated_pnl"]) for r in resolved)
        return wins / len(resolved), pnl, wins, len(resolved)

    old_implieds = [float(r["implied_prob"]) for r in valid]
    new_implieds = [r["implied_new"]         for r in valid]
    old_divs     = [float(r["divergence"])   for r in valid]
    new_divs     = [r["divergence_new"]      for r in valid]
    rvols        = [r["dynamic_hourly_vol"]  for r in valid]

    mean_imp_old = _mean(old_implieds)
    mean_imp_new = _mean(new_implieds)
    mean_div_old = _mean(old_divs)
    mean_div_new = _mean(new_divs)

    n_higher = sum(1 for o, n in zip(old_implieds, new_implieds) if n > o + 1e-6)
    n_equal  = sum(1 for o, n in zip(old_implieds, new_implieds) if abs(n - o) <= 1e-6)
    n_lower  = sum(1 for o, n in zip(old_implieds, new_implieds) if n < o - 1e-6)

    rvol_min    = min(rvols) if rvols else 0.0
    rvol_max    = max(rvols) if rvols else 0.0
    rvol_median = _median(rvols)

    wr_fire, pnl_fire, wins_fire, n_fire = _win_pnl(fire_new)
    wr_no,   pnl_no,   wins_no,   n_no   = _win_pnl(no_fire)

    # ── skip breakdown ────────────────────────────────────────────────────────
    skip_counts: dict[str, int] = {}
    for r in augmented:
        sr = r.get("_skip_reason", "")
        if sr:
            skip_counts[sr] = skip_counts.get(sr, 0) + 1

    # ═════════════════════════════════════════════════════════════════════════
    print()
    print(_sep(72, "═"))
    print("  REPLAY: CALIBRATED-VOL MODEL  vs  OLD STATIC-VOL MODEL")
    print(f"  Input:  {INPUT_CSV}  ({total} resolved trades)")
    print(_sep(72, "═"))

    # ── Section 1: implied probability comparison ─────────────────────────────
    print()
    print(_sep())
    print("  OLD vs NEW IMPLIED PROBABILITY")
    print(_sep())
    _row("Valid rows (new model computed)",  f"{len(valid)} / {total}")
    for reason, cnt in sorted(skip_counts.items()):
        _row(f"  skipped ({reason})", str(cnt))

    print()
    _row("Mean implied   (old model)",       _pct(mean_imp_old))
    _row("Mean implied   (new model)",       _pct(mean_imp_new))
    _row("  Δ implied",                      f"{(mean_imp_new - mean_imp_old)*100:+.2f}pp")
    print()
    _row("Mean divergence  (old model)",     _pct(mean_div_old))
    _row("Mean divergence  (new model)",     _pct(mean_div_new))
    _row("  Δ divergence",                   f"{(mean_div_new - mean_div_old)*100:+.2f}pp")
    print()
    _row("implied_new > implied_old",        str(n_higher))
    _row("implied_new ≈ implied_old",        str(n_equal))
    _row("implied_new < implied_old",        str(n_lower))
    print()
    _row("dynamic_hourly_vol  min",          f"{rvol_min:.4f}  ({rvol_min*100:.3f}%/hr)")
    _row("dynamic_hourly_vol  median",       f"{rvol_median:.4f}  ({rvol_median*100:.3f}%/hr)")
    _row("dynamic_hourly_vol  max",          f"{rvol_max:.4f}  ({rvol_max*100:.3f}%/hr)")
    _row("  (old model used fixed)",         "0.0100  (1.000%/hr)")

    # ── Section 2: which signals still fire ───────────────────────────────────
    print()
    print(_sep())
    print("  WHICH SIGNALS WOULD STILL FIRE")
    print(f"  (threshold={DIVERGENCE_THRESHOLD:.0%}  min_entry_price={MIN_ENTRY_PRICE:.0%})")
    print(_sep())
    _row("would_fire_new = TRUE",            f"{len(fire_new)} / {total}")
    _row("would_fire_new = FALSE",           f"{len(no_fire)} / {total}")
    if skipped:
        _row("skipped (vol / expiry)",       f"{len(skipped)} / {total}")

    print()
    if wr_fire is not None:
        _row("Still-fire  win rate",         _winrate(wins_fire, n_fire))
        _row("Still-fire  net P&L",          _usd(pnl_fire))
    else:
        _row("Still-fire  win rate",         "--")

    print()
    if wr_no is not None:
        _row("Filtered-out  win rate",       _winrate(wins_no, n_no))
        _row("Filtered-out  net P&L",        _usd(pnl_no))
    else:
        _row("Filtered-out  win rate",       "--")

    # ── Section 3: direction check — 5 rows with largest |Δimplied| ──────────
    print()
    print(_sep())
    print("  DIRECTION CHECK  (5 rows with largest |Δimplied|)")
    print(_sep())

    ranked = sorted(valid, key=lambda r: abs(r["implied_new"] - float(r["implied_prob"])), reverse=True)
    top5   = ranked[:5]

    # Column widths: ticker(26) btc(10) rvol(7) impl_old(9) impl_new(9) div_old(8) div_new(8)
    print(f"  {'ticker':<26} {'btc':>10} {'rvol%':>7} {'impl_old':>9} {'impl_new':>9} {'div_old':>8} {'div_new':>8}")
    print(f"  {_sep(26+10+7+9+9+8+8+6, '─')}")
    for r in top5:
        ticker  = r["market_id"]
        # Keep last 26 chars if ticker is very long
        if len(ticker) > 26:
            ticker = ticker[-26:]
        btc     = float(r["btc_price"])
        vol     = float(r["vol_15m_pct"])
        imp_old = float(r["implied_prob"])
        imp_new = r["implied_new"]
        div_old = float(r["divergence"])
        div_new = r["divergence_new"]
        print(
            f"  {ticker:<26} {btc:>10,.0f} {vol:>6.3f}%"
            f" {imp_old*100:>8.1f}% {imp_new*100:>8.1f}%"
            f" {div_old*100:>+7.1f}% {div_new*100:>+7.1f}%"
        )

    # ── Section 4: verdict ────────────────────────────────────────────────────
    print()
    print(_sep())
    print("  VERDICT")
    print(_sep())

    delta_div_pp = (mean_div_new - mean_div_old) * 100
    fire_pct     = len(fire_new) / total * 100 if total else 0.0

    if abs(delta_div_pp) > 2.0:
        direction   = "MORE aggressive" if delta_div_pp > 0 else "LESS aggressive"
        implication = (
            "higher implied divergence → more signals at the same threshold"
            if delta_div_pp > 0
            else "lower implied divergence → fewer signals at the same threshold"
        )
        _row("Model direction",          direction)
        _row("  Δ mean divergence",      f"{delta_div_pp:+.2f}pp  —  {implication}")
    else:
        _row("Model direction",          f"similar  (Δdiv = {delta_div_pp:+.2f}pp, within ±2pp)")

    print()
    if len(fire_new) == 0:
        _row("Signal frequency",         "WARNING: 0 of 50 signals survive — model may be too conservative")
    elif fire_pct < 20:
        _row("Signal frequency",         f"WARNING: only {len(fire_new)}/{total} ({fire_pct:.0f}%) signals survive")
        _row("",                         "Signals will be rare — consider lowering threshold")
    elif fire_pct >= 80:
        _row("Signal frequency",         f"{len(fire_new)}/{total} ({fire_pct:.0f}%) — comparable to old model")
        _row("",                         "Signal volume similar; quality may differ via vol calibration")
    else:
        _row("Signal frequency",         f"{len(fire_new)}/{total} ({fire_pct:.0f}%) — reduced vs old model")
        _row("",                         "New model is more selective; check filtered-out win rate above")

    print()
    _row("Output CSV written",           str(OUTPUT_CSV))
    print()
    print(_sep(72, "═"))
    print()


if __name__ == "__main__":
    main()
