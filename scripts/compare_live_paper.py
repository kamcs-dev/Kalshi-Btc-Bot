#!/usr/bin/env python3
"""Compare data/live_trades.csv against data/trades.csv for live vs paper validation.

Usage:
    python scripts/compare_live_paper.py [--live FILE] [--paper FILE]
"""
from __future__ import annotations

import argparse
import csv
import re
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

LIVE_PATH  = Path("data/live_trades.csv")
PAPER_PATH = Path("data/trades.csv")
MIN_N      = 5   # minimum bucket size before we suppress the win rate

_MONTH_MAP = {
    "JAN": 1, "FEB": 2, "MAR": 3, "APR": 4, "MAY": 5,  "JUN": 6,
    "JUL": 7, "AUG": 8, "SEP": 9, "OCT": 10, "NOV": 11, "DEC": 12,
}
_ET = ZoneInfo("America/New_York")


# ── ticker helpers ─────────────────────────────────────────────────────────────

def _parse_expiry(ticker: str) -> Optional[datetime]:
    m = re.match(r"^KX[A-Z]+-(\d{2})([A-Z]{3})(\d{2,4})-[BT]", ticker)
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


def _tte_bucket(ticker: str, placed_ts: float) -> str:
    expiry = _parse_expiry(ticker)
    if expiry is None:
        return "unknown"
    tte_min = (expiry.timestamp() - placed_ts) / 60.0
    if tte_min < 0:
        return "unknown"
    if tte_min < 3:
        return "0-3m"
    if tte_min < 7:
        return "3-7m"
    if tte_min < 12:
        return "7-12m"
    return "12-15m"


def _ask_bucket(frac: float) -> str:
    if frac < 0.25:
        return "<25%"
    if frac < 0.40:
        return "25-40%"
    if frac < 0.55:
        return "40-55%"
    if frac < 0.70:
        return "55-70%"
    return "70%+"


# ── parsing ────────────────────────────────────────────────────────────────────

def _parse_live(path: Path) -> dict:
    """Parse live_trades.csv into placed/settled/filled/unfilled buckets.

    filled   = order_ids with both PLACED and SETTLED where pnl_usd != 0
    unfilled = PLACED rows with no SETTLED or SETTLED with pnl_usd == 0
    """
    if not path.exists() or path.stat().st_size == 0:
        return {"placed": {}, "settled": {}, "filled": [], "unfilled": []}

    placed:  dict[str, dict] = {}
    settled: dict[str, dict] = {}
    try:
        with path.open(newline="", encoding="utf-8", errors="replace") as f:
            for row in csv.DictReader(f):
                evt = row.get("event_type", "")
                oid = row.get("order_id", "")
                if not oid:
                    continue
                if evt == "PLACED":
                    try:
                        placed[oid] = {
                            "ticker":         row["ticker"],
                            "price_cents":    int(row.get("price_cents") or 0),
                            "placed_ts":      float(row.get("timestamp") or 0),
                            "trade_size_usd": float(row.get("trade_size_usd") or 0),
                        }
                    except (ValueError, KeyError):
                        pass
                elif evt == "SETTLED":
                    try:
                        settled[oid] = {
                            "result":    (row.get("result") or "").upper(),
                            "pnl_usd":  float(row.get("pnl_usd") or 0),
                            "timestamp": float(row.get("timestamp") or 0),
                        }
                    except (ValueError, KeyError):
                        pass
    except OSError:
        pass

    filled:   list[dict] = []
    unfilled: list[dict] = []
    for oid, p in placed.items():
        s = settled.get(oid)
        if s and s["pnl_usd"] != 0.0:
            merged = dict(p)
            merged.update(s)
            merged["order_id"] = oid
            filled.append(merged)
        else:
            unfilled.append(dict(p, order_id=oid, has_settled=(s is not None)))

    return {"placed": placed, "settled": settled, "filled": filled, "unfilled": unfilled}


def _parse_paper(path: Path) -> list[dict]:
    """Return settled paper trades (YES/NO only, no VOIDED)."""
    if not path.exists() or path.stat().st_size == 0:
        return []
    try:
        with path.open(newline="", encoding="utf-8", errors="replace") as f:
            return [r for r in csv.DictReader(f) if r.get("resolved") in ("YES", "NO")]
    except OSError:
        return []


