import logging
import os
from pathlib import Path
from dotenv import load_dotenv

logger = logging.getLogger(__name__)


def locate_env_file() -> Path | None:
    """Find the HyperAgent .env file.

    Lookup order (first match wins):
      1. $HYPERAGENT_ENV_FILE
      2. ./.env (developer / repo-clone flow)
      3. ~/.config/hyperagent/.env (standard user install)
      4. ~/.hyperagent/.env (Windows / legacy fallback)
    """
    override = os.environ.get("HYPERAGENT_ENV_FILE")
    if override:
        p = Path(override).expanduser()
        return p if p.is_file() else None

    candidates = [
        Path.cwd() / ".env",
        Path.home() / ".config" / "hyperagent" / ".env",
        Path.home() / ".hyperagent" / ".env",
    ]
    for p in candidates:
        if p.is_file():
            return p
    return None


def _safe_load_dotenv(path: Path) -> None:
    """Load a .env file, self-healing cp1252-encoded files written by older
    Windows installs (which crashed python-dotenv's UTF-8 reader)."""
    try:
        load_dotenv(path)
        return
    except UnicodeDecodeError:
        pass

    try:
        text = path.read_text(encoding="cp1252")
    except (OSError, UnicodeDecodeError):
        logger.warning(
            "Could not decode %s as UTF-8 or cp1252. Skipping; run "
            "`hyperagent setup` to regenerate it.", path,
        )
        return

    try:
        path.write_text(text, encoding="utf-8")
    except OSError as exc:
        logger.warning("Could not rewrite %s as UTF-8: %s", path, exc)
        return

    load_dotenv(path)


ENV_FILE_PATH: Path | None = locate_env_file()
if ENV_FILE_PATH is not None:
    _safe_load_dotenv(ENV_FILE_PATH)

MAINNET_API_URL = "https://api.hyperliquid.xyz"
TESTNET_API_URL = "https://api.hyperliquid-testnet.xyz"

# Trading mode: "testnet" (default) or "paper". No mainnet mode exists.
VALID_MODES: frozenset[str] = frozenset({"testnet", "paper"})
MODE: str = os.getenv("HYPERAGENT_MODE", "").strip().lower() or "testnet"


def validate_mode() -> str:
    """Return MODE if valid, else raise ValueError with a clear message."""
    if MODE not in VALID_MODES:
        raise ValueError(
            f"Invalid HYPERAGENT_MODE={MODE!r}. Allowed modes: 'testnet', 'paper' "
            "(mainnet trading is not supported)."
        )
    if "ai_trader" in ENABLED_STRATEGIES and MODE != "paper":
        raise ValueError(
            f"Strategy 'ai_trader' is paper mode only (current HYPERAGENT_MODE={MODE!r}). "
            "Set HYPERAGENT_MODE=paper or remove 'ai_trader' from HYPERAGENT_ENABLED_STRATEGIES."
        )
    return MODE


def _parse_paper_balance(raw: str) -> float:
    raw = raw.strip()
    if not raw:
        return 100.0
    try:
        value = float(raw)
    except ValueError:
        return -1.0
    return value


PAPER_BALANCE: float = _parse_paper_balance(
    os.getenv("HYPERAGENT_PAPER_BALANCE", "100")
)

# Agent wallet (see README "Safety"): a trade-only, revocable key the user
# approves on app.hyperliquid-testnet.xyz/API. It cannot withdraw funds —
# that permission is exchange-enforced, not something we implement here.
HL_AGENT_PRIVATE_KEY = os.getenv("HL_AGENT_PRIVATE_KEY", "")
HL_MAIN_ADDRESS = os.getenv("HL_MAIN_ADDRESS", "")

# Legacy TESTNET_PRIVATE_KEY: pre-agent-wallet users had a master key here.
# One-version fallback so existing .env files don't break on upgrade.
_legacy_testnet_key = os.getenv("TESTNET_PRIVATE_KEY", "")
if _legacy_testnet_key and not HL_AGENT_PRIVATE_KEY:
    logger.warning(
        "TESTNET_PRIVATE_KEY is deprecated. Rename it to HL_AGENT_PRIVATE_KEY "
        "and set HL_MAIN_ADDRESS to your main wallet address. Run "
        "`hyperagent setup` to reconfigure with an agent wallet."
    )
    HL_AGENT_PRIVATE_KEY = _legacy_testnet_key

