"""Rendering helpers shared by the TUI screens and widgets."""

from __future__ import annotations

import logging
from typing import Callable, List, Sequence

from textual.widgets import DataTable

from hyperagent.core.state import AgentState

logger = logging.getLogger(__name__)

_reported: set = set()


def fmt_price(price: float) -> str:
    """Price with enough decimals to stay meaningful for sub-dollar coins."""
    if price >= 10_000:
        return f"${price:,.0f}"
    if price >= 100:
        return f"${price:,.2f}"
    if price >= 1:
        return f"${price:,.4f}"
    if price >= 0.01:
        return f"${price:,.5f}"
    return f"${price:,.8f}"


def fmt_pnl(pnl: float) -> str:
    return f"+${pnl:,.2f}" if pnl >= 0 else f"-${abs(pnl):,.2f}"


def paper_banner(state: AgentState) -> str:
    """Mode + starting/current balance banner for paper mode, else empty."""
    if getattr(state, "mode", "testnet") != "paper":
        return ""
    start = getattr(state, "paper_starting_balance", 0.0)
    bal = getattr(state, "account_value", 0.0)
    bal_str = f"${bal:,.2f}" if bal > 0 else "—"
    return f"PAPER | Start: ${start:,.2f} | Balance: {bal_str}"


def sync_rows(table: DataTable, rows: List[Sequence[str]]) -> None:
    """Make `table` show `rows`, keeping the user's cursor and scroll position."""
    if table.row_count == len(rows):
        for r, row in enumerate(rows):
            for c, (old, new) in enumerate(zip(table.get_row_at(r), row)):
                if old != new:
                    table.update_cell_at((r, c), new, update_width=True)
        return
    cursor, scroll_y = table.cursor_row, table.scroll_y
    table.clear()
    table.add_rows(rows)
    if rows:
        table.move_cursor(row=min(cursor, len(rows) - 1), scroll=False)
        table.scroll_to(y=scroll_y, animate=False)


def guarded(state: AgentState, name: str, refresh: Callable, *args) -> None:
    """Run one panel's refresh. A broken panel must not stop the others, and
    refreshes run every second, so each distinct failure is reported once."""
    try:
        refresh(*args)
    except Exception as exc:
        key = (name, type(exc))
        if key not in _reported:
            _reported.add(key)
            logger.exception("%s refresh failed", name)
            state.add_log(f"[UI] ERROR: {name} refresh failed: {exc}")
