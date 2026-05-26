"""
Append a snapshot of current variant edges to data/edge_history.csv.

Usage: python scripts/edge_history.py [shadow_signals.csv]

Each run appends one row timestamped in UTC. Never overwrites existing rows.
Run periodically (e.g. once a day) to track edge trajectories over time.
"""
from __future__ import annotations

import csv
import sys
from datetime import datetime, timezone
from pathlib import Path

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

HISTORY_PATH = Path("data/edge_history.csv")

HISTORY_FIELDS = ["timestamp_utc", "total_settled"]
for _v in VARIANTS:
    HISTORY_FIELDS.extend([f"{_v}_n", f"{_v}_edge"])


def compute_stats(rows: list[dict], variant: str) -> tuple[int, float]:
    """Return (n, edge_pp) for settled rows passing variant."""
    field = f"passed_{variant}"
    subset = [
        r for r in rows
        if r.get(field, "").strip().upper() == "TRUE"
        and r.get("kalshi_result", "").strip().lower() in ("yes", "no")
    ]
    n = len(subset)
    if n == 0:
        return 0, 0.0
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
    return n, edge_pp


def main() -> None:
    shadow_path = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("data/shadow_signals.csv")
    if not shadow_path.exists():
        print(f"File not found: {shadow_path}", file=sys.stderr)
        sys.exit(1)

    rows: list[dict] = []
    total_settled = 0
    with shadow_path.open(newline="", encoding="utf-8", errors="replace") as f:
        for raw in csv.DictReader(f):
            rows.append(raw)
            if raw.get("kalshi_result", "").strip().lower() in ("yes", "no"):
                total_settled += 1

    # Compute variant stats
    variant_stats: dict[str, tuple[int, float]] = {v: compute_stats(rows, v) for v in VARIANTS}

    # Build new history row
    now_utc = datetime.now(timezone.utc).isoformat(timespec="seconds")
    new_row: dict[str, str] = {
        "timestamp_utc":  now_utc,
        "total_settled":  str(total_settled),
    }
    for v in VARIANTS:
        n, edge_pp = variant_stats[v]
        new_row[f"{v}_n"]    = str(n)
        new_row[f"{v}_edge"] = f"{edge_pp:.1f}"

    # Migrate edge_history.csv schema if new variant columns are missing
    history_exists = HISTORY_PATH.exists() and HISTORY_PATH.stat().st_size > 0
    if history_exists:
        with HISTORY_PATH.open(newline="") as f:
            existing_fields = (csv.DictReader(f).fieldnames or [])
        missing = [c for c in HISTORY_FIELDS if c not in existing_fields]
        if missing:
            with HISTORY_PATH.open(newline="") as f:
                old_rows = list(csv.DictReader(f))
            with HISTORY_PATH.open("w", newline="") as f:
                writer = csv.DictWriter(f, fieldnames=HISTORY_FIELDS)
                writer.writeheader()
                for r in old_rows:
                    for col in HISTORY_FIELDS:
                        r.setdefault(col, "")
                    writer.writerow(r)
            print(f"edge_history.csv: migrated schema (added {len(missing)} columns)")

    # Append to history (create with header if new)
    history_exists = HISTORY_PATH.exists() and HISTORY_PATH.stat().st_size > 0
    with HISTORY_PATH.open("a", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=HISTORY_FIELDS)
        if not history_exists:
            writer.writeheader()
        writer.writerow(new_row)

    # Count total history rows
    with HISTORY_PATH.open(newline="") as f:
        history_rows = list(csv.DictReader(f))
    n_history = len(history_rows)

    print(f"Edge history updated: shadow={total_settled} settled, {n_history} rows in history file.")
    print()

    # Print last 5 rows — show timestamp, settled, and edge for 5 key variants
    recent = history_rows[-5:]
    key_variants = ["current", "straddle_only", "current_optimal", "max_filter", "current_optimal_tte"]
    header_parts = [f"{'TIMESTAMP':<22}", f"{'SETTL':>5}"]
    for kv in key_variants:
        short = kv.replace("current_optimal_tte", "opt_tte").replace("current_optimal", "optimal").replace("current", "curr").replace("straddle_only", "straddle")
        header_parts.append(f"  {short:>9}pp")
    sep = "  " + "-" * (sum(len(p) for p in header_parts) + 2)
    print("  Recent trajectory (last up to 5 snapshots):")
    print("  " + "  ".join(header_parts))
    print(sep)
    for r in recent:
        ts = r.get("timestamp_utc", "")[:19]
        settled = r.get("total_settled", "")
        line_parts = [f"{ts:<22}", f"{settled:>5}"]
        for kv in key_variants:
            edge_val = r.get(f"{kv}_edge", "")
            n_val    = r.get(f"{kv}_n", "")
            try:
                disp = f"{float(edge_val):>+6.1f}"
            except (ValueError, TypeError):
                disp = f"{'?':>6}"
            line_parts.append(f"  {disp} (n={n_val})")
        print("  " + "  ".join(line_parts))


if __name__ == "__main__":
    main()
