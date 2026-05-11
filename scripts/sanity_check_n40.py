"""Sanity check trades.csv before committing to v2.

Looks for: contaminating widths, bimodal ask distribution,
edge concentration in specific buckets, time-of-day clustering.
"""
import csv
from collections import Counter
from pathlib import Path


def main():
    rows = []
    with Path("data/trades.csv").open(newline="") as f:
        for r in csv.DictReader(f):
            try:
                rows.append({
                    "ticker": r["market_id"],
                    "floor": float(r["floor"]),
                    "ceiling": float(r["ceiling"]),
                    "ask": float(r["simulated_entry"]),
                    "pnl": float(r["simulated_pnl"]),
                    "won": r["resolved"].strip().upper() == "YES",
                    "btc_price": float(r["btc_price"]),
                    "vol": float(r["vol_15m_pct"]),
                    "div": float(r["divergence"]),
                    "ts": float(r["timestamp"]),
                })
            except (KeyError, ValueError):
                continue
    n = len(rows)
    print(f"Total trades in CSV: {n}")
    print()

    # 1. Width contamination check
    print("=" * 60)
    print("1. WIDTH CHECK (bot is supposed to trade $100 hourly only)")
    print("=" * 60)
    widths = Counter()
    bad_rows = []
    for r in rows:
        w = round(r["ceiling"] - r["floor"], 0)
        widths[w] += 1
        if w > 105:
            bad_rows.append(r)
    for w, c in sorted(widths.items()):
        marker = "  <-- NON-HOURLY (should be filtered)" if w > 105 else ""
        print(f"  Width ${int(w):>4}: {c} trades{marker}")
    print()
    if bad_rows:
        print("Non-hourly trades that slipped through:")
        for r in bad_rows:
            print(f"  {r['ticker']:30s}  ask={r['ask']:.2%}  pnl={r['pnl']:+.2f}  won={r['won']}")
        print()

    # Recompute headline excluding non-hourly
    pure = [r for r in rows if (r["ceiling"] - r["floor"]) <= 105]
    n_pure = len(pure)
    wins = sum(1 for r in pure if r["won"])
    avg_ask = sum(r["ask"] for r in pure) / n_pure if n_pure else 0
    wr = wins / n_pure if n_pure else 0
    print(f"Headline with only $100 trades: n={n_pure}  WR={wr:.1%}  avg_ask={avg_ask:.1%}  edge={(wr-avg_ask)*100:+.1f}pp")
    pnl = sum(r["pnl"] for r in pure)
    print(f"  P&L (excluding contamination): ${pnl:+.2f}")
    print()

    # 2. Ask distribution
    print("=" * 60)
    print("2. ASK DISTRIBUTION")
    print("=" * 60)
    ask_buckets = [
        ("0-15%",  lambda x: x < 0.15),
        ("15-25%", lambda x: 0.15 <= x < 0.25),
        ("25-35%", lambda x: 0.25 <= x < 0.35),
        ("35-45%", lambda x: 0.35 <= x < 0.45),
        ("45-55%", lambda x: 0.45 <= x < 0.55),
        ("55-65%", lambda x: 0.55 <= x < 0.65),
        ("65-75%", lambda x: 0.65 <= x < 0.75),
        ("75-85%", lambda x: 0.75 <= x < 0.85),
        ("85-95%", lambda x: 0.85 <= x < 0.95),
        ("95%+",   lambda x: x >= 0.95),
    ]
    for label, pred in ask_buckets:
        bucket = [r for r in pure if pred(r["ask"])]
        nb = len(bucket)
        if nb == 0:
            print(f"  {label:8s}  -")
        else:
            w = sum(1 for r in bucket if r["won"])
            avg = sum(r["ask"] for r in bucket) / nb
            edge_pp = (w/nb - avg) * 100
            pnl = sum(r["pnl"] for r in bucket)
            print(f"  {label:8s}  n={nb:<2}  W={w}/{nb}  avg_ask={avg:.1%}  edge={edge_pp:+5.1f}pp  pnl=${pnl:+.2f}")
    print()

    # 3. Edge concentration: where did the wins come from?
    print("=" * 60)
    print("3. WHERE THE P&L COMES FROM (top 5 wins, top 5 losses)")
    print("=" * 60)
    by_pnl = sorted(pure, key=lambda r: r["pnl"], reverse=True)
    print("Top 5 winners:")
    for r in by_pnl[:5]:
        bp = "STRADDLE" if r["floor"] <= r["btc_price"] < r["ceiling"] else ("ABOVE" if r["floor"] > r["btc_price"] else "BELOW")
        print(f"  {r['ticker']:30s}  ask={r['ask']:.0%}  pnl={r['pnl']:+6.2f}  pos={bp}  vol={r['vol']:.3%}  div={r['div']:+.1%}")
    print("Top 5 losers:")
    for r in by_pnl[-5:]:
        bp = "STRADDLE" if r["floor"] <= r["btc_price"] < r["ceiling"] else ("ABOVE" if r["floor"] > r["btc_price"] else "BELOW")
        print(f"  {r['ticker']:30s}  ask={r['ask']:.0%}  pnl={r['pnl']:+6.2f}  pos={bp}  vol={r['vol']:.3%}  div={r['div']:+.1%}")
    print()

    # 4. Time-of-day distribution
    print("=" * 60)
    print("4. TIME-OF-DAY (UTC hour at signal)")
    print("=" * 60)
    from datetime import datetime, timezone
    hour_pnl = {}
    hour_n = {}
    hour_w = {}
    for r in pure:
        h = datetime.fromtimestamp(r["ts"], tz=timezone.utc).hour
        hour_pnl[h] = hour_pnl.get(h, 0) + r["pnl"]
        hour_n[h] = hour_n.get(h, 0) + 1
        if r["won"]:
            hour_w[h] = hour_w.get(h, 0) + 1
    for h in sorted(hour_n.keys()):
        w = hour_w.get(h, 0)
        nh = hour_n[h]
        print(f"  {h:02d}:00 UTC  n={nh}  W={w}/{nh}  pnl=${hour_pnl[h]:+.2f}")
    print()

    # 5. STRADDLE-only check (proposed v2 cut)
    print("=" * 60)
    print("5. PROPOSED v2 SUBSET PERFORMANCE")
    print("=" * 60)
    straddle = [r for r in pure if r["floor"] <= r["btc_price"] < r["ceiling"]]
    print(f"STRADDLE only: n={len(straddle)}", end=" ")
    if straddle:
        w = sum(1 for r in straddle if r["won"])
        avg = sum(r["ask"] for r in straddle) / len(straddle)
        print(f"  W={w}/{len(straddle)} ({w/len(straddle):.1%})  avg_ask={avg:.1%}  edge={(w/len(straddle)-avg)*100:+.1f}pp")
        pnl = sum(r["pnl"] for r in straddle)
        print(f"  P&L: ${pnl:+.2f}")
    print()
    straddle_lowvol = [r for r in straddle if r["vol"] < 0.025]
    print(f"STRADDLE + LOW vol (<2.5%): n={len(straddle_lowvol)}", end=" ")
    if straddle_lowvol:
        w = sum(1 for r in straddle_lowvol if r["won"])
        avg = sum(r["ask"] for r in straddle_lowvol) / len(straddle_lowvol)
        print(f"  W={w}/{len(straddle_lowvol)} ({w/len(straddle_lowvol):.1%})  avg_ask={avg:.1%}  edge={(w/len(straddle_lowvol)-avg)*100:+.1f}pp")
        pnl = sum(r["pnl"] for r in straddle_lowvol)
        print(f"  P&L: ${pnl:+.2f}")


if __name__ == "__main__":
    main()
