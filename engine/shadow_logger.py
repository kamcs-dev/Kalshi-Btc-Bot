"""Shadow signal logger — records broad-scope hypothetical signals for research.

For every market evaluation where divergence >= SHADOW_MIN_DIVERGENCE (3pp),
records the signal data and whether the current live filter (including the
three new cuts: HIGH_VOL, ABOVE_BRACKET, ASK_LT_25) would have accepted it.
Polls Kalshi for settlement outcomes and writes final rows to shadow_signals.csv.

Does NOT affect simulator balance, does NOT place orders.
"""
from __future__ import annotations

import asyncio
import csv
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional

from engine.simulator import KALSHI_FEE_PER_CONTRACT, SETTLED_STATUSES, VOID_AFTER_SECONDS

log = logging.getLogger(__name__)

SHADOW_MIN_DIVERGENCE = 0.03   # log evaluations at or above this divergence
SHADOW_TRADE_SIZE     = 5.0    # hypothetical $5 trade for would_have_pnl calc
SHADOW_POLL_INTERVAL  = 60.0   # seconds between Kalshi settlement polls

CSV_FIELDS = [
    "timestamp", "market_id", "market_name", "floor", "ceiling",
    "btc_price", "market_odds", "implied_prob", "divergence",
    "simulated_entry", "momentum_pct", "vol_15m_pct",
    "minutes_to_expiry", "bracket_position",
    "live_filter_passed", "filter_rejection_reasons",
    "kalshi_result", "kalshi_settlement_price",
    "would_have_won", "would_have_pnl",
]


@dataclass
class _PendingShadow:
    timestamp: float
    market_id: str
    market_name: str
    floor: float
    ceiling: float
    btc_price: float
    market_odds: float
    implied_prob: float
    divergence: float
    simulated_entry: Optional[float]
    momentum_pct: float
    vol_15m_pct: float
    minutes_to_expiry: Optional[float]
    bracket_position: str
    live_filter_passed: bool
    filter_rejection_reasons: str   # pipe-separated list of reason codes
    expiry_time: Optional[float]


