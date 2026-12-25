"""Persist trading state across restarts.

Only what cannot be re-read from the exchange is stored: open-position context
(stops, high-water marks, originating signal), entry orders in flight, trade
history, daily loss and cooldowns. The exchange stays the source of truth, so callers must run
risk.sync_with_exchange() after load_state().
"""

import json
import logging
import os
import tempfile
import threading
import time
from dataclasses import asdict, fields
from pathlib import Path
from typing import IO, Optional

from eth_account import Account

from hyperagent import config
from hyperagent.core.state import (
    ActivePosition, AgentState, PendingEntry, Signal, TradeRecord,
)

logger = logging.getLogger(__name__)

# Several workers save; without this an older snapshot could land last.
_save_lock = threading.Lock()


def state_path() -> Path:
    override = os.environ.get("HYPERAGENT_STATE_FILE")
    if override:
        return Path(override).expanduser()
    filename = "state-paper.json" if config.MODE == "paper" else "state-testnet.json"
    return Path.home() / ".config" / "hyperagent" / filename


def paper_account_path(state_file: Optional[Path] = None) -> Path:
    """Separate storage file for the paper exchange account (beside state)."""
    base = Path(state_file) if state_file is not None else state_path()
    return base.with_name("paper-account.json")


def ai_state_path(state_file: Optional[Path] = None) -> Path:
    """Persistent AI trader state (day-start equity, trades/day, lessons, failures)."""
    base = Path(state_file) if state_file is not None else state_path()
    return base.with_name("ai-state.json")


def ai_spending_path(state_file: Optional[Path] = None) -> Path:
    """Persistent AI API spending ledger ($3/day, $90/month, crash-safe reservations)."""
    base = Path(state_file) if state_file is not None else state_path()
    return base.with_name("ai-spending.json")


def ai_universe_path(state_file: Optional[Path] = None) -> Path:
    """Weekly-refreshed top-15 Hyperliquid perp universe for AI trader."""
    base = Path(state_file) if state_file is not None else state_path()
    return base.with_name("ai-universe.json")


def lock_state(path: Optional[Path] = None) -> Optional[IO]:
    """Claim the state file for this process. None if another one has it.

    The lock lasts until the returned file is closed, and the OS releases it
    even when the process is killed.
    """
    path = Path(os.path.realpath(path or state_path()))
    path.parent.mkdir(parents=True, exist_ok=True)
    file = open(path.with_name(f"{path.name}.lock"), "a")
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        logger.warning("Could not lock %s: %s", file.name, exc)
        file.close()
        return None
    return file


def atomic_write(path: Path, text: str) -> None:
    """Replace *path* in one step. The file is never readable by other users,
    not even briefly: mkstemp creates it with mode 0600."""
    path = Path(os.path.realpath(path))  # keep a symlinked file a symlink
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


def account_address() -> str:
    if config.MODE == "paper":
        return "paper"
    address = config.HL_MAIN_ADDRESS
    if not address and config.HL_AGENT_PRIVATE_KEY:
        address = Account.from_key(config.HL_AGENT_PRIVATE_KEY).address
    return address.lower()


def save_state(state: AgentState, path: Optional[Path] = None) -> None:
    with _save_lock:
        with state._lock:
            data = {
                "address": account_address(),
                "positions": [asdict(p) for p in state.positions],
                "pending_entries": [asdict(e) for e in state.pending_entries],
                "trade_history": [asdict(t) for t in state.trade_history],
                "daily_pnl": state.daily_pnl,
                "daily_date": state.daily_date,
                "total_trades": state.total_trades,
                "winning_trades": state.winning_trades,
                "last_trade_time": dict(state.last_trade_time),
                "killed_at": state.killed_at,
                "peak_equity": state.peak_equity,
                "drawdown_stopped": state.drawdown_stopped,
                "drawdown_stopped_at": state.drawdown_stopped_at,
            }
        # default: strategies compute with numpy, whose scalars json rejects.
        text = json.dumps(data, default=lambda o: o.item())
        atomic_write(Path(path or state_path()), text)


def load_state(state: AgentState, path: Optional[Path] = None) -> bool:
    """Restore *state* from disk. False (state untouched) if there is nothing
    usable; an unusable file is moved aside so the next save cannot destroy it.
    """
    path = Path(path or state_path())
    if not path.is_file():
        return False
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        address = str(data["address"])
        drawdown_stopped = bool(data.get("drawdown_stopped", False))
        loaded = {
            "positions": [_build(ActivePosition, p) for p in data["positions"]],
            # .get(): absent in files written before the field existed.
            "pending_entries": [
                _build(PendingEntry, e) for e in data.get("pending_entries", [])
            ],
            "trade_history": [_build(TradeRecord, t) for t in data["trade_history"]],
            "daily_pnl": float(data["daily_pnl"]),
            "daily_date": str(data["daily_date"]),
            "total_trades": int(data["total_trades"]),
            "winning_trades": int(data["winning_trades"]),
            "last_trade_time": {
                c: float(t) for c, t in data["last_trade_time"].items()
            },
            "killed_at": float(data.get("killed_at", 0.0)),
            "peak_equity": float(data.get("peak_equity", 0.0)),
            "drawdown_stopped": drawdown_stopped,
            "drawdown_stopped_at": float(data.get("drawdown_stopped_at", 0.0)),
            "drawdown_mode": "stopped" if drawdown_stopped else "normal",
        }
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        logger.error("State file %s is unusable: %s", path, exc)
        _move_aside(state, path, "corrupt")
        return False

    if address != account_address():
        _move_aside(state, path, f"other-account-{address[:10]}")
        return False

    with state._lock:
        for name, value in loaded.items():
            setattr(state, name, value)
    return True


def _build(cls, data: dict):
    # Ignore fields written by another version of the app.
    known = {f.name for f in fields(cls)}
    kwargs = {k: v for k, v in data.items() if k in known}
    if "signal" in kwargs:
        kwargs["signal"] = _build(Signal, kwargs["signal"])
    return cls(**kwargs)


def _move_aside(state: AgentState, path: Path, why: str) -> None:
    target = path.with_name(f"{path.name}.{why}-{int(time.time())}")
    try:
        path.replace(target)
        state.add_log(f"[INIT] WARNING: saved state not loaded ({why}), kept as {target}")
    except OSError as exc:
        state.add_log(f"[INIT] WARNING: saved state not loaded ({why}): {exc}")
