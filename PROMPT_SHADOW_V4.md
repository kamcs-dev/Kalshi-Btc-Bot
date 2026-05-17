# Prompt: Add max_filter and current_optimal_tte shadow variants

Stop the bot first. Same in-place schema migration pattern as v3.

---

Working in `C:\Users\Bread\Documents\Code\apps\trade_bot`. The bot is stopped. `LIVE_TRADING=false`, `BOUNDARY_FLIP_ENABLED=false`. Do NOT start the bot.

Goal: Add two more shadow filter variants. Preserve all existing rows in `data/shadow_signals.csv` — header gets rewritten in place to add two new columns; old rows get empty values in those columns (analyzer handles via `.get()` defaults).

## The two new variants

**`max_filter`**: STRADDLE + ASK≥40 + LOW vol. Tests whether stacking all three identified cuts adds independent edge, or whether returns are diminishing once you have STRADDLE + ASK≥40.

**`current_optimal_tte`**: STRADDLE + ASK≥40 + TTE ≤ 7 minutes. Tests whether tightening the TTE window from 15min to 7min on top of the best ask+position combo improves edge. Live trades.csv showed TTE 0-3m at 77.3% WR vs TTE 12-15m at 43.9% WR — there's a clear TTE gradient that's currently unused as a filter.

## Implementation

### 1. engine/arbitrage.py

Add two new entries to `SHADOW_VARIANTS`. Keep all existing variants unchanged:

```python
SHADOW_VARIANTS: dict[str, dict] = {
    "current":            {"skip_high_vol": True,  "skip_above": True,  "min_ask": 0.25, "straddle_only": False, "low_vol_only": False, "max_tte_minutes": None},
    "tight_ask":          {"skip_high_vol": True,  "skip_above": True,  "min_ask": 0.35, "straddle_only": False, "low_vol_only": False, "max_tte_minutes": None},
    "straddle_only":      {"skip_high_vol": True,  "skip_above": True,  "min_ask": 0.25, "straddle_only": True,  "low_vol_only": False, "max_tte_minutes": None},
    "straddle_lowvol":    {"skip_high_vol": True,  "skip_above": True,  "min_ask": 0.25, "straddle_only": True,  "low_vol_only": True,  "max_tte_minutes": None},
    "current_plus_ask40": {"skip_high_vol": True,  "skip_above": True,  "min_ask": 0.40, "straddle_only": False, "low_vol_only": False, "max_tte_minutes": None},
    "current_optimal":    {"skip_high_vol": True,  "skip_above": True,  "min_ask": 0.40, "straddle_only": True,  "low_vol_only": False, "max_tte_minutes": None},
    # NEW:
    "max_filter":         {"skip_high_vol": True,  "skip_above": True,  "min_ask": 0.40, "straddle_only": True,  "low_vol_only": True,  "max_tte_minutes": None},
    "current_optimal_tte":{"skip_high_vol": True,  "skip_above": True,  "min_ask": 0.40, "straddle_only": True,  "low_vol_only": False, "max_tte_minutes": 7.0},
}
```

