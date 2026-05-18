# Scripts — Data Analysis & Diagnostics

Reference for the analyzer, replay, and diagnostic scripts in this directory.
Read CATCHUP.md and CLAUDE.md first for project context; this file just
documents how to use each script.

All commands assume you're running from the project root
(`C:\Users\Bread\Documents\Code\apps\trade_bot`).

---

## Daily / Weekly Check-ins

### Quick variant status

```cmd
python scripts/variant_status.py data/shadow_signals.csv
```

Sorted table of all 8 shadow variants showing n, win rate, edge, gap vs
`current` baseline, and a status flag (NEED DATA / MARGINAL / PROMISING /
SWAP CANDIDATE / DROP).

Use this for fast daily check-ins. Replaces scrolling through the full
`analyze_shadow` output when you just want to see which variants are
worth watching.

### Append trajectory snapshot

```cmd
python scripts/edge_history.py data/shadow_signals.csv
```

Appends one timestamped row to `data/edge_history.csv` with current
variant edges and sample sizes. Prints the last 5 snapshots as a small
trajectory table.

Run this once per check-in (daily or every few days) to build a history
of how variant edges evolve over time. Lets you see if a variant is
climbing, stable, or regressing without trying to remember numbers from
previous readings.

### Live paper performance

```cmd
python scripts/analyze_segment.py data/trades.csv
```

Full breakdown of the live (paper) trade log: win rate vs breakeven,
P&L net of fees, plus bucket analysis (TTE, ask, bracket position,
vol tercile, signals by hour). This is the source of truth for whether
the current live filter is producing edge.

### Full shadow report

```cmd
python scripts/analyze_shadow.py data/shadow_signals.csv
```

Comprehensive shadow analysis with all pre-committed buckets (vol,
position, ask, TTE, divergence, bracket depth, momentum) and the
`BY FILTER VARIANT` section showing each of the 8 variants. Use this
when `variant_status.py` flags something interesting and you want the
broader context.

You can also run this against the archived v1 file:

```cmd
python scripts/analyze_shadow.py data/shadow_signals_v1.csv
```

The v1 archive has 344 settled rows and is useful for pre-committed
bucket analyses, but v2-only sections (variant flags, bracket depth,
momentum) will show empty or too-small samples.

---

## When Something Looks Wrong

### Check Kalshi market state (live)

```cmd
python scripts/check_hourly.py
```

Current snapshot: how many hourly, daily, and weekly KXBTC contracts
are live right now, what widths, what close times. Run this if the
bot reports unexpectedly few or many markets.

```cmd
python scripts/check_history.py
```

Last 72h of settled KXBTC contracts with their actual widths. Use this
to verify hourly is still $100-wide (the May 9 BRACKET_MODE rabbit hole
came from misreading Kalshi's UI; this script is the ground truth).

### Read-only Kalshi connection check

```cmd
python scripts/test_connection.py
```

Authenticates with the live Kalshi API and reads your balance.
Read-only — does NOT place any orders. Use this before considering
going live, or to verify the RSA key is still valid.

### Live API inspector

```cmd
python scripts/kalshi_debug.py --query KXBTC
```

Live API exploration tool. Useful for ad-hoc questions like "what does
this market look like right now". Note: only paginates 3 pages by
default and may miss contracts beyond the first 300 — the bot's
discovery uses 10 pages and finds more.

---

## Replay & Backtest

### Backtest grid search

```cmd
python scripts/backtest.py data/trades.csv
```

Grid search over strategy parameters (threshold, min_ask, etc.) on an
archived trade log. Results are descriptive of that segment, not
predictive. Useful for understanding parameter sensitivity but be
skeptical of any single backtest result — sample sizes are small and
multiple-comparison risk is real.

### Re-implied probability on archived data

```cmd
python scripts/recompute_implied.py data/trades.csv
```

Recomputes the implied probability column for each trade using the
current model code. Useful for checking how recent model changes (like
the May 8 calibrated-vol fix) would have affected old data.

### Replay calibrated vol model

```cmd
python scripts/replay_calibrated_vol.py
```

Runs the May 8 calibrated-vol math against archived pre-May-8 trades to
show how many signals the new model would have killed vs kept. Use this
when reviewing whether the calibrated-vol fix was the right call.

### Boundary-flip isolation (legacy)

```cmd
python scripts/analyze_boundary_flip.py
python scripts/replay_boundary_check.py
```

Both relate to the old 20% boundary-flip mechanism in the simulator,
removed May 8 when real Kalshi settlements replaced it. These scripts
only make sense on archived `*_pre_real_settlements.csv` data. Don't
use them on current data — flips no longer fire.

### Breakeven required-WR table

```cmd
python scripts/breakeven_table.py
```

Prints a table of required win rate vs entry price (ask), accounting
for Kalshi's 7% fee on winnings. Useful for sanity-checking whether
a given bucket's win rate beats the actual breakeven (which is higher
than the bare ask due to fees).