# Reconcile-on-boot flag: set by wizard step 2 when user opts in. Cleared
# by app.py after the reconcile modal runs once.
HL_RECONCILE_ON_BOOT = os.getenv("HL_RECONCILE_ON_BOOT", "") == "1"

# Dedicated Anthropic API key for ai_trader (never falls back to ambient logins).
HYPERAGENT_ANTHROPIC_API_KEY: str = os.getenv("HYPERAGENT_ANTHROPIC_API_KEY", "").strip()

# Strategies are disabled by default: none made money after costs in replay.
# Opt in explicitly via HYPERAGENT_ENABLED_STRATEGIES (comma-separated keys).
KNOWN_STRATEGIES: frozenset[str] = frozenset({
    "trend_follower",
    "momentum",
    "funding_carry",
    "volatility_breakout",
    "pairs_reversion",
    "ai_trader",
})


def _parse_enabled_strategies(raw: str) -> frozenset[str]:
    names = [part.strip() for part in raw.split(",") if part.strip()]
    unknown = sorted(set(names) - KNOWN_STRATEGIES)
    if unknown:
        logger.warning(
            "Ignoring unknown strategy name(s) in HYPERAGENT_ENABLED_STRATEGIES: %s "
            "(valid: %s)",
            ", ".join(unknown),
            ", ".join(sorted(KNOWN_STRATEGIES)),
        )
    return frozenset(name for name in names if name in KNOWN_STRATEGIES)


ENABLED_STRATEGIES: frozenset[str] = _parse_enabled_strategies(
    os.getenv("HYPERAGENT_ENABLED_STRATEGIES", "")
)

MONITORED_ASSETS = ["BTC", "ETH", "SOL", "DOGE", "XRP", "SUI", "AVAX", "LINK"]

# Scout-tier gate: the lowest composite score at which a strategy will emit a
# signal at all. Low-score signals still
# trade but at reduced size — risk.calculate_position_size scales by
# score/75, so a score-40 signal auto-shrinks to ~0.53x base. The
# MIN_POSITION_SIZE_USD floor is the secondary backstop.
STRATEGY_SCORE_MIN = 40

# --- Trend Follower (replaces Cascade as primary strategy) ---
TREND_ADX_PERIOD = 14
# Wilder's ADX>25 is the daily-chart standard; on 4h crypto the equivalent
# "established trend" threshold is 18. 25 was rejecting 8/8 coins on most ticks.
TREND_ADX_THRESHOLD = 14          # was 25; 18 still caught XRP on the boundary
TREND_ADX_EXIT = 10               # was 20 — preserves EXIT < THRESHOLD invariant
TREND_EMA_FAST = 21
TREND_EMA_SLOW = 55
TREND_CANDLE_INTERVAL = "4h"
TREND_CANDLE_COUNT = 100
# 0.5x ATR pullback only catches price at EMA; 1.0x lets normal retrace enter.
TREND_PULLBACK_ATR_MULT = 2.0     # was 0.5 then 1.0; 2.0 catches extended-but-trending moves
# The trail starts at entry, inside the hard stop, so it always exits first. The
# hard stop then only sets the exchange backup stop (x NATIVE_STOP_WIDEN_MULT).
TREND_STOP_ATR_MULT = 3.0  # was 2.0
TREND_TP_ATR_MULT = 6.0    # was 4.0 — maintain 2:1 R:R with wider stop
TREND_TRAIL_ATR_MULT = 2.0 # was 1.5

# --- Momentum (enhanced weighted scoring) ---
MOMENTUM_RSI_PERIOD = 8
MOMENTUM_RSI_BULL = 60
MOMENTUM_RSI_BEAR = 40
MOMENTUM_MACD_FAST = 14
MOMENTUM_MACD_SLOW = 23
MOMENTUM_MACD_SIGNAL = 9
MOMENTUM_EMA_FAST = 7
MOMENTUM_EMA_SLOW = 26
MOMENTUM_BB_PERIOD = 20
MOMENTUM_BB_STD = 2
# 50/100 = 3 of 6 sub-signals aligned. 60 needed 4+ which rarely happens in chop.
MOMENTUM_VOTE_THRESHOLD = 50      # was 60
MOMENTUM_ADX_GATE = 12            # was 20 — let directional-but-choppy bars through
MOMENTUM_CANDLE_INTERVAL = "1h"
MOMENTUM_CANDLE_COUNT = 100
MOMENTUM_HTF_INTERVAL = "4h"
# EMA55 is undefined below 55 bars and still biased by its first value until
# about 3x that.
MOMENTUM_HTF_CANDLE_COUNT = 200

