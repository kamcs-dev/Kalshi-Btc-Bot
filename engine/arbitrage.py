"""Range-bracket implied probability engine for Kalshi KXBTC markets.

Each KXBTC market is a $250-wide price bracket: YES resolves if BTC closes
within [floor, ceiling). Implied probability is modeled as a normal distribution
centered on current BTC spot price with volatility that scales by sqrt(time):

    sigma = hourly_vol * btc_price * sqrt(hours_to_close)
    P(close in [floor, ceiling)) = Phi((ceiling - mu) / sigma)
                                 - Phi((floor  - mu) / sigma)

A signal fires when divergence = implied - kalshi_midpoint > threshold.
The at-the-money bracket (containing current price) will have the highest
implied probability; mispricings there are the primary target.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, asdict
from typing import List, Optional

from scipy.stats import norm

from feeds.binance import BinancePriceFeed
from feeds.kalshi import KalshiMarket, KalshiFeed

log = logging.getLogger(__name__)

HOURLY_VOL = 0.01    # 1% per hour default (~93% annualised for BTC)
MIN_HOURS  = 1 / 12  # 5-minute floor so sigma never collapses to zero


def bracket_implied_prob(
    market: KalshiMarket,
    btc_price: float,
    hourly_vol: float = HOURLY_VOL,
) -> Optional[float]:
    """P(BTC closing price falls within [floor, ceiling)) using a normal model."""
    secs = market.seconds_to_expiry
    if secs is None or secs <= 0:
        return None

    raw_hours = secs / 3600.0
    hours     = max(MIN_HOURS, raw_hours)
    sigma     = hourly_vol * btc_price * (hours ** 0.5)

    lo    = (market.strike  - btc_price) / sigma
    hi    = (market.ceiling - btc_price) / sigma
    cdf_lo = float(norm.cdf(lo))
    cdf_hi = float(norm.cdf(hi))
    prob   = cdf_hi - cdf_lo

    log.debug(
        "IMPLIED  %s  btc=%.2f  floor=%.0f  ceil=%.0f"
        "  secs=%.0f  raw_h=%.4f  clamped_h=%.4f  sigma=%.2f"
        "  lo=%.4f  hi=%.4f  cdf_lo=%.6f  cdf_hi=%.6f  prob=%.6f%s",
        market.ticker,
        btc_price,
        market.strike,
        market.ceiling,
        secs,
        raw_hours,
        hours,
        sigma,
        lo,
        hi,
        cdf_lo,
        cdf_hi,
        prob,
        "  [FLOOR_HIT]" if raw_hours < MIN_HOURS else "",
    )

    return prob


@dataclass
class Signal:
    timestamp: float
    market_id: str
    market_name: str
    floor: float
    ceiling: float
    market_odds: float      # Kalshi YES midpoint (used for divergence, not fill price)
    implied_prob: float     # normal-distribution estimate
    divergence: float
    momentum_pct: float
    btc_price: float
    signal_strength: float
    expiry_time: Optional[float] = None
    yes_bid: Optional[float] = None   # raw Kalshi bid (for spread check)
    yes_ask: Optional[float] = None   # fill price (simulator buys at ask)

    def to_row(self) -> dict:
        return asdict(self)


class ArbitrageEngine:
    def __init__(
        self,
        binance: BinancePriceFeed,
        kalshi: KalshiFeed,
        threshold: float,
        min_odds_for_entry: float,
        max_entry_price: float = 1.0,
        max_minutes_to_expiry: Optional[float] = 15.0,
        min_entry_price: float = 0.10,
        hourly_vol: float = HOURLY_VOL,
    ):
        self.binance = binance
        self.kalshi = kalshi
        self.threshold = threshold
        self.min_odds_for_entry = min_odds_for_entry
        self.max_entry_price = max_entry_price
        self.max_minutes_to_expiry = max_minutes_to_expiry
        self.min_entry_price = min_entry_price
        self.hourly_vol = hourly_vol
        # Maps ticker → unix timestamp until which the ticker is blocked.
        # Set to the contract's expiry_time when a signal fires, so the same
        # ticker cannot fire again until the contract expires.
        self._blocked_until: dict[str, float] = {}

    def evaluate(self) -> List[Signal]:
        price = self.binance.current_price
        if price is None:
            return []
        momentum_pct, _ = self.binance.momentum()
        momentum_pct = momentum_pct or 0.0

        signals: List[Signal] = []
        now = time.time()
        for market in self.kalshi.tradeable_markets:
            if not market.ticker.startswith("KXBTC"):
                continue
            sig = self._evaluate_market(market, price, momentum_pct, now)
            if sig is not None:
                signals.append(sig)
        signals.sort(key=lambda s: s.divergence, reverse=True)
        return signals

    def nearest_brackets_debug(self, n: int = 5) -> List[dict]:
        """Return diagnostics for the N bracket markets nearest to current BTC price.

        Each dict has: ticker, floor, ceiling, market_odds, implied, divergence,
        filter_reason (one of SIGNAL / DIV_TOO_LOW / IMPL_TOO_LOW / NO_EXPIRY /
        DEBOUNCE / NO_MIDPOINT).
        """
        price = self.binance.current_price
        if price is None:
            return []
        markets = [
            m for m in self.kalshi.active_markets
            if m.ticker.startswith("KXBTC") and m.midpoint is not None
        ]
        markets.sort(key=lambda m: abs((m.strike + m.ceiling) / 2.0 - price))
        now = time.time()
        out = []
        for m in markets[:n]:
            secs = m.seconds_to_expiry
            tte_min = secs / 60.0 if secs is not None else None
            implied = bracket_implied_prob(m, price, self.hourly_vol)
            mid = m.midpoint
            if self.max_minutes_to_expiry is not None and (tte_min is None or tte_min > self.max_minutes_to_expiry):
                reason = f"TTE_TOO_HIGH ({tte_min:.0f}m > max {self.max_minutes_to_expiry:.0f}m)" if tte_min is not None else "NO_EXPIRY"
            elif implied is None:
                reason = "NO_EXPIRY"
            elif implied < self.min_odds_for_entry:
                reason = f"IMPL_TOO_LOW ({implied:.1%} < min {self.min_odds_for_entry:.1%})"
            elif mid is None:
                reason = "NO_MIDPOINT"
            else:
                div = implied - mid
                if div < self.threshold:
                    reason = f"DIV_TOO_LOW ({div:+.1%} < threshold {self.threshold:.1%})"
                elif m.yes_ask is not None and m.yes_ask < self.min_entry_price:
                    reason = f"ASK_TOO_LOW ({m.yes_ask:.1%} < min {self.min_entry_price:.1%})"
                elif m.yes_ask is not None and m.yes_ask > self.max_entry_price:
                    reason = f"ASK_TOO_HIGH ({m.yes_ask:.1%} > max {self.max_entry_price:.1%})"
                elif now < self._blocked_until.get(m.ticker, 0.0):
                    reason = "DEBOUNCE"
                else:
                    reason = "SIGNAL"
            out.append({
                "ticker": m.ticker,
                "floor": m.strike,
                "ceiling": m.ceiling,
                "market_odds": mid,
                "implied": implied,
                "divergence": (implied - mid) if implied is not None and mid is not None else None,
                "filter_reason": reason,
            })
        return out

    def _evaluate_market(
        self,
        market: KalshiMarket,
        price: float,
        momentum_pct: float,
        now: float,
    ) -> Optional[Signal]:
        if market.midpoint is None:
            return None

        if self.max_minutes_to_expiry is not None:
            secs = market.seconds_to_expiry
            if secs is None or secs / 60.0 > self.max_minutes_to_expiry:
                return None

        implied = bracket_implied_prob(market, price, self.hourly_vol)
        if implied is None or implied < self.min_odds_for_entry - 0.001:
            log.debug(
                "SKIP  %s  implied=%.1f%%  min_odds=%.1f%%  [IMPL_TOO_LOW]",
                market.ticker,
                (implied or 0) * 100,
                self.min_odds_for_entry * 100,
            )
            return None

        divergence = implied - market.midpoint
        if divergence < self.threshold:
            log.debug(
                "SKIP  %s  div=%+.1f%%  threshold=%.1f%%  [DIV_TOO_LOW]",
                market.ticker, divergence * 100, self.threshold * 100,
            )
            return None

        if now < self._blocked_until.get(market.ticker, 0.0):
            return None

        if market.yes_ask is not None and market.yes_ask < self.min_entry_price:
            log.debug(
                "SKIP  %s  yes_ask=%.1f%%  min_entry=%.1f%%  [ASK_TOO_LOW]",
                market.ticker, market.yes_ask * 100, self.min_entry_price * 100,
            )
            return None

        if market.yes_ask is not None and market.yes_ask > self.max_entry_price:
            log.debug(
                "SKIP  %s  yes_ask=%.1f%%  max_entry=%.1f%%  [ASK_TOO_HIGH]",
                market.ticker, market.yes_ask * 100, self.max_entry_price * 100,
            )
            return None

        expiry_ts = market.expiration.timestamp() if market.expiration else None
        # Block this ticker until the contract expires so we never emit a second
        # signal for the same bracket within the same contract lifetime.
        self._blocked_until[market.ticker] = expiry_ts if expiry_ts else now + 86400.0

        strength = min(1.0, divergence / max(self.threshold, 1e-9))
        log.info(
            "SIGNAL  %s  $%.0f-$%.0f  btc=%.2f  "
            "kalshi=%.1f%%  implied=%.1f%%  div=%.1f%%",
            market.ticker, market.strike, market.ceiling, price,
            market.midpoint * 100, implied * 100, divergence * 100,
        )
        return Signal(
            timestamp=now,
            market_id=market.ticker,
            market_name=market.display_name,
            floor=market.strike,
            ceiling=market.ceiling,
            market_odds=market.midpoint,
            implied_prob=implied,
            divergence=divergence,
            momentum_pct=momentum_pct,
            btc_price=price,
            signal_strength=strength,
            expiry_time=expiry_ts,
            yes_bid=market.yes_bid,
            yes_ask=market.yes_ask,
        )
