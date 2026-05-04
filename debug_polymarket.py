"""One-shot Polymarket CLOB inspector.

Walks the public /markets endpoint, filters anything mentioning BTC/Bitcoin
in the question, slug, description, or category, and prints status + YES/NO
midpoint odds for each.

Usage:
    python debug_polymarket.py                # print active BTC markets
    python debug_polymarket.py --all          # include closed/archived too
    python debug_polymarket.py --pages 10     # walk more pages
    python debug_polymarket.py --query ether  # filter by a different term
"""
from __future__ import annotations

import argparse
import re
import sys
from typing import Optional

import requests

BASE_URL = "https://clob.polymarket.com"
TIMEOUT = 15


def fetch_markets(pages: int) -> list[dict]:
    markets: list[dict] = []
    cursor = ""
    for _ in range(pages):
        params = {"next_cursor": cursor} if cursor else {}
        r = requests.get(f"{BASE_URL}/markets", params=params, timeout=TIMEOUT)
        r.raise_for_status()
        payload = r.json()
        chunk = payload.get("data") or []
        markets.extend(chunk)
        cursor = payload.get("next_cursor") or ""
        if not cursor or cursor in ("LTE=",):
            break
    return markets


def matches(market: dict, pattern: re.Pattern) -> bool:
    blob = " ".join(
        str(market.get(k) or "")
        for k in ("question", "slug", "market_slug", "description", "category")
    )
    return bool(pattern.search(blob))


def status(market: dict) -> str:
    if market.get("archived"):
        return "ARCHIVED"
    if market.get("closed"):
        return "CLOSED"
    if market.get("active") is False:
        return "INACTIVE"
    if market.get("accepting_orders") is False:
        return "PAUSED"
    return "ACTIVE"


def best(levels: list[dict] | None, *, want_max: bool) -> Optional[float]:
    if not levels:
        return None
    prices = []
    for lvl in levels:
        try:
            prices.append(float(lvl.get("price")))
        except (TypeError, ValueError):
            continue
    if not prices:
        return None
    return max(prices) if want_max else min(prices)


def fetch_book(token_id: str) -> tuple[Optional[float], Optional[float], Optional[float]]:
    """Return (best_bid, best_ask, midpoint) for a token, or (None, None, None)."""
    try:
        r = requests.get(f"{BASE_URL}/book", params={"token_id": token_id}, timeout=TIMEOUT)
    except requests.RequestException:
        return None, None, None
    if r.status_code != 200:
        return None, None, None
    book = r.json()
    bid = best(book.get("bids"), want_max=True)
    ask = best(book.get("asks"), want_max=False)
    if bid is not None and ask is not None:
        mid = (bid + ask) / 2
    elif bid is not None:
        mid = bid
    elif ask is not None:
        mid = ask
    else:
        mid = None
    return bid, ask, mid


def fmt_odds(x: Optional[float]) -> str:
    return f"{x * 100:5.1f}%" if x is not None else "  —  "


def print_market(market: dict) -> None:
    name = market.get("question") or market.get("slug") or market.get("market_slug") or "(no name)"
    cid = market.get("condition_id") or market.get("question_id") or ""
    end = market.get("end_date_iso") or market.get("end_date") or "—"
    state = status(market)
    print(f"[{state}] {name}")
    print(f"   condition_id: {cid}")
    print(f"   slug:         {market.get('market_slug') or market.get('slug') or '—'}")
    print(f"   end_date:     {end}")
    print(f"   accepting:    {market.get('accepting_orders')}")

    tokens = market.get("tokens") or []
    if not tokens:
        print("   (no tokens listed)")
        print()
        return

    for tok in tokens:
        outcome = tok.get("outcome") or "?"
        token_id = tok.get("token_id") or tok.get("tokenID")
        if not token_id:
            print(f"   {outcome:>6}: (no token_id)")
            continue
        bid, ask, mid = fetch_book(token_id)
        print(
            f"   {outcome:>6}: bid={fmt_odds(bid)}  ask={fmt_odds(ask)}  "
            f"mid={fmt_odds(mid)}  token={token_id[:12]}…"
        )
    print()


def main() -> int:
    p = argparse.ArgumentParser(description="Polymarket CLOB BTC market inspector")
    p.add_argument("--all", action="store_true",
                   help="Include closed/archived/inactive markets in output")
    p.add_argument("--pages", type=int, default=6,
                   help="How many pages of /markets to walk (default 6)")
    p.add_argument("--query", default="btc|bitcoin",
                   help="Regex (case-insensitive) to match market text (default btc|bitcoin)")
    p.add_argument("--no-book", action="store_true",
                   help="Skip /book lookups (faster, no odds)")
    p.add_argument("--raw", action="store_true",
                   help="Print one-line `[STATUS] question` for every BTC match "
                        "(implies --all, --no-book) — useful for surveying naming "
                        "conventions like 'above/below' vs 'up/down'.")
    args = p.parse_args()

    pattern = re.compile(args.query, re.IGNORECASE)
    print(f"Fetching markets from {BASE_URL} (up to {args.pages} pages)…")
    try:
        markets = fetch_markets(args.pages)
    except requests.RequestException as exc:
        print(f"ERROR: failed to fetch markets: {exc}", file=sys.stderr)
        return 1
    print(f"Total markets pulled: {len(markets)}")

    matching = [m for m in markets if matches(m, pattern)]
    print(f"Matched /{pattern.pattern}/: {len(matching)}")

    if args.raw:
        print()
        if not matching:
            print("(no matching markets)")
            return 0
        # Sort: ACTIVE first, then by status, then alphabetically — easier to scan.
        order = {"ACTIVE": 0, "PAUSED": 1, "INACTIVE": 2, "CLOSED": 3, "ARCHIVED": 4}
        matching.sort(key=lambda m: (order.get(status(m), 9),
                                     (m.get("question") or "").lower()))
        for m in matching:
            q = m.get("question") or m.get("slug") or m.get("market_slug") or "(no name)"
            print(f"[{status(m):8}] {q}")
        return 0

    if not args.all:
        matching = [m for m in matching if status(m) == "ACTIVE"]
        print(f"Active only: {len(matching)}")

    print()
    if not matching:
        print("(no matching markets)")
        return 0

    if args.no_book:
        # Patch fetch_book out for speed.
        global fetch_book  # noqa: PLW0603
        fetch_book = lambda _tid: (None, None, None)  # noqa: E731

    for m in matching:
        print_market(m)
    return 0


if __name__ == "__main__":
    sys.exit(main())
