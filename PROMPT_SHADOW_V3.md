# Prompt: Add two new shadow variants (in-place schema migration)

Stop the bot first. This is a small additive change — no live filter modifications, just two new shadow variant booleans added to the existing CSV.

---

Working in `C:\Users\Bread\Documents\Code\apps\trade_bot`. The bot is stopped. `LIVE_TRADING=false`, `BOUNDARY_FLIP_ENABLED=false`. Do NOT start the bot.

Goal: Add two new shadow filter variants for forward-testing without changing the live filter. Preserve the existing 826 settled rows in `data/shadow_signals.csv` — do NOT archive or recreate the file. Old rows will have empty values in the two new columns; analyzer handles this via `.get()` defaults.

Live trades.csv at n=174 shows the ASK 25-40% bucket is the dominant loser (27/92 = 29.3% win rate). Both new variants test what happens when that bucket is cut.

## The two new variants

**`current_plus_ask40`**: same as `current` but `min_ask` raised from 0.25 to 0.40. Tests "what if we just cut the losing ask bucket from the current filter."

**`current_optimal`**: combines STRADDLE-only AND `min_ask >= 0.40`. Tests "what if we apply both insights from live data — cut BELOW position AND cut low-ask trades."

## Implementation

### 1. engine/arbitrage.py

Add two new entries to the `SHADOW_VARIANTS` dict. Keep all existing variants unchanged:

```python
SHADOW_VARIANTS = {
    "current":            {"skip_high_vol": True,  "skip_above": True,  "min_ask": 0.25, "straddle_only": False, "low_vol_only": False},
    "tight_ask":          {"skip_high_vol": True,  "skip_above": True,  "min_ask": 0.35, "straddle_only": False, "low_vol_only": False},
    "straddle_only":      {"skip_high_vol": True,  "skip_above": True,  "min_ask": 0.25, "straddle_only": True,  "low_vol_only": False},
    "straddle_lowvol":    {"skip_high_vol": True,  "skip_above": True,  "min_ask": 0.25, "straddle_only": True,  "low_vol_only": True},
    # NEW variants:
    "current_plus_ask40": {"skip_high_vol": True,  "skip_above": True,  "min_ask": 0.40, "straddle_only": False, "low_vol_only": False},
    "current_optimal":    {"skip_high_vol": True,  "skip_above": True,  "min_ask": 0.40, "straddle_only": True,  "low_vol_only": False},
}
```

No changes needed to `_evaluate_variant` — it already handles the cuts generically via the dict.

### 2. engine/shadow_logger.py — IN-PLACE schema migration

Add two new boolean fields to `_PendingShadow` dataclass:

```python
passed_current_plus_ask40: bool
passed_current_optimal: bool
```

Add the two new columns to `CSV_FIELDS`, after `passed_straddle_lowvol`:

```python
"passed_current", "passed_tight_ask",
"passed_straddle_only", "passed_straddle_lowvol",
"passed_current_plus_ask40", "passed_current_optimal",  # NEW
```

In `_write_row`, write the two new booleans as "TRUE"/"FALSE" strings.

**IMPORTANT — handle the in-place schema migration carefully:**

When the bot starts, `_ensure_csvs()` should check if `data/shadow_signals.csv` exists AND has the OLD header (missing the two new columns). If so, **rewrite the file's header line to include the two new columns**, leaving existing data rows unchanged. Old rows will have fewer fields than the new header — that's fine, csv.DictReader handles missing fields by returning empty string defaults.

Pseudocode for the migration logic in `_ensure_csvs()`:

```python
def _ensure_csvs(self):
    path = self.log_file
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists() or path.stat().st_size == 0:
        # Brand new file — write full header
        with path.open("w", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(CSV_FIELDS)
        return

    # File exists — check if header needs migration
    with path.open("r", newline="") as f:
        first_line = f.readline().strip()
    existing_header = first_line.split(",")
    if existing_header == CSV_FIELDS:
        return  # already up to date

    # Migration needed: rewrite header in place, preserve data rows
    if set(CSV_FIELDS) > set(existing_header):
        # Read all existing rows
        with path.open("r", newline="") as f:
            reader = csv.DictReader(f)
            old_rows = list(reader)
        # Rewrite with new header
        with path.open("w", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=CSV_FIELDS)
            writer.writeheader()
            for row in old_rows:
                # Fill missing new columns with empty string
                for col in CSV_FIELDS:
                    row.setdefault(col, "")
                writer.writerow(row)
        log.info("shadow_signals.csv: migrated schema (added %d new columns)",
                 len(CSV_FIELDS) - len(existing_header))
    else:
        log.warning("shadow_signals.csv has unexpected schema; not migrating")
```

