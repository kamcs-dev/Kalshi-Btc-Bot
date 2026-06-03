#!/usr/bin/env python3
"""Backfill orphaned live trade settlements from Kalshi API.

Finds PLACED orders in data/live_trades.csv with no matching SETTLED row,
queries Kalshi for actual fill and settlement outcomes, and reports what
would be written. Runs read-only by default; requires --apply to write.

Usage:
    python scripts/backfill_live_settlements.py          # dry-run
    python scripts/backfill_live_settlements.py --apply  # write rows
"""
from __future__ import annotations

import argparse
import base64
import csv
import datetime
import sys
from pathlib import Path
from typing import Optional

import requests
from cryptography.hazmat.backends import default_backend
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

KALSHI_BASE_URL = "https://api.elections.kalshi.com"

LIVE_TRADE_FIELDS = [
    "event_type", "timestamp", "order_id", "ticker",
    "side", "count", "price_cents", "quoted_ask_cents", "trade_size_usd",
    "result", "pnl_usd",
]


# ── auth (mirrors engine/live_trader.py) ──────────────────────────────────────

class _KalshiClient:
    def __init__(self, api_key_id: str, private_key_path: str) -> None:
        self.api_key_id = api_key_id
        with open(Path(private_key_path), "rb") as f:
            self._private_key = serialization.load_pem_private_key(
                f.read(), password=None, backend=default_backend()
            )
        self._session = requests.Session()

    def _sign(self, text: str) -> str:
        return base64.b64encode(
            self._private_key.sign(
                text.encode("utf-8"),
                padding.PSS(
                    mgf=padding.MGF1(hashes.SHA256()),
                    salt_length=padding.PSS.DIGEST_LENGTH,
                ),
                hashes.SHA256(),
            )
        ).decode("utf-8")

    def _headers(self, method: str, path: str) -> dict:
        ts_ms = str(int(datetime.datetime.now().timestamp() * 1000))
        path_no_query = path.split("?")[0]
        return {
            "KALSHI-ACCESS-KEY": self.api_key_id,
            "KALSHI-ACCESS-SIGNATURE": self._sign(ts_ms + method.upper() + path_no_query),
            "KALSHI-ACCESS-TIMESTAMP": ts_ms,
            "Content-Type": "application/json",
        }

    def get(self, path: str) -> dict:
        url = KALSHI_BASE_URL + path
        resp = self._session.get(url, headers=self._headers("GET", path), timeout=10)
        resp.raise_for_status()
        return resp.json()


# ── CSV helpers ───────────────────────────────────────────────────────────────

def _find_orphaned(live_path: Path) -> list[dict]:
    """Return PLACED rows that have no matching SETTLED row."""
    placed:  dict[str, dict] = {}
    settled: set[str] = set()
    with live_path.open(newline="", encoding="utf-8", errors="replace") as f:
        for row in csv.DictReader(f):
            oid = row.get("order_id", "")
            if not oid:
                continue
            if row.get("event_type") == "PLACED":
                placed[oid] = row
            elif row.get("event_type") == "SETTLED":
                settled.add(oid)
    return [row for oid, row in placed.items() if oid not in settled]


# ── Kalshi API calls ──────────────────────────────────────────────────────────

def _check_order(client: _KalshiClient, order_id: str) -> dict:
    """Return {status, filled, remaining, orig_count} for an order."""
    data  = client.get(f"/trade-api/v2/portfolio/orders/{order_id}")
    order = data.get("order") or {}
    orig_count = int(order.get("count") or order.get("order_count") or 0)
    remaining  = int(order.get("remaining_count") or orig_count)
    status     = (order.get("status") or "unknown").lower()
    # "executed" means fully filled; partial fill means remaining < orig_count
    filled = (remaining < orig_count) or (status in ("executed", "filled"))
    return {
        "status":     status,
        "filled":     filled,
        "remaining":  remaining,
        "orig_count": orig_count,
        "raw":        order,
    }


