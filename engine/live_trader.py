"""
Kalshi Live Trader
==================
Places real orders on Kalshi using RSA-PSS authentication.
Drop this file into engine/live_trader.py
"""
from __future__ import annotations

import asyncio
import base64
import csv
import datetime
import json
import logging
import re
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional, Set, Tuple

import requests
from cryptography.hazmat.backends import default_backend
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

from engine.arbitrage import Signal

log = logging.getLogger(__name__)

KALSHI_BASE_URL = "https://api.elections.kalshi.com"

LIVE_TRADE_FIELDS = [
    "event_type", "timestamp", "order_id", "ticker",
    "side", "count", "price_cents", "quoted_ask_cents", "trade_size_usd",
    "result", "pnl_usd",
]


@dataclass
class LivePosition:
    order_id: str
    ticker: str
    side: str
    count: int
    price_cents: int
    trade_size_usd: float
    opened_at: float = field(default_factory=time.time)


class DailyRiskTracker:
    """Tracks realized P&L per UTC day and halts new entries on limit breach.

    State is persisted to a JSON file so watchdog restarts don't reset the
    counter mid-day.  On startup the file is loaded; if the date doesn't
    match today the counter resets automatically.

    Usage:
        ok, reason = tracker.can_trade()
        if not ok:
            log.warning("Halted: %s", reason)
            return
        # ... place order ...
        tracker.record_pnl(pnl)   # call after settlement is known
    """

    def __init__(self, daily_loss_limit: float, state_file: Path) -> None:
        self.daily_loss_limit = daily_loss_limit
        self.state_file = state_file
        self._date: str = ""
        self._realized_pnl: float = 0.0
        self._load()

    # ── persistence ───────────────────────────────────────────────────────────

    @staticmethod
    def _today_utc() -> str:
        return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")

    def _load(self) -> None:
        today = self._today_utc()
        if self.state_file.exists():
            try:
                data = json.loads(self.state_file.read_text(encoding="utf-8"))
                if data.get("date") == today:
                    self._date = today
                    self._realized_pnl = float(data["realized_pnl"])
                    log.info(
                        "DailyRiskTracker: loaded state  date=%s  pnl=$%+.2f  limit=-$%.2f",
                        self._date, self._realized_pnl, self.daily_loss_limit,
                    )
                    return
            except (OSError, json.JSONDecodeError, KeyError, ValueError) as exc:
                log.warning("DailyRiskTracker: could not load state file: %s", exc)
        self._date = today
        self._realized_pnl = 0.0

    def _save(self) -> None:
        try:
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            self.state_file.write_text(
                json.dumps({"date": self._date, "realized_pnl": self._realized_pnl}),
                encoding="utf-8",
            )
        except OSError as exc:
            log.warning("DailyRiskTracker: could not save state: %s", exc)

    def _check_rollover(self) -> None:
        today = self._today_utc()
        if self._date != today:
            log.info(
                "DailyRiskTracker: UTC day rollover — resetting P&L (was $%+.2f)",
                self._realized_pnl,
            )
            self._date = today
            self._realized_pnl = 0.0
            self._save()

    # ── public API ────────────────────────────────────────────────────────────

    def can_trade(self) -> Tuple[bool, str]:
        """Return (True, 'ok') or (False, reason) if the daily limit is hit."""
        self._check_rollover()
        if self._realized_pnl <= -self.daily_loss_limit:
            return False, (
                f"daily loss limit hit "
                f"(${self._realized_pnl:+.2f} / -${self.daily_loss_limit:.2f})"
            )
        return True, "ok"

    def record_pnl(self, pnl: float) -> None:
        """Record settled trade P&L.  Call after each Kalshi settlement."""
        self._check_rollover()
        self._realized_pnl += pnl
        self._save()
        log.info(
            "DailyRiskTracker: recorded $%+.2f  daily_total=$%+.2f  limit=-$%.2f",
            pnl, self._realized_pnl, self.daily_loss_limit,
        )

    @property
    def realized_pnl(self) -> float:
        """Current UTC-day realized P&L. Resets at midnight."""
        self._check_rollover()
        return self._realized_pnl

    @property
    def status(self) -> str:
        self._check_rollover()
        remaining = self.daily_loss_limit + self._realized_pnl
        return (
            f"date={self._date}  "
            f"daily_pnl=${self._realized_pnl:+.2f}  "
            f"limit=-${self.daily_loss_limit:.2f}  "
            f"remaining=${remaining:.2f}"
        )