# ── statistics ────────────────────────────────────────────────────────────────

def _live_stats(filled: list[dict]) -> dict:
    if not filled:
        return {"n": 0, "wins": 0, "wr": 0.0, "avg_ask": 0.0, "edge": 0.0, "net_pnl": 0.0, "empty": True}
    n    = len(filled)
    wins = sum(1 for t in filled if t["result"] == "YES")
    asks = [t["price_cents"] / 100.0 for t in filled]
    avg_ask = sum(asks) / n
    wr      = wins / n
    return {
        "n": n, "wins": wins, "wr": wr,
        "avg_ask": avg_ask, "edge": wr - avg_ask,
        "net_pnl": sum(t["pnl_usd"] for t in filled),
        "empty": False,
    }


def _paper_stats(rows: list[dict]) -> dict:
    if not rows:
        return {"n": 0, "wins": 0, "wr": 0.0, "avg_ask": 0.0, "edge": 0.0, "net_pnl": 0.0, "empty": True}
    n    = len(rows)
    wins = sum(1 for r in rows if r["resolved"] == "YES")
    asks = []
    for r in rows:
        try:
            asks.append(float(r["simulated_entry"]))
        except (ValueError, TypeError):
            pass
    avg_ask = sum(asks) / len(asks) if asks else 0.0
    wr      = wins / n
    return {
        "n": n, "wins": wins, "wr": wr,
        "avg_ask": avg_ask, "edge": wr - avg_ask,
        "net_pnl": sum(float(r.get("simulated_pnl") or 0) for r in rows),
        "empty": False,
    }


# ── formatting helpers ─────────────────────────────────────────────────────────

_WIDE = "=" * 65
_THIN = "-" * 65


def _pct(v: float) -> str:
    return f"{v*100:.1f}%"


def _signed_pp(v: float) -> str:
    sign = "+" if v >= 0 else ""
    return f"{sign}{v*100:.1f}pp"


def _usd(v: float) -> str:
    return f"+${v:.2f}" if v >= 0 else f"-${abs(v):.2f}"


def _wr_str(wins: int, total: int) -> str:
    if total == 0:
        return "--"
    if total < MIN_N:
        return f"(n={total} - too small)"
    return f"{wins}/{total} ({wins/total*100:.1f}%)"


# ── section 1: headline comparison ────────────────────────────────────────────

def _section1(live_data: dict, paper_rows: list[dict]) -> None:
    filled   = live_data["filled"]
    n_placed = len(live_data["placed"])
    n_filled = len(filled)
    n_paper  = len(paper_rows)

    ls = _live_stats(filled)
    ps = _paper_stats(paper_rows)

    print()
    print(_WIDE)
    print("  LIVE vs PAPER COMPARISON")
    print(_WIDE)
    print()

    if n_placed == 0:
        print("  No live trades yet.")
        print()
        return

    live_lbl  = f"LIVE  ({n_filled}/{n_placed} filled)"
    paper_lbl = f"PAPER ({n_paper} settled)"
    lw = max(len(live_lbl), len(paper_lbl)) + 2

    def _row(lbl: str, s: dict) -> None:
        if s["empty"]:
            print(f"  {lbl:<{lw}}   (no data)")
            return
        print(
            f"  {lbl:<{lw}}"
            f"   edge {_signed_pp(s['edge']):<12}"
            f"  WR {_pct(s['wr']):<10}"
            f"  avg ask {_pct(s['avg_ask']):<10}"
            f"  P&L {_usd(s['net_pnl'])}"
        )

    _row(live_lbl, ls)
    _row(paper_lbl, ps)
    print()

    if not ls["empty"] and not ps["empty"]:
        fill_pct  = n_filled / n_placed * 100 if n_placed else 0.0
        delta_e   = ls["edge"] - ps["edge"]
        print(f"  Delta Edge (Live - Paper):  {_signed_pp(delta_e)}")
        print(f"  Fill rate:                  {n_filled}/{n_placed} = {fill_pct:.0f}%")
    print()


# ── section 2: period-matched ─────────────────────────────────────────────────

