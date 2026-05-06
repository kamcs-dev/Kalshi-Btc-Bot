"""BTC/USDT trade WebSocket client with momentum tracking.

Primary source is Binance's public trade stream. If Binance returns HTTP 451
(region-blocked) or fails to connect 3 times in a row, we fall back to
Bitstamp's public WS (`wss://ws.bitstamp.net`), which has no region
restrictions. The fallback is sticky — we don't oscillate back to Binance —
but the public interface (current_price, momentum) is identical.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import statistics
import time
from collections import deque
from dataclasses import dataclass
from typing import Deque, Optional, Tuple

import websockets
from websockets.exceptions import ConnectionClosed, InvalidStatus, WebSocketException

log = logging.getLogger(__name__)


BITSTAMP_WS_URL = "wss://ws.bitstamp.net"
BITSTAMP_SUBSCRIBE = {
    "event": "bts:subscribe",
    "data": {"channel": "live_trades_btcusd"},
}
FAILOVER_AFTER_RETRIES = 3


@dataclass
class Trade:
    price: float
    timestamp: float


class BinancePriceFeed:
    """Streams BTC/USDT prices (Binance primary, CoinCap fallback)."""

    def __init__(self, ws_url: str, momentum_window_seconds: int):
        self.primary_url = ws_url
        self.fallback_url = BITSTAMP_WS_URL
        self._active_url = ws_url
        self._using_fallback = False
        self._consecutive_failures = 0
        self.window = momentum_window_seconds
        self._trades: Deque[Trade] = deque()
        self._min_prices: Deque[Trade] = deque(maxlen=17)  # one snapshot/min; 16 snaps = 15 returns
        self._last_min_snapshot: float = 0.0
        self._lock = asyncio.Lock()
        self._connected = False
        self._last_msg_at: Optional[float] = 0.0

    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def source(self) -> str:
        return "bitstamp" if self._using_fallback else "binance"

    @property
    def current_price(self) -> Optional[float]:
        if not self._trades:
            return None
        return self._trades[-1].price

    def _prune(self, now: float) -> None:
        cutoff = now - self.window
        while self._trades and self._trades[0].timestamp < cutoff:
            self._trades.popleft()

    def momentum(self) -> Tuple[Optional[float], Optional[float]]:
        """Return (pct_change_over_window, implied_prob_up)."""
        if len(self._trades) < 2:
            return None, None
        self._prune(time.time())
        if len(self._trades) < 2:
            return None, None
        first = self._trades[0].price
        last = self._trades[-1].price
        if first <= 0:
            return None, None
        pct = (last - first) / first
        implied = self._momentum_to_prob(pct)
        return pct, implied

    @staticmethod
    def _momentum_to_prob(pct_change: float) -> float:
        """Map BTC % move over the window to implied P(up) in [0, 1].

        Heuristic: a 0.20% move over 30s is a strong directional signal
        and maps to ~95% implied probability. A flat tape -> 50/50.
        """
        scale = 0.002  # 0.2% move saturates the signal
        x = max(-1.0, min(1.0, pct_change / scale))
        return 0.5 + 0.45 * x

    def _switch_to_fallback(self) -> None:
        if self._using_fallback:
            return
        self._using_fallback = True
        self._active_url = self.fallback_url
        self._consecutive_failures = 0

    async def run(self) -> None:
        """Connect, consume messages, auto-reconnect forever."""
        backoff = 1.0
        while True:
            failed = False
            failure_reason = ""
            try:
                async with websockets.connect(
                    self._active_url,
                    ping_interval=20,
                    ping_timeout=20,
                    close_timeout=5,
                ) as ws:
                    self._connected = True
                    self._consecutive_failures = 0
                    backoff = 1.0
                    log.info("%s WS connected (%s)", self.source, self._active_url)
                    if self._using_fallback:
                        await ws.send(json.dumps(BITSTAMP_SUBSCRIBE))
                    async for raw in ws:
                        await self._handle(raw)
            except InvalidStatus as exc:
                failed = True
                status = getattr(exc.response, "status_code", None)
                failure_reason = f"HTTP {status or '?'}"
                # HTTP 451 = region-blocked; switch immediately and log a single
                # clean line rather than the "reconnecting in Xs" noise.
                if not self._using_fallback and status == 451:
                    log.info("BTC price feed: Binance unavailable (HTTP 451), using Bitstamp fallback")
                    self._switch_to_fallback()
                    backoff = 1.0
                    continue
                log.warning("%s WS rejected: %s -- reconnecting in %.1fs",
                            self.source, failure_reason, backoff)
            except (ConnectionClosed, OSError, asyncio.TimeoutError, WebSocketException) as exc:
                failed = True
                failure_reason = str(exc)
                log.warning("%s WS dropped: %s — reconnecting in %.1fs",
                            self.source, exc, backoff)
            except Exception as exc:  # noqa: BLE001
                failed = True
                failure_reason = str(exc)
                log.exception("Unexpected %s WS error: %s", self.source, exc)
            finally:
                self._connected = False

            if failed:
                self._consecutive_failures += 1
                if (
                    not self._using_fallback
                    and self._consecutive_failures >= FAILOVER_AFTER_RETRIES
                ):
                    log.warning(
                        "BTC price feed: switching to Bitstamp fallback after %d consecutive failures (%s)",
                        self._consecutive_failures, failure_reason,
                    )
                    self._switch_to_fallback()
                    backoff = 1.0
                    continue

            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 30.0)

    def vol_15m_pct(self) -> Optional[float]:
        """Std dev of 1-min log returns over the last ~15 min, as a percentage.

        Returns None if fewer than 2 minute-snapshots have been collected.
        """
        snaps = list(self._min_prices)
        if len(snaps) < 2:
            return None
        returns = [
            math.log(snaps[i + 1].price / snaps[i].price)
            for i in range(len(snaps) - 1)
            if snaps[i].price > 0 and snaps[i + 1].price > 0
        ]
        if len(returns) < 2:
            return None
        return statistics.stdev(returns) * 100

    async def _handle(self, raw: str) -> None:
        price_ts = self._parse_message(raw)
        if price_ts is None:
            return
        price, ts_s = price_ts
        async with self._lock:
            now_t = time.time()
            self._trades.append(Trade(price=price, timestamp=ts_s))
            self._prune(now_t)
            self._last_msg_at = now_t
            if now_t - self._last_min_snapshot >= 60.0:
                self._min_prices.append(Trade(price=price, timestamp=now_t))
                self._last_min_snapshot = now_t

    def _parse_message(self, raw: str) -> Optional[Tuple[float, float]]:
        """Parse a price update from whichever feed is active.

        Binance trade payload:  {"p": "67234.51", "T": 1714502400000, ...}
        Bitstamp trade payload: {"event": "trade", "channel": "live_trades_btcusd",
                                 "data": {"price": "104250.00", "timestamp": "1234567890"}}
        """
        try:
            msg = json.loads(raw)
        except json.JSONDecodeError:
            return None
        if not isinstance(msg, dict):
            return None

        if self._using_fallback:
            # Only act on actual trade events. Bitstamp also sends
            # bts:subscription_succeeded, bts:request_reconnect, etc.
            if msg.get("event") != "trade":
                return None
            data = msg.get("data") or {}
            try:
                price = float(data["price"])
                ts_seconds = int(data["timestamp"])
            except (KeyError, TypeError, ValueError):
                return None
            # Internal storage is float seconds; Bitstamp gives us seconds
            # directly, so no scaling needed.
            return price, float(ts_seconds)

        # Binance trade stream
        if "p" not in msg:
            return None
        try:
            price = float(msg["p"])
        except (TypeError, ValueError):
            return None
        ts = msg.get("T")
        ts_s = ts / 1000.0 if isinstance(ts, (int, float)) else time.time()
        return price, ts_s