**Backwards-compat note**: existing variants get `"max_tte_minutes": None` (no TTE override beyond the engine's default 15min cap). Only `current_optimal_tte` uses a tighter TTE.

Update `_evaluate_variant` to honor the new `max_tte_minutes` config when set:

```python
def _evaluate_variant(
    cfg: dict,
    *,
    divergence: float,
    threshold: float,
    minutes_to_expiry: Optional[float],
    max_minutes_to_expiry: Optional[float],
    vol_15m: float,
    ask: Optional[float],
    min_entry_price: float,
    max_entry_price: float,
    bracket_position: str,
    debounced: bool,
) -> bool:
    """Return True if this signal would pass the given variant filter configuration."""
    if divergence < threshold:
        return False
    if debounced:
        return False
    # Engine-wide TTE cap (default 15min, set by engine)
    if max_minutes_to_expiry is not None and (
        minutes_to_expiry is None or minutes_to_expiry > max_minutes_to_expiry
    ):
        return False
    # Variant-specific TTE override (tighter cap if set)
    variant_tte_cap = cfg.get("max_tte_minutes")
    if variant_tte_cap is not None and (
        minutes_to_expiry is None or minutes_to_expiry > variant_tte_cap
    ):
        return False
    if ask is not None and ask < min_entry_price:
        return False
    if ask is not None and ask > max_entry_price:
        return False
    if cfg["skip_high_vol"] and vol_15m >= HIGH_VOL_THRESHOLD:
        return False
    if cfg["skip_above"] and bracket_position == "ABOVE":
        return False
    if ask is not None and ask < cfg["min_ask"]:
        return False
    if cfg["straddle_only"] and bracket_position != "STRADDLE":
        return False
    if cfg["low_vol_only"] and vol_15m >= LOW_VOL_THRESHOLD:
        return False
    return True
```

### 2. engine/shadow_logger.py

Add two new boolean fields to `_PendingShadow` dataclass:

```python
passed_max_filter: bool
passed_current_optimal_tte: bool
```

Add the two new columns to `CSV_FIELDS`, after `passed_current_optimal`:

```python
# P4: 6 original + 2 new variant pass/fail booleans (8 total)
"passed_current", "passed_tight_ask", "passed_straddle_only", "passed_straddle_lowvol",
"passed_current_plus_ask40", "passed_current_optimal",
"passed_max_filter", "passed_current_optimal_tte",
```

In `record()`, extract both new variants from `variant_results` with `False` defaults:

```python
vr = variant_results or {}
passed_current               = vr.get("current",               False)
passed_tight_ask             = vr.get("tight_ask",             False)
passed_straddle_only         = vr.get("straddle_only",         False)
passed_straddle_lowvol       = vr.get("straddle_lowvol",       False)
passed_current_plus_ask40    = vr.get("current_plus_ask40",    False)
passed_current_optimal       = vr.get("current_optimal",       False)
passed_max_filter            = vr.get("max_filter",            False)
passed_current_optimal_tte   = vr.get("current_optimal_tte",   False)
```

Add them to the `_PendingShadow` constructor call. In `_write_row`, write the two new booleans as "TRUE"/"FALSE" strings.

The existing `_ensure_csvs` migration logic should automatically handle this — it detects that CSV_FIELDS is a superset of the existing header and rewrites the header in place. Verify this works on the existing 827-line shadow_signals.csv.

### 3. scripts/analyze_shadow.py

In the `BY FILTER VARIANT` section, add the two new variants to the iteration list:

```python
for variant in ["current", "tight_ask", "straddle_only", "straddle_lowvol",
                "current_plus_ask40", "current_optimal",
                "max_filter", "current_optimal_tte"]:
    ...
```

### 4. scripts/retro_new_variants.py (optional but useful)

Update the `VARIANTS` dict at the top to include the two new variants so retrospective analysis on the existing data shows what they would have looked like:

```python
VARIANTS = {
    "current":             (0.25, False, False, None),
    "tight_ask":           (0.35, False, False, None),
    "straddle_only":       (0.25, True,  False, None),
    "straddle_lowvol":     (0.25, True,  True,  None),
    "current_plus_ask40":  (0.40, False, False, None),
    "current_optimal":     (0.40, True,  False, None),
    "max_filter":          (0.40, True,  True,  None),
    "current_optimal_tte": (0.40, True,  False, 7.0),
}
```

Update the tuple unpacking and `passes_variant()` to accept a fourth parameter `max_tte`. If `max_tte is not None`, additionally require `row["tte"] <= max_tte`.

### 5. Update CATCHUP.md

Append:

```markdown
## May 16+ — added max_filter and current_optimal_tte variants

### Rationale

After current_plus_ask40 and current_optimal were added, two unexplored
combinations remained:
1. Stacking all three identified cuts (STRADDLE + ASK>=40 + LOW vol)
2. Adding a TTE filter on top of the best ask+position combo

### Two new variants

- `max_filter`: STRADDLE + ASK>=40 + LOW vol. Tests whether all three cuts add
  independently or returns are diminishing once we have STRADDLE + ASK>=40.
- `current_optimal_tte`: STRADDLE + ASK>=40 + TTE <= 7min. Tests whether tightening
  the TTE window on top of the best ask+position combo improves edge. Live data
  showed strong TTE gradient (77.3% WR at 0-3m vs 43.9% at 12-15m).

### Schema change

In-place migration of shadow_signals.csv adds two new columns (passed_max_filter,
passed_current_optimal_tte). Old rows get empty values; analyzer handles via .get()
defaults. Existing variant samples are preserved.

### TTE plumbing

SHADOW_VARIANTS dict now has a `max_tte_minutes` field on every variant (None for
the original 6, 7.0 for current_optimal_tte). _evaluate_variant honors this override
on top of the engine's default TTE cap.

### Decision rule unchanged

Same 5pp gap requirement at n>=40 for any variant to qualify as a swap candidate.
The two new variants get the same forward-test discipline.
```

## Files to NOT touch

- engine/simulator.py
- engine/live_trader.py
- main.py
- ui/dashboard.py
- feeds/binance.py, feeds/kalshi.py
- .env (LIVE_TRADING=false, do not change)
- data/trades.csv, data/risk_state.json, data/seen_settlements.json
- kalshi-key.txt

Only `engine/arbitrage.py`, `engine/shadow_logger.py`, `scripts/analyze_shadow.py`, `scripts/retro_new_variants.py`, and `CATCHUP.md` should be modified. `data/shadow_signals.csv` modified in place (header rewritten, data preserved).

## Sanity checks

1. Confirm `LIVE_TRADING=false` unchanged
2. Show diff of `engine/arbitrage.py` (SHADOW_VARIANTS dict + _evaluate_variant updates)
3. Show diff of `engine/shadow_logger.py` (new fields, new CSV columns, _write_row updates)
4. Show diff of `scripts/analyze_shadow.py` (variant list extension)
5. Show diff of `scripts/retro_new_variants.py` (added two variants + max_tte param)
6. Confirm `data/shadow_signals.csv` line count unchanged (827 lines), header now has 34 columns
7. Run `python -c "from engine.arbitrage import SHADOW_VARIANTS; print(list(SHADOW_VARIANTS.keys()))"` and confirm 8 variants
8. Run `python scripts/retro_new_variants.py data/shadow_signals.csv` and paste the output (shows retrospective edge for all 8 variants including the two new ones)
9. Do NOT start the bot — I will start it after reviewing