def _section2(live_data: dict, paper_rows: list[dict]) -> None:
    filled   = live_data["filled"]
    n_filled = len(filled)

    print(_THIN)
    print(f"  PERIOD-MATCHED  (last {n_filled} paper vs all {n_filled} live filled trades)")
    print(_THIN)
    print()

    if not filled:
        print("  No live trades - nothing to match.")
        print()
        return

    last_paper = paper_rows[-n_filled:] if len(paper_rows) >= n_filled else list(paper_rows)

    ls = _live_stats(filled)
    ps = _paper_stats(last_paper)

    lw = 22

    def _pm(lbl: str, s: dict) -> None:
        if s["empty"]:
            print(f"  {lbl:<{lw}}  (no data)")
            return
        print(
            f"  {lbl:<{lw}}"
            f"  edge {_signed_pp(s['edge']):<14}"
            f"  WR {_pct(s['wr']):<12}"
            f"  avg ask {_pct(s['avg_ask'])}"
        )

    _pm(f"PAPER (last {n_filled}):", ps)
    _pm(f"LIVE  (n={n_filled}):", ls)
    print()


# ── section 3: bucket comparison ──────────────────────────────────────────────

def _brow(bucket: str, l_wins: int, l_total: int, p_wins: int, p_total: int) -> None:
    live_s  = _wr_str(l_wins, l_total) if l_total > 0 else "--"
    paper_s = _wr_str(p_wins, p_total) if p_total > 0 else "--"
    print(f"  {bucket:<16}  LIVE: {live_s:<28}  PAPER: {paper_s}")


def _section3(live_data: dict, paper_rows: list[dict]) -> None:
    filled = live_data["filled"]

    print(_THIN)
    print("  BUCKET COMPARISON")
    print(_THIN)

    if not filled:
        print("\n  No live trades - bucket comparison not available.")
        print()
        return

    # ── BY ENTRY ASK ──────────────────────────────────────────────────────────
    print("\n  BY ENTRY ASK")
    ask_order = ("25-40%", "40-55%", "55-70%", "70%+")

    l_ask: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for t in filled:
        b = _ask_bucket(t["price_cents"] / 100.0)
        l_ask[b][1] += 1
        if t["result"] == "YES":
            l_ask[b][0] += 1

    p_ask: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for r in paper_rows:
        try:
            b = _ask_bucket(float(r["simulated_entry"]))
            p_ask[b][1] += 1
            if r["resolved"] == "YES":
                p_ask[b][0] += 1
        except (ValueError, TypeError):
            pass

    any_ask = False
    for b in ask_order:
        lv, pv = l_ask[b], p_ask[b]
        if lv[1] == 0 and pv[1] == 0:
            continue
        any_ask = True
        _brow(b, lv[0], lv[1], pv[0], pv[1])
    if not any_ask:
        print("  (no data)")

    # ── BY TIME TO EXPIRY ─────────────────────────────────────────────────────
    print("\n  BY TIME TO EXPIRY")
    tte_order = ("0-3m", "3-7m", "7-12m", "12-15m")

    l_tte: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for t in filled:
        b = _tte_bucket(t["ticker"], t["placed_ts"])
        l_tte[b][1] += 1
        if t["result"] == "YES":
            l_tte[b][0] += 1

    p_tte: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for r in paper_rows:
        expiry = _parse_expiry(r.get("market_id", ""))
        try:
            if expiry is None:
                b = "unknown"
            else:
                tte_min = (expiry.timestamp() - float(r["timestamp"])) / 60.0
                if tte_min < 0:
                    b = "unknown"
                elif tte_min < 3:
                    b = "0-3m"
                elif tte_min < 7:
                    b = "3-7m"
                elif tte_min < 12:
                    b = "7-12m"
                else:
                    b = "12-15m"
        except (ValueError, TypeError):
            b = "unknown"
        p_tte[b][1] += 1
        if r["resolved"] == "YES":
            p_tte[b][0] += 1

    any_tte = False
    for b in tte_order:
        lv, pv = l_tte[b], p_tte[b]
        if lv[1] == 0 and pv[1] == 0:
            continue
        any_tte = True
        _brow(b, lv[0], lv[1], pv[0], pv[1])
    if not any_tte:
        print("  (no data)")

    # ── BY BRACKET POSITION ───────────────────────────────────────────────────
    print("\n  BY BRACKET POSITION")
    print("  (live: not available - btc_price at signal time not in live_trades.csv)")

    p_pos: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for r in paper_rows:
        try:
            btc    = float(r["btc_price"])
            flr    = float(r["floor"])
            cel    = float(r["ceiling"])
        except (KeyError, ValueError, TypeError):
            continue
        pos = "STRADDLE" if flr <= btc < cel else ("BELOW" if cel <= btc else "ABOVE")
        p_pos[pos][1] += 1
        if r["resolved"] == "YES":
            p_pos[pos][0] += 1

    for b in ("STRADDLE", "BELOW", "ABOVE"):
        pv = p_pos[b]
        if pv[1] == 0:
            continue
        paper_s = _wr_str(pv[0], pv[1])
        print(f"  {b:<16}  LIVE: (n/a){'':>28}  PAPER: {paper_s}")

    # ── BY REALIZED VOL TERCILE ───────────────────────────────────────────────
    print("\n  BY REALIZED VOL TERCILE")
    print("  (live: not available - vol not recorded in live_trades.csv)")

    vol_pairs: list[tuple[int, float]] = []
    for i, r in enumerate(paper_rows):
        raw = r.get("vol_15m_pct", "")
        if raw not in (None, ""):
            try:
                vol_pairs.append((i, float(raw)))
            except ValueError:
                pass

    if len(vol_pairs) >= 3:
        sorted_vols = sorted(vol_pairs, key=lambda x: x[1])
        n_v    = len(sorted_vols)
        lo_cut = n_v // 3
        hi_cut = 2 * n_v // 3
        t_map: dict[int, str] = {}
        for rank, (idx, _) in enumerate(sorted_vols):
            t_map[idx] = "LOW" if rank < lo_cut else ("MID" if rank < hi_cut else "HIGH")
        vt: dict[str, list[int]] = defaultdict(lambda: [0, 0])
        for i, r in enumerate(paper_rows):
            if i not in t_map:
                continue
            t = t_map[i]
            vt[t][1] += 1
            if r["resolved"] == "YES":
                vt[t][0] += 1
        for b in ("LOW", "MID", "HIGH"):
            pv = vt.get(b, [0, 0])
            if pv[1] == 0:
                continue
            paper_s = _wr_str(pv[0], pv[1])
            print(f"  {b:<16}  LIVE: (n/a){'':>28}  PAPER: {paper_s}")
    else:
        print("  (no vol data in paper trades)")

    print()


