"""Range-bracket implied probability engine for Kalshi KXBTC markets.

Each KXBTC market is a variable-width price bracket: YES resolves if BTC closes
within [floor, ceiling). Width varies by series ($100 hourly, $250 EOD, $500 daily).
Ceiling is sourced from cap_strike in the API response. Implied probability is modeled
as a normal distribution
centered on current BTC spot price with volatility that scales by sqrt(time):

    sigma = hourly_vol * btc_price * sqrt(hours_to_close)
    P(close in [floor, ceiling)) = Phi((ceiling - mu) / sigma)
                                 - Phi((floor  - mu) / sigma)

A signal fires when divergence = implied - kalshi_midpoint > threshold.
The at-the-money bracket (containing current price) will have the highest
implied probability; mispricings there are the primary target.
"""
from __future__ import annotations

import csv
import logging
import time
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Any, List, Optional

from scipy.stats import norm

from feeds.binance import BinancePriceFeed
from feeds.kalshi import KalshiMarket, KalshiFeed

log = logging.getLogger(__name__)

# Retained for offline analysis / backtesting only — not used in the live evaluation path.
HOURLY_VOL = 0.01    # 1% per hour default (~93% annualised for BTC)

HIGH_VOL_THRESHOLD    = 0.04   # vol_15m_pct at or above this = HIGH tercile, skip live
SKIP_ABOVE_BRACKET    = True   # bracket entirely above btc_price = skip live
MIN_ASK_FOR_TRADE     = 0.25   # minimum ask for live trades (supersedes min_entry_price=0.10)
SHADOW_MIN_DIVERGENCE = 0.03   # shadow-log all evaluations at or above this divergence
LOW_VOL_THRESHOLD     = 0.025  # below this = LOW vol tercile (used by straddle_lowvol variant)

SHADOW_VARIANTS: dict[str, dict] = {
    "current": {
        "skip_high_vol":   True,
        "skip_above":      True,
        "min_ask":         0.25,
        "straddle_only":   False,
        "low_vol_only":    False,
        "max_tte_minutes": None,
    },
    "tight_ask": {
        "skip_high_vol":   True,
        "skip_above":      True,
        "min_ask":         0.35,   # test cutting the 25-35% bucket (was -2.2pp edge on n=18)
        "straddle_only":   False,
        "low_vol_only":    False,
        "max_tte_minutes": None,
    },
    "straddle_only": {
        "skip_high_vol":   True,
        "skip_above":      True,
        "min_ask":         0.25,
        "straddle_only":   True,
        "low_vol_only":    False,
        "max_tte_minutes": None,
    },
    "straddle_lowvol": {
        "skip_high_vol":   True,
        "skip_above":      True,
        "min_ask":         0.25,
        "straddle_only":   True,
        "low_vol_only":    True,
        "max_tte_minutes": None,
    },
    "current_plus_ask40": {
        "skip_high_vol":   True,
        "skip_above":      True,
        "min_ask":         0.40,   # cuts the 25-40% losing ask bucket (29.3% WR on n=174)
        "straddle_only":   False,
        "low_vol_only":    False,
        "max_tte_minutes": None,
    },
    "current_optimal": {
        "skip_high_vol":   True,
        "skip_above":      True,
        "min_ask":         0.40,   # combines STRADDLE + high ask — both strongest live signals
        "straddle_only":   True,
        "low_vol_only":    False,
        "max_tte_minutes": None,
    },
    "max_filter": {
        "skip_high_vol":   True,
        "skip_above":      True,
        "min_ask":         0.40,   # STRADDLE + ASK>=40 + LOW vol — all three cuts stacked
        "straddle_only":   True,
        "low_vol_only":    True,
        "max_tte_minutes": None,
    },
    "current_optimal_tte": {
        "skip_high_vol":   True,
        "skip_above":      True,
        "min_ask":         0.40,   # STRADDLE + ASK>=40 + TTE<=7m (live data: 77% WR at 0-3m)
        "straddle_only":   True,
        "low_vol_only":    False,
        "max_tte_minutes": 7.0,
    },
    # live_v2 candidates: start from passed_current, add tighter ask/TTE cuts
    "live_v2_ask55_tte7": {
        "skip_high_vol":   True,
        "skip_above":      True,
        "min_ask":         0.55,
        "straddle_only":   False,
        "low_vol_only":    False,
        "max_tte_minutes": 7.0,
    },
    "live_v2_ask70_tte7": {
        "skip_high_vol":   True,
        "skip_above":      True,
        "min_ask":         0.70,
        "straddle_only":   False,
        "low_vol_only":    False,
        "max_tte_minutes": 7.0,
    },
    "live_v2_tte3": {
        "skip_high_vol":   True,
        "skip_above":      True,
        "min_ask":         0.25,
        "straddle_only":   False,
        "low_vol_only":    False,
        "max_tte_minutes": 3.0,
    },
    "live_v2_ask70": {
        "skip_high_vol":   True,
        "skip_above":      True,
        "min_ask":         0.70,
        "straddle_only":   False,
        "low_vol_only":    False,
        "max_tte_minutes": None,
    },
}

