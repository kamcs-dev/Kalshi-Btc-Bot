"""Kalshi paper trader dashboard.

No Rich Live or Layout — uses cursor-home + fixed-line console.print() each
tick. The render() method always prints exactly the same number of lines so
overwriting the previous frame never leaves residue.
"""
from __future__ import annotations

import sys
import time
from typing import Optional

from rich.console import Console
from rich.text import Text

from engine.arbitrage import ArbitrageEngine, bracket_implied_prob
from engine.simulator import Simulator
from feeds.binance import BinancePriceFeed
from feeds.kalshi import KalshiFeed

_SEP_BLUE    = Text("─" * 72, style="blue")
_SEP_CYAN    = Text("─" * 72, style="cyan")
_SEP_MAGENTA = Text("─" * 72, style="magenta")


class Dashboard:
    MAX_MARKET_ROWS = 10
    MAX_SIGNAL_ROWS = 5

    def __init__(
        self,
        binance: BinancePriceFeed,
        kalshi: KalshiFeed,
        simulator: Simulator,
        engine: ArbitrageEngine,
        threshold: float,
        window_seconds: int,
        starting_balance: float = 100.0,
    ):
        self.binance = binance
        self.kalshi = kalshi
        self.simulator = simulator
        self.engine = engine
        self.threshold = threshold
        self.window_seconds = window_seconds
        self.starting_balance = starting_balance
        self.started_at = time.time()

    def render(self, console: Console) -> None:
        # ── header (3 lines) ──────────────────────────────────────────
        console.print(_SEP_BLUE)
        console.print(Text.assemble(
            ("  Kalshi BTC Paper Trader", "bold white"),
            (f"   threshold={self.threshold:.0%}  window={self.window_seconds}s", "dim"),
        ))
        console.print(_SEP_BLUE)

        # ── spot (3 lines) ────────────────────────────────────────────
        price = self.binance.current_price
        momentum_pct, _ = self.binance.momentum()
        price_str = f"${price:,.2f}" if price is not None else "--"
        mom_str = f"{momentum_pct * 100:+.3f}%" if momentum_pct is not None else "--"
        if momentum_pct is None:
            arrow, arrow_style = "*", "dim"
        elif momentum_pct > 0.0005:
            arrow, arrow_style = "^", "bold green"
        elif momentum_pct < -0.0005:
            arrow, arrow_style = "v", "bold red"
        else:
            arrow, arrow_style = "->", "yellow"
        ws_state = "live" if self.binance.connected else "reconnecting..."
        ws_style = "green" if self.binance.connected else "red"

        console.print(Text.assemble(
            ("  BTC/USDT  ", "dim"),
            (price_str, "bold yellow"),
            (f"   {self.binance.source} WS: ", "dim"),
            (ws_state, ws_style),
        ))
        console.print(Text.assemble(
            (f"  {self.window_seconds}s momentum  ", "dim"),
            (mom_str, "white"),
            ("  " + arrow, arrow_style),
        ))
        next_secs = min(
            (s for m in self.kalshi.active_markets
             if (s := m.seconds_to_expiry) is not None and s > 0),
            default=None,
        )
        if next_secs is not None:
            mins = int(next_secs // 60)
            secs = int(next_secs % 60)
            expiry_style = "bold red" if mins < 5 else ("yellow" if mins < 15 else "white")
            expiry_str = f"{mins}m {secs:02d}s"
        else:
            expiry_style, expiry_str = "dim", "--"
        console.print(Text.assemble(
            ("  Next expiry  ", "dim"),
            (expiry_str, expiry_style),
        ))

        # ── debug: nearest ATM brackets with filter analysis ──────────
        console.print(_SEP_CYAN)
        debug_rows = self.engine.nearest_brackets_debug(n=3)
        if debug_rows:
            console.print(Text.assemble(
                ("  ATM BRACKET ANALYSIS", "bold cyan"),
                ("  (why signals are/aren't firing)", "dim"),
            ))
            for d in debug_rows:
                atm_marker = "*" if (price is not None and d["floor"] <= price < d["ceiling"]) else " "
                mkt_s   = f"{d['market_odds'] * 100:.1f}%" if d["market_odds"] is not None else "  --"
                impl_s  = f"{d['implied'] * 100:.1f}%"     if d["implied"]      is not None else "  --"
                div_s   = f"{d['divergence'] * 100:+.1f}%" if d["divergence"]   is not None else "   --"
                reason  = d["filter_reason"]
                reason_style = "green" if reason == "SIGNAL" else ("yellow" if reason.startswith("DIV") else "red")
                line = Text()
                line.append(f" {atm_marker}", style="bold yellow")
                line.append(f"${d['floor']:,.0f}-${d['ceiling']:,.0f}  ", style="white")
                line.append(f"mkt={mkt_s}  ", style="cyan")
                line.append(f"impl={impl_s}  ", style="magenta")
                line.append(f"div={div_s}  ", style="dim")
                line.append(f"[{reason}]", style=reason_style)
                console.print(line)
        else:
            console.print(Text("  ATM BRACKET ANALYSIS  (no active markets yet)", style="dim"))
            console.print("")
            console.print("")
        console.print(_SEP_CYAN)

        # ── markets: bell-curve layout centered on peak bracket ──────
        # Only KXBTC markets: implied-prob model and ● marker both use BTC spot.
        btc_markets = [m for m in self.kalshi.active_markets if m.ticker.startswith("KXBTC")]
        # One entry per floor strike: when multiple expiry dates share a price
        # range, keep only the nearest-expiry contract (most actionable).
        _seen_floors: set[float] = set()
        markets = []
        for _m in sorted(btc_markets, key=lambda m: m.seconds_to_expiry or float("inf")):
            if _m.strike not in _seen_floors:
                _seen_floors.add(_m.strike)
                markets.append(_m)

        btc_hdr = f"BTC ${price:,.0f}" if price is not None else "BTC --"
        console.print(Text.assemble(
            ("  KALSHI BRACKET MARKETS", "bold cyan"),
            (f"  ({len(markets)} KXBTC  {btc_hdr}  peak-centered)", "dim"),
        ))
        console.print(Text.assemble(
            ("  MK", "bold"),
            ("  %-20s" % "Range", "bold"),
            (" D", "bold"),
            ("  %-8s" % "Bar", "bold"),
            ("%7s" % "Mkt", "bold"),
            ("%7s" % "Impl", "bold"),
            ("%8s" % "Div", "bold"),
        ))

        # Peak = KXBTC bracket with highest yes_bid (crowd's most-likely bracket).
        peak = max(
            (m for m in markets if m.yes_bid is not None),
            key=lambda m: m.yes_bid,  # type: ignore[return-value]
            default=None,
        )

        # Descending by floor so higher-priced brackets sit at the top.
        sorted_mkts = sorted(markets, key=lambda m: m.strike, reverse=True)

        if peak is not None:
            try:
                peak_idx = next(i for i, m in enumerate(sorted_mkts) if m.ticker == peak.ticker)
            except StopIteration:
                peak_idx = 0
            start = max(0, peak_idx - 4)
            end   = start + self.MAX_MARKET_ROWS
            if end > len(sorted_mkts):
                end   = len(sorted_mkts)
                start = max(0, end - self.MAX_MARKET_ROWS)
            display_markets = sorted_mkts[start:end]
        else:
            display_markets = sorted_mkts[:self.MAX_MARKET_ROWS]

        max_bid = max((m.yes_bid for m in display_markets if m.yes_bid is not None), default=1.0) or 1.0

        if momentum_pct is not None and momentum_pct > 0.0005:
            mom_dir = "up"
        elif momentum_pct is not None and momentum_pct < -0.0005:
            mom_dir = "down"
        else:
            mom_dir = "flat"

        rows = 0
        for m in display_markets:
            implied = bracket_implied_prob(m, price) if price is not None else None
            is_atm  = price is not None and m.strike <= price < m.ceiling
            is_peak = peak is not None and m.ticker == peak.ticker

            if m.midpoint is None or implied is None:
                console.print("")
                rows += 1
                continue

            div       = implied - m.midpoint
            div_style = "green" if div >= self.threshold else ("yellow" if div > 0 else "dim")

            # ● = contains current BTC price;  ★ = highest-bid bracket.
            if is_atm and is_peak:
                marker, marker_style = "●★", "bold yellow"
            elif is_atm:
                marker, marker_style = "● ", "bold yellow"
            elif is_peak:
                marker, marker_style = " ★", "bold cyan"
            else:
                marker, marker_style = "  ", "dim"

            range_str   = f"${m.strike:,.0f}-${m.ceiling:,.0f}"
            range_style = "bold yellow" if is_atm else ("cyan" if is_peak else "white")

            # Directional arrow: ↑ on above-price brackets when BTC rising,
            # ↓ on below-price brackets when BTC falling, → on ATM when flat.
            above_price = price is not None and m.strike >= price
            below_price = price is not None and m.ceiling <= price
            if   mom_dir == "up"   and above_price:
                dir_char, dir_style = "↑", "bold green"
            elif mom_dir == "down" and below_price:
                dir_char, dir_style = "↓", "bold red"
            elif mom_dir == "flat" and is_atm:
                dir_char, dir_style = "→", "yellow"
            else:
                dir_char, dir_style = " ", "dim"

            filled   = round(8 * (m.yes_bid or 0.0) / max_bid)
            bar      = "█" * filled + "░" * (8 - filled)
            bar_style = "bold cyan" if is_peak else "cyan"

            line = Text()
            line.append(f"  {marker}", style=marker_style)
            line.append(f"  {range_str:<20}", style=range_style)
            line.append(f" {dir_char}", style=dir_style)
            line.append(f"  {bar}", style=bar_style)
            line.append(f"{m.midpoint * 100:>6.1f}%", style="cyan")
            line.append(f" {implied * 100:>6.1f}%", style="magenta")
            line.append(f"{div * 100:>+7.1f}%", style=div_style)
            console.print(line)
            rows += 1

        for _ in range(self.MAX_MARKET_ROWS - rows):
            console.print("")

        # ── signals (2 + MAX_SIGNAL_ROWS lines) ───────────────────────
        console.print(_SEP_MAGENTA)
        pnl = self.simulator.cumulative_pnl
        pnl_style = "bold green" if pnl >= 0 else "bold red"
        pending_count = len(self.simulator.pending)
        slip = self.simulator.slippage_events
        console.print(Text.assemble(
            ("  RESOLVED TRADES", "bold magenta"),
            (f"  ({self.simulator.total_resolved} resolved  ", "dim"),
            (f"{pending_count} pending  ", "yellow" if pending_count else "dim"),
            (f"fees=${self.simulator.total_fees:.2f}  ", "dim"),
            (f"{slip} slip  " if slip else "", "yellow"),
            (f"P&L: ", "dim"),
            (f"${pnl:+,.2f}", pnl_style),
            (")", "dim"),
        ))

        sigs = 0
        for trade in list(self.simulator.recent)[::-1][:self.MAX_SIGNAL_ROWS]:
            sig = trade.signal
            ts = time.strftime("%H:%M:%S", time.localtime(sig.timestamp))
            pnl_s = "green" if trade.simulated_pnl >= 0 else "red"
            outcome = "YES" if trade.resolved else "NO "
            outcome_style = "green" if trade.resolved else "red"
            boundary_marker = "~" if trade.boundary else " "
            range_str = f"${sig.floor:,.0f}-${sig.ceiling:,.0f}"
            line = Text()
            line.append(f"  {ts}  ", style="dim")
            line.append(f"{range_str:<22}", style="yellow")
            line.append(f"{outcome}", style=outcome_style)
            line.append(f"{boundary_marker} ", style="yellow" if trade.boundary else "dim")
            line.append(f"btc={trade.resolved_btc_price:,.0f}  ", style="dim")
            line.append(f"ask={trade.simulated_entry * 100:.0f}%  ", style="cyan")
            line.append(f"fees=${trade.fees:.2f}  ", style="dim")
            line.append(f"{trade.simulated_pnl:>+.2f}", style=pnl_s)
            console.print(line)
            sigs += 1
        for _ in range(self.MAX_SIGNAL_ROWS - sigs):
            console.print("")

        # ── footer (3 lines) ──────────────────────────────────────────
        console.print(_SEP_BLUE)
        pending   = list(self.simulator.pending)
        deployed  = sum(pt.trade_size for pt in pending)
        n_open    = len(pending)
        equity    = self.simulator.balance + deployed
        diff      = equity - self.simulator.starting_balance
        pct       = (diff / self.simulator.starting_balance * 100) if self.simulator.starting_balance else 0.0
        bal_color = "green" if diff > 0 else ("red" if diff < 0 else "white")
        deployed_str = f"  (${deployed:,.2f} in {n_open} open)" if n_open else ""
        console.print(Text.assemble(
            ("  Paper Equity: ", "dim"),
            (f"${self.simulator.starting_balance:,.2f}", "white"),
            (" -> ", "dim"),
            (f"${equity:,.2f}", bal_color),
            ("  [", "dim"),
            (f"{diff:+,.2f} | {pct:+.2f}%", bal_color),
            ("]", "dim"),
            (deployed_str, "dim"),
        ))
        uptime = int(time.time() - self.started_at)
        h, rem = divmod(uptime, 3600)
        m_up, s = divmod(rem, 60)
        k_state = "live" if self.kalshi.connected else (self.kalshi.last_error or "connecting...")
        k_style = "green" if self.kalshi.connected else "yellow"
        console.print(Text.assemble(
            ("  uptime ", "dim"),
            (f"{h:02d}:{m_up:02d}:{s:02d}", "bold"),
            ("    kalshi: ", "dim"),
            (k_state, k_style),
            ("    Ctrl-C to quit", "dim"),
        ))


class _EraseLineWriter:
    """Wraps a stream and inserts \\033[K before every newline.

    Rich writes each dashboard line ending with \\n.  Prepending \\033[K
    (erase to end of line) means the old content to the right of the new
    text is cleared per-line rather than requiring a full-screen \\033[J.
    """
    def __init__(self, stream) -> None:
        self._stream = stream

    def write(self, s: str) -> int:
        self._stream.write(s.replace("\n", "\033[K\n"))
        return len(s)

    def flush(self) -> None:
        self._stream.flush()

    def __getattr__(self, name: str):
        return getattr(self._stream, name)


async def run_dashboard(dashboard: Dashboard) -> None:
    import asyncio

    console = Console(file=_EraseLineWriter(sys.stdout), force_terminal=True)
    sys.stdout.write("\033[?25l")   # hide cursor
    sys.stdout.flush()
    try:
        while True:
            sys.stdout.write("\033[H\033[J")   # cursor to home, clear to end of screen
            sys.stdout.flush()
            dashboard.render(console)
            await asyncio.sleep(2.0)
    finally:
        sys.stdout.write("\033[?25h")   # restore cursor
        sys.stdout.flush()
