"""Paper-trade simulator with Kalshi real-settlement.

Settlement model (BOUNDARY_FLIP_ENABLED=false, the default):
  Trades resolve using the result and BRTI expiration price that Kalshi
  publishes on their public market endpoint (GET /markets/{ticker}).
  poll_settlements() is a long-running async task that queries Kalshi
  every 30 seconds for each pending trade whose expiry_time has passed.

  The Bitstamp spot price at poll time is recorded in the CSV for research
  (bitstamp_settle_price / resolved_btc_price) but is NOT used to determine
  the YES/NO outcome — that comes entirely from Kalshi's published result.

  VOIDED: if Kalshi still hasn't settled a market 1 hour after expiry_time,
  the trade is voided (pnl=0, trade_size restored to balance).

Legacy mode (BOUNDARY_FLIP_ENABLED=true):
  Falls back to the old Bitstamp+20%-boundary-flip settlement model. Useful
  for offline testing and replay only. Should remain false in live operation.

Entry:
  - Trade size = SIMULATED_TRADE_SIZE_USD (fixed for edge validation).
  - Fill at yes_ask (not midpoint). Skip if yes_ask is None or zero.
  - Reject if spread (yes_ask - yes_bid) > MAX_SPREAD (10pp).
  - contracts = trade_size / yes_ask

P&L formulas (after fees):
  YES:    +trade_size * (1 / entry - 1) - fees
  NO:     -trade_size - fees
  VOIDED: 0  (trade_size restored to balance; no fees charged)
"""
from __future__ import annotations

import asyncio
import csv
import logging
import os
import random
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Deque, List, Optional

from engine.arbitrage import Signal

log = logging.getLogger(__name__)

KALSHI_FEE_PER_CONTRACT = 0.07
MAX_SPREAD               = 0.10   # 10 percentage points
BOUNDARY_DISTANCE        = 50.0   # dollars from bracket edge (legacy mode only)
BOUNDARY_FLIP_P          = 0.20   # probability of outcome flip (legacy mode only)
MAX_PENDING              = 10     # maximum open paper trades at any time
VOID_AFTER_SECONDS       = 3600.0 # void a trade if Kalshi hasn't settled within 1 hour
SETTLED_STATUSES         = ("settled", "finalized", "determined")

# Read at module load time — dotenv is already loaded by config.py before simulator is imported.
BOUNDARY_FLIP_ENABLED = os.getenv("BOUNDARY_FLIP_ENABLED", "false").strip().lower() in ("1", "true", "yes")

CSV_FIELDS = [
    "timestamp",
    "market_id",
    "market_name",
    "floor",
    "ceiling",
    "market_odds",
    "implied_prob",
    "divergence",
    "momentum_pct",
    "simulated_entry",
    "contracts",
    "resolved",
    "boundary",
    "resolved_btc_price",
    "fees",
    "simulated_pnl",
    "signal_strength",
    "btc_price",
    "vol_15m_pct",
    "shadow_no_pnl",
    "kalshi_settlement_price",
    "bitstamp_settle_price",
]


@dataclass
class PendingTrade:
    signal: Signal
    entry: float        # yes_ask clamped to [0.01, 0.99]
    contracts: float    # trade_size / entry
    trade_size: float   # USD committed
    latest_btc_price: Optional[float] = None  # updated each tick by resolve_pending()


@dataclass
class Trade:
    signal: Signal
    simulated_entry: float
    contracts: float
    resolved: bool               # True = YES, False = NO
    boundary: bool               # True = price was within $50 of a bracket edge (legacy only)
    resolved_btc_price: float    # Bitstamp price at settlement time (research only)
    fees: float
    simulated_pnl: float
    kalshi_settlement_price: Optional[float] = None  # BRTI expiration_value from Kalshi
    bitstamp_settle_price: Optional[float] = None    # Bitstamp price at settlement moment
    voided: bool = False                              # True if Kalshi never settled within 1 hour


