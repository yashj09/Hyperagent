"""
Gate-rejection → parameter tuning advice.

When a strategy has been silent for several ticks, the
TickDiagnostics.gate_rejections dict tells us WHY. This module turns
those gate counts into the parameter behind each gate:

    "Lower BREAKOUT_SQUEEZE_BARS from 3 → 2 (fewer bars in Keltner band)"

Design notes:
  - The advice table is curated by hand. Gate codes are finite and stable
    (they're string literals in each strategy's generate_signal), so a
    dict lookup is simpler than any generic rule engine.
  - Suggestions respect the ParamSpec min/max bounds declared in
    tui/param_schema.py. We never recommend a value the edit modal would
    reject, so cross-field invariants are checked too.
  - Non-tunable gates (candles_missing, atr_zero, zscore_calc_failed,
    bad_candle_data) return a diagnostic message with no config_key, so
    the UI can display the reason without pointing at a param to edit.
  - probe_alternatives() reads AgentState directly (funding_rates) instead of
    running other strategies, so it can only report on funding_carry.
  - Every suggestion loosens a gate. That yields more signals, not better
    ones, and nothing here is backtested: wording must not promise otherwise.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from hyperagent import config
from hyperagent.core.state import AgentState, TickDiagnostics
from hyperagent.tui.param_schema import ParamSpec, check_invariants, get_spec_by_key


# ---------------------------------------------------------------------------
# Advice records
# ---------------------------------------------------------------------------


@dataclass
class Advice:
    """How to respond to one gate-rejection code.

    Either points at a config knob (config_key set) or is purely
    informational (config_key=None, note set).
    """

    config_key: Optional[str]
    # "lower" means "reduce the numeric value to make the gate pass more
    # easily"; "raise" is the opposite. Signalling direction explicitly
    # because some params are thresholds (lower = looser) and some are
    # counts (raise = looser — e.g. LOOKBACK_CANDLES).
    direction: str
    # Multiplier applied to the CURRENT value to produce the suggestion.
    # 0.5 = half, 0.7 = 70%. Chosen so a single click nudges the param
    # without jumping to an extreme. Clamped inside ParamSpec bounds.
    factor: float
    rationale: str
    # If True, skip the config_key lookup — used for informational
    # advice (e.g. "data stale, wait a tick"). note is returned as-is.
    note: Optional[str] = None


@dataclass
class Suggestion:
    """Resolved suggestion — safe to render directly in the UI."""

    config_key: Optional[str]
    label: str                   # e.g. "Squeeze Bars Min"
    current_display: str         # e.g. "3"
    suggested_display: str       # e.g. "2"
    current_value: Any           # raw numeric (for tests + comparisons)
    suggested_value: Any
    rationale: str


# ---------------------------------------------------------------------------
# Curated gate → advice map
# ---------------------------------------------------------------------------
#
# Each strategy's dict maps a stable gate_code string (from its
# generate_signal) to ONE Advice. Multiple gates can point at the same
# param (e.g. score_below_min on a strategy with multiple scoring
# contributors), which the builder de-duplicates.
#
# Why a flat advice-per-gate instead of a list? Because a single gate has
# exactly one most-effective knob. Overloading gates with 3 suggestions
# each produces a noisy UI where users don't know where to start.
#
# _INFO() is a small helper for informational-only rows (no config_key).


def _INFO(note: str) -> Advice:
    return Advice(config_key=None, direction="", factor=0.0, rationale=note, note=note)


_ADVICE: Dict[str, Dict[str, Advice]] = {
    "trend_follower": {
        "regime_unknown": _INFO("Market regime not classified yet."),
        "regime_not_trending": _INFO(
            "Regime is ranging/squeeze — trend-following has no edge here. "
            "Waiting for a trend."
        ),
        "adx_below_threshold": Advice(
            "TREND_ADX_THRESHOLD", "lower", 0.8,
            "Would accept weaker trends."
        ),
        "pullback_too_far": Advice(
            "TREND_PULLBACK_ATR_MULT", "raise", 1.5,
            "Would allow entries further from the EMA."
        ),
        "funding_against": _INFO(
            "Funding rate contradicts trend direction on evaluated coins."
        ),
        "score_below_min": Advice(
            "TREND_ADX_THRESHOLD", "lower", 0.8,
            "Would raise the ADX part of the score by accepting weaker trends."
        ),
        "candles_missing": _INFO(
            "Price history still warming up — wait ~30s after start."
        ),
        "atr_zero": _INFO("ATR calculation returned zero — price feed issue."),
        "di_ema_disagree": _INFO(
            "DI direction and EMA direction disagree — waiting for alignment."
        ),
    },
    "momentum": {
        "regime_unknown": _INFO("Market regime not classified yet."),
        "regime_ranging": _INFO(
            "Markets are ranging — momentum has no edge here."
        ),
        "adx_below_gate": Advice(
            "MOMENTUM_ADX_GATE", "lower", 0.7,
            "Would trade in choppier markets."
        ),
        "score_below_threshold": Advice(
            "MOMENTUM_VOTE_THRESHOLD", "lower", 0.8,
            "Would fire on weaker momentum."
        ),
        "candles_missing": _INFO(
            "Price history still warming up — wait ~30s."
        ),
    },
    "funding_carry": {
        "funding_too_low": Advice(
            "FUNDING_THRESHOLD", "lower", 0.5,
            "Would accept smaller funding income per trade; fees may exceed it."
        ),
        "trend_against_carry": _INFO(
            "Price is trending against the carry side — skipped by design."
        ),
    },
    "volatility_breakout": {
        "no_squeeze": Advice(
            "BREAKOUT_SQUEEZE_BARS", "lower", 0.5,
            "Would accept shorter squeezes."
        ),
        "move_below_breakout": Advice(
            "BREAKOUT_ATR_MULT", "lower", 0.7,
            "Would accept smaller breakout moves."
        ),
        "volume_too_low": Advice(
            "BREAKOUT_VOLUME_MULT", "lower", 0.7,
            "Would accept breakouts with less volume behind them."
        ),
        "score_below_min": Advice(
            "BREAKOUT_ATR_MULT", "lower", 0.7,
            "Would raise the breakout part of the score by accepting smaller moves."
        ),
        "candles_missing": _INFO(
            "15m candles still warming up — wait ~1 min."
        ),
        "atr_zero": _INFO("ATR calculation returned zero."),
        "bad_candle_data": _INFO("Malformed candle data from API — retrying."),
    },
    "pairs_reversion": {
        "correlation_too_low": Advice(
            "PAIRS_MIN_CORRELATION", "lower", 0.8,
            "Would trade looser pairs (higher divergence risk)."
        ),
        "zscore_below_entry": Advice(
            "PAIRS_ZSCORE_ENTRY", "lower", 0.8,
            "Would enter on smaller divergences (less to gain per trade)."
        ),
        "score_below_min": Advice(
            "PAIRS_ZSCORE_ENTRY", "lower", 0.8,
            "Would enter on smaller divergences (less to gain per trade)."
        ),
        "zscore_calc_failed": _INFO(
            "Z-score computation failed — likely insufficient candle history."
        ),
    },
    "ai_trader": {},
}


# ---------------------------------------------------------------------------
# Bound-respecting value resolution
# ---------------------------------------------------------------------------


def _apply_factor(
    current: float, direction: str, factor: float, spec: ParamSpec
) -> Optional[float]:
    """Multiply `current` by the advice's factor, respecting direction and
    ParamSpec min/max. Returns None if the suggestion would be a no-op
    (i.e. current is already at the recommended extreme).
    """
    if direction == "lower":
        # Factor < 1 reduces. If factor was authored > 1 by mistake, guard
        # against it so we never suggest "lower X from 3 to 6".
        f = min(factor, 1.0)
        proposed = current * f
        if spec.min is not None and proposed < spec.min:
            proposed = spec.min
        if proposed >= current:
            return None  # already at or below the bound
    else:  # "raise"
        f = max(factor, 1.0)
        proposed = current * f
        if spec.max is not None and proposed > spec.max:
            proposed = spec.max
        if proposed <= current:
            return None  # already at or above the bound

    # Integer-kind specs need whole-number values. Truncate toward the
    # loosening direction so we don't accidentally round up a "lower"
    # suggestion into a no-op (e.g. lower 3 * 0.5 = 1.5, int() = 1, good).
    if spec.kind in ("int", "seconds"):
        proposed = int(proposed) if direction == "lower" else int(proposed + 0.999)
        if proposed == current:
            return None

    return proposed


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def suggest(
    strategy: str, tick: TickDiagnostics, max_items: int = 3
) -> List[Suggestion]:
    """Produce up to `max_items` ranked suggestions from a tick's gate
    rejections.

    Ranking: by gate count desc (most-rejected gate first), with
    informational rows interleaved but de-prioritized. Suggestions
    pointing at the same config_key are collapsed (keeping the first —
    i.e. the most-rejected gate's advice for that param).

    Returns an empty list when no actionable advice exists (e.g. all
    gates are informational-only like "data warming up").
    """
    advice_table = _ADVICE.get(strategy, {})
    if not advice_table or not tick.gate_rejections:
        return []

    # Sort gates by count desc so the biggest blocker gets suggested first.
    ranked = sorted(
        (
            (gate, count)
            for gate, count in tick.gate_rejections.items()
            if count > 0
        ),
        key=lambda kv: -kv[1],
    )

    out: List[Suggestion] = []
    seen_keys: set = set()
    seen_info: set = set()

    for gate, _count in ranked:
        if len(out) >= max_items:
            break
        advice = advice_table.get(gate)
        if advice is None:
            continue

        if advice.config_key is None:
            # Informational row — no param change, just a note.
            # Deduplicate on rationale text so two gates pointing at the
            # same note don't duplicate the line.
            note = advice.note or advice.rationale
            if note in seen_info:
                continue
            seen_info.add(note)
            out.append(Suggestion(
                config_key=None,
                label="(info)",
                current_display="",
                suggested_display="",
                current_value=None,
                suggested_value=None,
                rationale=note,
            ))
            continue

        # Param-pointing advice — look up the spec and the current value.
        if advice.config_key in seen_keys:
            continue
        spec = get_spec_by_key(strategy, advice.config_key)
        if spec is None:
            # Advice references a key not in the schema (schema drift).
            # Skip silently — don't break the UI.
            continue
        current = getattr(config, advice.config_key, None)
        if current is None:
            continue

        proposed = _apply_factor(float(current), advice.direction, advice.factor, spec)
        if proposed is None or check_invariants(
            config, strategy, advice.config_key, proposed
        ):
            continue

        seen_keys.add(advice.config_key)
        out.append(Suggestion(
            config_key=advice.config_key,
            label=spec.label,
            current_display=spec.format(current),
            suggested_display=spec.format(proposed),
            current_value=current,
            suggested_value=proposed,
            rationale=advice.rationale,
        ))

    return out


def probe_alternatives(current: str, state: AgentState) -> List[str]:
    """Hints about strategies whose data is already in AgentState.

    Dict inspection only, so a hint says what the data shows, not that the
    strategy would trade: its trend filter and the risk checks have not run.
    """
    if (
        current == "funding_carry"
        or time.time() - state.funding_updated > config.FUNDING_MAX_AGE_SEC
    ):
        return []
    rates = {c: state.funding_rates.get(c, 0.0) for c in config.MONITORED_ASSETS}
    if not rates:
        return []
    coin = max(rates, key=lambda c: abs(rates[c]))
    if abs(rates[coin]) < config.FUNDING_THRESHOLD:
        return []
    return [
        f"{coin} funding {rates[coin]:+.4%}/h is above the Funding Carry "
        f"threshold (its trend filter is not checked here)"
    ]
