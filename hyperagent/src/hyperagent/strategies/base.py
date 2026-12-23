"""
Abstract base class for all HyperAgent trading strategies.
"""

import math
import time
from abc import ABC, abstractmethod
from typing import Optional, Set

from hyperagent.core.state import ActivePosition, AgentState, Signal, TickDiagnostics


def has_nan(*values: float) -> bool:
    """True if any indicator is undefined (not enough bars). NaN makes every
    comparison False, so check before using one."""
    return any(not math.isfinite(v) for v in values)


class BaseStrategy(ABC):
    """Base class that all strategies must inherit from."""

    # Populated by the worker before each call to generate_signal().
    # Strategies mutate this (via self.tick.reject(...), etc.) so the
    # UI can see why a tick produced no signal. Worker pulls the record
    # off after the call to attach timing + publish to state.last_tick.
    tick: Optional[TickDiagnostics] = None

    @property
    @abstractmethod
    def name(self) -> str:
        """Human-readable strategy name."""
        ...

    @property
    @abstractmethod
    def description(self) -> str:
        """One-line description of the strategy."""
        ...

    @abstractmethod
    async def generate_signal(self, state: AgentState) -> Optional[Signal]:
        """Analyze market data and return a Signal or None."""
        pass

    async def should_exit(
        self, position: ActivePosition, state: AgentState
    ) -> Optional[str]:
        """Return a reason to close `position` now, or None to keep it.

        None also means "not enough data to tell"; stops still protect the
        position. For pairs this is called on either leg.
        """
        return None

    @staticmethod
    def unavailable_coins(state: AgentState) -> Set[str]:
        """Coins the app would refuse to enter. Skip them while scanning, or a
        held coin that keeps scoring best hides every other coin."""
        with state._lock:
            return (
                {p.coin for p in state.positions}
                | state.untracked_coins
                | state.reconciliation_ignored
                | state.skip_coins
            )

    @staticmethod
    def traded_on_bar(state: AgentState, coin: str, bar_ts: int) -> bool:
        """True if a trade opened from this same bar was already closed. The
        app allows one entry per coin and bar."""
        with state._lock:
            return any(
                t.coin == coin and t.signal.bar_ts == bar_ts
                for t in state.trade_history
            )

    def begin_tick(self, strategy_code: str) -> TickDiagnostics:
        """Attach a fresh TickDiagnostics to this strategy for the upcoming
        signal pass. Safe to call even if the worker doesn't (e.g. tests)
        — in that case self.tick is just discarded.

        Returns the diagnostics so call sites can bind it locally and
        avoid repeated `self.tick is not None` checks in hot loops.
        """
        diag = TickDiagnostics(strategy=strategy_code, started_at=time.time())
        self.tick = diag
        return diag

    async def initialize(self):
        """Called when strategy is activated. Override for setup."""
        pass

    async def cleanup(self):
        """Called when strategy is deactivated. Override for cleanup."""
        pass
