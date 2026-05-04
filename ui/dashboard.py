"""Kalshi paper trader dashboard — Textual TUI."""
from __future__ import annotations

import asyncio
import time

from rich.text import Text
from textual.app import App, ComposeResult
from textual.widgets import DataTable, Static
from textual.containers import VerticalScroll

from engine.arbitrage import ArbitrageEngine, bracket_implied_prob
from engine.simulator import Simulator
from feeds.binance import BinancePriceFeed
from feeds.kalshi import KalshiFeed


class Dashboard:
    """Data container — keeps main.py interface unchanged."""

    MAX_MARKET_ROWS = 10
    MAX_SIGNAL_ROWS = 10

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


class TraderApp(App):
    CSS = """
    Screen { layout: vertical; background: $surface; }

    #header-bar {
        height: 5;
        background: $panel;
        border: solid $primary;
        padding: 0 2;
    }
    #atm-table {
        height: auto;
        border: solid $accent;
    }
    #markets-title {
        height: 1;
        padding: 0 0;
    }
    #markets-table {
        height: auto;
        border: solid $secondary;
    }
    #trades-title {
        height: 1;
        padding: 0 0;
    }
    #trades-table {
        height: auto;
        border: solid $warning;
    }
    #footer-equity {
        height: 3;
        background: $panel;
        border: solid $primary;
        padding: 0 2;
        text-align: left;
        content-align: left middle;
    }
    #footer-status {
        height: 3;
        background: $panel;
        border: solid $primary;
        padding: 0 2;
        text-align: left;
        content-align: left middle;
    }
    """

    BINDINGS = [("q", "quit", "Quit")]

    def __init__(self, dashboard: Dashboard) -> None:
        super().__init__()
        self._d = dashboard

    def compose(self) -> ComposeResult:
        yield Static("", id="header-bar")
        yield DataTable(id="atm-table", cursor_type="none")
        yield Static("", id="markets-title")
        yield DataTable(id="markets-table", cursor_type="none")
        yield Static("", id="trades-title")
        yield DataTable(id="trades-table", cursor_type="none")
        yield Static("", id="footer-equity", markup=False)
        yield Static("", id="footer-status", markup=False)

    def on_mount(self) -> None:
        self.query_one("#atm-table", DataTable).add_columns(
            "", "Range", "Mkt%", "Impl%", "Div%", "Filter"
        )
        self.query_one("#markets-table", DataTable).add_columns(
            "MK", "Range", "D", "Bar", "Mkt%", "Impl%", "Div%"
        )
        self.query_one("#trades-table", DataTable).add_columns(
            "Time", "Range", "Out", "B", "BTC", "Ask%", "Fees", "P&L"
        )
        self.set_interval(2.0, self.refresh_data)

    async def refresh_data(self) -> None:  # noqa: C901
        d = self._d
        price = d.binance.current_price
        momentum_pct, _ = d.binance.momentum()

        # ── header ────────────────────────────────────────────────────
        price_str = f"${price:,.2f}" if price is not None else "--"
        mom_str   = f"{momentum_pct * 100:+.3f}%" if momentum_pct is not None else "--"
        if momentum_pct is None:
            arrow_m = "[dim]*[/]"
        elif momentum_pct > 0.0005:
            arrow_m = "[bold green]^[/]"
        elif momentum_pct < -0.0005:
            arrow_m = "[bold red]v[/]"
        else:
            arrow_m = "[yellow]->[/]"
        ws_m = "[green]live[/]" if d.binance.connected else "[red]reconnecting...[/]"

        next_secs = min(
            (s for m in d.kalshi.active_markets
             if (s := m.seconds_to_expiry) is not None and s > 0),
            default=None,
        )
        if next_secs is not None:
            mins, secs = divmod(int(next_secs), 60)
            es = f"{mins}m {secs:02d}s"
            expiry_m = (
                f"[bold red]{es}[/]" if mins < 5 else
                f"[yellow]{es}[/]"   if mins < 15 else es
            )
        else:
            expiry_m = "[dim]--[/]"

        self.query_one("#header-bar", Static).update(
            f"[bold white]  Kalshi BTC Paper Trader[/]  "
            f"[dim]threshold={d.threshold:.0%}  window={d.window_seconds}s[/]\n"
            f"  [dim]BTC/USDT[/]  [bold yellow]{price_str}[/]   "
            f"[dim]{d.binance.source} WS:[/] {ws_m}   "
            f"[dim]{d.window_seconds}s momentum[/] {mom_str} {arrow_m}\n"
            f"  [dim]Next expiry[/]  {expiry_m}"
        )

        # ── ATM bracket analysis ──────────────────────────────────────
        atm_tbl = self.query_one("#atm-table", DataTable)
        atm_tbl.clear()
        for dr in d.engine.nearest_brackets_debug(n=3):
            atm_m  = Text("*", style="bold yellow") if (price is not None and dr["floor"] <= price < dr["ceiling"]) else " "
            mkt_s  = f"{dr['market_odds'] * 100:.1f}%" if dr["market_odds"] is not None else "--"
            impl_s = f"{dr['implied'] * 100:.1f}%"     if dr["implied"]      is not None else "--"
            div_s  = f"{dr['divergence'] * 100:+.1f}%" if dr["divergence"]   is not None else "--"
            reason = dr["filter_reason"]
            r_sty  = "green" if reason == "SIGNAL" else ("yellow" if reason.startswith("DIV") else "red")
            atm_tbl.add_row(atm_m, f"${dr['floor']:,.0f}-${dr['ceiling']:,.0f}",
                            mkt_s, impl_s, div_s, Text(reason, style=r_sty))

        # ── bracket markets ───────────────────────────────────────────
        mkts_tbl = self.query_one("#markets-table", DataTable)
        mkts_tbl.clear()

        btc_markets = [m for m in d.kalshi.display_markets if m.ticker.startswith("KXBTC")]
        btc_hdr = f"BTC ${price:,.0f}" if price is not None else "BTC --"
        seen_floors: set[float] = set()
        markets: list = []
        for _m in sorted(btc_markets, key=lambda m: m.seconds_to_expiry or float("inf")):
            if _m.strike not in seen_floors:
                seen_floors.add(_m.strike)
                markets.append(_m)

        self.query_one("#markets-title", Static).update(
            f"  [bold cyan]KALSHI BRACKET MARKETS[/]  "
            f"[dim]({len(markets)} KXBTC  {btc_hdr}  peak-centered)[/]"
        )

        peak = max(
            (m for m in markets if m.yes_bid is not None),
            key=lambda m: m.yes_bid,  # type: ignore[return-value]
            default=None,
        )
        sorted_mkts = sorted(markets, key=lambda m: m.strike, reverse=True)

        if peak is not None:
            try:
                peak_idx = next(i for i, m in enumerate(sorted_mkts) if m.ticker == peak.ticker)
            except StopIteration:
                peak_idx = 0
            start = max(0, peak_idx - 4)
            end   = min(len(sorted_mkts), start + Dashboard.MAX_MARKET_ROWS)
            start = max(0, end - Dashboard.MAX_MARKET_ROWS)
            display_markets = sorted_mkts[start:end]
        else:
            display_markets = sorted_mkts[:Dashboard.MAX_MARKET_ROWS]

        max_bid = max((m.yes_bid for m in display_markets if m.yes_bid is not None), default=1.0) or 1.0

        if momentum_pct is not None and momentum_pct > 0.0005:
            mom_dir = "up"
        elif momentum_pct is not None and momentum_pct < -0.0005:
            mom_dir = "down"
        else:
            mom_dir = "flat"

        for m in display_markets:
            implied = bracket_implied_prob(m, price) if price is not None else None
            is_atm  = price is not None and m.strike <= price < m.ceiling
            is_peak = peak is not None and m.ticker == peak.ticker

            if m.midpoint is None or implied is None:
                mkts_tbl.add_row("", "", "", "", "", "", "")
                continue

            div = implied - m.midpoint

            if is_atm and is_peak:
                marker = Text("●★", style="bold yellow")
            elif is_atm:
                marker = Text("● ", style="bold yellow")
            elif is_peak:
                marker = Text(" ★", style="bold cyan")
            else:
                marker = Text("  ")

            above_price = price is not None and m.strike >= price
            below_price = price is not None and m.ceiling <= price
            if   mom_dir == "up"   and above_price:
                dir_cell = Text("^", style="bold green")
            elif mom_dir == "down" and below_price:
                dir_cell = Text("v", style="bold red")
            elif mom_dir == "flat" and is_atm:
                dir_cell = Text(">", style="yellow")
            else:
                dir_cell = Text(" ")

            filled   = round(8 * (m.yes_bid or 0.0) / max_bid)
            bar_cell = Text("█" * filled + "░" * (8 - filled),
                            style="bold cyan" if is_peak else "cyan")
            div_sty  = "green" if div >= d.threshold else ("yellow" if div > 0 else "dim")
            rng_sty  = "bold yellow" if is_atm else ("cyan" if is_peak else "white")

            mkts_tbl.add_row(
                marker,
                Text(f"${m.strike:,.0f}-${m.ceiling:,.0f}", style=rng_sty),
                dir_cell,
                bar_cell,
                f"{m.midpoint * 100:.1f}%",
                f"{implied * 100:.1f}%",
                Text(f"{div * 100:+.1f}%", style=div_sty),
            )

        # ── resolved trades ───────────────────────────────────────────
        pending_count = len(d.simulator.pending)
        self.query_one("#trades-title", Static).update(
            f"  [bold magenta]RESOLVED TRADES[/]  "
            f"[dim]({d.simulator.total_resolved} resolved"
            + (f"  {pending_count} pending" if pending_count else "")
            + "[/])"
        )
        trades_tbl = self.query_one("#trades-table", DataTable)
        trades_tbl.clear()
        recent = list(d.simulator.recent)[::-1][:Dashboard.MAX_SIGNAL_ROWS]
        if not recent:
            trades_tbl.add_row(
                "--", Text("No resolved trades yet", style="dim"),
                "", "", "", "", "", "",
            )
        for trade in recent:
            sig     = trade.signal
            ts      = time.strftime("%H:%M:%S", time.localtime(sig.timestamp))
            outcome = Text("YES" if trade.resolved else "NO ",
                           style="green" if trade.resolved else "red")
            bnd     = Text("~" if trade.boundary else " ",
                           style="yellow" if trade.boundary else "dim")
            pnl_sty = "green" if trade.simulated_pnl >= 0 else "red"
            trades_tbl.add_row(
                ts,
                f"${sig.floor:,.0f}-${sig.ceiling:,.0f}",
                outcome, bnd,
                f"{trade.resolved_btc_price:,.0f}",
                f"{trade.simulated_entry * 100:.0f}%",
                f"${trade.fees:.2f}",
                Text(f"{trade.simulated_pnl:+.2f}", style=pnl_sty),
            )

        # ── footer ────────────────────────────────────────────────────
        pending  = list(d.simulator.pending)
        deployed = sum(pt.trade_size for pt in pending)
        n_open   = len(pending)
        equity   = d.simulator.balance + deployed
        diff     = equity - d.simulator.starting_balance
        pct      = (diff / d.simulator.starting_balance * 100) if d.simulator.starting_balance else 0.0
        bal_col  = "green" if diff > 0 else ("red" if diff < 0 else "white")
        uptime   = int(time.time() - d.started_at)
        h, rem   = divmod(uptime, 3600)
        m_up, s  = divmod(rem, 60)
        k_state  = "live" if d.kalshi.connected else (d.kalshi.last_error or "connecting...")
        k_sty    = "green" if d.kalshi.connected else "yellow"
        pnl      = d.simulator.cumulative_pnl
        pnl_col  = "green" if pnl >= 0 else "red"

        eq = Text(no_wrap=True, justify="left")
        eq.append("  Paper Equity: ", style="dim")
        eq.append(f"${d.simulator.starting_balance:,.2f} → ")
        eq.append(f"${equity:,.2f}  [{diff:+,.2f} | {pct:+.2f}%]", style=bal_col)
        if n_open:
            eq.append(f"  (${deployed:,.2f} in {n_open} open)", style="dim")
        self.query_one("#footer-equity", Static).update(eq)

        st = Text(no_wrap=True, justify="left")
        st.append("  uptime ", style="dim")
        st.append(f"{h:02d}:{m_up:02d}:{s:02d}")
        st.append("  |  kalshi: ", style="dim")
        st.append(k_state, style=k_sty)
        st.append("  |  fees=", style="dim")
        st.append(f"${d.simulator.total_fees:.2f}")
        st.append("  |  signals: ", style="dim")
        st.append(str(d.simulator.total_signals))
        st.append("  |  P&L: ", style="dim")
        st.append(f"${pnl:+,.2f}", style=pnl_col)
        self.query_one("#footer-status", Static).update(st)


async def run_dashboard(dashboard: Dashboard) -> None:
    app = TraderApp(dashboard)
    await app.run_async()
    # Textual app exited (q or ctrl+c) — cancel sibling tasks for clean shutdown.
    for task in asyncio.all_tasks():
        if task is not asyncio.current_task():
            task.cancel()