SKIPPED_FIELDS = [
    "timestamp", "ticker", "floor", "ceiling",
    "divergence", "implied", "market_odds",
    "minutes_to_expiry", "yes_ask", "skip_reason",
]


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
    sigma     = hourly_vol * btc_price * (raw_hours ** 0.5)

    lo    = (market.strike  - btc_price) / sigma
    hi    = (market.ceiling - btc_price) / sigma
    cdf_lo = float(norm.cdf(lo))
    cdf_hi = float(norm.cdf(hi))
    prob   = cdf_hi - cdf_lo

    log.debug(
        "IMPLIED  %s  btc=%.2f  floor=%.0f  ceil=%.0f"
        "  secs=%.0f  raw_h=%.4f  sigma=%.2f"
        "  lo=%.4f  hi=%.4f  cdf_lo=%.6f  cdf_hi=%.6f  prob=%.6f",
        market.ticker,
        btc_price,
        market.strike,
        market.ceiling,
        secs,
        raw_hours,
        sigma,
        lo,
        hi,
        cdf_lo,
        cdf_hi,
        prob,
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
    vol_15m_pct: Optional[float] = None  # realized 1-min return std over last 15 min (%)

    def to_row(self) -> dict:
        return asdict(self)


def _evaluate_variant(
    cfg: dict,
    *,
    divergence: float,
    threshold: float,
    minutes_to_expiry: Optional[float],
    max_minutes_to_expiry: Optional[float],
    vol_15m: float,
    ask: Optional[float],
    min_entry_price: float,
    max_entry_price: float,
    bracket_position: str,
    debounced: bool,
) -> bool:
    """Return True if this signal would pass the given variant filter configuration."""
    if divergence < threshold:
        return False
    if debounced:
        return False
    if max_minutes_to_expiry is not None and (
        minutes_to_expiry is None or minutes_to_expiry > max_minutes_to_expiry
    ):
        return False
    # Variant-specific TTE cap (tighter than the engine-wide cap when set)
    variant_tte_cap = cfg.get("max_tte_minutes")
    if variant_tte_cap is not None and (
        minutes_to_expiry is None or minutes_to_expiry > variant_tte_cap
    ):
        return False
    if ask is not None and ask < min_entry_price:
        return False
    if ask is not None and ask > max_entry_price:
        return False
    if cfg["skip_high_vol"] and vol_15m >= HIGH_VOL_THRESHOLD:
        return False
    if cfg["skip_above"] and bracket_position == "ABOVE":
        return False
    if ask is not None and ask < cfg["min_ask"]:
        return False
    if cfg["straddle_only"] and bracket_position != "STRADDLE":
        return False
    if cfg["low_vol_only"] and vol_15m >= LOW_VOL_THRESHOLD:
        return False
    return True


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
        skipped_log: Optional[Path] = None,
        shadow_logger: Optional[Any] = None,
        live_filter_variant: str = "current",
    ):
        self.binance = binance
        self.kalshi = kalshi
        self.threshold = threshold
        self.min_odds_for_entry = min_odds_for_entry
        self.max_entry_price = max_entry_price
        self.max_minutes_to_expiry = max_minutes_to_expiry
        self.min_entry_price = min_entry_price
        self.hourly_vol = hourly_vol
        self.skipped_log = skipped_log
        self.shadow_logger = shadow_logger
        # Maps ticker → unix timestamp until which the ticker is blocked.
        # Set to the contract's expiry_time when a signal fires, so the same
        # ticker cannot fire again until the contract expires.
        self._blocked_until: dict[str, float] = {}

        vcfg = SHADOW_VARIANTS.get(live_filter_variant)
        if vcfg is None:
            raise ValueError(
                f"Unknown LIVE_FILTER_VARIANT {live_filter_variant!r}; "
                f"valid choices: {list(SHADOW_VARIANTS)}"
            )
        self._live_variant_cfg = vcfg
        self._live_filter_variant_name = live_filter_variant
        log.info(
            "Live filter variant: %s  (min_ask=%.2f  straddle_only=%s"
            "  max_tte=%s  low_vol_only=%s)",
            live_filter_variant,
            vcfg["min_ask"],
            vcfg["straddle_only"],
            vcfg.get("max_tte_minutes"),
            vcfg["low_vol_only"],
        )
        self._ensure_skipped_csv()

    def _ensure_skipped_csv(self) -> None:
        if self.skipped_log is None:
            return
        self.skipped_log.parent.mkdir(parents=True, exist_ok=True)
        if not self.skipped_log.exists() or self.skipped_log.stat().st_size == 0:
            with self.skipped_log.open("w", newline="") as f:
                csv.DictWriter(f, fieldnames=SKIPPED_FIELDS).writeheader()

    def _log_skipped(
        self,
        market: KalshiMarket,
        now: float,
        implied: float,
        divergence: float,
        minutes_to_expiry: Optional[float],
        reason: str,
    ) -> None:
        log.debug(
            "SKIPPED  %s  div=%+.1f%%  reason=%s",
            market.ticker, divergence * 100, reason,
        )
        if self.skipped_log is None:
            return
        row = {
            "timestamp":        f"{now:.3f}",
            "ticker":           market.ticker,
            "floor":            f"{market.strike:.2f}",
            "ceiling":          f"{market.ceiling:.2f}",
            "divergence":       f"{divergence:.4f}",
            "implied":          f"{implied:.4f}",
            "market_odds":      f"{market.midpoint:.4f}",
            "minutes_to_expiry": f"{minutes_to_expiry:.1f}" if minutes_to_expiry is not None else "",
            "yes_ask":          f"{market.yes_ask:.4f}" if market.yes_ask is not None else "",
            "skip_reason":      reason,
        }
        try:
            with self.skipped_log.open("a", newline="") as f:
                csv.DictWriter(f, fieldnames=SKIPPED_FIELDS).writerow(row)
        except OSError as exc:
            log.warning("Could not append to skipped log %s: %s", self.skipped_log, exc)

    def evaluate(self) -> List[Signal]:
        price = self.binance.current_price
        if price is None:
            return []
        momentum_pct, _ = self.binance.momentum()
        momentum_pct = momentum_pct or 0.0

        signals: List[Signal] = []
        now = time.time()
        kxbtc = [m for m in self.kalshi.tradeable_markets if m.ticker.startswith("KXBTC")]
        # Determine which hourly ticker expires soonest (is_closest_expiry dimension).
        kxbtc_hourly = [
            m for m in kxbtc
            if m.seconds_to_expiry is not None and (m.ceiling - m.strike) <= 100.05
        ]
        closest = min(kxbtc_hourly, key=lambda m: m.seconds_to_expiry, default=None)
        closest_ticker: Optional[str] = closest.ticker if closest is not None else None
        for market in kxbtc:
            sig = self._evaluate_market(
                market, price, momentum_pct, now,
                is_closest_expiry=(market.ticker == closest_ticker),
            )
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
            if m.ticker.startswith("KXBTC")
            and m.midpoint is not None
            and (m.ceiling - m.strike) <= 100.05  # hourly only — match dashboard filter
        ]
        markets.sort(key=lambda m: abs((m.strike + m.ceiling) / 2.0 - price))
        now = time.time()
        vol_15m = self.binance.vol_15m_pct()
        dynamic_hourly_vol = (vol_15m / 100.0) * (60.0 ** 0.5) if (vol_15m is not None and vol_15m > 0) else None
        out = []
        for m in markets[:n]:
            secs = m.seconds_to_expiry
            tte_min = secs / 60.0 if secs is not None else None
            if dynamic_hourly_vol is None:
                implied = None
                reason = "NO_REALIZED_VOL"
            else:
                implied = bracket_implied_prob(m, price, dynamic_hourly_vol)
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
                    elif vol_15m is not None and vol_15m >= HIGH_VOL_THRESHOLD:
                        reason = f"HIGH_VOL ({vol_15m:.3f}% >= {HIGH_VOL_THRESHOLD:.3f}%)"
                    elif SKIP_ABOVE_BRACKET and m.strike > price:
                        reason = "ABOVE_BRACKET"
                    elif m.yes_ask is not None and m.yes_ask < MIN_ASK_FOR_TRADE:
                        reason = f"ASK_LT_25 ({m.yes_ask:.1%} < {MIN_ASK_FOR_TRADE:.1%})"
                    else:
                        # Variant-specific cuts — read from same config as live filter.
                        vcfg = self._live_variant_cfg
                        if m.ceiling <= price:
                            bp = "BELOW"
                        elif m.strike > price:
                            bp = "ABOVE"
                        else:
                            bp = "STRADDLE"
                        if vcfg["max_tte_minutes"] is not None and (
                            tte_min is None or tte_min > vcfg["max_tte_minutes"]
                        ):
                            reason = (
                                f"VARIANT_TTE_HIGH ({tte_min:.0f}m > {vcfg['max_tte_minutes']:.0f}m)"
                                if tte_min is not None else "VARIANT_TTE_HIGH (no expiry)"
                            )
                        elif m.yes_ask is not None and m.yes_ask < vcfg["min_ask"]:
                            reason = f"VARIANT_ASK_LOW ({m.yes_ask:.0%} < {vcfg['min_ask']:.0%})"
                        elif vcfg["straddle_only"] and bp != "STRADDLE":
                            reason = "VARIANT_NOT_STRADDLE"
                        elif vcfg["low_vol_only"] and vol_15m is not None and vol_15m >= LOW_VOL_THRESHOLD:
                            reason = "VARIANT_NOT_LOWVOL"
                        else:
                            reason = "SIGNAL"
            out.append({
                "ticker": m.ticker,
                "floor": m.strike,
                "ceiling": m.ceiling,
                "market_odds": m.midpoint,
                "implied": implied,
                "divergence": (implied - m.midpoint) if implied is not None and m.midpoint is not None else None,
                "filter_reason": reason,
            })
        return out

    def _evaluate_market(
        self,
        market: KalshiMarket,
        price: float,
        momentum_pct: float,
        now: float,
        is_closest_expiry: bool = False,
    ) -> Optional[Signal]:
        if market.midpoint is None:
            return None

        if (market.ceiling - market.strike) > 100.05:
            return None   # skip $250 daily and $500 weekly — hourly $100 contracts only

        vol_15m = self.binance.vol_15m_pct()
        if vol_15m is None or vol_15m <= 0:
            log.debug("SKIP %s no_realized_vol", market.ticker)
            return None
        dynamic_hourly_vol = (vol_15m / 100.0) * (60.0 ** 0.5)

        implied = bracket_implied_prob(market, price, dynamic_hourly_vol)
        if implied is None or implied < self.min_odds_for_entry - 0.001:
            log.debug(
                "SKIP  %s  implied=%.1f%%  min_odds=%.1f%%  [IMPL_TOO_LOW]",
                market.ticker,
                (implied or 0) * 100,
                self.min_odds_for_entry * 100,
            )
            return None

        divergence = implied - market.midpoint

        # Compute TTE and expiry now so shadow logger and live filter share them.
        secs = market.seconds_to_expiry
        minutes_to_expiry = secs / 60.0 if secs is not None else None
        expiry_ts = market.expiration.timestamp() if market.expiration else None

        # Compute bracket_position once — used by shadow logger, variant eval, and live filter.
        if market.ceiling <= price:
            bracket_position = "BELOW"
        elif market.strike > price:
            bracket_position = "ABOVE"
        else:
            bracket_position = "STRADDLE"

        # Shadow logging: capture all evaluations with divergence >= 3pp.
        if self.shadow_logger is not None and divergence >= SHADOW_MIN_DIVERGENCE:
            debounced = now < self._blocked_until.get(market.ticker, 0.0)
            reasons: List[str] = []
            if divergence < self.threshold:
                reasons.append("DIVERGENCE_TOO_LOW")
            if self.max_minutes_to_expiry is not None and (
                minutes_to_expiry is None or minutes_to_expiry > self.max_minutes_to_expiry
            ):
                reasons.append("TTE_TOO_HIGH")
            if debounced:
                reasons.append("DEBOUNCED")
            ask = market.yes_ask
            if ask is not None and ask < self.min_entry_price:
                reasons.append("ASK_TOO_LOW")
            if ask is not None and ask > self.max_entry_price:
                reasons.append("ASK_TOO_HIGH")
            if vol_15m >= HIGH_VOL_THRESHOLD:
                reasons.append("HIGH_VOL")
            if SKIP_ABOVE_BRACKET and market.strike > price:
                reasons.append("ABOVE")
            if ask is not None and ask < MIN_ASK_FOR_TRADE:
                reasons.append("ASK_LT_25")
            variant_results = {
                name: _evaluate_variant(
                    cfg,
                    divergence=divergence,
                    threshold=self.threshold,
                    minutes_to_expiry=minutes_to_expiry,
                    max_minutes_to_expiry=self.max_minutes_to_expiry,
                    vol_15m=vol_15m,
                    ask=market.yes_ask,
                    min_entry_price=self.min_entry_price,
                    max_entry_price=self.max_entry_price,
                    bracket_position=bracket_position,
                    debounced=debounced,
                )
                for name, cfg in SHADOW_VARIANTS.items()
            }
            self.shadow_logger.record(
                market_id=market.ticker,
                market_name=market.display_name,
                floor=market.strike,
                ceiling=market.ceiling,
                btc_price=price,
                market_odds=market.midpoint,
                implied_prob=implied,
                divergence=divergence,
                simulated_entry=market.yes_ask,
                yes_bid=market.yes_bid,
                momentum_pct=momentum_pct,
                vol_15m_pct=vol_15m,
                minutes_to_expiry=minutes_to_expiry,
                bracket_position=bracket_position,
                live_filter_passed=len(reasons) == 0,
                rejection_reasons=reasons,
                expiry_time=expiry_ts,
                is_closest_expiry=is_closest_expiry,
                variant_results=variant_results,
            )

        if divergence < self.threshold:
            log.debug(
                "SKIP  %s  div=%+.1f%%  threshold=%.1f%%  [DIV_TOO_LOW]",
                market.ticker, divergence * 100, self.threshold * 100,
            )
            return None

        if now < self._blocked_until.get(market.ticker, 0.0):
            return None

        # Divergence threshold passed — skips beyond this point are recorded.
        if self.max_minutes_to_expiry is not None:
            if minutes_to_expiry is None or minutes_to_expiry > self.max_minutes_to_expiry:
                self._log_skipped(market, now, implied, divergence, minutes_to_expiry, "TTE_TOO_HIGH")
                return None

        if market.yes_ask is not None and market.yes_ask < self.min_entry_price:
            self._log_skipped(market, now, implied, divergence, minutes_to_expiry, "ASK_TOO_LOW")
            return None

        if market.yes_ask is not None and market.yes_ask > self.max_entry_price:
            log.debug(
                "SKIP  %s  yes_ask=%.1f%%  max_entry=%.1f%%  [ASK_TOO_HIGH]",
                market.ticker, market.yes_ask * 100, self.max_entry_price * 100,
            )
            return None

        # Three additional live filter cuts (added May 9).
        if vol_15m >= HIGH_VOL_THRESHOLD:
            self._log_skipped(market, now, implied, divergence, minutes_to_expiry, "HIGH_VOL")
            return None

        if SKIP_ABOVE_BRACKET and market.strike > price:
            self._log_skipped(market, now, implied, divergence, minutes_to_expiry, "ABOVE_BRACKET")
            return None

        if market.yes_ask is not None and market.yes_ask < MIN_ASK_FOR_TRADE:
            self._log_skipped(market, now, implied, divergence, minutes_to_expiry, "ASK_LT_25")
            return None

        # Variant-specific cuts — derived directly from SHADOW_VARIANTS[live_filter_variant]
        # so the live path and shadow evaluation can never drift.
        vcfg = self._live_variant_cfg
        if vcfg["max_tte_minutes"] is not None and (
            minutes_to_expiry is None or minutes_to_expiry > vcfg["max_tte_minutes"]
        ):
            self._log_skipped(market, now, implied, divergence, minutes_to_expiry, "VARIANT_TTE_TOO_HIGH")
            return None
        if market.yes_ask is not None and market.yes_ask < vcfg["min_ask"]:
            self._log_skipped(market, now, implied, divergence, minutes_to_expiry, "VARIANT_ASK_TOO_LOW")
            return None
        if vcfg["straddle_only"] and bracket_position != "STRADDLE":
            self._log_skipped(market, now, implied, divergence, minutes_to_expiry, "VARIANT_NOT_STRADDLE")
            return None
        if vcfg["low_vol_only"] and vol_15m >= LOW_VOL_THRESHOLD:
            self._log_skipped(market, now, implied, divergence, minutes_to_expiry, "VARIANT_NOT_LOW_VOL")
            return None

        # Block this ticker until the contract expires so we never emit a second
        # signal for the same bracket within the same contract lifetime.
        self._blocked_until[market.ticker] = expiry_ts if expiry_ts else now + 86400.0

        strength = min(1.0, divergence / max(self.threshold, 1e-9))
        log.info(
            "SIGNAL  %s  $%.0f-$%.0f  btc=%.2f  "
            "kalshi=%.1f%%  implied=%.1f%%  div=%.1f%%  "
            "rvol_15m=%.3f%%  hourly_vol=%.4f",
            market.ticker, market.strike, market.ceiling, price,
            market.midpoint * 100, implied * 100, divergence * 100,
            vol_15m, dynamic_hourly_vol,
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
            vol_15m_pct=vol_15m,
        )
