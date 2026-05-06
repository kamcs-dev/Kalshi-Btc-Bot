"""
Kalshi Live Trader
==================
Places real orders on Kalshi using RSA-PSS authentication.
Drop this file into engine/live_trader.py
"""
from __future__ import annotations

import base64
import datetime
import json
import logging
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional, Tuple

import requests
from cryptography.hazmat.backends import default_backend
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

from engine.arbitrage import Signal

log = logging.getLogger(__name__)

KALSHI_BASE_URL = "https://trading-api.kalshi.com"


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
    def status(self) -> str:
        self._check_rollover()
        remaining = self.daily_loss_limit + self._realized_pnl
        return (
            f"date={self._date}  "
            f"daily_pnl=${self._realized_pnl:+.2f}  "
            f"limit=-${self.daily_loss_limit:.2f}  "
            f"remaining=${remaining:.2f}"
        )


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
    ):
        self.api_key_id = api_key_id
        self.trade_size_usd = trade_size_usd
        self.max_position_usd = max_position_usd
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

        price_cents = max(1, min(99, round(ask * 100)))
        count = max(1, round(self.trade_size_usd / ask))

        log.info(
            "LIVE_ORDER  %s  ask=%.4f → %dc  count=%d  size=$%.2f",
            signal.market_id, ask, price_cents, count, self.trade_size_usd,
        )
        order_id = self.place_order(signal.market_id, "yes", count, price_cents)
        if order_id:
            self.positions.append(LivePosition(
                order_id=order_id,
                ticker=signal.market_id,
                side="yes",
                count=count,
                price_cents=price_cents,
                trade_size_usd=self.trade_size_usd,
            ))

    def get_balance_display(self) -> str:
        try:
            return f"${self.get_balance():.2f}"
        except Exception:
            return "error"
