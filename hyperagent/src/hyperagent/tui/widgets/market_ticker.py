"""
Market price ticker widget.

Displays current prices for monitored assets with the change since the
first price seen in this session.
"""

from textual.widgets import Static
from rich.text import Text

from hyperagent import config
from hyperagent.tui.render import fmt_price


class MarketTicker(Static):
    """Live prices: BTC $84,532 (+0.3%) | ETH ..."""

    def __init__(self, **kwargs):
        super().__init__(" MARKETS  Connecting...", id="market-panel", **kwargs)
        self._session_start: dict = {}

    def update_prices(self, prices: dict):
        """Render `prices` ({coin: float})."""
        output = Text()
        output.append(" MARKETS ", style="bold cyan on #161b22")
        output.append(" change since app start:  ", style="dim")

        shown = [(c, prices[c]) for c in config.MONITORED_ASSETS if prices.get(c)]
        for i, (coin, price) in enumerate(shown):
            if i:
                output.append(" | ", style="dim")
            start = self._session_start.setdefault(coin, price)
            pct_change = (price - start) / start * 100
            output.append(f"{coin} ", style="bold white")
            output.append(f"{fmt_price(price)} ", style="white")
            output.append(
                f"({pct_change:+.2f}%)",
                style="bold #3fb950" if pct_change >= 0 else "bold #f85149",
            )

        if not shown:
            output.append("Waiting for price data...", style="dim italic")

        self.update(output)
