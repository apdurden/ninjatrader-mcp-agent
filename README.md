# ninjatrader-mcp-agent

Regulated-finance autonomous Micro E-mini Nasdaq-100 (`MNQ`) futures demo agent over official NinjaTrader Demo MCP (`OAuth 2.1 + PKCE`), wrapped in deterministic Python risk rails, CME calendar/macro blackouts, and schema-bound Gemini reasoning.

---

## Problem & Motivation

Autonomous LLM trading prototypes routinely fail in two predictable ways:

1. **Unbounded authority:** Asking a language model to size positions, select endpoints, or decide when to stop trading invites hallucinated quantities, unhedged overnight holds, or runaway loss streaks.
2. **LLM calls in the hot path:** Polling an LLM on every market tick adds latency, burns API quota on noise, and mixes deterministic market mechanics with fuzzy judgment.

This architecture separates **deterministic control** from **bounded judgment**. Pure Python owns OAuth endpoint pinning, CME session/holiday enforcement, Tier-1 macro blackouts, technical feature calculation, order validation, OCO bracket geometry, and hard kill-switches. Gemini (`google-genai` Interactions API) is invoked only at defined decision points with strict JSON schemas—and every proposal is re-validated by Python before reaching the Demo broker.

---

## Architecture

```mermaid
flowchart LR
    MCP["NinjaTrader Demo MCP\n(OAuth 2.1 + PKCE)"] --> Guard["Market, CME Calendar &\nMacro Blackout Guard"]
    Guard --> Scanner["Deterministic 1m/5m/15m\nSetup Scanner (<5ms)"]
    Scanner --> Analyst["Schema-Bound Gemini Analyst\n(Interactions API)"]
    Analyst --> Cage["Immutable Python\nHard Safety Cage"]
    Cage --> Brackets["Demo Broker\nOCO Bracket Orders"]
    Brackets --> Ledger["SQLite Ledger, MAE/MFE\n& EOD Review"]
```

### Core Components

| Module | Responsibility |
| --- | --- |
| [`mnq_agent/config.py`](mnq_agent/config.py) | `HardSafetyRails` immutable guardrail constants and env-backed `Config.from_env()` |
| [`mnq_agent/broker_mcp.py`](mnq_agent/broker_mcp.py) | Demo-pinned (`ALLOWED_DEMO_HOSTS`) OAuth 2.1 PKCE client, SSE/JSON-RPC transport, and locked token store |
| [`mnq_agent/calendar_guard.py`](mnq_agent/calendar_guard.py) | `America/New_York` RTH windows, US/CME equity-index holidays, 1:00 PM ET early closes, and Tier-1 macro blackouts |
| [`mnq_agent/indicators.py`](mnq_agent/indicators.py) | Incomplete-bar trimming, session VWAP, opening range, ATR/EMA/RSI, orderflow delta, and setup scanner |
| [`mnq_agent/risk_engine.py`](mnq_agent/risk_engine.py) | Pre-trade bracket validation, tick alignment, fee/slippage net R:R enforcement, and account circuit breakers |
| [`mnq_agent/brain.py`](mnq_agent/brain.py) | `GeminiInteractionsBrain` (`google-genai >= 3.5.0`, `store=False`, structured JSON schemas) and offline `MockBrain` |
| [`mnq_agent/engine.py`](mnq_agent/engine.py) | Lifecycle orchestration: `monitor_tick`, `scan_tick`, `emergency_flatten`, `run_morning_brief`, `run_eod_review` |
| [`mnq_agent/playbook.py`](mnq_agent/playbook.py) | Versioned playbook schema validation, safety clamping, archival, and rollback |
| [`mnq_agent/file_lock.py`](mnq_agent/file_lock.py) | Cross-platform advisory file locking (`fcntl.flock` on POSIX, `msvcrt.locking` on Windows) |
| [`mnq_agent/db.py`](mnq_agent/db.py) | WAL-mode SQLite persistence for state, AI decisions, trades, MAE/MFE, and daily P&L |
| [`mnq_agent/mcp_bridge.py`](mnq_agent/mcp_bridge.py) | Stdio-to-Streamable-HTTP MCP bridge sharing the auto-refreshing Demo OAuth token |

---

## Immutable Safety Rails