_MONTH_MAP = {
    "JAN": 1, "FEB": 2, "MAR": 3, "APR": 4, "MAY": 5, "JUN": 6,
    "JUL": 7, "AUG": 8, "SEP": 9, "OCT": 10, "NOV": 11, "DEC": 12,
}
_TICKER_RE = re.compile(r"[A-Z]+-(\d{2})([A-Z]{3})(\d{2})(\d{2})-")


def _parse_ticker_expiry(ticker: str) -> Optional[datetime.datetime]:
    """Return UTC close time from a ticker like KXBTC-26MAY2020-B77450, or None."""
    m = _TICKER_RE.match(ticker)
    if not m:
        return None
    yy, mon, dd, hh = m.group(1), m.group(2), m.group(3), m.group(4)
    month = _MONTH_MAP.get(mon)
    if month is None:
        return None
    try:
        return datetime.datetime(
            2000 + int(yy), month, int(dd), int(hh), 0, 0,
            tzinfo=datetime.timezone.utc,
        )
    except ValueError:
        return None


class LiveTrader:
    """
    Places real limit orders on Kalshi for YES side of bracket markets.
    Runs alongside the paper Simulator — both receive the same signals.
    """

    def __init__(
        self,
        api_key_id: str,
        private_key_path: str,
        trade_size_usd: float = 5.0,
        max_position_usd: float = 50.0,
        daily_loss_limit: float = 20.0,
        risk_state_file: Optional[Path] = None,
        bid_buffer_cents: int = 2,
    ):
        self.api_key_id = api_key_id
        self.trade_size_usd = trade_size_usd
        self.max_position_usd = max_position_usd
        self.bid_buffer_cents = bid_buffer_cents
        self.positions: list[LivePosition] = []
        self._session = requests.Session()

        # Load private key
        path = Path(private_key_path)
        if not path.exists():
            raise FileNotFoundError(f"Kalshi private key not found: {path}")
        with open(path, "rb") as f:
            self._private_key = serialization.load_pem_private_key(
                f.read(), password=None, backend=default_backend()
            )
        log.info("LiveTrader: loaded private key from %s", path)

        state_file = risk_state_file or Path(__file__).resolve().parent.parent / "data" / "risk_state.json"
        self.risk = DailyRiskTracker(daily_loss_limit, state_file)
        self._seen_settlements_file = state_file.parent / "seen_settlements.json"
        self._live_log_file = state_file.parent / "live_trades.csv"
        self._fee_audit_done = False
        self.current_balance: Optional[float] = None
        self._session_start_ts = time.time()
        self._ensure_live_csv()
        self._hydrate_positions_from_csv()

    def _ensure_live_csv(self) -> None:
        self._live_log_file.parent.mkdir(parents=True, exist_ok=True)
        if not self._live_log_file.exists() or self._live_log_file.stat().st_size == 0:
            with self._live_log_file.open("w", newline="") as f:
                csv.DictWriter(f, fieldnames=LIVE_TRADE_FIELDS).writeheader()
        else:
            self._migrate_live_csv_schema()

    def _migrate_live_csv_schema(self) -> None:
        """Add quoted_ask_cents column to live_trades.csv if not already present.

        PLACED rows are backfilled with price_cents (best guess before any bid
        buffer existed). SETTLED rows get empty string. No-op if up to date.
        """
        try:
            with self._live_log_file.open(newline="", encoding="utf-8", errors="replace") as f:
                reader = csv.DictReader(f)
                if reader.fieldnames and "quoted_ask_cents" in reader.fieldnames:
                    return  # already current schema
                rows = [dict(r) for r in reader]
        except OSError as exc:
            log.warning("LiveTrader: could not read live_trades.csv for migration: %s", exc)
            return

        for row in rows:
            if row.get("event_type") == "PLACED":
                row["quoted_ask_cents"] = row.get("price_cents", "")
            else:
                row["quoted_ask_cents"] = ""

        try:
            with self._live_log_file.open("w", newline="") as f:
                writer = csv.DictWriter(f, fieldnames=LIVE_TRADE_FIELDS, extrasaction="ignore")
                writer.writeheader()
                writer.writerows(rows)
            log.info(
                "LiveTrader: migrated live_trades.csv schema -- added quoted_ask_cents (%d rows)",
                len(rows),
            )
        except OSError as exc:
            log.warning("LiveTrader: could not write migrated live_trades.csv: %s", exc)

    def _hydrate_positions_from_csv(self) -> None:
        """Restore in-flight positions from a previous process on restart.

        Reads live_trades.csv, finds PLACED rows with no matching SETTLED row,
        and reconstructs LivePosition objects so _check_settlements() can settle them.
        Skips positions whose market closed >30 min ago (needs backfill script instead).
        Idempotent: never adds an order_id already in self.positions.
        """
        if not self._live_log_file.exists():
            return

        placed: dict[str, dict] = {}
        settled: set[str] = set()
        try:
            with self._live_log_file.open(newline="", encoding="utf-8", errors="replace") as f:
                for row in csv.DictReader(f):
                    oid = row.get("order_id", "")
                    if not oid:
                        continue
                    evt = row.get("event_type", "")
                    if evt == "PLACED":
                        placed[oid] = row
                    elif evt == "SETTLED":
                        settled.add(oid)
        except OSError as exc:
            log.warning("LiveTrader: could not read live_trades.csv for hydration: %s", exc)
            return

        now = datetime.datetime.now(datetime.timezone.utc)
        cutoff = now - datetime.timedelta(minutes=30)
        existing_ids = {p.order_id for p in self.positions}

        hydrated = 0
        for oid, row in placed.items():
            if oid in settled or oid in existing_ids:
                continue

            ticker = row.get("ticker", "")
            expiry = _parse_ticker_expiry(ticker)
            if expiry is not None and expiry < cutoff:
                log.warning(
                    "LiveTrader: orphaned position %s (%s) closed >30 min ago at %s UTC"
                    " -- run scripts/backfill_live_settlements.py",
                    oid[:8], ticker, expiry.strftime("%b %d %H:%M"),
                )
                continue

            try:
                pos = LivePosition(
                    order_id=oid,
                    ticker=ticker,
                    side=row.get("side", "yes"),
                    count=int(row.get("count") or 1),
                    price_cents=int(row.get("price_cents") or 0),
                    trade_size_usd=float(row.get("trade_size_usd") or 0.0),
                    opened_at=float(row.get("timestamp") or time.time()),
                )
            except (ValueError, TypeError) as exc:
                log.warning("LiveTrader: could not reconstruct position %s: %s", oid[:8], exc)
                continue

            self.positions.append(pos)
            existing_ids.add(oid)
            hydrated += 1

        if hydrated:
            log.info(
                "LiveTrader: hydrated %d orphaned position(s) from live_trades.csv on startup",
                hydrated,
            )

    def _append_live_row(self, row: dict) -> None:
        try:
            with self._live_log_file.open("a", newline="") as f:
                csv.DictWriter(f, fieldnames=LIVE_TRADE_FIELDS).writerow(row)
        except OSError as exc:
            log.warning("Could not append to live trades log: %s", exc)

    def _sign(self, text: str) -> str:
        message = text.encode("utf-8")
        signature = self._private_key.sign(
            message,
            padding.PSS(
                mgf=padding.MGF1(hashes.SHA256()),
                salt_length=padding.PSS.DIGEST_LENGTH,
            ),
            hashes.SHA256(),
        )
        return base64.b64encode(signature).decode("utf-8")

    def _headers(self, method: str, path: str) -> dict:
        ts_ms = str(int(datetime.datetime.now().timestamp() * 1000))
        path_no_query = path.split("?")[0]
        msg = ts_ms + method.upper() + path_no_query
        return {
            "KALSHI-ACCESS-KEY": self.api_key_id,
            "KALSHI-ACCESS-SIGNATURE": self._sign(msg),
            "KALSHI-ACCESS-TIMESTAMP": ts_ms,
            "Content-Type": "application/json",
        }

    def _get(self, path: str) -> dict:
        url = KALSHI_BASE_URL + path
        resp = self._session.get(url, headers=self._headers("GET", path), timeout=10)
        resp.raise_for_status()
        return resp.json()

    def _post(self, path: str, body: dict) -> dict:
        url = KALSHI_BASE_URL + path
        resp = self._session.post(
            url, json=body, headers=self._headers("POST", path), timeout=10
        )
        resp.raise_for_status()
        return resp.json()

    def get_balance(self) -> float:
        """Returns available balance in USD."""
        data = self._get("/trade-api/v2/portfolio/balance")
        return data.get("balance", 0) / 100

    def place_order(self, ticker: str, side: str, count: int, price_cents: int) -> Optional[str]:
        """Places a limit order. Returns order_id or None on failure."""
        path = "/trade-api/v2/portfolio/orders"
        body = {
            "ticker": ticker,
            "action": "buy",
            "side": side,
            "type": "limit",
            "count": count,
            "yes_price": price_cents if side == "yes" else 100 - price_cents,
            "client_order_id": str(uuid.uuid4()),
        }
        try:
            data = self._post(path, body)
            order_id = data["order"]["order_id"]
            log.info("LIVE_ORDER placed: %s %s %d @ %dc  order_id=%s",
                     ticker, side.upper(), count, price_cents, order_id)
            return order_id
        except Exception as e:
            log.error("LIVE_ORDER failed: %s %s — %s", ticker, side, e)
            return None

    def handle(self, signal: Signal) -> None:
        """Receives a signal and places a real order."""
        ok, reason = self.risk.can_trade()
        if not ok:
            log.warning("LIVE_ORDER halted: %s", reason)
            return

        deployed = sum(p.trade_size_usd for p in self.positions)
        if deployed + self.trade_size_usd > self.max_position_usd:
            log.debug("LIVE_ORDER skipped: max position reached ($%.2f deployed)", deployed)
            return

        ask = signal.yes_ask
        if ask is None or ask <= 0:
            log.warning("LIVE_ORDER skipped: no ask price for %s (ask=%s)", signal.market_id, ask)
            return

        quoted_ask_cents = round(ask * 100)
        bid_price_cents = min(99, max(1, quoted_ask_cents + self.bid_buffer_cents))
        count = max(1, round(self.trade_size_usd / ask))  # size on observed ask, not buffered

        log.info(
            "LIVE PLACED: %s  %d @ %dc  (ask=%dc, buffer=+%dc, size=$%.2f)",
            signal.market_id, count, bid_price_cents,
            quoted_ask_cents, self.bid_buffer_cents, self.trade_size_usd,
        )
        order_id = self.place_order(signal.market_id, "yes", count, bid_price_cents)
        if order_id:
            self.positions.append(LivePosition(
                order_id=order_id,
                ticker=signal.market_id,
                side="yes",
                count=count,
                price_cents=bid_price_cents,
                trade_size_usd=self.trade_size_usd,
            ))
            self._append_live_row({
                "event_type": "PLACED",
                "timestamp": f"{time.time():.3f}",
                "order_id": order_id,
                "ticker": signal.market_id,
                "side": "yes",
                "count": count,
                "price_cents": bid_price_cents,
                "quoted_ask_cents": quoted_ask_cents,
                "trade_size_usd": f"{self.trade_size_usd:.2f}",
                "result": "",
                "pnl_usd": "",
            })

    # ── settlement polling ────────────────────────────────────────────────────

    def _load_seen_settlements(self) -> Set[str]:
        if not self._seen_settlements_file.exists():
            return set()
        try:
            data = json.loads(self._seen_settlements_file.read_text(encoding="utf-8"))
            if data.get("date") == DailyRiskTracker._today_utc():
                return set(data.get("tickers", []))
        except (OSError, json.JSONDecodeError, KeyError):
            pass
        return set()

    def _save_seen_settlements(self, seen: Set[str]) -> None:
        try:
            self._seen_settlements_file.parent.mkdir(parents=True, exist_ok=True)
            self._seen_settlements_file.write_text(
                json.dumps({"date": DailyRiskTracker._today_utc(), "tickers": sorted(seen)}),
                encoding="utf-8",
            )
        except OSError as exc:
            log.warning("Could not save seen_settlements: %s", exc)

    def _check_settlements(self) -> None:
        """Fetch today's settlements from Kalshi and record new ones in the risk tracker.

        Runs synchronously in a thread pool so it doesn't block the event loop.
        Each ticker settles exactly once; we use ticker as the deduplication key,
        reset daily (matches DailyRiskTracker's UTC-day window).
        """
        if not self.positions:
            return

        open_tickers: dict[str, LivePosition] = {p.ticker: p for p in self.positions}

        # Detect first poll of this UTC day (file absent or from a previous day).
        sf = self._seen_settlements_file
        is_first_poll = not sf.exists()
        if not is_first_poll:
            try:
                is_first_poll = (
                    json.loads(sf.read_text(encoding="utf-8")).get("date")
                    != DailyRiskTracker._today_utc()
                )
            except (OSError, json.JSONDecodeError):
                is_first_poll = True

        seen = self._load_seen_settlements()

        today_midnight = datetime.datetime.now(datetime.timezone.utc).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        min_ts = int(today_midnight.timestamp())

        path_base = "/trade-api/v2/portfolio/settlements"
        cursor = ""
        newly_settled: Set[str] = set()
        n_skipped_first_poll = 0

        while True:
            qs = f"min_ts={min_ts}&limit=100"
            if cursor:
                qs += f"&cursor={cursor}"
            path = f"{path_base}?{qs}"

            try:
                data = self._get(path)
            except Exception as exc:
                log.warning("poll_settlements: API call failed — %s", exc)
                break

            for s in data.get("settlements", []):
                ticker = s.get("ticker", "")
                if ticker not in open_tickers or ticker in seen:
                    continue

                pos = open_tickers[ticker]

                if is_first_poll and pos.opened_at < self._session_start_ts:
                    # Pre-session position (placed before this process started, recovered
                    # via hydration): skip to avoid double-counting a settlement that may
                    # already have been recorded in a prior session.
                    newly_settled.add(ticker)
                    n_skipped_first_poll += 1
                    continue
                # Same-session position OR non-first-poll: record normally.

                result = (s.get("market_result") or "").lower()
                revenue_cents = int(s.get("revenue") or 0)
                yes_cost = float(s.get("yes_total_cost_dollars") or 0)
                fee_cost = float(s.get("fee_cost") or 0)
                pnl = revenue_cents / 100.0 - yes_cost - fee_cost

                settle_c = 100 if result == "yes" else 0

                if not self._fee_audit_done:
                    avg_fill = pos.price_cents
                    count = pos.count
                    log.info(
                        "FEE_AUDIT %s revenue=%dc yes_total_cost=$%.4f fee_cost=$%.4f "
                        "contracts=%d avg_fill_cents=%d raw_cost_check=$%.4f "
                        "→ if yes_total_cost ≈ raw_cost_check, fees are separate (formula correct); "
                        "if yes_total_cost > raw_cost_check by ~fee_cost, drop the fee subtraction",
                        ticker, revenue_cents, yes_cost, fee_cost,
                        count, avg_fill, count * avg_fill / 100,
                    )
                    self._fee_audit_done = True

                log.info(
                    "SETTLEMENT  %s  result=%s  entry=%dc  settle=%dc  contracts=%d  pnl=$%+.2f",
                    ticker, result.upper(), pos.price_cents, settle_c, pos.count, pnl,
                )

                self.risk.record_pnl(pnl)
                self._append_live_row({
                    "event_type": "SETTLED",
                    "timestamp": f"{time.time():.3f}",
                    "order_id": pos.order_id,
                    "ticker": ticker,
                    "side": "",
                    "count": "",
                    "price_cents": "",
                    "quoted_ask_cents": "",
                    "trade_size_usd": "",
                    "result": result.upper(),
                    "pnl_usd": f"{pnl:.4f}",
                })
                newly_settled.add(ticker)

            cursor = data.get("cursor", "")
            if not cursor or not data.get("settlements"):
                break

        if newly_settled:
            if is_first_poll and n_skipped_first_poll:
                n_recorded = len(newly_settled) - n_skipped_first_poll
                log.info(
                    "First settlement poll of %s — skipped %d pre-session settlement(s)"
                    " (no P&L recorded); recorded %d same-session settlement(s) normally",
                    DailyRiskTracker._today_utc(), n_skipped_first_poll, n_recorded,
                )
            self.positions = [p for p in self.positions if p.ticker not in newly_settled]
            self._save_seen_settlements(seen | newly_settled)

    async def poll_balance(self) -> None:
        """Async task: polls Kalshi account balance every 60s.

        First poll fires immediately so the UI has data within seconds of startup.
        On failure, keeps the last known value rather than resetting to None.
        Logs DEBUG on routine polls; logs INFO when balance moves by >$0.10
        (signals a real fill or settlement outside our orders).
        """
        first = True
        while True:
            if not first:
                await asyncio.sleep(60.0)
            first = False
            try:
                new_bal = await asyncio.to_thread(self.get_balance)
                prev = self.current_balance
                if prev is None or abs(new_bal - prev) >= 0.10:
                    log.info(
                        "Balance: $%.2f%s",
                        new_bal,
                        f" (prev ${prev:.2f})" if prev is not None else " (first poll)",
                    )
                else:
                    log.debug("Balance poll: $%.2f", new_bal)
                self.current_balance = new_bal
            except Exception as exc:
                log.warning("Balance poll failed: %s", exc)
                # Keep self.current_balance unchanged on transient failure.

    async def poll_settlements(self) -> None:
        """Async task: checks Kalshi for settled positions every 30 seconds."""
        while True:
            await asyncio.sleep(30.0)
            try:
                await asyncio.to_thread(self._check_settlements)
            except Exception as exc:
                log.warning("poll_settlements: unexpected error — %s", exc)

    def get_balance_display(self) -> str:
        try:
            return f"${self.get_balance():.2f}"
        except Exception:
            return "error"
