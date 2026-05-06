"""Paper-trade simulator with realistic fill, fee, and settlement modelling.

Entry:
  - Trade size = SIMULATED_TRADE_SIZE_USD (fixed; intentional for edge validation).
  - Fill at yes_ask (not midpoint).  Skip if yes_ask is None or zero.
  - Reject if spread (yes_ask - yes_bid) > MAX_SPREAD (10pp).  Log SKIPPED_WIDE_SPREAD.
  - contracts = trade_size / yes_ask

Resolution (called each tick after expiry):
  - YES if btc_price in [floor, ceiling); NO otherwise.
  - Boundary: if btc_price is within BOUNDARY_DISTANCE ($50) of floor or ceiling,
    mark the trade as boundary=True and flip the outcome with BOUNDARY_FLIP_P (20%)
    to simulate Coinbase vs Bitstamp settlement disagreement.
  - Fees: KALSHI_FEE * contracts subtracted from P&L regardless of outcome.

P&L formulas (after fees):
  YES: +trade_size * (1 / entry - 1) - fees
  NO:  -trade_size - fees
"""
from __future__ import annotations

import csv
import logging
import random
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Deque, List, Optional

from engine.arbitrage import Signal

log = logging.getLogger(__name__)

KALSHI_FEE_PER_CONTRACT = 0.07
MAX_SPREAD               = 0.10   # 10 percentage points
BOUNDARY_DISTANCE        = 50.0   # dollars from bracket edge
BOUNDARY_FLIP_P          = 0.20   # probability of outcome flip near boundary
MAX_PENDING              = 10     # maximum open paper trades at any time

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
]


@dataclass
class PendingTrade:
    signal: Signal
    entry: float       # yes_ask clamped to [0.01, 0.99]
    contracts: float   # trade_size / entry
    trade_size: float  # USD committed; computed from balance at signal time


@dataclass
class Trade:
    signal: Signal
    simulated_entry: float
    contracts: float
    resolved: bool             # True = YES resolved, False = NO
    boundary: bool             # True = BTC was within $50 of a bracket edge
    resolved_btc_price: float
    fees: float
    simulated_pnl: float       # net of fees


