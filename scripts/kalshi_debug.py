"""Kalshi event-contract inspector.

Walks the public /markets endpoint (no auth required), filters for BTC/ETH
event contracts (series KXBTC / KXETH by default), and prints ticker, title,
status, yes_bid, yes_ask, and expiration for each match.

Usage:
    python scripts/kalshi_debug.py                           # KXBTC + KXETH active markets
    python scripts/kalshi_debug.py --query KXBTC             # BTC only
    python scripts/kalshi_debug.py --query KXBTC|KXETH       # same as default
    python scripts/kalshi_debug.py --pages 5                 # walk more pages per series
    python scripts/kalshi_debug.py --all                     # include non-active markets
    python scripts/kalshi_debug.py --near-price 78000        # strikes within 5% of $78k
    python scripts/kalshi_debug.py --near-price 78000 --within 10  # widen band to 10%
"""
from __future__ import annotations

import argparse
import sys
from typing import Optional

import requests

BASE_URL = "https://api.elections.kalshi.com/trade-api/v2"
TIMEOUT = 15


def fetch_markets(series_ticker: str, pages: int, status_filter: Optional[str]) -> list[dict]:
    markets: list[dict] = []
    cursor = ""
    for _ in range(pages):
        params: dict = {"series_ticker": series_ticker, "limit": 100}
        if status_filter:
            params["status"] = status_filter
        if cursor:
            params["cursor"] = cursor
        r = requests.get(f"{BASE_URL}/markets", params=params, timeout=TIMEOUT)
        r.raise_for_status()
        payload = r.json()
        chunk = payload.get("markets") or []
        markets.extend(chunk)
        cursor = payload.get("cursor") or ""
        if not cursor:
            break
    return markets


def pct(val: Optional[str]) -> str:
    """Format a dollar-unit probability string (0.0000-1.0000) as a percentage."""
    if val is None:
        return "  n/a"
    try:
        return f"{float(val) * 100:5.1f}%"
    except (TypeError, ValueError):
        return "  n/a"


def print_market(market: dict) -> None:
    ticker      = market.get("ticker") or "?"
    title       = market.get("title") or "(no title)"
    subtitle    = market.get("subtitle") or market.get("yes_sub_title") or ""
    status      = (market.get("status") or "?").upper()
    yes_bid     = market.get("yes_bid_dollars")
    yes_ask     = market.get("yes_ask_dollars")
    strike      = market.get("floor_strike")
    close_time  = market.get("close_time") or market.get("expiration_time") or "n/a"

    spread = ""
    if yes_bid is not None and yes_ask is not None:
        try:
            s = (float(yes_ask) - float(yes_bid)) * 100
            spread = f"  spread={s:.1f}pp"
        except (TypeError, ValueError):
            pass

    strike_str = f"  strike=${strike:,.2f}" if strike else ""

    print(f"[{status}] {ticker}")
    print(f"   title:    {title}")
    if subtitle:
        print(f"   subtitle: {subtitle}{strike_str}")
    print(f"   yes_bid:  {pct(yes_bid)}")
    print(f"   yes_ask:  {pct(yes_ask)}{spread}")
    print(f"   closes:   {close_time}")
    print()


def main() -> int:
    p = argparse.ArgumentParser(description="Kalshi BTC/ETH market inspector")
    p.add_argument(
        "--query",
        default="KXBTC|KXETH",
        help="Pipe-separated Kalshi series tickers to fetch (default: KXBTC|KXETH)",
    )
    p.add_argument(
        "--pages",
        type=int,
        default=3,
        help="Max pages per series, 100 markets/page (default 3)",
    )
    p.add_argument(
        "--all",
        action="store_true",
        help="Include non-active markets (closed, settled, etc.)",
    )
    p.add_argument(
        "--near-price",
        type=float,
        default=None,
        metavar="PRICE",
        help="Only show markets whose strike is within --within %% of PRICE",
    )
    p.add_argument(
        "--within",
        type=float,
        default=5.0,
        metavar="PCT",
        help="Percentage band around --near-price (default 5)",
    )
    args = p.parse_args()

    series_list = [s.strip() for s in args.query.split("|") if s.strip()]
    # Kalshi's status query param is "open" (returns markets with status field "active")
    status_filter: Optional[str] = None if args.all else "open"

    print(f"Kalshi API:  {BASE_URL}")
    print(f"Series:      {', '.join(series_list)}")
    print(f"Status:      {status_filter or 'all'}")
    print(f"Max pages:   {args.pages} x 100 per series")
    if args.near_price is not None:
        lo = args.near_price * (1 - args.within / 100)
        hi = args.near_price * (1 + args.within / 100)
        print(f"Strike filter: ${lo:,.2f} -- ${hi:,.2f}  ({args.within:.0f}% band around ${args.near_price:,.2f})")
    print()

    all_markets: list[dict] = []
    for series in series_list:
        print(f"Fetching {series}...", end=" ", flush=True)
        try:
            markets = fetch_markets(series, args.pages, status_filter)
        except requests.HTTPError as exc:
            print(f"HTTP {exc.response.status_code}: {exc.response.text[:200]}", file=sys.stderr)
            continue
        except requests.RequestException as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            continue
        print(f"{len(markets)} markets")
        all_markets.extend(markets)

    if args.near_price is not None:
        lo = args.near_price * (1 - args.within / 100)
        hi = args.near_price * (1 + args.within / 100)
        all_markets = [
            m for m in all_markets
            if (s := m.get("floor_strike")) is not None and lo <= float(s) <= hi
        ]

    total = len(all_markets)
    print(f"\nTotal: {total} market(s)\n")
    print("=" * 64)
    print()

    if not all_markets:
        print("(no markets found)")
        print()
        print("Tips:")
        print("  --all             include non-active markets")
        print("  --query KXBTC     BTC only")
        return 0

    # Sort: active first, then by close_time ascending.
    order = {"ACTIVE": 0, "CLOSED": 1, "SETTLED": 2}
    all_markets.sort(
        key=lambda m: (
            order.get((m.get("status") or "").upper(), 9),
            m.get("close_time") or m.get("expiration_time") or "",
        )
    )

    for m in all_markets:
        print_market(m)

    return 0


if __name__ == "__main__":
    sys.exit(main())
