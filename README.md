# Kalshi BTC Bracket Trading Bot

A research project that built, validated, and live-tested an algorithmic
trading strategy for [Kalshi](https://kalshi.com) hourly Bitcoin price-bracket
prediction markets — and reached a clean, well-documented negative result.

The strategy has a real, measurable edge in simulation. That edge does **not**
survive live execution, for a structural reason this project pinned down with
data: **adverse selection on retail limit orders.** This README explains the
strategy, the infrastructure built to test it honestly, and how the conclusion
was reached.

---

## TL;DR

- **Strategy:** buy YES on $100-wide BTC hourly brackets when a volatility-based
  probability model judges them underpriced relative to the market ask.
- **In simulation (shadow / paper):** consistent positive edge, ~+12pp on the
  best filter across hundreds of settled signals.
- **In live trading:** three independent configurations, all net-negative,
  losing ~$24 total over three weeks at $1/trade.
- **Why:** the simulated edge assumes you fill at the quoted ask. On a real
  order book you don't — your limit orders fill mainly when the counterparty is
  right (the losers) and go unfilled when they're wrong (the winners). The edge
  is real; it just belongs to whoever is on the other side of the fill.
- **Outcome:** the experiment answered its question. The strategy as designed is
  not viable live. The result was reached through disciplined, small-stakes
  validation rather than a blow-up.

---

## The strategy

Kalshi lists hourly markets on whether BTC will close inside a given $100 price
bracket (e.g. "$67,300–$67,400"). Each bracket trades as a YES/NO contract that
settles at $1 or $0.

The bot:

1. Streams live BTC prices (Bitstamp WebSocket) and computes 15-minute realized
   volatility.
2. Models the probability that BTC lands in each bracket at expiry using a normal
   distribution centered on the current price, scaled by realized volatility and
   time-to-expiry (scipy).
3. Compares that **model-implied probability** to the **market ask**. When the
   model thinks a bracket is underpriced by more than a divergence threshold,
   it's a candidate trade.
4. Applies a filter (volatility caps, bracket position, ask floor, time-to-expiry)
   and places a YES limit order, sized to a fixed dollar risk.

The thesis: the crowd misprices short-dated brackets, and a disciplined model can
systematically buy the underpriced ones.

---

## What was built to test it honestly

The point of this project was never "make a bot that trades." It was "find out
whether the edge is real, without lying to myself." Most of the engineering went
into making the test trustworthy:

- **Three parallel evaluation tracks.** Every market tick is scored three ways
  simultaneously:
  - **Live** — real orders, real money, the ground truth.
  - **Paper** — a simulator that assumes instant fills at the quoted ask (the
    optimistic baseline).
  - **Shadow** — a logger that scores **twelve** filter variants in parallel
    against real settlements, so new filter ideas can be evaluated on historical
    signal flow *before* risking money.

- **A reconciliation layer.** Live settlements are pulled from Kalshi's API and
  reconciled against an append-only trade ledger, with idempotent recovery that
  survives process restarts, position hydration, and the exchange's settlement-API
  lag. Real money accounting has to be exactly right or the whole experiment is
  worthless.

- **Risk infrastructure.** A daily loss kill-switch, position caps, fixed small
  sizing, and a strict "stop and re-evaluate at N trades" validation protocol —
  enforced even when the in-the-moment temptation was to keep going.

- **A research harness.** Scripts to compute edge by bucket (ask, time-to-expiry,
  hour, regime), compare live vs. paper vs. shadow, and track each filter
  variant's edge trajectory over time.

The trading code is a few hundred lines. The bookkeeping, validation, and
analysis around it are most of the repository — because that's what makes a
negative result *credible* instead of just discouraging.

---

## How the conclusion was reached

The investigation ran over several weeks. The short version:

**1. Simulation looked good.** The best filter showed a persistent ~+12pp edge in
shadow across every rolling time window — stable, not a small-sample fluke.

**2. Live trading lost money — repeatably.** Three configurations were tested with
strict pre-committed stop rules:

| Configuration                         | Live edge | Net result |
|---------------------------------------|-----------|------------|
| Loose filter, no execution buffer     | −5.0pp    | ~−$17      |
| Loose filter, +2¢ bid buffer          | −3.6pp    | ~−$5       |
| Tight filter, +2¢ bid buffer          | −3.8pp    | ~−$1.59    |

Each run was stopped at its checkpoint when the edge came back negative.

**3. The cause was isolated: adverse selection.** Comparing the *same filter* in
shadow vs. live over the *same window*:

- Shadow win rate: **~79%**
- Live win rate: **~55%**
- A ~23-point win-rate gap, equivalent to roughly **−16pp of execution friction.**

This isn't price slippage. The trades that actually *filled* were disproportionately
the ones the market was correct to sell — and the high-confidence winners went
*unfilled*. The unfilled orders, when checked against settlement, won far more often
than the filled ones. The counterparty on a retail exchange only trades with you
when they think you're wrong.

**4. The edge is real but not yours to capture.** Sub-bucket analysis (e.g. by
time-to-expiry) showed apparent live "edges" that vanished in shadow — meaning they
were artifacts of *where adverse selection happened to be weakest in a small sample*,
not durable strategy structure. There was no filter that escaped the problem,
because the problem lives at the order-placement layer, not the signal layer.

**Conclusion:** retail limit orders on Kalshi BTC hourly brackets get adversely
selected, and the model's edge is not large enough to overcome it. The strategy is
not viable as built. Reaching that conclusion cost ~$24 — kept small by the
sizing and stop-rule discipline.

---

## What this project demonstrates

It did not produce a profitable trading bot. It produced something arguably more
useful as an engineering artifact:

- A full async market-data and execution pipeline against a real exchange API
  (RSA-PSS authenticated).
- A rigorous A/B/shadow validation methodology that separates *model edge* from
  *execution reality* — the exact distinction most retail strategies never test.
- Disciplined experimental practice: pre-committed stop rules, small sizing,
  one-variable-at-a-time changes, and the willingness to accept and document a
  negative result rather than rationalize continuing.

The discipline is the point. A strategy that loses $24 and yields a clean,
explained "no" is a better outcome than one that loses $240 chasing a mirage.

---

## Architecture

```
main.py              Async orchestration loop
config.py            Settings loaded from environment (.env)
engine/
  arbitrage.py       Probability model, signal generation, filter variants
  live_trader.py     Real order placement, settlement polling, risk tracking
  simulator.py       Paper-trading simulator (optimistic instant-fill baseline)
  shadow_logger.py   Parallel scoring of all filter variants vs. settlements
ui/
  dashboard.py       Live terminal dashboard (Textual)
scripts/
  analyze_shadow.py             Full shadow-data edge report
  variant_status.py             Filter-variant comparison table
  edge_history.py               Edge trajectory over time
  compare_live_paper.py         Live vs. paper side-by-side
  backfill_live_settlements.py  Reconcile missing settlements from Kalshi API
```

## Tech

Python 3.11+ · asyncio · scipy (probability model) · Textual (terminal UI) ·
Kalshi CLOB API (RSA-PSS auth) · Bitstamp WebSocket (BTC price feed)

## Running it

Configuration (API keys, trade size, filter selection, risk limits) is supplied
via a local `.env` file and an RSA private key — **neither is included in this
repository.** Trade-history and runtime data are likewise excluded.

> ⚠️ This is research code documenting a strategy that **loses money live.** It is
> published as an engineering and methodology artifact, not as something to run
> with real funds. Prediction-market trading carries real financial risk.

---

## Status

**Complete.** The research question — *does this strategy have a live edge that
survives execution?* — has been answered: no, due to adverse selection. The
codebase is preserved as a record of the experiment and its methodology.

One open question is noted for any future continuation: the failure is at the
*execution* layer, so the only plausible path forward would be modeling *when an
order is about to be adversely selected* (from order-book dynamics at placement
time) rather than refining the signal filter. That is a different project with a
different thesis.