class Simulator:
    def __init__(self, log_file: Path, trade_size_usd: float, starting_balance: float = 100.0, max_entry_price: float = 0.12):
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
        # ticker → expiry_time of the entered contract; cleared when that trade resolves.
        # Blocks re-entry for the entire remaining life of the contract.
        self._last_entered: dict[str, float] = {}
        self._replay_history()
        self._ensure_csv()

    def _replay_history(self) -> None:
        """Restore balance and lifetime stats from existing trade log on startup."""
        if not self.log_file.exists() or self.log_file.stat().st_size == 0:
            return
        try:
            with self.log_file.open(newline="") as f:
                for row in csv.DictReader(f):
                    pnl  = float(row["simulated_pnl"])
                    fees = float(row["fees"])
                    # Net lifecycle effect on balance: open deducts trade_size,
                    # close returns trade_size + pnl — equivalent to += pnl.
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
        """Accept the highest-divergence signals that fit in the open slot budget.

        Signals must arrive pre-ranked by divergence descending (as evaluate()
        guarantees). We take only the top N where N = available open slots, so
        the 5 pending slots are always filled with the best opportunities rather
        than whichever signals happened to fire first.
        """
        available_slots = MAX_PENDING - len(self.pending)
        if available_slots <= 0:
            return

        # Trim to available slots before entering the loop — no per-signal
        # break needed. If a candidate fails a per-signal check (spread, debounce,
        # etc.) that slot simply goes unfilled this tick rather than falling back
        # to a lower-divergence signal.
        candidates = sorted(signals, key=lambda s: s.divergence, reverse=True)[:available_slots]

        now = time.time()
        # Build once; updated inline as we accept trades in this batch.
        pending_tickers = {pt.signal.market_id for pt in self.pending}

        for sig in candidates:
            if self.balance < self.trade_size_usd:
                log.info("SKIPPED_INSUFFICIENT_FUNDS  balance=$%.2f  required=$%.2f", self.balance, self.trade_size_usd)
                break
            trade_size = self.trade_size_usd

            # Hard per-ticker limit: never hold two trades for the same bracket.
            if sig.market_id in pending_tickers:
                log.debug("SKIPPED_ALREADY_PENDING  %s", sig.market_id)
                continue

            if sig.expiry_time is None:
                log.warning("SKIPPED_NO_EXPIRY  %s", sig.market_id)
                continue

            # Expiry-based debounce: blocked until the previous trade for this
            # ticker was resolved (entry cleared in resolve_pending).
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
            self.pending.append(PendingTrade(signal=sig, entry=entry, contracts=contracts, trade_size=trade_size))
            self.balance -= trade_size
            # Block this ticker until its contract expires; cleared at resolution.
            self._last_entered[sig.market_id] = sig.expiry_time
            pending_tickers.add(sig.market_id)  # keep local set in sync for this batch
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
        """Settle any pending trades whose expiry has passed.

        Call each tick with the current Binance spot price.
        """
        if btc_price is None:
            return []

        now = time.time()
        resolved: List[Trade] = []
        remaining: List[PendingTrade] = []

        # Diagnostic: log first pending trade's expiry vs now, at most once per 30s.
        if self.pending and now - self._last_pending_log >= 30.0:
            pt0 = self.pending[0]
            exp = pt0.signal.expiry_time
            delta = f"{exp - now:+.0f}s" if exp is not None else "None — will never resolve!"
            log.info(
                "PENDING_STATUS  count=%d  first=%s  expiry_time=%s  now=%.0f  delta=%s",
                len(self.pending),
                pt0.signal.market_id,
                exp,
                now,
                delta,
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
            if yes:
                gross = pt.trade_size * (1.0 / pt.entry - 1.0)
            else:
                gross = -pt.trade_size
            pnl = gross - fees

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
            self.balance += pt.trade_size + pnl
            self.cumulative_pnl += pnl
            self.total_fees += fees
            self.total_resolved += 1
            self._append_row(trade)
            resolved.append(trade)
            # Clear the debounce entry so this ticker can be re-entered if the
            # same contract ever becomes tradeable again (e.g. re-listing).
            self._last_entered.pop(pt.signal.market_id, None)

            log.info(
                "RESOLVED %s  btc=%.2f  $%.0f-$%.0f  %s%s  contracts=%.1f  fees=$%.2f  pnl=%+.2f",
                pt.signal.market_id,
                btc_price,
                pt.signal.floor,
                pt.signal.ceiling,
                "YES" if yes else "NO ",
                " BOUNDARY" if boundary else "",
                pt.contracts,
                fees,
                pnl,
            )

        self.pending = remaining
        return resolved

    def _shadow_no_pnl(self, trade: Trade) -> float:
        """Hypothetical P&L if we had bought NO at (1 - simulated_entry).

        NO wins when the bracket does NOT resolve YES — the inverse of the
        existing outcome. Same fee logic as the live YES path; no order is
        placed and this value is observational only.
        """
        trade_size = trade.contracts * trade.simulated_entry  # inverse of contracts = size/entry
        no_entry   = max(0.01, min(0.99, 1.0 - trade.simulated_entry))
        no_contracts = trade_size / no_entry
        raw_fees = no_contracts * KALSHI_FEE_PER_CONTRACT
        fee_cap  = trade_size * KALSHI_FEE_PER_CONTRACT
        no_fees  = min(raw_fees, fee_cap)
        no_wins  = not trade.resolved  # NO wins when YES did not resolve
        if no_wins:
            gross = trade_size * (1.0 / no_entry - 1.0)
        else:
            gross = -trade_size
        return gross - no_fees

    def _append_row(self, trade: Trade) -> None:
        sig = trade.signal
        row = {
            "timestamp":          f"{sig.timestamp:.3f}",
            "market_id":          sig.market_id,
            "market_name":        sig.market_name,
            "floor":              f"{sig.floor:.2f}",
            "ceiling":            f"{sig.ceiling:.2f}",
            "market_odds":        f"{sig.market_odds:.4f}",
            "implied_prob":       f"{sig.implied_prob:.4f}",
            "divergence":         f"{sig.divergence:.4f}",
            "momentum_pct":       f"{sig.momentum_pct:.6f}",
            "simulated_entry":    f"{trade.simulated_entry:.4f}",
            "contracts":          f"{trade.contracts:.2f}",
            "resolved":           "YES" if trade.resolved else "NO",
            "boundary":           "YES" if trade.boundary else "NO",
            "resolved_btc_price": f"{trade.resolved_btc_price:.2f}",
            "fees":               f"{trade.fees:.4f}",
            "simulated_pnl":      f"{trade.simulated_pnl:.4f}",
            "signal_strength":    f"{sig.signal_strength:.4f}",
            "btc_price":          f"{sig.btc_price:.2f}",
            "vol_15m_pct":        f"{sig.vol_15m_pct:.6f}" if sig.vol_15m_pct is not None else "",
            "shadow_no_pnl":      f"{self._shadow_no_pnl(trade):.4f}",
        }
        try:
            with self.log_file.open("a", newline="") as f:
                csv.DictWriter(f, fieldnames=CSV_FIELDS).writerow(row)
        except OSError as exc:
            log.warning("Could not append trade to %s: %s", self.log_file, exc)