# ── section 4: fill rate ───────────────────────────────────────────────────────

def _section4(live_data: dict) -> None:
    placed   = live_data["placed"]
    filled   = live_data["filled"]
    unfilled = live_data["unfilled"]
    n_placed = len(placed)

    print(_THIN)
    print("  FILL RATE BREAKDOWN")
    print(_THIN)
    print()

    if n_placed == 0:
        print("  No placed orders in live_trades.csv.")
        print()
        return

    lw = 40
    print(f"  {'Total placed orders:':<{lw}} {n_placed}")
    print(f"  {'Filled (P&L != 0):':<{lw}} {len(filled)}")
    print(f"  {'Unfilled (P&L = 0 or no SETTLED row):':<{lw}} {len(unfilled)}")

    if unfilled:
        print()
        print("  Unfilled orders:")
        for t in sorted(unfilled, key=lambda x: x["placed_ts"]):
            ticker = t["ticker"]
            pc     = t["price_cents"]
            ts_utc = datetime.fromtimestamp(t["placed_ts"], tz=timezone.utc)
            ts_str = ts_utc.strftime("%H:%M UTC")
            note   = "(settled pnl=0)" if t.get("has_settled") else "(pending - no settlement)"
            print(f"    {ticker:<40}  bid {pc}c  placed {ts_str}  {note}")

    print()


# ── main ───────────────────────────────────────────────────────────────────────

def main() -> None:
    ap = argparse.ArgumentParser(description="Compare live vs paper trade performance")
    ap.add_argument("--live",  default=str(LIVE_PATH),  help="live_trades.csv path")
    ap.add_argument("--paper", default=str(PAPER_PATH), help="trades.csv path")
    args = ap.parse_args()

    live_data  = _parse_live(Path(args.live))
    paper_rows = _parse_paper(Path(args.paper))

    _section1(live_data, paper_rows)
    _section2(live_data, paper_rows)
    _section3(live_data, paper_rows)
    _section4(live_data)


if __name__ == "__main__":
    main()