---

## Calibration & Direction

### Realized vs model vol calibration

```cmd
python scripts/sigma_calibration.py
```

Empirical 15-min hit rate vs the model's predicted hit rate, bucketed
by realized vol. Diagnostic for whether the volatility input to the
implied-prob model is well-calibrated. Last run (May 6) showed empirical
35.4% vs model 10.5%, which led to the May 8 calibrated-vol fix.

### YES vs NO direction check

```cmd
python scripts/direction_analysis.py
```

Compares the `simulated_pnl` column (YES direction) to the
`shadow_no_pnl` column (NO direction) on the same trades. Validates
the strategy is on the right side of the trade. Currently YES is
correct — spread strongly favors it.

### Estimate v2 filter funnel

```cmd
python scripts/estimate_v2_filter.py
```

Retrospective filter funnel on shadow data: shows how many signals
each filter rule would have kept vs cut. Useful for understanding the
attrition rate when stacking filters (STRADDLE + ASK>=40 + LOW vol).

---

## Typical Workflows

### "I'm checking in for the first time in a few days"

```cmd
python scripts/edge_history.py data/shadow_signals.csv
python scripts/variant_status.py data/shadow_signals.csv
python scripts/analyze_segment.py data/trades.csv
```

Three commands. Two minutes. You'll know exactly where the strategy
stands.

### "Something looks off — bot isn't trading"

```cmd
python scripts/check_hourly.py
type data\bot.log | tail -50
```

(Or `tail -50 data/bot.log` in Git Bash.) First confirms there ARE
hourly markets to trade. Second confirms the bot is alive and what
it's seeing. If both look fine and BTC is in a tight range, the bot
is correctly doing nothing.

### "I want to think about going live"

```cmd
python scripts/test_connection.py
python scripts/analyze_segment.py data/trades.csv
python scripts/variant_status.py data/shadow_signals.csv
python scripts/breakeven_table.py
```

API works. Live edge is real. Variants confirm or challenge current.
Breakeven table reminds you what win rate is actually required after
fees. Then re-read the "Before going live" checklist in CLAUDE.md.

### "I'm investigating a specific hypothesis"

Use `analyze_shadow.py` for the v2 schema buckets, `analyze_segment.py`
for live data buckets. **Don't add new bucket combinations to your
analysis without first writing them into CATCHUP.md** under the
pre-committed list. Retrospective bucket mining is how spurious edges
get manufactured.

---

## What NOT to Do

- **Do NOT** modify `trades.csv`, `shadow_signals.csv`,
  `live_trades.csv`, `risk_state.json`, or `seen_settlements.json`
  manually. They're managed by the bot. Manual edits cause accounting
  drift and data corruption.
- **Do NOT** delete `data/edge_history.csv` rows. Append-only.
  Trajectory loses meaning if history gets pruned.
- **Do NOT** run `analyze_boundary_flip.py` or `replay_boundary_check.py`
  on current data. They're for archived `*_pre_real_settlements.csv`
  files only.
- **Do NOT** trust `kalshi_debug.py` for full market discovery — it
  only paginates 3 pages. Use `check_hourly.py` or the bot's own logs.
- **Do NOT** data-mine new bucket combinations without first adding
  them to CATCHUP.md's pre-committed analysis list. See CLAUDE.md.

---

## Pre-Committed Analyses

The current pre-committed list is in CATCHUP.md (search for "pre-committed
analyses" in the May 9 update and the May 11 update — the v2 list
supersedes the v1 list). Stick to those slices when looking at shadow
data. Anything beyond that list is hypothesis-generating, not validating,
and needs fresh data before any action.
