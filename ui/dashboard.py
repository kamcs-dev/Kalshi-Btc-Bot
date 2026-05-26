"""Kalshi paper trader dashboard — Textual TUI."""
from __future__ import annotations

import asyncio
import csv
import re
import time
from pathlib import Path

from rich.text import Text
from textual.app import App, ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import DataTable, Static

from engine.arbitrage import ArbitrageEngine, bracket_implied_prob
from engine.simulator import Simulator, BOUNDARY_FLIP_ENABLED
from feeds.binance import BinancePriceFeed
from feeds.kalshi import KalshiFeed


def _ticker_range(ticker: str) -> str:
    """Extract '$floor-$ceiling' from a KXBTC/KXETH ticker (assumes $100-wide bracket)."""
    m = re.search(r"-[BT]([\d.]+)$", ticker)
    if m:
        try:
            floor = float(m.group(1))
            return f"${floor:,.0f}-${floor+100:,.0f}"
        except ValueError:
            pass
    return ticker[-12:] if len(ticker) > 12 else ticker


def _read_paper_recent(path: Path, n: int = 10) -> list:
    """Read last n settled paper trades from trades.csv as duck-typed objects.

    Returns objects whose attributes match what _render_paper_rows() accesses
    in both compact and full modes. Newest first.
    """
    import types
    if not path.exists():
        return []

    def _fv(raw: str, default):
        try:
            return float(raw) if raw else default
        except (ValueError, TypeError):
            return default

    rows: list = []
    try:
        with path.open(newline="", encoding="utf-8", errors="replace") as f:
            for r in csv.DictReader(f):
                status = r.get("resolved", "")
                if status not in ("YES", "NO", "VOIDED"):
                    continue
                try:
                    sig = types.SimpleNamespace(
                        timestamp=float(r.get("timestamp") or 0),
                        floor=float(r.get("floor") or 0),
                        ceiling=float(r.get("ceiling") or 0),
                    )
                    rows.append(types.SimpleNamespace(
                        signal=sig,
                        simulated_entry=float(r.get("simulated_entry") or 0),
                        resolved=status == "YES",
                        simulated_pnl=float(r.get("simulated_pnl") or 0),
                        voided=status == "VOIDED",
                        resolved_btc_price=_fv(r.get("resolved_btc_price", ""), None),
                        fees=_fv(r.get("fees", ""), 0.0),
                        kalshi_settlement_price=_fv(r.get("kalshi_settlement_price", ""), None),
                        bitstamp_settle_price=_fv(r.get("bitstamp_settle_price", ""), None),
                    ))
                except (ValueError, TypeError):
                    continue
    except OSError:
        pass
    return rows[-n:][::-1]


def _read_live_settled(path: Path) -> list[dict]:
    """Return SETTLED rows from live_trades.csv, newest first.

    Merges price_cents from the matching PLACED row so ask% is available.
    """
    if not path.exists():
        return []
    try:
        placed: dict[str, dict] = {}
        settled: list[dict] = []
        with path.open(newline="", encoding="utf-8", errors="replace") as f:
            for row in csv.DictReader(f):
                evt = row.get("event_type", "")
                if evt == "PLACED":
                    placed[row.get("ticker", "")] = row
                elif evt == "SETTLED":
                    ticker = row.get("ticker", "")
                    merged = dict(row)
                    if ticker in placed:
                        merged["price_cents"] = placed[ticker].get("price_cents", "")
                    settled.append(merged)
        return settled[::-1]
    except OSError:
        return []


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
        live_trader=None,
    ):
        self.binance = binance
        self.kalshi = kalshi
        self.simulator = simulator
        self.engine = engine
        self.threshold = threshold
        self.window_seconds = window_seconds
        self.starting_balance = starting_balance
        self.live_trader = live_trader  # None in paper mode; LiveTrader when LIVE_TRADING=true
        self.started_at = time.time()
        self._last_btc_price = None
        self._last_momentum = None


