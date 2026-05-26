"""Shadow signal logger — records broad-scope hypothetical signals for research.

v2 schema: adds bracket_depth, spread_pp, momentum_bucket, hour_of_day_utc,
day_of_week, is_closest_expiry (P2 dimensions) and passed_current,
passed_tight_ask, passed_straddle_only, passed_straddle_lowvol (P4 variants).

For every market evaluation where divergence >= SHADOW_MIN_DIVERGENCE (3pp),
records the signal data and whether the current live filter (including the
three cuts: HIGH_VOL, ABOVE_BRACKET, ASK_LT_25) would have accepted it.
Polls Kalshi for settlement outcomes and writes final rows to shadow_signals.csv.

P1 coverage fix: dedup logic now allows replacing a rejected pending record with
a passed record, so live trades always appear as live_filter_passed=TRUE in shadow.

Does NOT affect simulator balance, does NOT place orders.
"""
from __future__ import annotations

import asyncio
import csv
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional

from engine.simulator import KALSHI_FEE_PER_CONTRACT, SETTLED_STATUSES, VOID_AFTER_SECONDS

log = logging.getLogger(__name__)

SHADOW_MIN_DIVERGENCE = 0.03   # log evaluations at or above this divergence
SHADOW_TRADE_SIZE     = 5.0    # hypothetical $5 trade for would_have_pnl calc
SHADOW_POLL_INTERVAL  = 60.0   # seconds between Kalshi settlement polls