def _find_settlement(client: _KalshiClient, ticker: str, min_ts: float) -> Optional[dict]:
    """Search portfolio settlements from min_ts for ticker. Returns record or None."""
    min_ts_int = int(min_ts)
    cursor = ""
    for _ in range(20):   # up to 20 pages × 100 = 2000 settlements
        qs = f"min_ts={min_ts_int}&limit=100"
        if cursor:
            qs += f"&cursor={cursor}"
        data = client.get(f"/trade-api/v2/portfolio/settlements?{qs}")
        for s in data.get("settlements") or []:
            if (s.get("ticker") or "").upper() == ticker.upper():
                return s
        cursor = data.get("cursor") or ""
        if not cursor or not data.get("settlements"):
            break
    return None


def _settle_ts(s: dict) -> float:
    """Best-effort settlement timestamp from a settlement record."""
    for key in ("settled_time", "closed_time", "expiration_time", "created_time", "updated_time"):
        raw = s.get(key)
        if raw:
            try:
                return datetime.datetime.fromisoformat(
                    str(raw).replace("Z", "+00:00")
                ).timestamp()
            except ValueError:
                pass
    return datetime.datetime.now(datetime.timezone.utc).timestamp()


def _compute_pnl(s: dict) -> float:
    """Matches the formula in live_trader._check_settlements()."""
    revenue_cents = int(s.get("revenue") or 0)
    yes_cost = float(s.get("yes_total_cost_dollars") or 0)
    fee_cost = float(s.get("fee_cost") or 0)
    return revenue_cents / 100.0 - yes_cost - fee_cost


# ── row builder ───────────────────────────────────────────────────────────────

def _settled_row(placed: dict, result: str, pnl: float, ts: float) -> dict:
    return {
        "event_type":     "SETTLED",
        "timestamp":      f"{ts:.3f}",
        "order_id":       placed["order_id"],
        "ticker":         placed["ticker"],
        "side":             "",
        "count":            "",
        "price_cents":      "",
        "quoted_ask_cents": "",
        "trade_size_usd":   "",
        "result":           result,
        "pnl_usd":          f"{pnl:.4f}",
    }


# ── formatting ────────────────────────────────────────────────────────────────

def _fmt_ts(ts: float) -> str:
    return datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc).strftime(
        "%b %d %H:%M UTC"
    )


# ── core logic ────────────────────────────────────────────────────────────────

