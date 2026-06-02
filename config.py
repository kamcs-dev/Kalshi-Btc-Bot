"""Settings loaded from .env with typed accessors."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")


def _float(name: str, default: float) -> float:
    raw = os.getenv(name)
    return float(raw) if raw not in (None, "") else default


def _int(name: str, default: int) -> int:
    raw = os.getenv(name)
    return int(raw) if raw not in (None, "") else default


def _str(name: str, default: str) -> str:
    raw = os.getenv(name)
    return raw if raw not in (None, "") else default


def _bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw in (None, ""):
        return default
    return raw.strip().lower() in ("1", "true", "yes")


@dataclass
class Settings:
    divergence_threshold: float
    momentum_window_seconds: int
    poll_interval_seconds: float
    min_odds_for_entry: float
    log_file: Path
    binance_ws_url: str
    kalshi_base_url: str
    market_refresh_seconds: int
    simulated_trade_size_usd: float
    starting_balance: float
    max_hours_to_expiry: float
    max_entry_price: float
    max_minutes_to_expiry: float
    min_entry_price: float
    live_trading: bool
    kalshi_api_key_id: str
    kalshi_private_key_path: str
    live_trade_size_usd: float
    max_live_position_usd: float
    daily_loss_limit: float
    max_price_feed_staleness_sec: int
    live_bid_buffer_cents: int
    live_filter_variant: str


def load_settings() -> Settings:
    log_path = Path(_str("LOG_FILE", "data/trades.csv"))
    if not log_path.is_absolute():
        log_path = ROOT / log_path
    log_path.parent.mkdir(parents=True, exist_ok=True)

    return Settings(
        divergence_threshold=_float("DIVERGENCE_THRESHOLD", 0.12),
        momentum_window_seconds=_int("MOMENTUM_WINDOW_SECONDS", 30),
        poll_interval_seconds=_float("POLL_INTERVAL_SECONDS", 2.0),
        min_odds_for_entry=_float("MIN_ODDS_FOR_ENTRY", 0.02),
        log_file=log_path,
        binance_ws_url=_str("BINANCE_WS_URL", "wss://stream.binance.com:9443/ws/btcusdt@trade"),
        kalshi_base_url=_str(
            "KALSHI_BASE_URL",
            "https://api.elections.kalshi.com/trade-api/v2",
        ).rstrip("/"),
        market_refresh_seconds=_int("MARKET_REFRESH_SECONDS", 45),
        simulated_trade_size_usd=_float("SIMULATED_TRADE_SIZE_USD", 5.0),
        starting_balance=_float("STARTING_BALANCE", 100.0),
        max_hours_to_expiry=_float("MAX_HOURS_TO_EXPIRY", 6.0),
        max_entry_price=_float("MAX_ENTRY_PRICE", 1.0),
        max_minutes_to_expiry=_float("MAX_MINUTES_TO_EXPIRY", 15.0),
        min_entry_price=_float("MIN_ENTRY_PRICE", 0.10),
        live_trading=_bool("LIVE_TRADING", False),
        kalshi_api_key_id=_str("KALSHI_API_KEY_ID", ""),
        kalshi_private_key_path=_str("KALSHI_PRIVATE_KEY_PATH", "kalshi-key.txt"),
        live_trade_size_usd=_float("LIVE_TRADE_SIZE", 5.0),
        max_live_position_usd=_float("MAX_LIVE_POSITION", 50.0),
        daily_loss_limit=_float("DAILY_LOSS_LIMIT", 20.0),
        max_price_feed_staleness_sec=_int("MAX_PRICE_FEED_STALENESS_SEC", 60),
        live_bid_buffer_cents=_int("LIVE_BID_BUFFER_CENTS", 2),
        live_filter_variant=_str("LIVE_FILTER_VARIANT", "current"),
    )


SETTINGS = load_settings()
