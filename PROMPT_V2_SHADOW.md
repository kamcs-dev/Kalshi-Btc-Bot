# Prompt 2 of 2: v2 shadow logger (P1 + P2 + P4)

Stop the bot first. Width-filter-bug fix should already be committed.

---

Working in `C:\Users\Bread\Documents\Code\apps\trade_bot`. The bot is stopped. `LIVE_TRADING=false`, `BOUNDARY_FLIP_ENABLED=false`. Do NOT start the bot at any point during this task.

Goal: Ship v2 of the shadow logger. Three priorities from the plan in CATCHUP.md ("May 11 early morning — v2 plan"):

- **Priority 1**: Fix coverage gap so shadow captures every evaluation (not just rejected near-misses).
- **Priority 2**: Add new dimensions to the shadow schema (bracket_depth, spread_pp, momentum_bucket, hour_of_day_utc, day_of_week, is_closest_expiry).
- **Priority 4**: Multi-variant filter testing — each row records whether each of 4 candidate filter configurations would have accepted the signal.

Priority 3 (lower threshold to 1pp) is INTENTIONALLY SKIPPED for this session.

## Background context

Current shadow logger fires from `engine/arbitrage.py::_evaluate_market` AFTER `min_odds_for_entry` check, AFTER divergence is computed, but BEFORE divergence threshold check. The recording goes into `data/shadow_signals.csv` with 20 columns and a `live_filter_passed` boolean + pipe-delimited rejection reasons.

In recent data (208 settled shadow signals over ~31 hours), only 3 rows show `live_filter_passed=TRUE` while live `trades.csv` has 40+ trades. The coverage gap is because shadow records the rejection reasons but does not consistently capture the same population the live trade firing represents.

We want shadow to be a clean parallel forward-test of multiple filter variants. Live trading continues unchanged (still uses current filter — DO NOT change live filter behavior).

## The four filter variants to test

