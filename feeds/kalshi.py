"""Kalshi event-contract poller for active KXBTC/KXETH price markets.

Discovery run every market_refresh_seconds (default 30s): walks all pages,
builds the full market list. Price refresh runs every poll_interval (default
2s): re-fetches page 1 of each series and updates yes_bid/yes_ask/midpoint
on already-known markets. Page 1 is sorted by closest expiry, so the most
actionable markets stay fresh.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

import aiohttp

log = logging.getLogger(__name__)

SERIES: Tuple[str, ...] = ("KXBTC", "KXETH")
SLOW_REFRESH_INTERVAL = 30.0   # seconds between full multi-page price refreshes


# ---------------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------------

def _parse_dollars(val: object) -> Optional[float]:
    if val is None:
        return None
    try:
        return float(val)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _parse_expiry(raw: dict) -> Optional[datetime]:
    """Prefer close_time (market closes to new bets); fall back to expiration."""
    ts = (
        raw.get("close_time")
        or raw.get("expected_expiration_time")
        or raw.get("expiration_time")
    )
    if not ts:
        return None
    try:
        return datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return None


def _parse_side(raw: dict) -> str:
    """Return 'ABOVE', 'BELOW', 'BRACKET', or 'UNKNOWN'."""
    strike_type = (raw.get("strike_type") or "").lower()
    if strike_type == "greater":
        return "ABOVE"
    if strike_type in ("less", "lesser"):
        return "BELOW"
    if strike_type == "between":
        return "BRACKET"
    # Fallback: read subtitle text.
    subtitle = (raw.get("subtitle") or raw.get("yes_sub_title") or "").lower()
    if "or above" in subtitle:
        return "ABOVE"
    if "or below" in subtitle:
        return "BELOW"
    if " to " in subtitle:
        return "BRACKET"
    return "UNKNOWN"


def _midpoint(bid: Optional[float], ask: Optional[float]) -> Optional[float]:
    if bid is not None and ask is not None:
        return (bid + ask) / 2.0
    return bid if bid is not None else ask


BRACKET_WIDTH = 250.0  # fallback only — live markets always return cap_strike


def _build_market(raw: dict) -> Optional[KalshiMarket]:
    ticker = raw.get("ticker")
    if not ticker:
        return None

    side = _parse_side(raw)

    # Only process bracket markets — ABOVE/BELOW require a different model.
    if side != "BRACKET":
        return None

    # floor_strike is the lower bound of the bracket (width varies: $100/$250/$500 by series).
    floor = raw.get("floor_strike")
    strike: Optional[float] = None
    if floor is not None:
        try:
            strike = float(floor)
        except (TypeError, ValueError):
            pass
    if strike is None:
        m = re.search(r"-[BT]([\d.]+)$", ticker)
        if m:
            try:
                strike = float(m.group(1))
            except ValueError:
                pass
    if strike is None:
        return None

    # Use cap_strike from the API (the inclusive upper bound); add 0.01 to make
    # the ceiling exclusive so the simulator check `floor <= price < ceiling` is correct.
    # cap_strike varies by series: $100 brackets → 99.99, $250 → 249.99, $500 → 499.99.
    cap = raw.get("cap_strike")
    if cap is not None:
        try:
            ceiling = float(cap) + 0.01
        except (TypeError, ValueError):
            ceiling = strike + BRACKET_WIDTH
    else:
        ceiling = strike + BRACKET_WIDTH

    yes_bid = _parse_dollars(raw.get("yes_bid_dollars"))
    yes_ask = _parse_dollars(raw.get("yes_ask_dollars"))

    return KalshiMarket(
        ticker=ticker,
        title=raw.get("title") or ticker,
        side=side,
        strike=strike,
        ceiling=ceiling,
        yes_bid=yes_bid,
        yes_ask=yes_ask,
        midpoint=_midpoint(yes_bid, yes_ask),
        expiration=_parse_expiry(raw),
        last_updated=time.time(),
        raw=raw,
    )


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------

@dataclass
class KalshiMarket:
    ticker: str
    title: str
    side: str               # "BRACKET" (only type we process now)
    strike: float           # lower bound (floor_strike from API)
    ceiling: float          # exclusive upper bound (cap_strike + 0.01 from API, or strike + BRACKET_WIDTH fallback)
    yes_bid: Optional[float]
    yes_ask: Optional[float]
    midpoint: Optional[float]
    expiration: Optional[datetime]
    last_updated: float = 0.0
    raw: dict = field(default_factory=dict)

    @property
    def display_name(self) -> str:
        subtitle = self.raw.get("subtitle") or self.raw.get("yes_sub_title") or ""
        series = self.ticker.split("-")[0]
        return f"{subtitle} [{series}]" if subtitle else self.ticker

    @property
    def spread(self) -> Optional[float]:
        if self.yes_bid is not None and self.yes_ask is not None:
            return self.yes_ask - self.yes_bid
        return None

    @property
    def seconds_to_expiry(self) -> Optional[float]:
        if self.expiration is None:
            return None
        return (self.expiration - datetime.now(timezone.utc)).total_seconds()


# ---------------------------------------------------------------------------
# Feed
# ---------------------------------------------------------------------------

class KalshiFeed:
    """Polls Kalshi KXBTC/KXETH markets for live YES/NO quotes."""

    def __init__(
        self,
        base_url: str,
        poll_interval: float,
        market_refresh_seconds: int,
        series: Tuple[str, ...] = SERIES,
        max_hours_to_expiry: float = 4.0,
    ):
        self.base_url = base_url.rstrip("/")
        self.poll_interval = max(poll_interval, 2.0)
        self.market_refresh_seconds = market_refresh_seconds
        self.series = series
        self.max_hours_to_expiry = max_hours_to_expiry
        self.markets: Dict[str, KalshiMarket] = {}
        self._session: Optional[aiohttp.ClientSession] = None
        self._last_refresh = 0.0
        self._last_slow_refresh = 0.0
        self._last_error: Optional[str] = None
        self._connected = False

    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def last_error(self) -> Optional[str]:
        return self._last_error

    MAX_TRADEABLE_SPREAD  = 0.10  # 10 percentage points
    MAX_HOURS_TO_EXPIRY   = 4.0  # default; overridden via constructor

    @property
    def active_markets(self) -> List[KalshiMarket]:
        """All bracket markets with a fresh quote (used for display)."""
        stale_cutoff = time.time() - 120.0
        return [
            m for m in self.markets.values()
            if m.midpoint is not None
            and m.side == "BRACKET"
            and m.last_updated > stale_cutoff
        ]

    @property
    def tradeable_markets(self) -> List[KalshiMarket]:
        """active_markets filtered to tradeable contracts only.

        Filters applied (in addition to active_markets base filters):
          - yes_ask > 0
          - spread <= MAX_TRADEABLE_SPREAD (10pp)
          - seconds_to_expiry <= max_hours_to_expiry * 3600
            (excludes 24-hour daily contracts whose sigma is too wide
            for wide/daily brackets to carry meaningful implied probability)

        active_markets is kept unfiltered so the dashboard can still
        display all brackets near the current price.
        """
        max_secs = self.max_hours_to_expiry * 3600.0
        return [
            m for m in self.active_markets
            if m.yes_ask is not None
            and m.yes_ask > 0
            and (m.spread is None or m.spread <= self.MAX_TRADEABLE_SPREAD)
            and m.seconds_to_expiry is not None
            and 0 < m.seconds_to_expiry <= max_secs
        ]

    @property
    def display_markets(self) -> List[KalshiMarket]:
        """Same as tradeable_markets — the subset shown in the bracket table."""
        return self.tradeable_markets

    async def run(self) -> None:
        timeout = aiohttp.ClientTimeout(total=15)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            self._session = session
            while True:
                try:
                    if time.time() - self._last_refresh > self.market_refresh_seconds:
                        await self._refresh_markets()
                    else:
                        await self._refresh_prices()
                    self._connected = True
                    self._last_error = None
                except aiohttp.ClientError as exc:
                    self._connected = False
                    self._last_error = f"HTTP error: {exc}"
                    log.warning("Kalshi request failed: %s", exc)
                except asyncio.TimeoutError:
                    self._connected = False
                    self._last_error = "Kalshi request timed out"
                    log.warning("Kalshi request timed out")
                except Exception as exc:  # noqa: BLE001
                    self._connected = False
                    self._last_error = f"Unexpected: {exc}"
                    log.exception("Kalshi loop error")
                await asyncio.sleep(self.poll_interval)

    async def _fetch_page(self, series: str, cursor: str = "") -> Tuple[List[dict], str]:
        assert self._session is not None
        params: dict = {"series_ticker": series, "status": "open", "limit": 100}
        if cursor:
            params["cursor"] = cursor
        async with self._session.get(f"{self.base_url}/markets", params=params) as resp:
            if resp.status != 200:
                log.warning("Kalshi /markets HTTP %s for series=%s", resp.status, series)
                return [], ""
            payload = await resp.json()
        return payload.get("markets") or [], payload.get("cursor") or ""

    async def _refresh_markets(self) -> None:
        """Additive discovery: merge new markets in, evict only confirmed-expired ones.

        Build-then-swap: all fetching happens into a local dict; self.markets is
        only replaced on clean completion. Any exception leaves self.markets intact.

        _last_refresh is bumped at the START so that _refresh_prices runs on the
        next cycle even if we fail mid-way — this keeps existing market quotes
        fresh instead of letting them go stale while discovery retries.
        """
        n_before = len(self.markets)
        log.info("_refresh_markets: starting (%d markets currently)", n_before)
        # Bump now so _refresh_prices can run on the next cycle even on failure.
        self._last_refresh = time.time()

        # Start from a copy — all modifications go into new_markets until success.
        new_markets: Dict[str, KalshiMarket] = dict(self.markets)
        newly_added: list[str] = []

        try:
            for series in self.series:
                cursor = ""
                for _ in range(10):
                    raws, cursor = await self._fetch_page(series, cursor)
                    for raw in raws:
                        m = _build_market(raw)
                        if m is None:
                            continue
                        # Preserve last_updated from existing entry so the staleness
                        # check in active_markets reflects the last real price update.
                        if m.ticker in new_markets:
                            m.last_updated = new_markets[m.ticker].last_updated
                        else:
                            newly_added.append(m.ticker)
                        new_markets[m.ticker] = m
                    if not cursor:
                        break

            # Evict markets whose expiration is confirmed in the past.
            now = datetime.now(timezone.utc)
            expired = [
                ticker for ticker, m in new_markets.items()
                if m.expiration is not None and m.expiration <= now
            ]
            for ticker in expired:
                del new_markets[ticker]

            # All pages fetched cleanly — commit the new dict.
            self.markets = new_markets
            if newly_added:
                log.info("New contracts discovered: %s", newly_added)
            log.info("_refresh_markets: completed (%d markets)", len(self.markets))

        except Exception as exc:
            # self.markets is untouched (new_markets was local-only).
            # _last_refresh was already bumped above so _refresh_prices will run
            # next cycle to keep existing quotes from going stale.
            log.warning(
                "_refresh_markets failed (%s: %s) — retaining %d existing markets",
                type(exc).__name__, exc, n_before,
            )

    async def fetch_market_status(self, ticker: str) -> Optional[dict]:
        """Return settlement info for one market from the public Kalshi API.

        Returns a dict with keys {status, result, expiration_value} on success,
        or None on any network/parse failure (caller should retry next cycle).
        No auth required — this is a public read-only endpoint.
        """
        if self._session is None:
            log.warning("fetch_market_status called before session is open for %s", ticker)
            return None
        try:
            url = f"{self.base_url}/markets/{ticker}"
            async with self._session.get(url) as resp:
                if resp.status != 200:
                    log.warning("fetch_market_status %s → HTTP %s", ticker, resp.status)
                    return None
                payload = await resp.json()
            market = payload.get("market") or {}
            return {
                "status":            market.get("status"),
                "result":            market.get("result"),
                "expiration_value":  market.get("expiration_value"),
            }
        except Exception as exc:  # noqa: BLE001
            log.warning("fetch_market_status %s error: %s", ticker, exc)
            return None

    async def _refresh_prices(self) -> None:
        """Quote refresh: update bid/ask on known markets.

        Fast path (every cycle): fetches page 1 per series — closest-expiry
        contracts, which are the most actionable.
        Slow path (every SLOW_REFRESH_INTERVAL seconds): fetches all 10 pages
        so further-out contracts stay fresh too.
        """
        now = time.time()
        do_slow_pages = (now - self._last_slow_refresh) >= SLOW_REFRESH_INTERVAL
        for series in self.series:
            cursor = ""
            pages_to_fetch = 10 if do_slow_pages else 1
            for _ in range(pages_to_fetch):
                raws, cursor = await self._fetch_page(series, cursor)
                for raw in raws:
                    ticker = raw.get("ticker")
                    if not ticker or ticker not in self.markets:
                        continue
                    bid = _parse_dollars(raw.get("yes_bid_dollars"))
                    ask = _parse_dollars(raw.get("yes_ask_dollars"))
                    if bid is None and ask is None:
                        continue
                    m = self.markets[ticker]
                    m.yes_bid = bid
                    m.yes_ask = ask
                    m.midpoint = _midpoint(bid, ask)
                    m.last_updated = now
                if not cursor:
                    break
        if do_slow_pages:
            self._last_slow_refresh = now