CSV_FIELDS = [
    # Signal-time columns (16 from v1)
    "timestamp", "market_id", "market_name", "floor", "ceiling",
    "btc_price", "market_odds", "implied_prob", "divergence",
    "simulated_entry", "momentum_pct", "vol_15m_pct",
    "minutes_to_expiry", "bracket_position",
    "live_filter_passed", "filter_rejection_reasons",
    # P2: 6 new dimension columns
    "bracket_depth", "spread_pp", "momentum_bucket",
    "hour_of_day_utc", "day_of_week", "is_closest_expiry",
    # P4: 8 variant pass/fail booleans
    "passed_current", "passed_tight_ask", "passed_straddle_only", "passed_straddle_lowvol",
    "passed_current_plus_ask40", "passed_current_optimal",
    "passed_max_filter", "passed_current_optimal_tte",
    # P5: 4 forward-test variants (live filter tightening candidates)
    "passed_live_v2_ask55_tte7", "passed_live_v2_ask70_tte7",
    "passed_live_v2_tte3", "passed_live_v2_ask70",
    # Settlement outcome (4 columns, filled at settlement time)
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
    filter_rejection_reasons: str
    # P2 dimensions
    bracket_depth: float
    spread_pp: float
    momentum_bucket: str
    hour_of_day_utc: int
    day_of_week: int
    is_closest_expiry: bool
    # P4 variants
    passed_current: bool
    passed_tight_ask: bool
    passed_straddle_only: bool
    passed_straddle_lowvol: bool
    passed_current_plus_ask40: bool
    passed_current_optimal: bool
    passed_max_filter: bool
    passed_current_optimal_tte: bool
    passed_live_v2_ask55_tte7: bool
    passed_live_v2_ask70_tte7: bool
    passed_live_v2_tte3: bool
    passed_live_v2_ask70: bool
    # Internal
    expiry_time: Optional[float]


class ShadowLogger:
    def __init__(self, log_file: Path) -> None:
        self.log_file = log_file
        self._pending: List[_PendingShadow] = []
        self._ensure_csvs()

    def _ensure_csvs(self) -> None:
        path = self.log_file
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists() or path.stat().st_size == 0:
            with path.open("w", newline="") as f:
                csv.DictWriter(f, fieldnames=CSV_FIELDS).writeheader()
            return

        with path.open("r", newline="") as f:
            first_line = f.readline().strip()
        existing_header = first_line.split(",")
        if existing_header == CSV_FIELDS:
            return  # already up to date

        if set(CSV_FIELDS) > set(existing_header):
            with path.open("r", newline="") as f:
                reader = csv.DictReader(f)
                old_rows = list(reader)
            with path.open("w", newline="") as f:
                writer = csv.DictWriter(f, fieldnames=CSV_FIELDS)
                writer.writeheader()
                for row in old_rows:
                    for col in CSV_FIELDS:
                        row.setdefault(col, "")
                    writer.writerow(row)
            log.info(
                "shadow_signals.csv: migrated schema (added %d new columns)",
                len(CSV_FIELDS) - len(existing_header),
            )
        else:
            log.warning("shadow_signals.csv has unexpected schema; not migrating")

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
        yes_bid: Optional[float],
        momentum_pct: float,
        vol_15m_pct: float,
        minutes_to_expiry: Optional[float],
        bracket_position: str,
        live_filter_passed: bool,
        rejection_reasons: List[str],
        expiry_time: Optional[float],
        is_closest_expiry: bool = False,
        variant_results: Optional[Dict[str, bool]] = None,
    ) -> None:
        """Record a market evaluation. Upgrades rejected → passed if status improves."""
        if divergence < SHADOW_MIN_DIVERGENCE:
            return

        # P1 coverage fix: allow replacing a rejected pending record with a passed one.
        existing = next((ps for ps in self._pending if ps.market_id == market_id), None)
        if existing is not None:
            if existing.live_filter_passed or not live_filter_passed:
                return  # already captured as passed, or no status upgrade
            self._pending.remove(existing)  # replace rejected record with new passed record

        # P2: compute new dimensions
        if btc_price < floor:
            bracket_depth = floor - btc_price
        elif btc_price >= ceiling:
            bracket_depth = btc_price - ceiling
        else:
            bracket_depth = min(btc_price - floor, ceiling - btc_price)

        spread_pp = (
            (simulated_entry - yes_bid) * 100
            if simulated_entry is not None and yes_bid is not None
            else 0.0
        )

        if momentum_pct > 0.001:
            momentum_bucket = "UP"
        elif momentum_pct < -0.001:
            momentum_bucket = "DOWN"
        else:
            momentum_bucket = "FLAT"

        dt_utc = datetime.fromtimestamp(time.time(), tz=timezone.utc)
        hour_of_day_utc = dt_utc.hour
        day_of_week = dt_utc.weekday()  # 0=Monday, 6=Sunday

        # P4: extract variant pass/fail booleans
        vr = variant_results or {}
        passed_current             = vr.get("current",              False)
        passed_tight_ask           = vr.get("tight_ask",            False)
        passed_straddle_only       = vr.get("straddle_only",        False)
        passed_straddle_lowvol     = vr.get("straddle_lowvol",      False)
        passed_current_plus_ask40  = vr.get("current_plus_ask40",   False)
        passed_current_optimal     = vr.get("current_optimal",      False)
        passed_max_filter          = vr.get("max_filter",           False)
        passed_current_optimal_tte = vr.get("current_optimal_tte",  False)
        passed_live_v2_ask55_tte7  = vr.get("live_v2_ask55_tte7",   False)
        passed_live_v2_ask70_tte7  = vr.get("live_v2_ask70_tte7",   False)
        passed_live_v2_tte3        = vr.get("live_v2_tte3",         False)
        passed_live_v2_ask70       = vr.get("live_v2_ask70",        False)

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
            bracket_depth=bracket_depth,
            spread_pp=spread_pp,
            momentum_bucket=momentum_bucket,
            hour_of_day_utc=hour_of_day_utc,
            day_of_week=day_of_week,
            is_closest_expiry=is_closest_expiry,
            passed_current=passed_current,
            passed_tight_ask=passed_tight_ask,
            passed_straddle_only=passed_straddle_only,
            passed_straddle_lowvol=passed_straddle_lowvol,
            passed_current_plus_ask40=passed_current_plus_ask40,
            passed_current_optimal=passed_current_optimal,
            passed_max_filter=passed_max_filter,
            passed_current_optimal_tte=passed_current_optimal_tte,
            passed_live_v2_ask55_tte7=passed_live_v2_ask55_tte7,
            passed_live_v2_ask70_tte7=passed_live_v2_ask70_tte7,
            passed_live_v2_tte3=passed_live_v2_tte3,
            passed_live_v2_ask70=passed_live_v2_ask70,
            expiry_time=expiry_time,
        ))
        log.debug(
            "SHADOW  %s  div=%+.1f%%  pos=%s  pass=%s  variants=%s",
            market_id, divergence * 100, bracket_position,
            live_filter_passed,
            "/".join(k for k, v in (vr or {}).items() if v) or "none",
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
                    "SHADOW_VOID %s - %.0fs past expiry with no settlement",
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
            "bracket_depth":            f"{ps.bracket_depth:.2f}",
            "spread_pp":                f"{ps.spread_pp:.2f}",
            "momentum_bucket":          ps.momentum_bucket,
            "hour_of_day_utc":          str(ps.hour_of_day_utc),
            "day_of_week":              str(ps.day_of_week),
            "is_closest_expiry":        "TRUE" if ps.is_closest_expiry else "FALSE",
            "passed_current":           "TRUE" if ps.passed_current else "FALSE",
            "passed_tight_ask":         "TRUE" if ps.passed_tight_ask else "FALSE",
            "passed_straddle_only":     "TRUE" if ps.passed_straddle_only else "FALSE",
            "passed_straddle_lowvol":     "TRUE" if ps.passed_straddle_lowvol     else "FALSE",
            "passed_current_plus_ask40":  "TRUE" if ps.passed_current_plus_ask40  else "FALSE",
            "passed_current_optimal":     "TRUE" if ps.passed_current_optimal     else "FALSE",
            "passed_max_filter":          "TRUE" if ps.passed_max_filter          else "FALSE",
            "passed_current_optimal_tte": "TRUE" if ps.passed_current_optimal_tte else "FALSE",
            "passed_live_v2_ask55_tte7":  "TRUE" if ps.passed_live_v2_ask55_tte7  else "FALSE",
            "passed_live_v2_ask70_tte7":  "TRUE" if ps.passed_live_v2_ask70_tte7  else "FALSE",
            "passed_live_v2_tte3":        "TRUE" if ps.passed_live_v2_tte3        else "FALSE",
            "passed_live_v2_ask70":       "TRUE" if ps.passed_live_v2_ask70       else "FALSE",
            "kalshi_result":              kalshi_result.upper() if kalshi_result else "",
            "kalshi_settlement_price":  f"{kalshi_price:.2f}" if kalshi_price is not None else "",
            "would_have_won":           would_have_won_str,
            "would_have_pnl":           would_have_pnl_str,
        }
        try:
            with self.log_file.open("a", newline="") as f:
                csv.DictWriter(f, fieldnames=CSV_FIELDS).writerow(row)
        except OSError as exc:
            log.warning("Could not append shadow row to %s: %s", self.log_file, exc)
