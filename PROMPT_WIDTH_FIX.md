# Prompt 1 of 2: Width filter bug fix

Stop the bot first. This is a small, narrow fix to run BEFORE the v2 prompt.

---

Working in `C:\Users\Bread\Documents\Code\apps\trade_bot`. The bot is stopped. `LIVE_TRADING=false`, `BOUNDARY_FLIP_ENABLED=false`. Do NOT start the bot.

## Bug

One $250-wide trade made it into `data/trades.csv` despite the bot being configured to trade $100 hourly contracts only.

The contaminating trade:
```
KXBTC-26MAY1117-B81875   floor=81750  ceiling=82000   width=$250   ask=86%
```

This contract closed at 17:00 ET (the daily close hour). Kalshi has a daily $250-wide contract that closes at this hour alongside (or in place of) the hourly $100. The bot's width filter `(ceiling - floor) <= 100.05` should have excluded this, but the trade fired anyway.

All 41 other trades in `data/trades.csv` are $100-wide as expected.

## Investigation needed

The width check exists in two places (per CLAUDE.md and earlier work):
1. `engine/arbitrage.py::nearest_brackets_debug` (for dashboard display)
2. `engine/arbitrage.py::_evaluate_market` (for live signal generation)

We added these together as the "hourly-only" filter on May 9. The bug is that the live signal path is missing the check, OR it has the check but somehow this contract slipped past.

Steps:
1. Read `_evaluate_market` carefully. Confirm whether the width check `(market.ceiling - market.strike) <= 100.05` is actually present in the live signal path.
2. If missing: add it as the FIRST filter check in `_evaluate_market`, returning `None` immediately for non-hourly markets.
3. If present but ineffective: identify why and fix.
4. Make sure the check uses the same `<= 100.05` constant as `nearest_brackets_debug` and the dashboard.

## Files to NOT touch

Only `engine/arbitrage.py`. Do not modify any other file. The simulator, shadow_logger, dashboard, kalshi feed, etc. should stay untouched.

## Sanity checks

1. Confirm `LIVE_TRADING=false` and `BOUNDARY_FLIP_ENABLED=false` unchanged
2. Show me the diff of `engine/arbitrage.py`
3. Briefly explain WHY the bug occurred (was the check missing, or was it ineffective?)
4. Do NOT start the bot — I will start it after reviewing and committing

After this is verified and committed, I'll send the second prompt (v2 shadow logger).
