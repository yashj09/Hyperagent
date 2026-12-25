# HyperAgent

[![PyPI version](https://img.shields.io/pypi/v/hyperliquidagent.svg)](https://pypi.org/project/hyperliquidagent/)
[![Python](https://img.shields.io/pypi/pyversions/hyperliquidagent.svg)](https://pypi.org/project/hyperliquidagent/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

**Autonomous Trading Terminal for Hyperliquid (testnet)**

HyperAgent is an interactive terminal-based trading agent that watches the market in real-time, detects trading opportunities using multiple strategies, executes trades autonomously, and manages risk with software and exchange-side stops — all from a single terminal interface.

You pick a strategy. You hit Start. It trades by itself.

> **No strategy here has a proven edge.** In replays on 50–200 days of real prices, none made money after fees. Treat this as a testbed.

## Quick Install (if you already have Python + pipx)

```bash
pipx install hyperliquidagent
hyperagent
```

First run launches a short setup wizard (asks for your main wallet address and an agent-wallet private key — see [Safety](#safety) below), then drops you into the TUI.

Upgrade any time:

```bash
pipx upgrade hyperliquidagent
```

**Never used Python before?** Jump to [Beginner Setup](#beginner-setup-no-python-no-problem) — it walks you through everything from scratch.

---

## ⚠️ Disclaimer

> **HyperAgent is experimental software provided "as-is" with no warranty of any kind.**
>
> - **Not financial advice.** Nothing in this project, its code, or its output constitutes financial, investment, or trading advice. Its signals can be wrong.
> - **Testnet only — for now.** This release signs exclusively on Hyperliquid *testnet*. Testnet USDC has no monetary value. Do **not** modify the code to point at mainnet unless you fully understand the risks and accept full responsibility for any losses.
> - **Trading is risky.** Automated trading strategies can and do lose money. Past performance of any strategy — backtested or live — is not indicative of future results. Liquidation cascades, funding flips, and breakout plays can move against you faster than stop-losses can react.
> - **Bugs happen.** This is experimental code. Expect edge cases, race conditions, and unhandled API errors. Review the source before running it, and never run it unattended with funds you cannot afford to lose.
> - **You are responsible.** By installing or running HyperAgent you acknowledge that all trades, gains, and losses executed through it are solely your responsibility. The authors and contributors accept no liability for any outcome.
> - **Compliance is on you.** Automated perpetual-futures trading may be restricted or regulated in your jurisdiction. Check your local laws before using this tool.

---

## Beginner Setup (no Python? no problem)

If you've never run a Python script, installed a CLI tool, or used a terminal before, follow this section from top to bottom. It takes ~10 minutes.

### 1. Prerequisites

You need three things on your computer:

1. **Python 3.10 to 3.14** — the language HyperAgent is written in
2. **pipx** — a tool that installs Python CLI apps cleanly (so they don't clash with anything else)
3. **A terminal** — Command Prompt / PowerShell on Windows, Terminal on macOS, any shell on Linux

You also need:
- A **crypto wallet** (MetaMask, Rabby, etc.) with a testnet-capable address
- ~10 minutes and an internet connection

### 2. Install Python

#### Windows

1. Go to [python.org/downloads](https://www.python.org/downloads/) and download the latest Python 3.14 installer (3.15 is not supported yet).
2. Run the installer. **Check the box that says "Add python.exe to PATH"** at the bottom of the first screen before clicking Install. This is the single most common thing beginners miss.
3. Open **PowerShell** (press `Win` key, type `powershell`, hit Enter) and verify:
   ```powershell
   python --version
   ```
   You should see `Python 3.12.x` or similar. If you see "command not found", close PowerShell, reopen it, and try again. If still broken, reinstall Python and double-check the PATH box.

#### macOS

Easiest path is [Homebrew](https://brew.sh):

```bash
/bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"
brew install python@3.14
python3.14 --version
```

#### Linux

Most distros ship Python 3. Verify with `python3 --version`. If missing:

```bash
# Debian/Ubuntu
sudo apt update && sudo apt install python3 python3-pip python3-venv
# Fedora
sudo dnf install python3 python3-pip
```

### 3. Install pipx

`pipx` installs command-line Python tools into their own sandbox so they don't break each other.

#### Windows (PowerShell)

```powershell
python -m pip install --user pipx
python -m pipx ensurepath
```

**Close and reopen PowerShell** after this. `ensurepath` adds pipx to your PATH, but existing shells won't see the change.

#### macOS

```bash
brew install pipx
pipx ensurepath
```

If Homebrew's default Python is 3.15, install with `pipx install --python python3.14 hyperliquidagent`.

#### Linux

```bash
python3 -m pip install --user pipx
python3 -m pipx ensurepath
```

Verify pipx works by running `pipx --version` in a fresh terminal window.

### 4. Install HyperAgent

Now the actual app. In your terminal:

```bash
pipx install hyperliquidagent
```

You should see pipx download the package and print something like `installed package hyperliquidagent 0.1.x`. If you ever need to update:

```bash
pipx upgrade hyperliquidagent
```

### 5. Get Testnet USDC

HyperAgent only trades Hyperliquid **testnet**, which uses play-money USDC. To fund your testnet wallet:

1. Visit [app.hyperliquid-testnet.xyz](https://app.hyperliquid-testnet.xyz).
2. Connect your wallet (MetaMask, Rabby, etc.).
3. Click the faucet / "Claim testnet USDC" option. You'll get free testnet funds — no real money moves.

### 6. Generate an Agent Wallet (read this carefully)

HyperAgent **never** asks for your main wallet's private key. Instead, you create a disposable "agent key" that can only place/cancel trades — Hyperliquid's exchange itself blocks it from withdrawing funds.

1. Go to [app.hyperliquid-testnet.xyz/API](https://app.hyperliquid-testnet.xyz/API).
2. Click **Generate**.
3. A `approveAgent` transaction pops up in your wallet. Sign it with your main wallet — this tells Hyperliquid "this agent key is allowed to trade on my behalf."
4. Copy the **agent private key** shown on screen (long hex string starting with `0x…`). Save it somewhere safe for now; you'll paste it into the wizard in step 7.
5. Also copy your **main wallet address** (the public `0x…` address you signed with).

You can revoke the agent key any time from the same page — one click, no email, no support ticket.

### 7. Run the Setup Wizard

In your terminal:

```bash
hyperagent
```

The wizard will prompt you, one at a time, for:

| Prompt | Paste here |
|---|---|
| Main wallet address | The `0x…` public address from step 6 |
| Agent private key (hidden) | The agent key from step 6 |

Input is hidden for sensitive fields (you won't see the key as you type/paste — that's normal).

When done, HyperAgent saves config to:
- **Windows**: `C:\Users\<you>\.config\hyperagent\.env`
- **macOS/Linux**: `~/.config/hyperagent/.env`

…with restrictive file permissions (`chmod 600` on Unix).

### 8. Trade

You'll land in the TUI. Pick a strategy from the dropdown, hit **Start**, and watch it go. Use the keybindings below to navigate.

To reconfigure later (for example to rotate keys):

```bash
hyperagent setup
```

### Troubleshooting

- **`hyperagent: command not found`** after `pipx install` — close and reopen your terminal. If still missing, run `pipx ensurepath` again, then reopen.
- **`'utf-8' codec can't decode byte …`** on startup — your `.env` file got saved with non-UTF-8 encoding (common on Windows if edited in Notepad with a legacy codepage). Delete it and re-run `hyperagent setup`:
  - Windows: `del C:\Users\<you>\.config\hyperagent\.env`
  - macOS/Linux: `rm ~/.config/hyperagent/.env`
- **Python not found on Windows** — reinstall Python and make sure "Add python.exe to PATH" is checked. Or use `py -3` instead of `python`.
- **`pipx install` fails with SSL errors** — you're behind a corporate proxy; try from a personal network.

## Safety

- **Testnet or paper only.** `HYPERAGENT_MODE=testnet` (default) signs only on Hyperliquid testnet. `HYPERAGENT_MODE=paper` uses live mainnet market data with pretend money — no key, no wizard, no signing, and no `/exchange` requests. There is no mainnet trading mode; any other `HYPERAGENT_MODE` value exits immediately.
- **Agent-wallet only — you never paste your main private key.** In testnet mode, HyperAgent uses Hyperliquid's native "agent wallet" feature. You generate an agent key on [app.hyperliquid-testnet.xyz/API](https://app.hyperliquid-testnet.xyz/API), sign one approval transaction with your main wallet, and paste only the agent key into the wizard. Hyperliquid's exchange enforces that agent keys **cannot withdraw funds** — only place and cancel trades. The wizard checks that the key really is an approved agent of your account.
- **Revocable any time.** If you ever want to cut off the bot, click "Revoke" on the same Hyperliquid page.
- **The exchange is the source of truth.** Positions are compared with Hyperliquid about every 30 seconds. A close counts only once the exchange confirms it, and entries are refused while anything is uncertain (positions, balance, prices, clock).
- **Every position gets a stop on the exchange.** If Hyperliquid refuses it, the position is closed. These stops stay active when the app is closed, but trailing stops and strategy exits need it running.
- **Peak drawdown limits (both modes).** The highest known equity is saved to disk. At 15% below peak (`REDUCE_ONLY_DRAWDOWN_PCT`), new entries pause until equity recovers above that line. At 30% below peak (`STOP_DRAWDOWN_PCT`), all positions are closed and entries stay blocked across restarts until you run `hyperagent resume` (which asks for confirmation and resets the peak to current equity). The daily loss limit (stricter of $100 or 5% of equity) still applies alongside this. On testnet, deposits, withdrawals, and transfers are not automatically adjusted out of peak equity because Hyperliquid's non-funding ledger delta schemas vary across account abstraction modes; a withdrawal can look like a drawdown (run `hyperagent resume` if needed) and a deposit raises the peak. Paper mode has no deposits or withdrawals.
- **Decision records.** Both modes write append-only monthly JSONL records (`records-<mode>-YYYY-MM.jsonl`) beside the state file covering every signal, refusal, order, fill, exit, funding payment, limit change, and restart (never private keys). A failed write is logged once, blocks new entries, and never stops exits. Run `hyperagent report` to recompute balance and results purely from the records and verify agreement to the cent (against `paper-account.json` in paper mode, or against closed trades since the first record in `state-testnet.json` on testnet, seeding any pre-record open positions from the first restart record and noting excluded open-position fees or older trades).
- **Restarts are safe.** Open positions, trade history, peak equity, drawdown stop state, daily loss and unconfirmed orders are saved to disk. Paper mode keeps its simulated exchange account (`paper-account.json`) and bot state (`state-paper.json`) separate from testnet files. Only one instance can run per state or paper account file.

## Paper Trading

Run against real mainnet prices and live order books without a key or testnet wallet:

```bash
HYPERAGENT_MODE=paper HYPERAGENT_ENABLED_STRATEGIES=momentum hyperagent
```

- Uses live mainnet `l2Book` (walking levels up to the slippage limit with partial fills), 0.045% taker fees, mark-price SL/TP triggers, hourly mainnet funding rates, and maintenance-margin liquidation. Unsettled funding hours (including rates published late, transient fetch failures, or positions closed right after the hour) are saved on disk with the size and oracle price held at the hour and retried with exponential backoff (up to 5 minutes), giving up with a log and decision record if a later hour is published, the coin is delisted, or 24 hours pass.
- On restart after downtime, or after a sleep or network outage longer than 90 seconds while running with open positions, catches up chronologically using 1-minute mainnet candles (falling back to coarser intervals with a log notice if the exchange returns empty or incomplete 1m data) and `fundingHistory` before matching any new order; if a candle touches both stop and target, the stop is assumed. Transient candle or funding fetch errors fail closed (blocking entries and retrying with backoff) rather than skipping the gap; coins that permanently return no data are logged and skipped. Verified active timestamps are saved at least once per minute while positions are open, and closing or placing/cancelling orders never advances them across unchecked time.
- Starting balance defaults to `$100` (`HYPERAGENT_PAPER_BALANCE`). Changing it later has no effect on an existing paper account until you run `hyperagent paper-reset`, which archives old paper files after confirmation without deleting them.

### Commands

| Command | Description |
|---------|-------------|
| `hyperagent` | Launch the TUI (testnet by default, or paper with `HYPERAGENT_MODE=paper`) |
| `hyperagent setup` | Run the testnet agent-wallet setup wizard |
| `hyperagent report` | Recompute balance and PnL from monthly JSONL decision records (with AI API cost shown separately) and check agreement to the cent |
| `hyperagent resume` | Clear a 30% peak drawdown stop after confirmation and reset peak equity to current equity |
| `hyperagent paper-reset` | Archive paper state, paper account, decision records and the AI trader's memory after confirmation (its API spending keeps counting) |
| `hyperagent ai-check` | Paper mode only: build the real AI trader input, print its size and worst-case cost without calling Claude. Add `--call` (asks confirmation) to run one dry-run call and show what each action would do without trading |

## AI Trader (Paper Only — Experimental)

> **Experimental testbed — not financial or trading advice.** AI Trader has no proven edge and is restricted strictly to `HYPERAGENT_MODE=paper`. No setting can enable it on testnet or mainnet.

### What it does
- **Claude decides; code enforces.** Once an hour at a fixed minute (only while started), `claude-opus-5-6` receives the current paper account state, live mainnet market metrics for the top 15 Hyperliquid perps by 7-day traded value (refreshed weekly), open positions with their written plans, recent refusals, past lessons, and recent closed trades, and returns a structured JSON decision (`open`, `close`, `reduce`, `tighten_stop`, or do nothing).
- **Hard guardrails in code (`core/ai_limits.py`).** Every answer is checked in code and anything outside a limit is **refused, never adjusted**, recorded, and shown to Claude next time:
  - Peak drawdown: 15% pauses new opens; 30% closes all positions until `hyperagent resume`.
  - UTC day loss: 6% of 00:00 UTC equity (open positions included, saved to disk) pauses new opens.
  - Risk per trade: at most 3% of equity lost at the stop, including both 0.045% taker fees and 0.2% slippage.
  - Leverage & count: at most 2x equity total, 1x per coin, 3 concurrent positions, and 6 opened trades per UTC day (persisted across restarts).
  - Stops, targets & time: stops 1%–8% from entry placed at that exact price on the paper exchange (no widening, no trailing stop); stops may only tighten towards price (new stop placed before old stop cancelled); target at most 50%; max holding time 7 days, enforced by code even when Claude is unreachable.
  - Freshness & reliability: inputs older than 2 minutes skip the call; opens are ignored if the answer is older than 2 minutes or price moved over 0.5%; 3 failed or invalid answers in a row pause opens until a valid answer arrives.
- **Exclusive when active.** When `ai_trader` is enabled, it is the only strategy allowed to open trades.

### How to switch it on

```bash
HYPERAGENT_MODE=paper \
HYPERAGENT_ENABLED_STRATEGIES=ai_trader \
HYPERAGENT_ANTHROPIC_API_KEY=sk-ant-api03-... \
hyperagent
```

To inspect the input size and worst-case call cost first without calling Claude:

```bash
HYPERAGENT_MODE=paper hyperagent ai-check
```

The API key is read **only** from `HYPERAGENT_ANTHROPIC_API_KEY` (ambient `ANTHROPIC_API_KEY`, OAuth subscription tokens `sk-ant-oat*`, admin keys `sk-ant-admin*`, and local Anthropic profiles are refused or ignored), and requests go only to `https://api.anthropic.com`.

### Costs
- **API spending caps:** hard-capped in code at **$3 per UTC day** and **$90 per UTC month**, persisted to `ai-spending.json` with cross-process file locking. Before every call the worst-case cost (conservative input token estimate at $4/M + full `max_tokens=16000` at $20/M, with `max_retries=0`) is reserved on disk; after the call real `usage` (including cache fields) is booked. A crash mid-call leaves the reservation booked; an unreadable spending or AI state file fails closed.
- **Reported separately:** expected hourly usage is roughly $50–$60/month in API spend. `hyperagent report` always reports AI calls and API cost separately and never mixes API cost into the paper trading balance.

---

## What It Does

1. **Watches** — live prices, funding rates and open interest from Hyperliquid mainnet
2. **Thinks** — runs the selected strategy on closed candles
3. **Decides** — trades only if the signal passes its threshold and every risk check
4. **Executes** — sends market orders on Hyperliquid testnet and places stop-loss and take-profit orders on the exchange
5. **Protects** — checks every position every 3 seconds against its stop, trailing stop and target
6. **Reconciles** — notices when the exchange closed something, and books real fills, fees and funding

---

## Architecture

```
 Mainnet data (read-only)                    Testnet account (trading)
 prices, candles, funding                    orders, positions, fills
          │                                           ▲ │
          ▼                                           │ ▼
   Strategies ──signal──> Entry gates ──> Client ─────┘ Account sync (30s)
                              │                              │
                              ▼                              ▼
                        Risk manager <────── positions, PnL, limits
                  (stops every 3s, one close path)
                              │
                              ▼
                     State file on disk ──> Terminal UI
```

---

## Trading Strategies

All strategies are disabled by default because none has a proven edge after fees; set `HYPERAGENT_ENABLED_STRATEGIES` (comma-separated keys: `trend_follower`, `momentum`, `funding_carry`, `volatility_breakout`, `pairs_reversion`, or `ai_trader` in paper mode only) to enable one for testing.

| Strategy | What it does |
|----------|-------------|
| **Trend Follower** | 4h ADX and EMA trend with pullback entries and ATR-based stops |
| **Momentum** | Weighted score of RSI, MACD, EMA, Bollinger %B, volume momentum and a 4h confirmation |
| **Funding Carry** | Trades against extreme hourly funding. Not hedged, and rarely triggers at default settings |
| **Volatility Breakout** | 15m Bollinger squeeze, then a breakout confirmed by volume |
| **Pairs Reversion** | BTC/ETH and SOL/AVAX spread reversion, with the hedge sized by the measured hedge ratio |
| **AI Trader** | Paper mode only (experimental): hourly Claude decisions inside hard code-enforced guardrails |

A sixth strategy, **Liquidation Cascade**, is in the code but parked: it needs a market-wide liquidation feed, and none is connected.

XRP and LINK are in the default coin list but aren't listed on Hyperliquid testnet, so they are skipped.

---

## Run from source (contributors)

```bash
git clone https://github.com/yashj09/Hyperagent
cd Hyperagent/hyperagent
python3 -m venv venv && source venv/bin/activate
pip install -e ".[dev]"
pytest          # no network or keys needed
hyperagent
```

---

## Keybindings

| Key | Action |
|-----|--------|
| `d` | Dashboard |
| `s` | Strategy Config |
| `j` | Trade Journal |
| `n` | Analytics |
| `k` | Kill all positions |
| `q` | Quit |

---

## Environment Variables

| Variable | Required | Description |
|----------|----------|-------------|
| `HYPERAGENT_MODE` | No | `testnet` (default) or `paper`. Any other value stops with an error (no mainnet mode exists) |
| `HYPERAGENT_PAPER_BALANCE` | No | Starting USDC balance for a new paper account (default `100`). Ignored once the paper account exists until `hyperagent paper-reset` |
| `HL_MAIN_ADDRESS` | Testnet only | Your main wallet address (0x…, public) |
| `HL_AGENT_PRIVATE_KEY` | Testnet only | Agent wallet private key from Hyperliquid — **never your main key** |
| `HYPERAGENT_ENABLED_STRATEGIES` | No | Comma-separated strategy keys allowed to open trades (`trend_follower`, `momentum`, `funding_carry`, `volatility_breakout`, `pairs_reversion`, or `ai_trader` in paper mode only). Empty by default — all strategies disabled |
| `HYPERAGENT_ANTHROPIC_API_KEY` | AI Trader only | Dedicated Anthropic API key for `ai_trader` (paper mode only). Ambient logins, `sk-ant-oat*`, and `sk-ant-admin*` keys are refused |
| `HYPERAGENT_ENV_FILE` | No | Override config file location |
| `HYPERAGENT_STATE_FILE` | No | Override where positions and trade history are saved (default `~/.config/hyperagent/state-testnet.json` or `state-paper.json`). The log file, monthly decision records, and `paper-account.json` sit beside it |

---

## Project Structure

```
hyperagent/
├── src/hyperagent/
│   ├── app.py            # Entry point, background workers, entry gates
│   ├── config.py         # All tunable constants
│   ├── core/             # Exchange client, risk manager, saved state, candles, regime
│   ├── strategies/       # One file per strategy
│   ├── tui/              # Screens and widgets
│   └── onboarding/       # Setup wizard
└── tests/
```