class ShadowLogger:
    def __init__(self, log_file: Path) -> None:
        self.log_file = log_file
        self._pending: List[_PendingShadow] = []
        self._ensure_csv()

    def _ensure_csv(self) -> None:
        self.log_file.parent.mkdir(parents=True, exist_ok=True)
        if not self.log_file.exists() or self.log_file.stat().st_size == 0:
            with self.log_file.open("w", newline="") as f:
                csv.DictWriter(f, fieldnames=CSV_FIELDS).writeheader()

    def record(
        self,
        *,
        market_id: str,
        market_name: str,
        floor: float,
        ceiling: float,
        btc_price: float,
        market_odds: float,
        implied_prob: float,
        divergence: float,
        simulated_entry: Optional[float],
        momentum_pct: float,
        vol_15m_pct: float,
        minutes_to_expiry: Optional[float],
        live_filter_passed: bool,
        rejection_reasons: List[str],
        expiry_time: Optional[float],
    ) -> None:
        """Record a market evaluation. One pending entry per market_id (deduped)."""
        if divergence < SHADOW_MIN_DIVERGENCE:
            return
        # Dedup: one pending shadow per market — same logic as live debounce.
        if any(ps.market_id == market_id for ps in self._pending):
            return

        if ceiling <= btc_price:
            bracket_position = "BELOW"
        elif floor > btc_price:
            bracket_position = "ABOVE"
        else:
            bracket_position = "STRADDLE"

        self._pending.append(_PendingShadow(
            timestamp=time.time(),
            market_id=market_id,
            market_name=market_name,
            floor=floor,
            ceiling=ceiling,
            btc_price=btc_price,
            market_odds=market_odds,
            implied_prob=implied_prob,
            divergence=divergence,
            simulated_entry=simulated_entry,
            momentum_pct=momentum_pct,
            vol_15m_pct=vol_15m_pct,
            minutes_to_expiry=minutes_to_expiry,
            bracket_position=bracket_position,
            live_filter_passed=live_filter_passed,
            filter_rejection_reasons="|".join(rejection_reasons),
            expiry_time=expiry_time,
        ))
        log.debug(
            "SHADOW  %s  div=%+.1f%%  pos=%s  pass=%s  reasons=%s",
            market_id, divergence * 100, bracket_position,
            live_filter_passed, "|".join(rejection_reasons) or "none",
        )

    async def poll_shadow_settlements(self, kalshi_feed) -> None:
        """Long-running async task: poll Kalshi every 60s for shadow settlements."""
        log.info("Shadow logger: started polling (interval=%.0fs)", SHADOW_POLL_INTERVAL)
        while True:
            await asyncio.sleep(SHADOW_POLL_INTERVAL)
            try:
                await self._check_pending(kalshi_feed)
            except Exception:  # noqa: BLE001
                log.exception("poll_shadow_settlements iteration error")

    async def _check_pending(self, kalshi_feed) -> None:
        now = time.time()
        snapshot = list(self._pending)
        settled_ids: set[int] = set()

        for ps in snapshot:
            expiry = ps.expiry_time
            if expiry is None or now < expiry:
                continue

            time_overdue = now - expiry

            if time_overdue > VOID_AFTER_SECONDS:
                log.debug(
                    "SHADOW_VOID %s — %.0fs past expiry with no settlement",
                    ps.market_id, time_overdue,
                )
                self._write_row(ps, kalshi_result="", kalshi_price=None)
                settled_ids.add(id(ps))
                continue

            status_info = await kalshi_feed.fetch_market_status(ps.market_id)
            if status_info is None:
                continue

            status = (status_info.get("status") or "").lower()
            if status not in SETTLED_STATUSES:
                continue

            result = (status_info.get("result") or "").lower()
            exp_val = status_info.get("expiration_value")
            try:
                kalshi_price: Optional[float] = float(exp_val) if exp_val is not None else None
            except (TypeError, ValueError):
                kalshi_price = None

            self._write_row(ps, kalshi_result=result, kalshi_price=kalshi_price)
            settled_ids.add(id(ps))
            log.debug(
                "SHADOW_SETTLED  %s  result=%s  brti=%.2f",
                ps.market_id, result.upper(), kalshi_price or 0.0,
            )

        if settled_ids:
            self._pending = [ps for ps in self._pending if id(ps) not in settled_ids]

    def _write_row(
        self,
        ps: _PendingShadow,
        kalshi_result: str,
        kalshi_price: Optional[float],
    ) -> None:
        won = kalshi_result == "yes"

        if kalshi_result and ps.simulated_entry and ps.simulated_entry > 0:
            entry = max(0.01, min(0.99, ps.simulated_entry))
            contracts = SHADOW_TRADE_SIZE / entry
            raw_fees = contracts * KALSHI_FEE_PER_CONTRACT
            fee_cap  = SHADOW_TRADE_SIZE * KALSHI_FEE_PER_CONTRACT
            fees     = min(raw_fees, fee_cap)
            gross    = SHADOW_TRADE_SIZE * (1.0 / entry - 1.0) if won else -SHADOW_TRADE_SIZE
            would_have_pnl = gross - fees
            would_have_won_str = "TRUE" if won else "FALSE"
            would_have_pnl_str = f"{would_have_pnl:.4f}"
        else:
            would_have_won_str = ""
            would_have_pnl_str = ""

        row = {
            "timestamp":                f"{ps.timestamp:.3f}",
            "market_id":                ps.market_id,
            "market_name":              ps.market_name,
            "floor":                    f"{ps.floor:.2f}",
            "ceiling":                  f"{ps.ceiling:.2f}",
            "btc_price":                f"{ps.btc_price:.2f}",
            "market_odds":              f"{ps.market_odds:.4f}",
            "implied_prob":             f"{ps.implied_prob:.4f}",
            "divergence":               f"{ps.divergence:.4f}",
            "simulated_entry":          f"{ps.simulated_entry:.4f}" if ps.simulated_entry is not None else "",
            "momentum_pct":             f"{ps.momentum_pct:.6f}",
            "vol_15m_pct":              f"{ps.vol_15m_pct:.6f}",
            "minutes_to_expiry":        f"{ps.minutes_to_expiry:.1f}" if ps.minutes_to_expiry is not None else "",
            "bracket_position":         ps.bracket_position,
            "live_filter_passed":       "TRUE" if ps.live_filter_passed else "FALSE",
            "filter_rejection_reasons": ps.filter_rejection_reasons,
            "kalshi_result":            kalshi_result.upper() if kalshi_result else "",
            "kalshi_settlement_price":  f"{kalshi_price:.2f}" if kalshi_price is not None else "",
            "would_have_won":           would_have_won_str,
            "would_have_pnl":           would_have_pnl_str,
        }
        try:
            with self.log_file.open("a", newline="") as f:
                csv.DictWriter(f, fieldnames=CSV_FIELDS).writerow(row)
        except OSError as exc:
            log.warning("Could not append shadow row to %s: %s", self.log_file, exc)