# --- Funding Sniper ---
# Hyperliquid funding is an HOURLY rate: APR = rate * 24 * 365.
#   0.0000125 = 11% (the usual baseline)   0.00003 = 26%   0.00008 = 70%
#   0.0002 = 175%   0.0003 = 263%
# 0.00008 was picked believing it meant ~7% APR. Over May-Dec 2026 on the
# monitored coins only ~0.2% of hours reached it.
FUNDING_THRESHOLD = 0.00008           # was 0.0003
FUNDING_HIGH_THRESHOLD = 0.0002       # was 0.0008 — keeps 2.5x ratio
# 3600 = whole hour (no dead-time window). 1800 blocked 50% of hour unnecessarily.
FUNDING_SETTLEMENT_WINDOW = 3600      # was 1800
# Must stay < FUNDING_THRESHOLD (invariant). Lowered to keep the gap.
FUNDING_NORMALIZATION_EXIT = 0.00003  # was 0.0001
FUNDING_POSITION_SIZE = 200
# Rates older than this are unknown: no entry and no funding-based exit.
FUNDING_MAX_AGE_SEC = 300

# --- Pairs Reversion (cointegration-based) ---
PAIRS_ZSCORE_ENTRY = 1.5              # was 2.0
PAIRS_ZSCORE_EXIT = 0.0
PAIRS_ZSCORE_STOP = 3.5
PAIRS_LOOKBACK_HOURS = 48
PAIRS_CANDLE_INTERVAL = "1h"
# Correlation of hourly RETURNS over the lookback. Median is ~0.85 for BTC/ETH
# and ~0.67 for SOL/AVAX, so this floor catches decoupling.
PAIRS_MIN_CORRELATION = 0.55          # was 0.70
PAIRS_POSITION_SIZE_PER_LEG = 50
# Stop, trail and target of each single leg, for disasters only: the z-score is
# the real exit. In May-Dec 2026 data one leg moved over 3.5% in 26% (BTC/ETH)
# and 49% (SOL/AVAX) of the pair trades, but over 15% in at most about 1%.
PAIRS_LEG_STOP_PCT = 0.15

# --- Volatility Breakout (squeeze-based) ---
# Three stacked AND filters each at ~25-30% hit rate = ~2% firing probability.
# Relaxed: 1x ATR breakout (was 1.5), 1 squeeze bar (was 3), 1.2x volume (was 1.5).
BREAKOUT_ATR_MULT = 1.0               # was 1.5
BREAKOUT_SQUEEZE_BARS = 1             # was 3
BREAKOUT_VOLUME_MULT = 1.2            # was 1.5
BREAKOUT_CANDLE_INTERVAL = "15m"
BREAKOUT_LOOKBACK_CANDLES = 40

# --- Risk (research-calibrated) ---
POSITION_SIZE_USD = 50            # base per-trade size (pre-scalar)
MIN_POSITION_SIZE_USD = 25        # skip-trade floor; don't force a $25 trade
MAX_POSITION_SIZE_USD = 200       # was implicit $500 in risk.py — now aligned with daily loss limit
MAX_LEVERAGE = 5
SLIPPAGE_PCT = 0.01
TRAILING_STOP_PCT = 0.015
INITIAL_STOP_PCT = 0.020
TAKE_PROFIT_PCT = 0.035
NATIVE_STOP_WIDEN_MULT = 1.5      # native HL stops set 50% wider than software stops
                                   # (native are disaster-recovery only; software fires first)
