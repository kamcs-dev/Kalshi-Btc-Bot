"""
Estimate the edge of the proposed v2 filter on shadow data.
v2 filter = STRADDLE + LOW vol + divergence >= 6pp + ask >= 25%
"""

import csv
import sys
from pathlib import Path


def main():
    path = Path("data/shadow_signals.csv")
    rows = []
    with path.open(newline="") as f:
        for r in csv.DictReader(f):
            result = (r.get("kalshi_result") or "").strip().upper()
            if result not in ("YES", "NO"):
                continue
            try:
                rows.append({
                    "would_have_won": r["would_have_won"].strip().upper() == "TRUE",
                    "simulated_entry": float(r["simulated_entry"]),
                    "divergence": float(r["divergence"]),
                    "vol_15m_pct": float(r["vol_15m_pct"]),
                    "minutes_to_expiry": float(r["minutes_to_expiry"]),
                    "bracket_position": r["bracket_position"].strip(),
                })
            except (KeyError, ValueError):
                continue

    print(f"Total settled shadow signals: {len(rows)}")
    print()

    # Compute vol terciles from data
    vols = sorted(r["vol_15m_pct"] for r in rows)
    p33 = vols[len(vols) // 3]
    p66 = vols[2 * len(vols) // 3]
    print(f"Vol terciles (data-driven): p33={p33*100:.2f}%  p66={p66*100:.2f}%")
    print()

    def stats(rs, label):
        n = len(rs)
        if n == 0:
            print(f"  {label}: empty")
            return
        wins = sum(1 for r in rs if r["would_have_won"])
        wr = wins / n * 100
        avg_entry = sum(r["simulated_entry"] for r in rs) / n * 100
        edge = wr - avg_entry
        print(f"  {label:<55}  n={n:<3}  wr={wr:5.1f}%  ask={avg_entry:5.1f}%  edge={edge:+5.1f}pp")

    print("Filter progression (cumulative cuts):")
    print()
    stats(rows, "ALL shadow signals")

    f1 = [r for r in rows if r["divergence"] >= 0.06]
    stats(f1, "div >= 6pp")

    f2 = [r for r in f1 if r["simulated_entry"] >= 0.25]
    stats(f2, "div >= 6pp + ask >= 25%")

    f3 = [r for r in f2 if r["minutes_to_expiry"] <= 15]
    stats(f3, "div >= 6pp + ask >= 25% + TTE <= 15m")

    f4 = [r for r in f3 if r["vol_15m_pct"] < 0.04]
    stats(f4, "above + NOT HIGH vol (current live filter approximation)")

    f5 = [r for r in f4 if r["bracket_position"] != "ABOVE"]
    stats(f5, "above + NOT ABOVE (current live filter approximation)")

    print()
    print("v2 candidate filters (additional cuts):")
    print()

    # v2a: cut BELOW too (STRADDLE only)
    v2a = [r for r in f5 if r["bracket_position"] == "STRADDLE"]
    stats(v2a, "v2a: above + STRADDLE only")

    # v2b: cut MID vol too (LOW vol only)
    v2b = [r for r in f5 if r["vol_15m_pct"] < p33]
    stats(v2b, "v2b: above + LOW vol only")

    # v2c: both (STRADDLE + LOW vol)
    v2c = [r for r in f5 if r["bracket_position"] == "STRADDLE" and r["vol_15m_pct"] < p33]
    stats(v2c, "v2c: above + STRADDLE + LOW vol")

    print()
    print("Sanity: alt thresholds for vol cut")
    v2d_static = [r for r in f5 if r["bracket_position"] == "STRADDLE" and r["vol_15m_pct"] < 0.025]
    stats(v2d_static, "STRADDLE + vol < 2.5% (static threshold)")
    v2d_loose = [r for r in f5 if r["bracket_position"] == "STRADDLE" and r["vol_15m_pct"] < 0.030]
    stats(v2d_loose, "STRADDLE + vol < 3.0% (looser)")


if __name__ == "__main__":
    main()