class TraderApp(App):
    CSS = """
    $background: #1a1b26;
    $surface: #1a1b26;
    $panel: #16161e;
    $foreground: #c0caf5;
    $primary: #7aa2f7;
    $secondary: #7dcfff;
    $accent: #bb9af7;
    $warning: #e0af68;
    $error: #f7768e;
    $success: #9ece6a;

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
    /* live-mode widgets (only rendered when LIVE_TRADING=true) */
    #trades-container {
        height: auto;
    }
    #live-side, #paper-side {
        width: 1fr;
        height: auto;
    }
    #live-trades-title, #paper-trades-title {
        height: 1;
        padding: 0 0;
    }
    #live-trades-table {
        height: auto;
        border: solid $error;
    }
    #paper-trades-table {
        height: auto;
        border: solid $warning;
    }
    #equity-container {
        height: 3;
    }
    #live-footer-equity {
        width: 1fr;
        height: 3;
        background: $panel;
        border: solid $error;
        padding: 0 2;
        text-align: left;
        content-align: left middle;
    }
    #paper-footer-equity {
        width: 1fr;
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
        if self._d.live_trader is not None:
            with Horizontal(id="trades-container"):
                with Vertical(id="live-side"):
                    yield Static("", id="live-trades-title")
                    yield DataTable(id="live-trades-table", cursor_type="none")
                with Vertical(id="paper-side"):
                    yield Static("", id="paper-trades-title")
                    yield DataTable(id="paper-trades-table", cursor_type="none")
            with Horizontal(id="equity-container"):
                yield Static("", id="live-footer-equity", markup=False)
                yield Static("", id="paper-footer-equity", markup=False)
        else:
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
        if self._d.live_trader is not None:
            self.query_one("#live-trades-table", DataTable).add_columns(
                "Time", "Range", "Ask%", "Result", "P&L"
            )
            self.query_one("#paper-trades-table", DataTable).add_columns(
                "Time", "Range", "Ask%", "Result", "P&L"
            )
        else:
            self.query_one("#trades-table", DataTable).add_columns(
                "Time", "Range", "Out", "Δ", "BTC", "Ask%", "Fees", "P&L"
            )
        self.set_interval(2.0, self.refresh_data)

    async def refresh_data(self) -> None:  # noqa: C901
        d = self._d
        price = d.binance.current_price
        momentum_pct, _ = d.binance.momentum()

        if price is not None:
            d._last_btc_price = price
        else:
            price = d._last_btc_price

        if momentum_pct is not None:
            d._last_momentum = momentum_pct
        else:
            momentum_pct = d._last_momentum

        # ── header ────────────────────────────────────────────────────
        if d.binance.current_price is None and d._last_btc_price is not None:
            price_str = f"[#e0af68]${price:,.2f}[/]"   # yellow = stale feed
        elif price is not None:
            price_str = f"${price:,.2f}"
        else:
            price_str = "--"
        mom_str   = f"{momentum_pct * 100:+.3f}%" if momentum_pct is not None else "--"
        if momentum_pct is None:
            arrow_m = "[#565f89]*[/]"
        elif momentum_pct > 0.0005:
            arrow_m = "[bold #9ece6a]^[/]"
        elif momentum_pct < -0.0005:
            arrow_m = "[bold #f7768e]v[/]"
        else:
            arrow_m = "[#e0af68]->[/]"
        ws_m = "[#9ece6a]live[/]" if d.binance.connected else "[#f7768e]reconnecting...[/]"

        next_secs = min(
            (s for m in d.kalshi.active_markets
             if (s := m.seconds_to_expiry) is not None and s > 0),
            default=None,
        )
        if next_secs is not None:
            mins, secs = divmod(int(next_secs), 60)
            es = f"{mins}m {secs:02d}s"
            expiry_m = (
                f"[bold #f7768e]{es}[/]" if mins < 5 else
                f"[#e0af68]{es}[/]"      if mins < 15 else es
            )
        else:
            expiry_m = "[#565f89]--[/]"

        settle_str = (
            "[bold #f7768e]legacy (FLIP MODE)[/]"
            if BOUNDARY_FLIP_ENABLED
            else "[#9ece6a]kalshi[/]"
        )

        lt = d.live_trader
        if lt is not None:
            title_str = "[bold #f7768e]  Kalshi BTC LIVE TRADER[/]"
            bal = lt.current_balance
            eq_str = f"${bal:,.2f}" if bal is not None else "$--.-"
            pnl_today = lt.risk.realized_pnl
            pnl_col = "#9ece6a" if pnl_today >= 0 else "#f7768e"
            live_suffix = (
                f"   [#565f89]|[/]  "
                f"[#565f89]Equity[/] [bold]{eq_str}[/]   "
                f"[#565f89]P&L Today[/] [{pnl_col}]{pnl_today:+.2f}[/]"
            )
        else:
            title_str = "[bold #c0caf5]  Kalshi BTC Paper Trader[/]"
            live_suffix = ""

        self.query_one("#header-bar", Static).update(
            f"{title_str}  "
            f"[#565f89]threshold={d.threshold:.0%}  window={d.window_seconds}s[/]\n"
            f"  [#565f89]BTC/USDT[/]  [bold #e0af68]{price_str}[/]   "
            f"[#565f89]{d.binance.source} WS:[/] {ws_m}   "
            f"[#565f89]{d.window_seconds}s momentum[/] {mom_str} {arrow_m}\n"
            f"  [#565f89]Next expiry[/]  {expiry_m}   "
            f"[#565f89]settle:[/] {settle_str}"
            + live_suffix
        )

        # ── ATM bracket analysis ──────────────────────────────────────
        atm_tbl = self.query_one("#atm-table", DataTable)
        atm_rows = d.engine.nearest_brackets_debug(n=3)
        if atm_rows:
            atm_tbl.clear()
            for dr in atm_rows:
                atm_m  = Text("*", style="bold #e0af68") if (price is not None and dr["floor"] <= price < dr["ceiling"]) else " "
                mkt_s  = f"{dr['market_odds'] * 100:.1f}%" if dr["market_odds"] is not None else "--"
                impl_s = f"{dr['implied'] * 100:.1f}%"     if dr["implied"]      is not None else "--"
                div_s  = f"{dr['divergence'] * 100:+.1f}%" if dr["divergence"]   is not None else "--"
                reason = dr["filter_reason"]
                r_sty  = "#9ece6a" if reason == "SIGNAL" else ("#e0af68" if reason.startswith("DIV") else "#f7768e")
                atm_tbl.add_row(atm_m, f"${dr['floor']:,.0f}-${dr['ceiling']:,.0f}",
                                mkt_s, impl_s, div_s, Text(reason, style=r_sty))

        # ── bracket markets ───────────────────────────────────────────
        mkts_tbl = self.query_one("#markets-table", DataTable)

        btc_markets = [
            m for m in d.kalshi.display_markets
            if m.ticker.startswith("KXBTC")
            and (m.ceiling - m.strike) <= 100.05   # hourly = $100 wide; skip $250/$500 daily/weekly
        ]
        btc_hdr = f"BTC ${price:,.0f}" if price is not None else "BTC --"
        seen_floors: set[float] = set()
        markets: list = []
        for _m in sorted(btc_markets, key=lambda m: m.seconds_to_expiry or float("inf")):
            if _m.strike not in seen_floors:
                seen_floors.add(_m.strike)
                markets.append(_m)

        self.query_one("#markets-title", Static).update(
            f"  [bold #7dcfff]KALSHI BRACKET MARKETS[/]  "
            f"[#565f89]({len(markets)} hourly KXBTC  {btc_hdr}  btc-centered)[/]"
        )

        sorted_mkts = sorted(markets, key=lambda m: m.strike, reverse=True)

        # Center on BTC: find the bracket containing BTC (or nearest by edge distance).
        if price is not None and sorted_mkts:
            def dist(m):
                if m.strike <= price < m.ceiling:
                    return 0.0
                if price < m.strike:
                    return m.strike - price
                return price - m.ceiling
            atm_idx = min(range(len(sorted_mkts)), key=lambda i: dist(sorted_mkts[i]))
            start = max(0, atm_idx - 4)
            end   = min(len(sorted_mkts), start + Dashboard.MAX_MARKET_ROWS)
            start = max(0, end - Dashboard.MAX_MARKET_ROWS)
            display_markets = sorted_mkts[start:end]
        else:
            display_markets = sorted_mkts[:Dashboard.MAX_MARKET_ROWS]

        # Peak is informational only — highest bid among the displayed window.
        peak = max(
            (m for m in display_markets if m.yes_bid is not None),
            key=lambda m: m.yes_bid,  # type: ignore[return-value]
            default=None,
        )

        if display_markets:
            mkts_tbl.clear()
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
                    marker = Text("●★", style="bold #e0af68")
                elif is_atm:
                    marker = Text("● ", style="bold #e0af68")
                elif is_peak:
                    marker = Text(" ★", style="bold #7dcfff")
                else:
                    marker = Text("  ")

                above_price = price is not None and m.strike >= price
                below_price = price is not None and m.ceiling <= price
                if   mom_dir == "up"   and above_price:
                    dir_cell = Text("^", style="bold #9ece6a")
                elif mom_dir == "down" and below_price:
                    dir_cell = Text("v", style="bold #f7768e")
                elif mom_dir == "flat" and is_atm:
                    dir_cell = Text(">", style="#e0af68")
                else:
                    dir_cell = Text(" ")

                filled   = round(8 * (m.yes_bid or 0.0) / max_bid)
                bar_cell = Text("█" * filled + "░" * (8 - filled),
                                style="bold #7dcfff" if is_peak else "#7dcfff")
                div_sty  = "#9ece6a" if div >= d.threshold else ("#e0af68" if div > 0 else "#565f89")
                rng_sty  = "bold #e0af68" if is_atm else ("#7dcfff" if is_peak else "#c0caf5")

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
        if d.live_trader is not None:
            lt = d.live_trader
            live_settled = _read_live_settled(lt._live_log_file)

            # Live trades panel (left)
            n_live_open = len(lt.positions)
            self.query_one("#live-trades-title", Static).update(
                f"  [bold #f7768e]LIVE TRADES[/]  "
                f"[#565f89]({len(live_settled)} settled"
                + (f"  {n_live_open} open" if n_live_open else "")
                + "[/])"
            )
            live_tbl = self.query_one("#live-trades-table", DataTable)
            live_tbl.clear()
            if not live_settled:
                live_tbl.add_row(
                    "--", Text("No live trades yet", style="#565f89"), "", "", ""
                )
            else:
                for row in live_settled[:Dashboard.MAX_SIGNAL_ROWS]:
                    ts_raw = row.get("timestamp", "")
                    try:
                        ts = time.strftime("%H:%M", time.localtime(float(ts_raw)))
                    except (ValueError, TypeError):
                        ts = str(ts_raw)[:5]
                    rng = _ticker_range(row.get("ticker", ""))
                    result_raw = (row.get("result") or "").upper()
                    result_cell = Text(
                        result_raw or "--",
                        style="#9ece6a" if result_raw == "YES" else "#f7768e",
                    )
                    pc_raw = row.get("price_cents", "")
                    try:
                        ask_pct = f"{int(pc_raw)}%"
                    except (ValueError, TypeError):
                        ask_pct = "--"
                    pnl_raw = row.get("pnl_usd", "")
                    try:
                        pnl_val = float(pnl_raw)
                        pnl_cell = Text(
                            f"${pnl_val:+.2f}",
                            style="#9ece6a" if pnl_val >= 0 else "#f7768e",
                        )
                    except (ValueError, TypeError):
                        pnl_cell = Text("--", style="#565f89")
                    live_tbl.add_row(ts, rng, ask_pct, result_cell, pnl_cell)

            # Paper trades panel (right)
            pending_count = len(d.simulator.pending)
            self.query_one("#paper-trades-title", Static).update(
                f"  [bold #bb9af7]PAPER TRADES[/]  "
                f"[#565f89]({d.simulator.total_resolved} resolved"
                + (f"  {pending_count} pending" if pending_count else "")
                + "[/])"
            )
            paper_tbl = self.query_one("#paper-trades-table", DataTable)
            paper_tbl.clear()
            recent = _read_paper_recent(d.simulator.log_file, Dashboard.MAX_SIGNAL_ROWS)
            if not recent:
                paper_tbl.add_row(
                    "--", Text("No resolved trades yet", style="#565f89"),
                    "", "", "",
                )
            self._render_paper_rows(paper_tbl, recent, compact=True)

        else:
            # Paper-only mode — unchanged behavior
            pending_count = len(d.simulator.pending)
            self.query_one("#trades-title", Static).update(
                f"  [bold #bb9af7]RESOLVED TRADES[/]  "
                f"[#565f89]({d.simulator.total_resolved} resolved"
                + (f"  {pending_count} pending" if pending_count else "")
                + "[/])"
            )
            trades_tbl = self.query_one("#trades-table", DataTable)
            trades_tbl.clear()
            recent = _read_paper_recent(d.simulator.log_file, Dashboard.MAX_SIGNAL_ROWS)
            if not recent:
                trades_tbl.add_row(
                    "--", Text("No resolved trades yet", style="#565f89"),
                    "", "", "", "", "", "",
                )
            self._render_paper_rows(trades_tbl, recent)

        # ── footer ────────────────────────────────────────────────────
        uptime  = int(time.time() - d.started_at)
        h, rem  = divmod(uptime, 3600)
        m_up, s = divmod(rem, 60)
        k_state = "live" if d.kalshi.connected else (d.kalshi.last_error or "connecting...")
        k_sty   = "#9ece6a" if d.kalshi.connected else "#e0af68"
        pnl     = d.simulator.cumulative_pnl
        pnl_col = "#9ece6a" if pnl >= 0 else "#f7768e"

        pending  = list(d.simulator.pending)
        deployed = sum(pt.trade_size for pt in pending)
        n_open   = len(pending)
        equity   = d.simulator.balance + deployed
        diff     = equity - d.simulator.starting_balance
        pct      = (diff / d.simulator.starting_balance * 100) if d.simulator.starting_balance else 0.0
        bal_col  = "#9ece6a" if diff > 0 else ("#f7768e" if diff < 0 else "#c0caf5")

        if d.live_trader is not None:
            lt = d.live_trader
            bal = lt.current_balance
            eq_str = f"${bal:,.2f}" if bal is not None else "$--.-"
            pnl_today = lt.risk.realized_pnl
            lt_pnl_col = "#9ece6a" if pnl_today >= 0 else "#f7768e"
            n_live_open = len(lt.positions)
            deployed_live = sum(p.trade_size_usd for p in lt.positions)

            live_eq = Text(no_wrap=True, justify="left")
            live_eq.append("  Live Balance: ", style="#565f89")
            live_eq.append(eq_str)
            live_eq.append("   P&L: ", style="#565f89")
            live_eq.append(f"${pnl_today:+.2f}", style=lt_pnl_col)
            if n_live_open:
                live_eq.append(f"  (${deployed_live:.2f} in {n_live_open} open)", style="#565f89")
            self.query_one("#live-footer-equity", Static).update(live_eq)

            paper_eq = Text(no_wrap=True, justify="left")
            paper_eq.append("  Paper Balance: ", style="#565f89")
            paper_eq.append(f"${equity:,.2f}")
            paper_eq.append("   P&L: ", style="#565f89")
            paper_eq.append(f"${diff:+,.2f}", style=bal_col)
            if n_open:
                paper_eq.append(f"  (${deployed:,.2f} in {n_open} open)", style="#565f89")
            self.query_one("#paper-footer-equity", Static).update(paper_eq)

            st = Text(no_wrap=True, justify="left")
            st.append("  uptime ", style="#565f89")
            st.append(f"{h:02d}:{m_up:02d}:{s:02d}")
            st.append("  |  kalshi: ", style="#565f89")
            st.append(k_state, style=k_sty)
            st.append("  |  signals: ", style="#565f89")
            st.append(str(d.simulator.total_signals))
            st.append("  |  paper P&L: ", style="#565f89")
            st.append(f"${pnl:+,.2f}", style=pnl_col)
            st.append("  |  live P&L: ", style="#565f89")
            st.append(f"${pnl_today:+.2f}", style=lt_pnl_col)
            self.query_one("#footer-status", Static).update(st)

        else:
            eq = Text(no_wrap=True, justify="left")
            eq.append("  Paper Equity: ", style="#565f89")
            eq.append(f"${d.simulator.starting_balance:,.2f} → ")
            eq.append(f"${equity:,.2f}  [{diff:+,.2f} | {pct:+.2f}%]", style=bal_col)
            if n_open:
                eq.append(f"  (${deployed:,.2f} in {n_open} open)", style="#565f89")
            self.query_one("#footer-equity", Static).update(eq)

            st = Text(no_wrap=True, justify="left")
            st.append("  uptime ", style="#565f89")
            st.append(f"{h:02d}:{m_up:02d}:{s:02d}")
            st.append("  |  kalshi: ", style="#565f89")
            st.append(k_state, style=k_sty)
            st.append("  |  fees=", style="#565f89")
            st.append(f"${d.simulator.total_fees:.2f}")
            st.append("  |  signals: ", style="#565f89")
            st.append(str(d.simulator.total_signals))
            st.append("  |  P&L: ", style="#565f89")
            st.append(f"${pnl:+,.2f}", style=pnl_col)
            self.query_one("#footer-status", Static).update(st)

    def _render_paper_rows(self, tbl: DataTable, recent: list, compact: bool = False) -> None:
        """Write paper trade rows into tbl.

        compact=True: 5-column layout for the side-by-side live/paper view.
        compact=False: full 8-column layout for the paper-only full-width view.
        """
        fmt = "%H:%M" if compact else "%H:%M:%S"
        for trade in recent:
            sig = trade.signal
            ts  = time.strftime(fmt, time.localtime(sig.timestamp))
            rng = f"${sig.floor:,.0f}-${sig.ceiling:,.0f}"

            if compact:
                if getattr(trade, "voided", False):
                    tbl.add_row(
                        ts, rng,
                        f"{trade.simulated_entry * 100:.0f}%",
                        Text("VOID", style="#e0af68"),
                        Text("$0.00", style="#565f89"),
                    )
                    continue
                outcome = Text("YES" if trade.resolved else "NO",
                               style="#9ece6a" if trade.resolved else "#f7768e")
                pnl_sty = "#9ece6a" if trade.simulated_pnl >= 0 else "#f7768e"
                tbl.add_row(
                    ts, rng,
                    f"{trade.simulated_entry * 100:.0f}%",
                    outcome,
                    Text(f"${trade.simulated_pnl:+.2f}", style=pnl_sty),
                )
                continue

            # Full 8-column layout (paper-only mode)
            if getattr(trade, "voided", False):
                outcome    = Text("VOID", style="#e0af68")
                delta_cell = Text(" ", style="#565f89")
                btc_col    = f"{trade.resolved_btc_price:,.0f}" if trade.resolved_btc_price else "--"
                tbl.add_row(
                    ts, rng,
                    outcome, delta_cell,
                    btc_col,
                    f"{trade.simulated_entry * 100:.0f}%",
                    "$0.00",
                    Text("$0.00", style="#565f89"),
                )
                continue

            outcome = Text("YES" if trade.resolved else "NO ",
                           style="#9ece6a" if trade.resolved else "#f7768e")

            ks = getattr(trade, "kalshi_settlement_price", None)
            bs = getattr(trade, "bitstamp_settle_price",   None)
            if ks is not None and bs is not None:
                disagreement = abs(ks - bs)
                if disagreement <= 5:
                    delta_cell = Text("=", style="#565f89")
                elif disagreement <= 50:
                    delta_cell = Text("Δ", style="#e0af68")
                else:
                    delta_cell = Text("!", style="#f7768e")
            else:
                delta_cell = Text(" ", style="#565f89")

            pnl_sty = "#9ece6a" if trade.simulated_pnl >= 0 else "#f7768e"
            tbl.add_row(
                ts, rng,
                outcome, delta_cell,
                f"{trade.resolved_btc_price:,.0f}",
                f"{trade.simulated_entry * 100:.0f}%",
                f"${trade.fees:.2f}",
                Text(f"{trade.simulated_pnl:+.2f}", style=pnl_sty),
            )


async def run_dashboard(dashboard: Dashboard) -> None:
    app = TraderApp(dashboard)
    await app.run_async()
    # Textual app exited (q or ctrl+c) — cancel sibling tasks for clean shutdown.
    for task in asyncio.all_tasks():
        if task is not asyncio.current_task():
            task.cancel()