This preserves all 826 settled rows and just adds the two new columns with empty values for old rows.

In `record()`, the `variant_results` dict already passes all variants through dynamically — no signature change needed if it's a dict. Just make sure the two new keys land in the dataclass fields. Verify by re-reading the assignment from `variant_results` to dataclass.

### 3. scripts/analyze_shadow.py

In the `BY FILTER VARIANT` section, add the two new variants to the iteration list:

```python
for variant in ["current", "tight_ask", "straddle_only", "straddle_lowvol",
                "current_plus_ask40", "current_optimal"]:
    ...
```

Existing logic with `.get(passed_col, "")` defaults handles backward compatibility — old rows where the column is empty string get filtered out of "passed" counts naturally because empty != "TRUE". So `current_plus_ask40` and `current_optimal` will only count NEW rows that have actual variant data.

For the variant section, also add a note when sample is small explaining why (e.g., "newly added variant — sample reflects only post-migration data").

### 4. Update CATCHUP.md

Append a section explaining the two new variants:

```markdown
## May 16+ — added current_plus_ask40 and current_optimal shadow variants

### Rationale

Live trades.csv at n=174 showed ASK 25-40% bucket as the dominant loser
(27/92 = 29.3% win rate, vs 73.2% win rate for ASK >= 40%). The existing
tight_ask variant (min_ask=0.35) only cuts part of this bucket. Want to
test more aggressive ask cuts.

### Two new variants

- `current_plus_ask40`: current filter + min_ask raised to 0.40.
  Tests: does cutting the full losing ask bucket from current improve edge?
- `current_optimal`: STRADDLE + min_ask=0.40.
  Tests: does combining the strongest live-data signals (STRADDLE position +
  high ask) produce the best edge ceiling?

### In-place schema migration

shadow_signals.csv was NOT archived. The existing 826 settled rows are
preserved with the original 4 variants intact. Two new columns were added
in-place; old rows have empty values in those columns. The analyzer handles
this via .get() defaults — old rows don't count toward the new variants'
samples, only newly-recorded rows do.

This means:
- current/tight_ask/straddle_only/straddle_lowvol keep their accumulated samples
- current_plus_ask40 and current_optimal start at n=0 and grow forward

### Decision rule unchanged

Same 5pp gap requirement at n>=40 for any variant to qualify as a swap
candidate. The two new variants get the same forward-test discipline.

### What this is NOT

This is NOT a change to the live filter. Live trades continue on the same
filter (current). The two new variants run in shadow only.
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

Only `engine/arbitrage.py`, `engine/shadow_logger.py`, `scripts/analyze_shadow.py`, and `CATCHUP.md` should be modified. `data/shadow_signals.csv` should be modified in-place (header rewritten, data preserved) — do NOT rename or recreate it.

## Sanity checks

1. Confirm `LIVE_TRADING=false` unchanged
2. Show the diff of `engine/arbitrage.py` (SHADOW_VARIANTS dict only)
3. Show the diff of `engine/shadow_logger.py` (new fields, new CSV columns, _write_row updates, _ensure_csvs migration logic)
4. Show the diff of `scripts/analyze_shadow.py` (variant list extension)
5. Confirm `data/shadow_signals.csv` was modified IN PLACE — line count should still be 827 (826 data + 1 header), but the header line should now have 32 columns including the two new ones
6. Run `python -c "from engine.arbitrage import SHADOW_VARIANTS; print(list(SHADOW_VARIANTS.keys()))"` and confirm 6 variants
7. Run `python scripts/analyze_shadow.py data/shadow_signals.csv` and confirm:
   - Existing variants (current, tight_ask, straddle_only, straddle_lowvol) still show their accumulated samples
   - New variants (current_plus_ask40, current_optimal) show n=0 or "too small" since no new rows yet
8. Do NOT start the bot — I will start it after reviewing
