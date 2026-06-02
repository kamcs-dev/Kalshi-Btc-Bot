"""Entry point — wires the feeds, engine, simulator, and dashboard together."""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

from config import SETTINGS
from engine.arbitrage import ArbitrageEngine
from engine.shadow_logger import ShadowLogger
from engine.simulator import Simulator
from feeds.binance import BinancePriceFeed
from feeds.kalshi import KalshiFeed
from ui.dashboard import Dashboard, run_dashboard

log = logging.getLogger(__name__)

# Module-level lock file handle kept alive for the bot's lifetime.
# Holding this handle prevents another bot instance from acquiring the lock.
_INSTANCE_LOCK_HANDLE = None


def acquire_instance_lock() -> bool:
    """Acquire an exclusive OS-level lock on data/bot.lock.

    Returns True on success, False if another instance already holds it.
    The lock is automatically released when the process exits.
    """
    global _INSTANCE_LOCK_HANDLE
    lock_path = Path(__file__).resolve().parent / "data" / "bot.lock"
    lock_path.parent.mkdir(exist_ok=True)
    try:
        # Open in append mode so the file is created if missing but not truncated.
        handle = open(lock_path, "a+")
    except OSError as exc:
        print(f"FATAL: cannot open lock file {lock_path}: {exc}", file=sys.stderr)
        return False

    try:
        if os.name == "nt":
            import msvcrt
            # Lock 1 byte at offset 0. Non-blocking — raises OSError if locked.
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return False

    # Write PID for diagnostics (not used for locking — the OS lock does that).
    handle.seek(0)
    handle.truncate()
    handle.write(f"{os.getpid()}\n")
    handle.flush()
    _INSTANCE_LOCK_HANDLE = handle  # keep alive for process lifetime
    return True


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Kalshi BTC paper trading bot")
    p.add_argument("--threshold", type=float, default=SETTINGS.divergence_threshold,
                   help="Divergence threshold to fire a signal (e.g. 0.15)")
    p.add_argument("--window", type=int, default=SETTINGS.momentum_window_seconds,
                   help="BTC momentum window in seconds")
    p.add_argument("--no-ui", action="store_true", help="Disable rich dashboard (log mode only)")
    return p.parse_args()


def setup_logging(use_ui: bool) -> None:
    log_dir = Path(__file__).resolve().parent / "data"
    log_dir.mkdir(exist_ok=True)
    handlers: list[logging.Handler] = [
        RotatingFileHandler(log_dir / "bot.log", maxBytes=2_000_000, backupCount=3)
    ]
    if not use_ui:
        handlers.append(logging.StreamHandler(sys.stderr))
    import os
    level = getattr(logging, os.environ.get("LOG_LEVEL", "INFO").upper(), logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=handlers,
    )


async def signal_loop(
    engine: ArbitrageEngine,
    simulator: Simulator,
    binance: BinancePriceFeed,
    live_trader=None,
) -> None:
    while True:
        try:
            signals = engine.evaluate()
            if signals:
                simulator.handle(signals)
                if live_trader is not None:
                    last_tick = binance._last_msg_at
                    stale = last_tick is None or (time.time() - last_tick) > SETTINGS.max_price_feed_staleness_sec
                    if stale:
                        log.warning(
                            "LIVE_ORDER skipped: BTC price feed stale (last_tick=%.0fs ago)",
                            time.time() - (last_tick or 0),
                        )
                    else:
                        for sig in signals:
                            live_trader.handle(sig)
            simulator.resolve_pending(binance.current_price)
        except Exception:  # noqa: BLE001
            logging.exception("Signal loop iteration failed")
        await asyncio.sleep(1.0)


async def status_loop(
    binance: BinancePriceFeed,
    kalshi: KalshiFeed,
    simulator: Simulator,
) -> None:
    """Periodic heartbeat so --no-ui runs show liveness in the log."""
    empty_markets_streak = 0
    while True:
        await asyncio.sleep(30.0)
        price = binance.current_price
        active = len(kalshi.active_markets)
        log.info(
            "Heartbeat: btc=$%.2f  active_markets=%d  signals=%d  pnl=$%.2f",
            price or 0.0, active, simulator.total_signals, simulator.cumulative_pnl,
        )
        if active == 0:
            empty_markets_streak += 1
            log.warning(
                "active_markets=0 (streak=%d/6 — exits at 6 for clean restart)",
                empty_markets_streak,
            )
            if empty_markets_streak >= 6:
                log.critical(
                    "Markets dict empty for 3 minutes (%d consecutive empty heartbeats)"
                    " — exiting for clean restart",
                    empty_markets_streak,
                )
                os._exit(1)
        else:
            if empty_markets_streak > 0:
                log.info("active_markets recovered (streak was %d)", empty_markets_streak)
            empty_markets_streak = 0