MAX_CONCURRENT_POSITIONS = 5
MAX_DAILY_LOSS_USD = 100          # absolute fallback
MAX_DAILY_LOSS_PCT = 0.05         # 5% of account_value — preferred limit; uses whichever is stricter
REDUCE_ONLY_DRAWDOWN_PCT = 0.15   # 15% drop from peak equity -> no new entries
STOP_DRAWDOWN_PCT = 0.30          # 30% drop from peak equity -> close all & require `hyperagent resume`
MAX_EQUITY_AGE = 120              # seconds before equity is considered stale
MAX_TOTAL_EXPOSURE_MULT = 3.0     # gross notional cap = 3x account_value
MAX_NET_DIRECTIONAL_POSITIONS = 3 # max |longs - shorts| across all open positions
TRADE_COOLDOWN_DEFAULT = 300

# Correlation groups — expanded per audit: DOGE + XRP share retail/meme beta;
# "large-cap L1" basket captures BTC/ETH/SOL co-moves.
CORRELATED_GROUPS = [
    ["BTC", "ETH", "SOL"],
    ["AVAX", "SUI", "LINK"],
    ["XRP", "DOGE"],
]

# --- Regime Detection ---
REGIME_UPDATE_INTERVAL = 300
# Regime thresholds lowered to match strategy ADX gates. The regime
# classifier runs BEFORE trend/momentum's own ADX checks; if we leave
# trending=25/ranging=20 while the strategy gates are lower, the regime marks
# coins "ranging" and the strategy skips them before ever seeing its
# own looser gate. Keep REGIME_ADX_RANGING <= the strategies' ADX gates.
REGIME_ADX_TRENDING = 14          # was 25; lowered alongside TREND_ADX_THRESHOLD
REGIME_ADX_RANGING = 10           # was 20

STOP_LOSS_POLL_INTERVAL = 3
PRICE_POLL_INTERVAL = 5
STRATEGY_POLL_INTERVAL = 15

# --- Coaching / tuning suggestions ---
# After this many consecutive silent ticks (no signal), the Strategy tab
# shows a "Tuning suggestions" panel pointing at params to loosen. At the
# default 15s poll, 20 ticks = ~5 minutes.
SUGGESTIONS_STALE_TICKS = 20
# After this many, also hint at Funding Carry when a current funding rate is
# above its threshold. No other strategy is probed. 40 ticks = ~10 minutes.
SUGGESTIONS_STALE_TICKS_STRONG = 40
# Seconds between re-emitting the "Silent for Nm — see Tuning suggestions"
# dashboard log line. Users who missed the first line (joined mid-session,
# scrolled past it) get a fresh reminder at this cadence.
SUGGESTIONS_REPEAT_INTERVAL_SEC = 300

# --- Liquidation Cascade v2 ---
# PARKED: the strategy is not registered in app.py because no liquidation data
# source is wired up. See docs/ for candidate sources.
# Rolling window tracking the last N minutes of liquidation events per coin/direction
CASCADE_V2_WINDOW_MINUTES = 60           # look at last hour of liquidations
CASCADE_V2_MIN_EVENT_USD = 10_000        # ignore sub-$10k "dust" liquidations
CASCADE_V2_FETCH_LIMIT = 500             # events per request; grows if a poll is truncated

# Thresholds — tuned per asset class because BTC liquidates far more in absolute $
# These are the "X dollars liquidated in one direction in the last hour" triggers
CASCADE_V2_THRESHOLD_BTC_USD = 5_000_000    # $5M BTC liquidated in one direction
CASCADE_V2_THRESHOLD_ETH_USD = 2_000_000    # $2M ETH
# Alt coins see $150k cascades daily; $500k was rarely hit outside major moves.
CASCADE_V2_THRESHOLD_DEFAULT_USD = 150_000  # was 500_000 — expands alt-coin coverage

# Directional imbalance multiplier: one side must dominate the other by this factor
# e.g. 2.0 means longs-liquidated must be 2x shorts-liquidated for a LONG-cascade signal
CASCADE_V2_IMBALANCE_RATIO = 2.0            # was 3.0 — 2x dominance is still clearly one-sided

# Acceleration check: more recent 15-min volume should exceed X% of the full hour's
# average-per-quarter. This confirms cascade is still unfolding (not fading).
CASCADE_V2_ACCELERATION_THRESHOLD = 1.3  # last 15 min > 130% of hourly average

# Exit timing — cascades burn out within 1-3 hours
CASCADE_V2_MAX_HOLD_SECONDS = 3 * 3600   # 3 hours max

DASHBOARD_REFRESH_RATE = 1
