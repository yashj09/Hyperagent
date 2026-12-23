"""
Live positions panel widget.

Shows active positions with entry, size, PnL, stops and take-profit targets,
and warns about exposure that is not managed here. Flashes red on stop-loss events.
"""

import time

from textual.widgets import Static
from rich.text import Text

from hyperagent.core.state import AgentState, ActivePosition
from hyperagent.tui.render import fmt_pnl, fmt_price


class PositionsPanel(Static):
    """Displays active positions with live PnL and trailing-stop info."""

    def __init__(self, **kwargs):
        super().__init__("POSITIONS\n" + "=" * 30 + "\n\n  No open positions.", id="positions-panel", **kwargs)
        self._flash_active = False

    def update_positions(self, state: AgentState):
        """Rebuild the positions display from current state."""
        output = Text()
        output.append("ACTIVE POSITIONS\n", style="bold cyan")
        output.append("=" * 30 + "\n", style="dim")

        untracked = sorted(state.untracked_coins)
        if untracked:
            output.append(
                f"\n  ⚠ On the exchange but NOT managed here: {', '.join(untracked)}"
                f" (${state.untracked_notional:,.0f})\n"
                "  Their stops are not watched and entries in them are blocked. They "
                "count towards the exposure cap.\n",
                style="bold #d29922",
            )

        for entry in list(state.pending_entries):
            output.append(
                f"\n  ⚠ Entry order NOT confirmed: {entry.signal.direction} "
                f"{entry.size:g} {entry.signal.coin}, sent "
                f"{max(0, time.time() - entry.created_at):.0f}s ago\n"
                "  It may have filled. All new entries wait until the exchange "
                "has answered.\n",
                style="bold #d29922",
            )

        # Worker threads append and remove while we render.
        positions = list(state.positions)
        if not positions:
            # Explain *why* it's empty so "No positions" doesn't look
            # broken to a first-time user staring at a still screen.
            # Three states: strategy not running (user hasn't hit Start),
            # running but no signals yet (scanning), or running and
            # actively evaluating (rare to observe but covered).
            if not state.is_running:
                output.append(
                    "\n  No open positions.\n",
                    style="dim italic",
                )
                output.append(
                    "  Strategy is stopped. Press 's' → Start to begin.\n",
                    style="dim",
                )
            else:
                output.append(
                    "\n  No open positions.\n",
                    style="dim italic",
                )
                output.append(
                    "  Strategy running — scanning for entries...\n",
                    style="#3fb950",
                )
            # Show account info if available
            if state.account_value > 0:
                output.append("\n  Account Value: ", style="dim")
                output.append(f"${state.account_value:,.2f}\n", style="bold white")
                output.append("  Available Margin: ", style="dim")
                output.append(f"${state.available_margin:,.2f}\n", style="white")

            self.update(output)
            return

        for pos in positions:
            self._render_position(output, pos)

        # Summary line
        total_pnl = sum(p.unrealized_pnl for p in positions)
        output.append("\n" + "-" * 30 + "\n", style="dim")
        output.append("  Total Unrealized PnL: ", style="dim")
        output.append(
            f"{fmt_pnl(total_pnl)}\n",
            style="bold #3fb950" if total_pnl >= 0 else "bold #f85149",
        )

        output.append("  Daily PnL: ", style="dim")
        output.append(
            f"{fmt_pnl(state.daily_pnl)}\n",
            style="#3fb950" if state.daily_pnl >= 0 else "#f85149",
        )

        self.update(output)

    def _render_position(self, output: Text, pos: ActivePosition):
        """Render a single position block."""
        side_str = pos.side.upper()
        side_style = "bold #f85149" if pos.side == "short" else "bold #3fb950"

        # Header: BTC SHORT @ $84,532 → $84,100
        output.append(f"\n  {pos.coin} ", style="bold white")
        output.append(f"{side_str}", style=side_style)
        output.append(" @ ", style="dim")
        output.append(fmt_price(pos.entry_price), style="white")
        output.append(f" → {fmt_price(pos.current_price)}\n", style="dim")

        # Size
        notional = pos.size * pos.current_price if pos.current_price > 0 else pos.size * pos.entry_price
        output.append(f"    Size: {pos.size} {pos.coin}", style="dim")
        output.append(f" (${notional:,.2f})\n", style="dim")

        # PnL
        pnl = pos.unrealized_pnl
        pnl_pct = 0.0
        cost_basis = pos.entry_price * pos.size
        if cost_basis > 0:
            pnl_pct = (pnl / cost_basis) * 100

        output.append("    PnL: ", style="dim")
        output.append(
            f"{fmt_pnl(pnl)} ({pnl_pct:+.1f}%)\n",
            style="bold #3fb950" if pnl >= 0 else "bold #f85149",
        )

        # Stop-loss
        output.append("    Stop: ", style="dim")
        output.append(fmt_price(pos.trailing_stop_price), style="#d29922")
        output.append(" (trailing)  ", style="dim")
        output.append(fmt_price(pos.stop_loss_price), style="#f85149")
        output.append(" (hard)\n", style="dim")

        # High-water mark
        hwm_label = "HWM" if pos.side == "long" else "LWM"
        output.append(f"    Trail {hwm_label}: ", style="dim")
        output.append(f"{fmt_price(pos.high_water_mark)}\n", style="white")

        # Take-profit
        output.append("    TP: ", style="dim")
        output.append(f"{fmt_price(pos.take_profit_price)}\n", style="#3fb950")

    def trigger_stop_loss_flash(self):
        """
        Flash the widget red for 3 seconds when a stop-loss fires.
        Uses add_class / remove_class for the CSS animation.
        """
        if self._flash_active:
            return
        self._flash_active = True
        self.add_class("stop-loss-flash")
        self.set_timer(3.0, self._remove_flash)

    def _remove_flash(self):
        """Remove the stop-loss flash class after the timer expires."""
        self.remove_class("stop-loss-flash")
        self._flash_active = False
