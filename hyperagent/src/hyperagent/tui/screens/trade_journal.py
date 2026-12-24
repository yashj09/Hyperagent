"""
Trade journal screen.

Shows both active (open) trades and completed (closed) trades
with summary statistics at the bottom.
"""

import time as _time

from textual.containers import Container
from textual.widgets import Static, DataTable
from rich.text import Text

from hyperagent import config
from hyperagent.core.state import AgentState
from hyperagent.tui.render import fmt_pnl, fmt_price, paper_banner, sync_rows


class TradeJournalScreen(Container):

    def __init__(self, state: AgentState, **kwargs):
        super().__init__(id="journal-container", **kwargs)
        self.state = state

    def compose(self):
        yield Static("TRADE JOURNAL", id="journal-header")
        yield DataTable(id="journal-table")
        yield Static("", id="journal-summary")

    def on_mount(self):
        table = self.query_one("#journal-table", DataTable)
        table.add_columns(
            "Status", "Time", "Strategy", "Asset", "Side",
            "Entry", "Exit/Current", "PnL", "Reason",
        )
        self._sync_header()

    def _sync_header(self) -> None:
        banner = paper_banner(self.state)
        title = f"TRADE JOURNAL  •  {banner}" if banner else "TRADE JOURNAL"
        self.query_one("#journal-header", Static).update(title)

    def refresh_journal(self, state: AgentState):
        self.state = state
        self._sync_header()
        rows = [self._open_row(p) for p in list(state.positions)]
        rows += [self._closed_row(t) for t in reversed(list(state.trade_history))]
        sync_rows(self.query_one("#journal-table", DataTable), rows)
        self._update_summary()

    @staticmethod
    def _time(timestamp: float) -> str:
        # Dated: history survives restarts, so it spans several days.
        return _time.strftime("%m-%d %H:%M:%S", _time.localtime(timestamp))

    @staticmethod
    def _shorten(text: str) -> str:
        return text[:47] + "..." if len(text) > 50 else text

    def _open_row(self, pos) -> tuple:
        return (
            "OPEN",
            self._time(pos.entry_time),
            pos.signal.strategy if pos.signal else "?",
            pos.coin,
            pos.side.upper(),
            fmt_price(pos.entry_price),
            fmt_price(pos.current_price),
            fmt_pnl(pos.unrealized_pnl),
            self._shorten(pos.signal.reason if pos.signal else "") or "-",
        )

    def _closed_row(self, trade) -> tuple:
        why = [trade.exit_reason, trade.signal.reason if trade.signal else ""]
        return (
            "CLOSED",
            self._time(trade.exit_time),
            trade.strategy,
            trade.coin,
            trade.side.upper(),
            fmt_price(trade.entry_price),
            fmt_price(trade.exit_price),
            fmt_pnl(trade.pnl),
            self._shorten(" ← ".join(w for w in why if w)) or "-",
        )

    def _update_summary(self):
        summary = self.query_one("#journal-summary", Static)
        output = Text()

        positions = list(self.state.positions)
        open_count = len(positions)
        closed_count = self.state.total_trades
        wins = self.state.winning_trades
        win_rate = self.state.win_rate
        realized = sum(t.pnl for t in list(self.state.trade_history))
        unrealized = sum(p.unrealized_pnl for p in positions)

        # Empty journal: "0% / $0" reads as "bot lost every trade" at a
        # glance, which is the worst possible first impression. Replace
        # with an explicit "no trades yet" state instead of fake stats.
        if closed_count == 0 and open_count == 0:
            if self.state.active_strategy not in config.ENABLED_STRATEGIES:
                output.append(
                    "  No trades yet — strategies are disabled by default.",
                    style="dim italic",
                )
            elif self.state.is_running:
                output.append(
                    "  No trades yet — strategy running, waiting for signal...",
                    style="dim italic",
                )
            else:
                output.append(
                    "  No trades yet. Press 's' → Start on the Strategy tab to begin.",
                    style="dim italic",
                )
            summary.update(output)
            return

        output.append("  Open: ", style="dim")
        output.append(f"{open_count}", style="bold #58a6ff")
        output.append("  |  Closed: ", style="dim")
        output.append(f"{closed_count}", style="bold white")
        output.append("  |  Wins: ", style="dim")
        output.append(f"{wins}", style="bold #3fb950")
        # Win rate only reads meaningfully once we have ≥1 closed trade.
        # Before that, hide it instead of rendering a misleading 0%.
        if closed_count > 0:
            output.append("  |  Win Rate: ", style="dim")
            output.append(
                f"{win_rate:.0f}%",
                style="bold #3fb950" if win_rate >= 50 else "bold #f85149"
            )
        for label, pnl in (
            ("Realized", realized),
            ("Today (UTC)", self.state.daily_pnl),
            ("Unrealized", unrealized),
        ):
            output.append(f"  |  {label}: ", style="dim")
            output.append(
                fmt_pnl(pnl), style="bold #3fb950" if pnl >= 0 else "bold #f85149"
            )

        summary.update(output)