class Simulator:
    def __init__(
        self,
        log_file: Path,
        trade_size_usd: float,
        starting_balance: float = 100.0,
        max_entry_price: float = 0.12,
    ):
        self.log_file = log_file
        self.trade_size_usd = trade_size_usd
        self.max_entry_price = max_entry_price
        self.starting_balance = starting_balance
        self.balance = starting_balance
        self.pending: List[PendingTrade] = []
        self.recent: Deque[Trade] = deque(maxlen=10)
        self.total_signals = 0
        self.total_resolved = 0
        self.total_fees = 0.0
        self.slippage_events = 0
        self.cumulative_pnl = 0.0
        self._last_pending_log = 0.0
        self._last_entered: dict[str, float] = {}
        self._replay_history()
        self._ensure_csv()

        mode = "LEGACY Bitstamp+flip" if BOUNDARY_FLIP_ENABLED else "Kalshi real-settlement"
        log.info("Simulator settlement mode: %s", mode)

    def _replay_history(self) -> None:
        """Restore balance and lifetime stats from existing trade log on startup."""
        if not self.log_file.exists() or self.log_file.stat().st_size == 0:
            return
        try:
            with self.log_file.open(newline="") as f:
                for row in csv.DictReader(f):
                    if row.get("resolved") == "VOIDED":
                        # VOIDED trades: pnl=0 and trade_size was already restored at void time.
                        self.total_resolved += 1
                        continue
                    pnl  = float(row["simulated_pnl"])
                    fees = float(row["fees"])
                    self.balance        += pnl
                    self.cumulative_pnl += pnl
                    self.total_fees     += fees
                    self.total_resolved += 1
        except (OSError, KeyError, ValueError) as exc:
            log.warning("Could not replay trade history from %s: %s", self.log_file, exc)

    def _ensure_csv(self) -> None:
        self.log_file.parent.mkdir(parents=True, exist_ok=True)
        if not self.log_file.exists() or self.log_file.stat().st_size == 0:
            with self.log_file.open("w", newline="") as f:
                csv.DictWriter(f, fieldnames=CSV_FIELDS).writeheader()

    def handle(self, signals: List[Signal]) -> None:
        """Accept the highest-divergence signals that fit in the open slot budget."""
        available_slots = MAX_PENDING - len(self.pending)
        if available_slots <= 0:
            return

        candidates = sorted(signals, key=lambda s: s.divergence, reverse=True)[:available_slots]

        now = time.time()
        pending_tickers = {pt.signal.market_id for pt in self.pending}

        for sig in candidates:
            if self.balance < self.trade_size_usd:
                log.info(
                    "SKIPPED_INSUFFICIENT_FUNDS  balance=$%.2f  required=$%.2f",
                    self.balance, self.trade_size_usd,
                )
                break
            trade_size = self.trade_size_usd

            if sig.market_id in pending_tickers:
                log.debug("SKIPPED_ALREADY_PENDING  %s", sig.market_id)
                continue

            if sig.expiry_time is None:
                log.warning("SKIPPED_NO_EXPIRY  %s", sig.market_id)
                continue

            blocked_until = self._last_entered.get(sig.market_id, 0.0)
            if now < blocked_until:
                log.debug(
                    "SKIPPED_DEBOUNCE  %s  unblocks_in=%.0fs",
                    sig.market_id, blocked_until - now,
                )
                continue

            ask = sig.yes_ask
            if ask is None or ask <= 0:
                log.info("SKIPPED_UNFILLABLE  %s  yes_ask=%s", sig.market_id, ask)
                continue

            if ask > self.max_entry_price:
                log.info(
                    "SKIPPED_ASK_TOO_HIGH  %s  yes_ask=%.1f%%  max=%.1f%%",
                    sig.market_id, ask * 100, self.max_entry_price * 100,
                )
                continue

            spread = (ask - sig.yes_bid) if sig.yes_bid is not None else None
            if spread is not None and spread > MAX_SPREAD:
                log.info(
                    "SKIPPED_WIDE_SPREAD  %s  bid=%.1f%%  ask=%.1f%%  spread=%.0fpp",
                    sig.market_id,
                    (sig.yes_bid or 0) * 100,
                    ask * 100,
                    spread * 100,
                )
                continue

            entry = max(0.01, min(0.99, ask))
            contracts = trade_size / entry
            self.pending.append(
                PendingTrade(signal=sig, entry=entry, contracts=contracts, trade_size=trade_size)
            )
            self.balance -= trade_size
            self._last_entered[sig.market_id] = sig.expiry_time
            pending_tickers.add(sig.market_id)
            self.total_signals += 1
            log.info(
                "PENDING  %s  size=$%.2f  ask=%.1f%%  contracts=%.1f  expiry_in=%.0fs  open=%d",
                sig.market_id,
                trade_size,
                entry * 100,
                contracts,
                sig.expiry_time - now,
                len(self.pending),
            )

    def resolve_pending(self, btc_price: Optional[float]) -> List[Trade]:
        """Update the latest Bitstamp price buffer for all pending trades.

        In real-settlement mode (BOUNDARY_FLIP_ENABLED=false):
          Never settles trades. Only records the latest Bitstamp price on each
          PendingTrade so poll_settlements() can write it to the CSV column.
          Returns an empty list.

        In legacy mode (BOUNDARY_FLIP_ENABLED=true):
          Falls back to the old Bitstamp+boundary-flip settlement. Returns the
          list of newly settled Trade objects, as before.
        """
        if BOUNDARY_FLIP_ENABLED:
            return self._resolve_pending_legacy(btc_price)

        # Real-settlement mode: just update the price buffer.
        if btc_price is not None:
            for pt in self.pending:
                pt.latest_btc_price = btc_price

        # Emit a periodic diagnostic so --no-ui runs show pending trade status.
        now = time.time()
        if self.pending and now - self._last_pending_log >= 30.0:
            pt0 = self.pending[0]
            exp = pt0.signal.expiry_time
            delta = f"{exp - now:+.0f}s" if exp is not None else "no expiry"
            log.info(
                "PENDING_STATUS  count=%d  first=%s  delta_to_expiry=%s",
                len(self.pending), pt0.signal.market_id, delta,
            )
            self._last_pending_log = now

        return []

    def _resolve_pending_legacy(self, btc_price: Optional[float]) -> List[Trade]:
        """Legacy settlement: Bitstamp price + 20% boundary flip.

        Only active when BOUNDARY_FLIP_ENABLED=true. Kept for offline
        replay and testing; should not run in normal live operation.
        """
        if btc_price is None:
            return []

        now = time.time()
        resolved: List[Trade] = []
        remaining: List[PendingTrade] = []

        if self.pending and now - self._last_pending_log >= 30.0:
            pt0 = self.pending[0]
            exp = pt0.signal.expiry_time
            delta = f"{exp - now:+.0f}s" if exp is not None else "None — will never resolve!"
            log.info(
                "PENDING_STATUS  count=%d  first=%s  expiry_time=%s  now=%.0f  delta=%s",
                len(self.pending), pt0.signal.market_id, exp, now, delta,
            )
            self._last_pending_log = now

        for pt in self.pending:
            expiry = pt.signal.expiry_time
            if expiry is None or now < expiry:
                remaining.append(pt)
                continue

            yes = pt.signal.floor <= btc_price < pt.signal.ceiling

            near_floor   = abs(btc_price - pt.signal.floor)   <= BOUNDARY_DISTANCE
            near_ceiling = abs(btc_price - pt.signal.ceiling) <= BOUNDARY_DISTANCE
            boundary = near_floor or near_ceiling
            if boundary and random.random() < BOUNDARY_FLIP_P:
                yes = not yes
                self.slippage_events += 1

            raw_fees = pt.contracts * KALSHI_FEE_PER_CONTRACT
            fee_cap  = pt.trade_size * KALSHI_FEE_PER_CONTRACT
            fees     = min(raw_fees, fee_cap)
            gross    = pt.trade_size * (1.0 / pt.entry - 1.0) if yes else -pt.trade_size
            pnl      = gross - fees

            trade = Trade(
                signal=pt.signal,
                simulated_entry=pt.entry,
                contracts=pt.contracts,
                resolved=yes,
                boundary=boundary,
                resolved_btc_price=btc_price,
                fees=fees,
                simulated_pnl=pnl,
            )
            self.recent.append(trade)
            self.balance         += pt.trade_size + pnl
            self.cumulative_pnl  += pnl
            self.total_fees      += fees
            self.total_resolved  += 1
            self._append_row(trade)
            resolved.append(trade)
            self._last_entered.pop(pt.signal.market_id, None)

            log.info(
                "RESOLVED(legacy) %s  btc=%.2f  $%.0f-$%.0f  %s%s"
                "  contracts=%.1f  fees=$%.2f  pnl=%+.2f",
                pt.signal.market_id, btc_price,
                pt.signal.floor, pt.signal.ceiling,
                "YES" if yes else "NO ",
                " BOUNDARY" if boundary else "",
                pt.contracts, fees, pnl,
            )

        self.pending = remaining
        return resolved

    async def poll_settlements(self, kalshi_feed) -> None:
        """Long-running async task: query Kalshi every 30s for settled markets.

        For each pending trade past expiry_time:
          - status == 'settled' → settle using Kalshi result + BRTI price.
          - status anything else → leave pending, retry next cycle.
          - None returned (network error) → leave pending, retry next cycle.
          - More than 1 hour past expiry → VOID (pnl=0, trade_size restored).

        Only active when BOUNDARY_FLIP_ENABLED=false. In legacy mode,
        resolve_pending() handles settlement and this loop is a no-op.
        """
        if BOUNDARY_FLIP_ENABLED:
            log.info("poll_settlements: legacy mode active — this loop is a no-op")
            while True:
                await asyncio.sleep(60.0)
            return

        log.info("poll_settlements: started (Kalshi real-settlement mode, interval=30s)")
        while True:
            await asyncio.sleep(30.0)
            try:
                await self._check_pending_settlements(kalshi_feed)
            except Exception:  # noqa: BLE001
                log.exception("poll_settlements iteration error")

    async def _check_pending_settlements(self, kalshi_feed) -> None:
        """Inner poll: inspect each expired pending trade and settle or void it.

        Takes a snapshot of self.pending before any awaits so that new trades
        added by handle() during awaits are preserved in self.pending.
        """
        now = time.time()
        # Snapshot before any awaits — new trades appended during awaits won't
        # appear in this list but won't be accidentally removed either.
        snapshot = list(self.pending)
        settled_ids: set[int] = set()

        for pt in snapshot:
            expiry = pt.signal.expiry_time
            if expiry is None or now < expiry:
                continue  # not yet expired — nothing to do

            time_overdue = now - expiry

            if time_overdue > VOID_AFTER_SECONDS:
                log.warning(
                    "VOIDED %s — %.0fs past expiry with no Kalshi settlement",
                    pt.signal.market_id, time_overdue,
                )
                self.balance += pt.trade_size   # restore entry cost
                self.total_resolved += 1
                self._last_entered.pop(pt.signal.market_id, None)
                self._append_voided_row(pt)
                void_trade = Trade(
                    signal=pt.signal,
                    simulated_entry=pt.entry,
                    contracts=pt.contracts,
                    resolved=False,
                    boundary=False,
                    resolved_btc_price=pt.latest_btc_price or 0.0,
                    fees=0.0,
                    simulated_pnl=0.0,
                    kalshi_settlement_price=None,
                    bitstamp_settle_price=pt.latest_btc_price,
                    voided=True,
                )
                self.recent.append(void_trade)
                settled_ids.add(id(pt))
                continue

            status_info = await kalshi_feed.fetch_market_status(pt.signal.market_id)
            if status_info is None:
                log.warning(
                    "fetch_market_status None for %s — will retry next cycle",
                    pt.signal.market_id,
                )
                continue

            status = (status_info.get("status") or "").lower()
            if status not in SETTLED_STATUSES:
                log.info(
                    "Awaiting Kalshi settlement for %s — status=%s  overdue=%.0fs",
                    pt.signal.market_id, status, time_overdue,
                )
                continue

            # Market is settled — extract result and BRTI price.
            result = (status_info.get("result") or "").lower()
            yes = result == "yes"

            exp_val = status_info.get("expiration_value")
            try:
                kalshi_price: Optional[float] = float(exp_val) if exp_val is not None else None
            except (TypeError, ValueError):
                kalshi_price = None

            raw_fees = pt.contracts * KALSHI_FEE_PER_CONTRACT
            fee_cap  = pt.trade_size * KALSHI_FEE_PER_CONTRACT
            fees     = min(raw_fees, fee_cap)
            gross    = pt.trade_size * (1.0 / pt.entry - 1.0) if yes else -pt.trade_size
            pnl      = gross - fees

            self.balance        += pt.trade_size + pnl
            self.cumulative_pnl += pnl
            self.total_fees     += fees
            self.total_resolved += 1
            self._last_entered.pop(pt.signal.market_id, None)

            log.info(
                "SETTLED %s via Kalshi  result=%s  brti=%.2f  contracts=%.1f"
                "  fees=$%.2f  pnl=%+.2f",
                pt.signal.market_id,
                result.upper(),
                kalshi_price or 0.0,
                pt.contracts,
                fees,
                pnl,
            )

            trade = Trade(
                signal=pt.signal,
                simulated_entry=pt.entry,
                contracts=pt.contracts,
                resolved=yes,
                boundary=False,   # boundary flip does not apply in real-settlement mode
                resolved_btc_price=pt.latest_btc_price or 0.0,
                fees=fees,
                simulated_pnl=pnl,
                kalshi_settlement_price=kalshi_price,
                bitstamp_settle_price=pt.latest_btc_price,
            )
            self.recent.append(trade)
            self._append_row(trade)
            settled_ids.add(id(pt))

        # Remove settled/voided trades. Trades added by handle() during the
        # awaits above will not be in settled_ids and are safely preserved.
        if settled_ids:
            self.pending = [pt for pt in self.pending if id(pt) not in settled_ids]

    def _shadow_no_pnl(self, trade: Trade) -> float:
        """Hypothetical P&L if we had bought NO at (1 - simulated_entry).

        Observational only — no order is placed.
        """
        trade_size   = trade.contracts * trade.simulated_entry
        no_entry     = max(0.01, min(0.99, 1.0 - trade.simulated_entry))
        no_contracts = trade_size / no_entry
        raw_fees     = no_contracts * KALSHI_FEE_PER_CONTRACT
        fee_cap      = trade_size * KALSHI_FEE_PER_CONTRACT
        no_fees      = min(raw_fees, fee_cap)
        no_wins      = not trade.resolved
        gross        = trade_size * (1.0 / no_entry - 1.0) if no_wins else -trade_size
        return gross - no_fees

    def _append_row(self, trade: Trade) -> None:
        sig = trade.signal
        row = {
            "timestamp":                 f"{sig.timestamp:.3f}",
            "market_id":                 sig.market_id,
            "market_name":               sig.market_name,
            "floor":                     f"{sig.floor:.2f}",
            "ceiling":                   f"{sig.ceiling:.2f}",
            "market_odds":               f"{sig.market_odds:.4f}",
            "implied_prob":              f"{sig.implied_prob:.4f}",
            "divergence":                f"{sig.divergence:.4f}",
            "momentum_pct":              f"{sig.momentum_pct:.6f}",
            "simulated_entry":           f"{trade.simulated_entry:.4f}",
            "contracts":                 f"{trade.contracts:.2f}",
            "resolved":                  "YES" if trade.resolved else "NO",
            "boundary":                  "YES" if trade.boundary else "NO",
            "resolved_btc_price":        f"{trade.resolved_btc_price:.2f}",
            "fees":                      f"{trade.fees:.4f}",
            "simulated_pnl":             f"{trade.simulated_pnl:.4f}",
            "signal_strength":           f"{sig.signal_strength:.4f}",
            "btc_price":                 f"{sig.btc_price:.2f}",
            "vol_15m_pct":               f"{sig.vol_15m_pct:.6f}" if sig.vol_15m_pct is not None else "",
            "shadow_no_pnl":             f"{self._shadow_no_pnl(trade):.4f}",
            "kalshi_settlement_price":   f"{trade.kalshi_settlement_price:.2f}" if trade.kalshi_settlement_price is not None else "",
            "bitstamp_settle_price":     f"{trade.bitstamp_settle_price:.2f}"   if trade.bitstamp_settle_price is not None else "",
        }
        try:
            with self.log_file.open("a", newline="") as f:
                csv.DictWriter(f, fieldnames=CSV_FIELDS).writerow(row)
        except OSError as exc:
            log.warning("Could not append trade to %s: %s", self.log_file, exc)

    def _append_voided_row(self, pt: PendingTrade) -> None:
        sig = pt.signal
        row = {
            "timestamp":                 f"{sig.timestamp:.3f}",
            "market_id":                 sig.market_id,
            "market_name":               sig.market_name,
            "floor":                     f"{sig.floor:.2f}",
            "ceiling":                   f"{sig.ceiling:.2f}",
            "market_odds":               f"{sig.market_odds:.4f}",
            "implied_prob":              f"{sig.implied_prob:.4f}",
            "divergence":               f"{sig.divergence:.4f}",
            "momentum_pct":              f"{sig.momentum_pct:.6f}",
            "simulated_entry":           f"{pt.entry:.4f}",
            "contracts":                 f"{pt.contracts:.2f}",
            "resolved":                  "VOIDED",
            "boundary":                  "NO",
            "resolved_btc_price":        f"{pt.latest_btc_price:.2f}" if pt.latest_btc_price is not None else "",
            "fees":                      "0.0000",
            "simulated_pnl":             "0.0000",
            "signal_strength":           f"{sig.signal_strength:.4f}",
            "btc_price":                 f"{sig.btc_price:.2f}",
            "vol_15m_pct":               f"{sig.vol_15m_pct:.6f}" if sig.vol_15m_pct is not None else "",
            "shadow_no_pnl":             "0.0000",
            "kalshi_settlement_price":   "",
            "bitstamp_settle_price":     "",
        }
        try:
            with self.log_file.open("a", newline="") as f:
                csv.DictWriter(f, fieldnames=CSV_FIELDS).writerow(row)
        except OSError as exc:
            log.warning("Could not append voided row to %s: %s", self.log_file, exc)