Define these in `engine/arbitrage.py` as module-level constants (so they're version-controlled, not buried in shadow code):

```python
# Pre-committed filter variants for shadow forward-testing.
# Each variant is a set of named cuts; a signal "passes" the variant if it
# satisfies all listed cuts. Variants share common gates (TTE, debounce, min_ask >= 0.10)
# baked into the shadow recording path — only the variant-specific cuts differ.
SHADOW_VARIANTS = {
    "current":          {"min_ask": 0.25, "skip_high_vol": True,  "skip_above": True,  "require_straddle": False, "require_low_vol": False},
    "tight_ask":        {"min_ask": 0.35, "skip_high_vol": True,  "skip_above": True,  "require_straddle": False, "require_low_vol": False},
    "straddle_only":    {"min_ask": 0.25, "skip_high_vol": True,  "skip_above": True,  "require_straddle": True,  "require_low_vol": False},
    "straddle_lowvol":  {"min_ask": 0.25, "skip_high_vol": True,  "skip_above": True,  "require_straddle": True,  "require_low_vol": True},
}

# vol_15m_pct < this counts as "LOW vol" for the straddle_lowvol variant.
LOW_VOL_THRESHOLD = 0.025
```

Each variant assumes the common gates also apply:
- Divergence >= 6pp (current threshold)
- TTE <= 15 minutes
- Not debounced
- Ask is not None

## Implementation

### 1. engine/arbitrage.py

Add `SHADOW_VARIANTS` and `LOW_VOL_THRESHOLD` constants near the existing constants block (next to `HIGH_VOL_THRESHOLD`, `SKIP_ABOVE_BRACKET`, etc.).

Add a helper function `_evaluate_variant`:

```python
def _evaluate_variant(
    variant_cuts: dict,
    *,
    divergence: float,
    threshold: float,
    minutes_to_expiry: Optional[float],
    max_minutes: Optional[float],
    yes_ask: Optional[float],
    max_entry_price: float,
    vol_15m: Optional[float],
    bracket_position: str,
    debounced: bool,
) -> bool:
    """Return True if a signal would pass the given variant filter."""
    if yes_ask is None:
        return False
    if divergence < threshold:
        return False
    if max_minutes is not None and (minutes_to_expiry is None or minutes_to_expiry > max_minutes):
        return False
    if debounced:
        return False
    if yes_ask < variant_cuts["min_ask"]:
        return False
    if yes_ask > max_entry_price:
        return False
    if variant_cuts["skip_high_vol"] and (vol_15m is None or vol_15m >= HIGH_VOL_THRESHOLD):
        return False
    if variant_cuts["skip_above"] and bracket_position == "ABOVE":
        return False
    if variant_cuts["require_straddle"] and bracket_position != "STRADDLE":
        return False
    if variant_cuts["require_low_vol"] and (vol_15m is None or vol_15m >= LOW_VOL_THRESHOLD):
        return False
    return True
```

In `_evaluate_market`, modify the existing shadow_logger.record() call to compute variant results and pass them through:

After computing `bracket_position` (which is currently done implicitly inside shadow_logger — move that computation up so it's available before the record call):

```python
# Compute bracket position once (shadow_logger needs it; variants need it).
if market.ceiling <= price:
    bracket_position = "BELOW"
elif market.strike > price:
    bracket_position = "ABOVE"
else:
    bracket_position = "STRADDLE"

# Compute variant pass/fail for each pre-committed variant.
debounced = now < self._blocked_until.get(market.ticker, 0.0)
variant_results = {
    name: _evaluate_variant(
        cuts,
        divergence=divergence,
        threshold=self.threshold,
        minutes_to_expiry=minutes_to_expiry,
        max_minutes=self.max_minutes_to_expiry,
        yes_ask=market.yes_ask,
        max_entry_price=self.max_entry_price,
        vol_15m=vol_15m,
        bracket_position=bracket_position,
        debounced=debounced,
    )
    for name, cuts in SHADOW_VARIANTS.items()
}
```

Pass `variant_results` and `bracket_position` to `shadow_logger.record()`.

**Coverage fix (Priority 1)**: Move the shadow_logger.record() call so it fires for EVERY evaluation that gets past `min_odds_for_entry`, not gated by divergence threshold. The shadow logger itself already filters by `SHADOW_MIN_DIVERGENCE` internally, so leave that alone — the gating happens inside shadow_logger. This ensures consistent coverage: every signal that would or wouldn't fire is captured.

Specifically: the existing code only calls shadow_logger.record() inside the `if self.shadow_logger is not None and divergence >= SHADOW_MIN_DIVERGENCE` block. Keep that gate, but make sure the call happens BEFORE the live filter's `divergence < self.threshold` early return (it already does — verify). Also ensure it happens regardless of which live filter cut would reject the trade (verify the call doesn't get short-circuited by an earlier early-return).

### 2. engine/shadow_logger.py

Update `_PendingShadow` dataclass to include the new fields:

```python
@dataclass
class _PendingShadow:
    # existing fields ...
    bracket_position: str           # passed in directly now (not computed)
    # P2 new dimensions:
    bracket_depth: float            # distance from BTC to nearest bracket edge ($, signed: + when inside, - when outside)
    spread_pp: Optional[float]      # yes_ask - yes_bid in percentage points
    momentum_bucket: str            # "UP" if momentum_pct > 0.0002, "DOWN" if < -0.0002, "FLAT" otherwise
    hour_of_day_utc: int            # 0-23
    day_of_week: int                # 0=Monday, 6=Sunday
    is_closest_expiry: bool         # True if this is the nearest-to-expiry tradeable contract
    # P4 variant results:
    passed_current: bool
    passed_tight_ask: bool
    passed_straddle_only: bool
    passed_straddle_lowvol: bool
```

Update `CSV_FIELDS` to include the new columns. Order:

```python
CSV_FIELDS = [
    "timestamp", "market_id", "market_name", "floor", "ceiling",
    "btc_price", "market_odds", "implied_prob", "divergence",
    "simulated_entry", "momentum_pct", "vol_15m_pct",
    "minutes_to_expiry", "bracket_position",
    # P2 dimensions
    "bracket_depth", "spread_pp", "momentum_bucket",
    "hour_of_day_utc", "day_of_week", "is_closest_expiry",
    # Live filter status (unchanged)
    "live_filter_passed", "filter_rejection_reasons",
    # P4 variant pass/fail
    "passed_current", "passed_tight_ask",
    "passed_straddle_only", "passed_straddle_lowvol",
    # Outcomes
    "kalshi_result", "kalshi_settlement_price",
    "would_have_won", "would_have_pnl",
]
```

Update `record()` signature to accept new params:

```python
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
    yes_bid: Optional[float],          # NEW (for spread computation)
    momentum_pct: float,
    vol_15m_pct: float,
    minutes_to_expiry: Optional[float],
    bracket_position: str,             # NEW (passed in, not computed)
    is_closest_expiry: bool,           # NEW
    live_filter_passed: bool,
    rejection_reasons: List[str],
    variant_results: dict,             # NEW: {"current": bool, "tight_ask": bool, ...}
    expiry_time: Optional[float],
) -> None:
```

In `record()`, compute the P2 derived fields from the inputs:

```python
# bracket_depth: signed distance from BTC to the nearest bracket edge.
# Positive when BTC is inside (i.e., bracket "depth"); negative when outside.
if floor <= btc_price < ceiling:
    bracket_depth = min(btc_price - floor, ceiling - btc_price)
elif btc_price < floor:
    bracket_depth = -(floor - btc_price)
else:
    bracket_depth = -(btc_price - ceiling)

# spread_pp: ask minus bid in percentage points.
if yes_bid is not None and simulated_entry is not None:
    spread_pp = (simulated_entry - yes_bid) * 100
else:
    spread_pp = None

# momentum_bucket: tertile based on momentum_pct sign and magnitude.
if momentum_pct > 0.0002:
    momentum_bucket = "UP"
elif momentum_pct < -0.0002:
    momentum_bucket = "DOWN"
else:
    momentum_bucket = "FLAT"

from datetime import datetime, timezone
now_dt = datetime.now(timezone.utc)
hour_of_day_utc = now_dt.hour
day_of_week = now_dt.weekday()  # 0=Monday
```

Update `_write_row` to write all new columns, including the variant booleans as "TRUE"/"FALSE" strings.

### 3. engine/arbitrage.py — additional changes for is_closest_expiry

Add this calculation in `evaluate()` before the loop:

```python
def evaluate(self) -> List[Signal]:
    price = self.binance.current_price
    if price is None:
        return []
    momentum_pct, _ = self.binance.momentum()
    momentum_pct = momentum_pct or 0.0

    # Identify the closest-to-expiry tradeable market so shadow can flag it.
    tradeable = list(self.kalshi.tradeable_markets)
    if tradeable:
        closest_expiry_ticker = min(
            (m for m in tradeable if m.ticker.startswith("KXBTC") and m.seconds_to_expiry is not None),
            key=lambda m: m.seconds_to_expiry,
            default=None,
        )
        closest_expiry_ticker = closest_expiry_ticker.ticker if closest_expiry_ticker else None
    else:
        closest_expiry_ticker = None

    signals: List[Signal] = []
    now = time.time()
    for market in tradeable:
        if not market.ticker.startswith("KXBTC"):
            continue
        sig = self._evaluate_market(
            market, price, momentum_pct, now,
            is_closest_expiry=(market.ticker == closest_expiry_ticker),
        )
        if sig is not None:
            signals.append(sig)
    signals.sort(key=lambda s: s.divergence, reverse=True)
    return signals
```

And update `_evaluate_market` signature to accept `is_closest_expiry: bool = False`.

### 4. Archive existing shadow_signals.csv

Move the current file to `data/shadow_signals_v1.csv` to preserve the 208 settled rows. The bot will create a fresh `shadow_signals.csv` with the new schema on next start.

### 5. Update scripts/analyze_shadow.py

Add the new dimensions to the bucket analyses:
- Add a `BY BRACKET DEPTH` section (-50 to -25, -25 to 0, 0 to 25, 25 to 50+ in dollars)
- Add a `BY MOMENTUM BUCKET` section (UP / FLAT / DOWN)
- Add a `BY VARIANT` section showing edge per filter variant (current / tight_ask / straddle_only / straddle_lowvol) — only counts rows where that variant passed, then reports n / win rate / edge / would_have_pnl total

Specifically the variant section:

```python
print("  BY FILTER VARIANT (forward-test results)")
for variant in ["current", "tight_ask", "straddle_only", "straddle_lowvol"]:
    passed_col = f"passed_{variant}"
    passed_rows = [r for r in rows_all if r.get(passed_col, "").upper() == "TRUE"]
    if len(passed_rows) < MIN_BUCKET_N:
        print(f"  {variant:<20}  (n={len(passed_rows)} — too small)")
        continue
    n = len(passed_rows)
    wins = sum(1 for r in passed_rows if r["would_have_won"])
    avg_entry = sum(r["simulated_entry"] for r in passed_rows) / n * 100
    wr = wins / n * 100
    edge = wr - avg_entry
    total_pnl = sum(float(r.get("would_have_pnl", 0) or 0) for r in passed_rows)
    print(f"  {variant:<20}  {wins}/{n} ({wr:.1f}%)  avg_ask={avg_entry:.1f}%  edge={edge:+.1f}pp  pnl=${total_pnl:+.2f}")
```

(Backward compat: if the row doesn't have the new variant columns — i.e., it's from the v1 file — the old analyzer logic should still work. Just skip variant section for v1 data.)

Update the `parse_row()` function to also extract the new fields. Use `.get(key, "")` defaults so old v1 rows don't crash.

### 6. Update CATCHUP.md

Append a new section at the bottom documenting that v2 has shipped, list the variants, list the new dimensions, and re-state the decision rule for variant evaluation:

```markdown
## May 11 — v2 shadow logger shipped

P1 (coverage fix), P2 (dimensions), P4 (multi-variant testing) shipped together.
P3 (lower threshold to 1pp) intentionally skipped to avoid Kalshi API rate-limit
complications.

### New dimensions captured per shadow row

- bracket_depth: signed $ distance to nearest bracket edge
- spread_pp: ask-bid in percentage points
- momentum_bucket: UP/FLAT/DOWN
- hour_of_day_utc, day_of_week
- is_closest_expiry: True for nearest-to-expiry tradeable bracket

### Four filter variants forward-tested

| Variant            | Differs from current by                         |
|--------------------|-------------------------------------------------|
| current            | (baseline — matches live filter)                |
| tight_ask          | min_ask 0.35 instead of 0.25                    |
| straddle_only      | requires STRADDLE position (cuts BELOW)         |
| straddle_lowvol    | requires STRADDLE AND vol_15m < 2.5%            |

Variants share the same divergence threshold (6%), TTE cap (15m), HIGH_VOL
skip, and ABOVE skip. They diverge only on min_ask and STRADDLE/LOW vol gates.

### Decision rule for variant evaluation

At n>=30 settled signals for a given variant:
- If variant edge > current variant edge by >= 5pp on equal sample size:
  candidate to replace live filter (still requires n>=40 on the variant first)
- If variant edge significantly worse (>= 3pp lower): drop the variant
- Otherwise: keep collecting

DO NOT switch the live filter to a variant until that variant has hit n>=40
shadow settlements AND its edge holds in the same regime as the current
filter's validation period.

### Files updated

- engine/arbitrage.py (SHADOW_VARIANTS, _evaluate_variant, is_closest_expiry plumbing)
- engine/shadow_logger.py (new schema, derived dimensions)
- scripts/analyze_shadow.py (new bucket sections, backward-compat for v1 file)
- data/shadow_signals_v1.csv (archived from old format)
- data/shadow_signals.csv (created fresh with new schema on first run)
```

## Files to NOT touch
- engine/simulator.py
- engine/live_trader.py
- feeds/binance.py
- feeds/kalshi.py
- main.py (no changes needed — wiring is unchanged)
- ui/dashboard.py
- .env
- kalshi-key.txt
- data/risk_state.json
- data/seen_settlements.json
- data/trades.csv (must NOT be reset — the 41 trades are valuable)

Only `engine/arbitrage.py`, `engine/shadow_logger.py`, `scripts/analyze_shadow.py`, and `CATCHUP.md` should be modified. `data/shadow_signals.csv` gets renamed (archived); a fresh one will be created on bot start.

## Sanity checks

1. Confirm `LIVE_TRADING=false` unchanged
2. Confirm `BOUNDARY_FLIP_ENABLED=false` unchanged
3. Show me the diff of `engine/arbitrage.py` (SHADOW_VARIANTS + _evaluate_variant + bracket_position computation + variant_results passing + is_closest_expiry plumbing)
4. Show me the diff of `engine/shadow_logger.py` (new schema fields, derived dimensions, expanded record signature, _write_row updates)
5. Show me the diff of `scripts/analyze_shadow.py` (new bucket sections + variant analysis + backward compat)
6. Confirm `data/shadow_signals.csv` was renamed to `data/shadow_signals_v1.csv`
7. Run `python -c "from engine.arbitrage import SHADOW_VARIANTS, LOW_VOL_THRESHOLD; print(SHADOW_VARIANTS)"` to verify imports cleanly
8. Run `python scripts/analyze_shadow.py data/shadow_signals_v1.csv` and confirm the old data still analyzes correctly (variant section will say "no variant columns" or similar — that's expected for v1 data)
9. Do NOT start the bot — I will start it after reviewing

After all sanity checks pass, paste the diffs and I'll verify before launch.