def run(live_path: Path, apply: bool, client: _KalshiClient) -> None:
    orphaned = _find_orphaned(live_path)
    if not orphaned:
        print("No orphaned PLACED rows found. Nothing to do.")
        return

    print(f"\nFound {len(orphaned)} orphaned PLACED rows (PLACED with no SETTLED).\n")
    print("=" * 65)

    rows_to_write: list[dict] = []
    n_filled   = 0
    n_unfilled = 0
    n_pending  = 0
    net_pnl    = 0.0

    for placed in orphaned:
        oid       = placed["order_id"]
        ticker    = placed["ticker"]
        count_str = placed.get("count", "?")
        pc_str    = placed.get("price_cents", "?")
        placed_ts = float(placed.get("timestamp") or 0)

        print(f"\nOrder {oid}")
        print(f"  Ticker:  {ticker}")
        print(f"  Placed:  {_fmt_ts(placed_ts)}, {count_str} contracts @ {pc_str}c")

        # ── step 1: check order fill status ──────────────────────────────────
        order_404 = False
        try:
            info = _check_order(client, oid)
        except requests.HTTPError as exc:
            if exc.response is not None and exc.response.status_code == 404:
                # Order purged from Kalshi history — fall through to settlement lookup
                print(f"  Order status: 404 (order not found in API - checking settlements directly)")
                order_404 = True
                info = {"status": "unknown", "filled": True, "remaining": 0, "orig_count": 0}
            else:
                print(f"  ERROR querying order: {exc}")
                continue
        except Exception as exc:
            print(f"  ERROR querying order: {exc}")
            continue

        if not order_404:
            status    = info["status"]
            filled    = info["filled"]
            remaining = info["remaining"]
            orig      = info["orig_count"]
            if filled and orig > 0:
                print(f"  Order status: {status} ({orig - remaining}/{orig} contracts filled)")
            elif filled:
                print(f"  Order status: {status} (filled)")
            else:
                print(f"  Order status: {status} (never filled, remaining={remaining}/{orig})")

        filled = info["filled"]
        if not filled:
            # canceled/expired without a fill → record pnl=0
            n_unfilled += 1
            now_ts = datetime.datetime.now(datetime.timezone.utc).timestamp()
            row = _settled_row(placed, "", 0.0, now_ts)
            print(f"  [will write SETTLED row: result='', pnl=0.00 (never filled)]")
            rows_to_write.append(row)
            continue

        # ── step 2: find portfolio settlement for this ticker ─────────────────
        try:
            s = _find_settlement(client, ticker, placed_ts)
        except Exception as exc:
            print(f"  ERROR querying settlements: {exc}")
            continue

        if s is None:
            n_pending += 1
            print(f"  Settlement: not found (market still open or not yet recorded)")
            print(f"  [PENDING - will not write row]")
            continue

        result   = (s.get("market_result") or "").upper()
        pnl      = _compute_pnl(s)
        ts_out   = _settle_ts(s)
        rev_c    = int(s.get("revenue") or 0)
        yes_cost = float(s.get("yes_total_cost_dollars") or 0)
        fee_cost = float(s.get("fee_cost") or 0)

        n_filled += 1
        net_pnl  += pnl
        row = _settled_row(placed, result, pnl, ts_out)
        rows_to_write.append(row)

        sign = "+" if pnl >= 0 else ""
        print(
            f"  Settlement:   {result}  revenue={rev_c}c  "
            f"cost=${yes_cost:.2f}  fees=${fee_cost:.2f}"
        )
        print(f"  Computed P&L: {sign}{pnl:.4f}")
        print(f"  [will write SETTLED row at timestamp {ts_out:.0f}]")

    # ── summary ───────────────────────────────────────────────────────────────
    print()
    print("=" * 65)
    print(
        f"\nSummary: {len(rows_to_write)} to backfill "
        f"({n_filled} filled, {n_unfilled} unfilled), "
        f"{n_pending} still pending"
    )
    if n_filled > 0:
        sign = "+" if net_pnl >= 0 else ""
        print(f"Net P&L from backfill: {sign}${net_pnl:.2f}")

    if not rows_to_write:
        print("\nNothing to write.")
        return

    if not apply:
        print("\nDry-run complete. Re-run with --apply to write these rows.")
        return

    # ── write ─────────────────────────────────────────────────────────────────
    print()
    confirm = input("Type YES to write these rows to live_trades.csv: ").strip()
    if confirm != "YES":
        print("Aborted.")
        return

    with live_path.open("a", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=LIVE_TRADE_FIELDS)
        for row in rows_to_write:
            writer.writerow(row)

    print(f"Done. Wrote {len(rows_to_write)} SETTLED rows to {live_path}.")


# ── entry point ───────────────────────────────────────────────────────────────

def main() -> None:
    ap = argparse.ArgumentParser(
        description="Backfill orphaned live settlements from Kalshi API"
    )
    ap.add_argument("--apply", action="store_true",
                    help="Write rows to CSV (default: dry-run only)")
    ap.add_argument("--live",  default="data/live_trades.csv",
                    help="Path to live_trades.csv")
    args = ap.parse_args()

    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from config import SETTINGS
    client = _KalshiClient(
        api_key_id=SETTINGS.kalshi_api_key_id,
        private_key_path=SETTINGS.kalshi_private_key_path,
    )
    run(Path(args.live), apply=args.apply, client=client)


if __name__ == "__main__":
    main()