Nothing in `strategy_playbook.json`, environment configuration, or Gemini JSON outputs can weaken `HardSafetyRails` or override `assert_demo_only_url`:

| Guardrail | Enforced Value | Where Enforced |
| --- | --- | --- |
| **Broker Environment** | Demo-only (`env=demo`, `ALLOWED_DEMO_HOSTS` allowlist) | `broker_mcp.py`, `risk_engine.py` |
| **Instrument** | Active front-month CME `MNQ` only (`$2.00/pt`, `0.25` tick / `$0.50`) | `config.py`, `engine.py`, `risk_engine.py` |
| **Account Baseline & Drawdown Floor** | `$5,000.00` baseline; `20%` drawdown floor (`$4,000.00` equity pause) | `config.py`, `risk_engine.py` |
| **Daily Loss Kill-Switch** | `-$250.00` daily P&L triggers auto-flatten + same-day entry lockout | `risk_engine.py`, `engine.py` |
| **Position & Contract Caps** | Max `2` contracts total; max `1` concurrent open/working position | `config.py`, `risk_engine.py` |
| **Per-Trade Risk & Bracket Geometry** | `$90.00` max stop risk; `$98.00` max worst-case risk incl. `$1.80` RT fees + `2` ticks (`$1.00`) slippage; min `4.0` pt stop | `config.py`, `risk_engine.py` |
| **Minimum Net Reward:Risk** | `>= 1.50x` (or higher playbook threshold) **after** fees & slippage | `risk_engine.py`, `playbook.py` |
| **US RTH & Overnight Protection** | `9:30–16:00 ET` (`13:00 ET` early close); no new entries `15` min before close; hard flatten `3:55 PM ET` (`12:55 PM ET` early close) | `calendar_guard.py`, `risk_engine.py` |
| **Tier-1 Macro Blackouts** | `±10` min around FOMC / CPI / NFP; `±5` min around standard Tier-1 US releases | `calendar_guard.py`, `risk_engine.py` |
| **Playbook Parameter Clamping** | Out-of-bounds quantities, risk multipliers, or R:R targets are clamped deterministically | `playbook.py` |

---

## Offline Verification & Quickstart

The entire safety cage, CME calendar/macro guard, OAuth/MCP transport layer, cross-platform file locking, and Gemini Interactions schema parsing are verified offline without live broker credentials or API quota:

```bash
uv run --python 3.12 --group dev pytest -v
```

### Configuration & Example Playbook

1. Copy `.env.example` to `.env` (kept untracked by `.gitignore`) and supply `GEMINI_API_KEY` and `NT_DEMO_ACCOUNT`.
2. Copy `strategy_playbook.example.json` to `strategy_playbook.json` (also untracked) or generate `v1` from live Demo bars via `python -m mnq_agent.cli bootstrap-v1`.
3. Authenticate NinjaTrader Demo OAuth 2.1 locally via `python -m mnq_agent.mcp_auth login`.
4. Systemd unit and timer templates for Linux host deployment live under [`deploy/`](deploy/).

---

## Design Trade-offs & AI-Assisted Development Note

- **Deterministic Python vs. Agentic Tool Loops:** Restricting Gemini to schema-bound structured outputs (`store=False`) keeps order execution deterministic, auditable in SQLite, and resilient to malformed responses (`BrainError` never consumes daily evaluation quota).
- **File-Locked SQLite + OAuth Token Store:** Using a single WAL-mode SQLite database with cross-platform advisory locking (`file_lock.py`) avoids external database infrastructure while preventing timer collisions between 1-minute safety monitors and 5-minute scanners.
- **Advisory Single-User Scheduling:** Timers (`deploy/`) target single-host Demo supervision rather than high-frequency co-located execution; all entry brackets require multi-bar confirmation and broker-side OCO stop/target legs.

*Adam Durden led problem framing, system architecture, deterministic safety rails, and verification; built collaboratively with AI coding agents.*

---

## Notice

**All Rights Reserved — published strictly as an architecture and engineering showcase for portfolio review; not licensed for production, commercial, or live trading use.**

**Demo-Only & Not Financial Advice:** This repository is pinned strictly to NinjaTrader / Tradovate Demo endpoints and is provided purely as a software engineering demonstration. Nothing in this codebase constitutes financial, investment, or trading advice.