async def amain(args: argparse.Namespace) -> None:
    binance = BinancePriceFeed(SETTINGS.binance_ws_url, args.window)
    kalshi = KalshiFeed(
        SETTINGS.kalshi_base_url,
        SETTINGS.poll_interval_seconds,
        SETTINGS.market_refresh_seconds,
        max_hours_to_expiry=SETTINGS.max_hours_to_expiry,
    )
    simulator = Simulator(SETTINGS.log_file, SETTINGS.simulated_trade_size_usd, SETTINGS.starting_balance, SETTINGS.max_entry_price)
    shadow_logger = ShadowLogger(SETTINGS.log_file.parent / "shadow_signals.csv")
    log.info("Shadow logger: enabled (broad scope, divergence>=3pp)")

    live_trader = None
    if SETTINGS.live_trading:
        from engine.live_trader import LiveTrader
        live_trader = LiveTrader(
            api_key_id=SETTINGS.kalshi_api_key_id,
            private_key_path=SETTINGS.kalshi_private_key_path,
            trade_size_usd=SETTINGS.live_trade_size_usd,
            max_position_usd=SETTINGS.max_live_position_usd,
            daily_loss_limit=SETTINGS.daily_loss_limit,
            risk_state_file=SETTINGS.log_file.parent / "risk_state.json",
            bid_buffer_cents=SETTINGS.live_bid_buffer_cents,
        )
        log.warning("LIVE TRADING ENABLED — real orders will be placed on Kalshi")

    engine = ArbitrageEngine(
        binance, kalshi, args.threshold,
        SETTINGS.min_odds_for_entry,
        SETTINGS.max_entry_price,
        SETTINGS.max_minutes_to_expiry,
        SETTINGS.min_entry_price,
        skipped_log=SETTINGS.log_file.parent / "skipped.csv",
        shadow_logger=shadow_logger,
        live_filter_variant=SETTINGS.live_filter_variant,
    )

    tasks = [
        asyncio.create_task(binance.run(), name="binance"),
        asyncio.create_task(kalshi.run(), name="kalshi"),
        asyncio.create_task(signal_loop(engine, simulator, binance, live_trader), name="signals"),
        asyncio.create_task(status_loop(binance, kalshi, simulator), name="status"),
        asyncio.create_task(simulator.poll_settlements(kalshi), name="sim_settlements"),
        asyncio.create_task(shadow_logger.poll_shadow_settlements(kalshi), name="shadow_settlements"),
    ]
    if live_trader is not None:
        tasks.append(asyncio.create_task(live_trader.poll_settlements(), name="live_settlements"))
        tasks.append(asyncio.create_task(live_trader.poll_balance(), name="balance_poll"))
    if not args.no_ui:
        dashboard = Dashboard(binance, kalshi, simulator, engine, args.threshold, args.window, SETTINGS.starting_balance, live_trader=live_trader)
        tasks.append(asyncio.create_task(run_dashboard(dashboard), name="dashboard"))

    try:
        await asyncio.gather(*tasks)
    except asyncio.CancelledError:
        pass
    finally:
        for t in tasks:
            t.cancel()
        for t in tasks:
            try:
                await t
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass


def main() -> None:
    args = parse_args()
    setup_logging(use_ui=not args.no_ui)
    if not acquire_instance_lock():
        log.error("Another bot instance is already running. Exiting.")
        print("Another bot instance is already running. Exiting.", file=sys.stderr)
        time.sleep(5)  # give the user a moment to see the message
        sys.exit(2)
    log.info("Instance lock acquired (PID=%d)", os.getpid())
    try:
        asyncio.run(amain(args))
    except KeyboardInterrupt:
        print("\nShutting down.", file=sys.stderr)


if __name__ == "__main__":
    main()
