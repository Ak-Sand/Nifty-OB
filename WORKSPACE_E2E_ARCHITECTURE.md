# Nifty-OB Workspace — End-to-End Architecture & Folder Map

> **Purpose:** Technical reference of the cleaned workspace layout (`crypto_automation/`, `local_llm_agent/`, `nifty_automation/`), what is handled by deterministic Python vs. local Ollama LLMs (`qwen2.5-coder:14b` & `qwen2.5:14b`), and end-to-end execution/reconciliation flows.

---

## 1. Workspace Directory Structure

```text
Nifty-OB/
├── crypto_automation/          # (formerly project-atm/) BTC live + ETH shadow options desk (:8787)
│   ├── agents/                 # Strategist, Entry, ExecutionAuditor, Principal, Dashboard/Telegram bridges
│   ├── broker/                 # Delta Exchange India REST client (delta_client.py)
│   ├── config/                 # settings.py, settings.yaml
│   ├── dashboard/              # FastAPI UI & API (app.py, static/index.html)
│   ├── data/                   # atm.db (spreads, closed_trades, decisions, pending_actions, execution_incidents)
│   ├── execution/              # spread_executor.py, reconciler.py, optimum_exit.py, action_runner.py
│   ├── logs/                   # factory.log, dashboard.log, supervise.log
│   ├── memory/                 # daily_journal.py
│   ├── notifications/          # telegram_bot.py (inline buttons + alerts)
│   ├── prompts/                # Strategist, entry, and execution audit prompts
│   ├── quant/                  # structure_brief.py, strike_engineer.py, probability_scorer.py, regime_backtester.py, session_schedule.py
│   ├── risk/                   # guardrails.py (CRO defined-risk & correlation limits)
│   ├── schemas/                # contracts.py (Pydantic schemas)
│   ├── scripts/                # supervise.py (caffeinate supervisor for main.py + uvicorn)
│   ├── storage/                # database.py (async SQLite layer)
│   └── main.py                 # Trading factory loop (scan every 60s when FLAT, monitor every 5s when OPEN)
│
├── local_llm_agent/            # (formerly akash-llm-agent/) Akash OS Multi-Entity AI Engine (:8790 standalone / embedded in :8787)
│   ├── akash_llm/
│   │   ├── entities/           # BaseEntity, TradingEntity, DevEntity, AstroEntity, GeneralEntity, ScrumMasterEntity
│   │   ├── prompts/            # base_grounding.txt, router_system.txt, trading_* state-machine prompts, dev/astro/general/scrum
│   │   ├── tools/              # registry.py, desk_tools.py, code_tools.py, astro_tools.py, ticket_tools.py
│   │   ├── assistant.py        # Unified request facade routing through router.py
│   │   ├── client.py           # Ollama client with ReAct tool loop, retry, trace & SFT logging
│   │   ├── coding_agent.py     # Verified file patching & pytest execution
│   │   ├── config.py           # Per-entity model, temp, num_ctx=8192, num_predict=900, history_window=4
│   │   ├── journal.py          # Daily/post-mortem journal & fact extraction
│   │   ├── memory.py           # UnifiedMemoryFabric (core markdown + SQLite episodic memory)
│   │   ├── router.py           # ChiefOfStaffRouter (/trade, /dev, /astro, /life, /scrum, MULTI)
│   │   └── server.py           # Standalone FastAPI server (/chat, /route, /health, /memory, /api/tickets)
│   ├── data/                   # personal_memory.md, tickets.json, standalone SQLite memory
│   ├── logs/                   # llm_trace.jsonl, sft_dataset.jsonl
│   ├── tests/                  # Routing, grounding, client/memory, scrum tests
│   └── BACKLOG.md              # Auto-synced Kanban sprint backlog
│
├── nifty_automation/           # (formerly nifty_3layer_system/) NIFTY/BANKNIFTY/SENSEX Dhan trading desk (:8000)
│   ├── webapp/                 # FastAPI app.py (:8000), static UI (equal-half 5m/15m index charts + R:R + ATM bracket executor)
│   ├── gann/                   # Gann Square of 9, CPR cockpit, auto_live_entry helpers
│   ├── integrations/           # DhanAPIClient, DhanOrderClient, DhanWebSocket, FuturesResolver
│   ├── intelligence/           # Adaptive trend, entry quality, failure analyzer, parameter learner, news_agent
│   ├── ml_models/              # XGBoost live_predictor, feature_engineer (74 features), data_extractor
│   ├── deployment/macos/       # start-dashboard.sh, stop-dashboard.sh
│   ├── data/                   # trading_metrics.db, position_risk.json, trading_mode.json, dashboard.log
│   └── tests/                  # Index bracket execution, position risk API, feed/exit tests
│
├── .github/workflows/          # ci.yml & release.yml (targeting nifty_automation/)
├── scripts/                    # setup_github_envs.sh
└── WORKSPACE_E2E_ARCHITECTURE.md
```

*(Note: `crypto_automation/.venv` links `local_llm_agent/` via editable `akash_llm_agent.pth`, exposing the `akash_llm` Python package without duplication.)*

---

## 2. High-Level Topology

```mermaid
flowchart TB
    subgraph Mac["MacBook Runtime"]
        subgraph Crypto["crypto_automation/ (scripts/supervise.py)"]
            Factory["crypto_automation/main.py<br/>Factory Loop (60s scan / 5s MTM / 10s recon)"]
            Dash["crypto_automation/dashboard/app.py<br/>ATM Desk UI (:8787)"]
            DB[("SQLite: crypto_automation/data/atm.db")]
        end

        subgraph Agent["local_llm_agent/akash_llm/"]
            OS["Akash OS Engine<br/>Router + 5 Entities + ReAct"]
            Mem[("personal_memory.md + tickets.json")]
        end

        subgraph Nifty["nifty_automation/"]
            NiftyApp["webapp/app.py (:8000)<br/>Dhan + Index Bracket ATM Executor"]
            NiftyDB[("nifty_automation/data/trading_metrics.db")]
        end
    end

    Ollama["Local Ollama (:11434)<br/>qwen2.5-coder:14b (Decisions)<br/>qwen2.5:14b (Chat / Sentinel)"]
    Delta["Delta Exchange India<br/>api.india.delta.exchange"]
    Dhan["Dhan API & WebSocket<br/>api.dhan.co"]
    TG["Telegram Bot API<br/>(Alerts + Approve/Reject Buttons)"]

    Factory <-->|"Signed REST Orders / Live Positions / MTM"| Delta
    Factory <-->|"Strategist, Entry, Audit, Sentinel"| Ollama
    Factory <-->|"Alerts, Pending Actions, Chat"| TG
    Dash <-->|"Chat / Live State / Commands / Sprint Board"| OS
    Factory -->|"Telegram Free-Text Q&A"| OS
    OS <-->|"Multi-Turn ReAct Tools"| Ollama
    OS -->|"Read-Only Exchange Proof & DB Tools"| Delta
    Factory <--> DB
    Dash <--> DB
    OS <--> Mem
    NiftyApp <-->|"Live Ticks & Orders"| Dhan
    NiftyApp <--> NiftyDB
```

---

## 3. Crypto Automation Responsibility Matrix (`crypto_automation/` + `local_llm_agent/`)

| Stage / Capability | Handled By | Exact Module | Uses LLM? |
| :--- | :--- | :--- | :--- |
| **Process Supervision** | Python | `crypto_automation/scripts/supervise.py` | No |
| **Entry Schedule Triggers** (`:05` hourly + `09:30`, `13:50`, `19:35` IST) | Python | `crypto_automation/quant/session_schedule.py` | No |
| **Blackouts & Market Indicators** (`expected_move_1sd_usd`, IV pct, IV-RV, 25d skew, OI walls, 30m BTC funding, 13:30–14:00 UTC US open) | Python | `crypto_automation/quant/structure_brief.py` | No |
| **90-Day Regime Backtest Stats** | Python | `crypto_automation/quant/regime_backtester.py` | No |
| **Regime Classification, Strategy Candidates & Tactical Bounds** | **Local LLM** (`qwen2.5-coder:14b`) + Python clamps | `crypto_automation/agents/structure_news_agent.py` | **Yes (Call #1)** |
| **14–16 DTE Strike Selection, PoP (`>= 65%`), EV & Sizing** | Python Quant | `crypto_automation/quant/strike_engineer.py`, `probability_scorer.py` | No |
| **Defined-Risk & Correlation CRO Guardrails** (`BTC` live + `ETH` shadow) | Python | `crypto_automation/risk/guardrails.py` | No |
| **Entry Confirmation / Thesis** | **Local LLM** (`qwen2.5-coder:14b`) + Python veto | `crypto_automation/agents/entry_agent.py`, `principal.py` | **Yes (Call #2)** |
| **Fresh Per-Leg Preflight, Wing-First Execution & Emergency Unwind** | Python | `crypto_automation/execution/spread_executor.py` | No |
| **Post-Trade Execution Cross-Verification** (`HEDGED` vs `NAKED_ALERT`) | **Local LLM** (`temp=0.0`) | `crypto_automation/agents/execution_auditor.py` | **Yes (Call #3)** |
| **Open-Trade MTM & Hard Exits** (`tp_55`, `1.3x` credit SL / `60%` max loss, `dte <= 3`, `mfe_protect`) | Python (every `5s`) | `crypto_automation/main.py` (`manage_open`), `execution/optimum_exit.py` | No |
| **Event-Driven Hourly Position Sentinel** (`60m` or spot/IV/mismatch trigger) | **Akash OS LLM** (`qwen2.5:14b`) | `local_llm_agent/akash_llm/entities/trading_entity.py` | **Yes (Hourly/Event)** |
| **Exchange-First Reconciliation & Ghost Purge** | Python (every `10s`) | `crypto_automation/execution/reconciler.py` | No |
| **Pending Action Queue (`Approve` / `Reject` Execution)** | Python + UI/Telegram | `crypto_automation/execution/action_runner.py` | No |
| **Dashboard + Telegram Chat, Entity Routing & Live Verification** | **Akash OS LLM** + ReAct | `local_llm_agent/akash_llm/router.py`, `entities/*`, `tools/desk_tools.py` | **Yes (ReAct)** |

---

## 4. End-to-End Automated Trade Flow (`crypto_automation/`)

### A. Entry Flow (`factory_loop` -> `try_deploy` in `crypto_automation/main.py`)
1. **Trigger Gate (`resolve_strategist_slot`):** Polled every `60s` while `FLAT`. Fires once per hour in `[HH:05, HH:20)` IST (`hourly_strategist: true`) plus fixed `09:30`, `13:50`, `19:35` IST slots (or anytime on manual `/scan`). Blocked if a spread is already open or `Principal.can_enter()` returns False (`paused`, `kill_switch`, `untracked_exchange_position`, or `30m` cooldown).
2. **Market Data + Quant Brief + 90d Backtest:** Fetches BTC candles/tickers (`ETH` scan-only), computes `StructureBrief`, evaluates blackouts, and runs `run_90d_regime_backtest()`.
3. **LLM Call #1 — Strategist (`structure_signal`):** Sends `StructureBrief`, 90d backtest stats, and last 3 trade lessons to `qwen2.5-coder:14b`. Returns `candidate_strategies` (`0–3` from `BULL_PUT_SPREAD`, `BEAR_CALL_SPREAD`, `IRON_CONDOR`) and optional clamped tactical overrides (`risk_scale`, `target_delta`, `wing_width_usd`).
4. **Quant Scoring (`select_best_strategy`):** Scores `14–16` DTE Friday expiries (`dte_window: [14, 16]`), checks `min_win_probability >= 0.65`, EV, bid-ask width (`max_bid_ask <= 0.15`), and CRO risk limits (`max_lots=1`, `risk_pct_equity=0.15`, `max_portfolio_risk_pct=0.25`).
5. **LLM Call #2 — Entry Confirmation (`entry_decision`):** Votes `ENTER` or `STAND_ASIDE` with thesis.
6. **Fresh Preflight & Atomic Execution (`SpreadExecutor.deploy`):**
   - Receives `tickers=None` so `preflight_liquidity_check` fetches **fresh post-LLM per-leg quotes in parallel** via `client.get_ticker(leg.symbol)` (avoiding pre-LLM stale-tick timeouts), falling back to `get_tickers` if needed.
   - Places **protective long wings first** (verified within `15s`), then **short legs** (`15s`). If any leg fails to fill, cancels resting orders, closes filled legs aggressively (`2%` slippage buffer, up to 3 retries), logs to `execution_incidents`, and alerts Telegram.
7. **Post-Trade Audit (`audit_spread_execution`):** Queries live Delta `/v2/positions/margined` + `/v2/orders`, runs `ExecutionAuditor` (`temperature=0.0`), and persists `audit_status` (`HEDGED` / `NAKED_ALERT`) in `atm.db`.

### B. Live Monitoring, Reconciliation & Exit (`manage_open` + `reconciler.py`)
1. Runs every `5s` deterministically: evaluates `55%` TP (`tp_55`), `1.3x` credit SL / `60%` max loss (`stop`), `50%` MFE giveback (`mfe_protect`), `35%` time harvest, and forced close at `dte <= 3`.
2. **Exchange-First Reconciler (every `10s`):**
   - Compares signed Delta positions/orders against `atm.db`.
   - Auto-purges ghost `open` DB spreads older than `60s` when Delta holds `0` positions and `0` open orders (`reconciled_no_exchange_position`).
   - Suppresses theoretical DB PnL whenever `in_sync=False` and displays live `exchange_upnl`.
   - Blocks new entries (`untracked_exchange_position`) if Delta holds positions missing from `atm.db`.
3. **Hourly / Event-Driven Sentinel (`TradingEntity`):** Fires every `60m` while `OPEN` or immediately on reconciliation mismatch, spot within `2.5%` of a short strike, IV spike `> 15%`, or HTF flip; pushes `[FACTS_EXTRACTED]` + `[VERDICT]` card to Telegram & Dashboard.
4. **Pending Action Queue (`pending_actions`):** `propose_order_action` (`CLOSE_ORPHAN`, `FLATTEN_SPREAD`, `BOOK_PROFIT`, `CANCEL_ORDER`) persists 5-minute TTL actions with 1-tap **Approve / Reject** buttons in Telegram & Dashboard (`/api/actions/{id}/approve|reject`).

---

## 5. Akash OS Multi-Entity Architecture (`local_llm_agent/`)

Served via `crypto_automation` Dashboard (`POST /api/agent/chat`), Telegram free-text, and standalone API (`local_llm_agent/akash_llm/server.py`, default `:8790`).

1. **Intent Router (`akash_llm/router.py`):** Classifies queries into `TRADING`, `DEV`, `ASTRO`, `GENERAL`, `SCRUM` (`/scrum`, `/sprint`, `/board`), or `MULTI` (`/trade`, `/dev`, `/astro`, `/life` shortcuts).
2. **Ground-Truth Hierarchy (`prompts/base_grounding.txt` & `entities/base.py`):**
   - **Priority 1:** Direct tool outputs + compact `LIVE_STATE` (`< 400` tokens).
   - **Priority 2–4:** User corrections in current turn > persistent memory (`data/personal_memory.md` + SQLite facts) > timestamp-tagged `history[-4:]`.
3. **State-Machine Prompt Switching (`entities/trading_entity.py`):**
   - Conversational Q&A loads `trading_qa_system.txt`; structured Sentinel/Origination audits swap prompts strictly by verified state: `NO_LIVE_POSITIONS`, `LIVE_POSITIONS_DETECTED`, or `MISMATCH_OR_ORPHAN`.
4. **RBAC Tools (`akash_llm/tools/registry.py`):**
   - `TRADING` (`temp=0.15`): `verify_live_exchange_positions`, `tail_service_logs`, `query_trade_db`, `propose_order_action`.
   - `DEV` (`temp=0.20`): `list_repo_files`, `read_project_file`, `search_code`, `git_status_diff`, `run_tests`, `apply_code_patch`, `apply_yaml_patch`.
   - `ASTRO` (`temp=0.35`): `compute_vedic_chart`, `compute_birth_and_current_transits` (Sidereal Lahiri, Sep 19, 1996, Coimbatore).
   - `GENERAL` (`temp=0.40`): `search_memory`, `save_memory_fact`.
   - `SCRUM`: `list_tickets`, `create_ticket`, `update_ticket_status` (pytest-gated `DONE` transitions, backed by `data/tickets.json` + `BACKLOG.md` and UI `/board`).

---

## 6. Nifty Automation Desk (`nifty_automation/`)

Separate standalone FastAPI + Dhan WebSocket server (`http://127.0.0.1:8000`, `deployment/macos/start-dashboard.sh`) for Indian index options (`NIFTY`, `BANKNIFTY`, `SENSEX`):
- **Charts Workspace:** Equal-half side-by-side `5m` & `15m` Index charts above equal-half `CE` & `PE` premium charts, paired with Gann Square of 9.
- **Index Bracket Auto-ATM Setup (`/api/index-bracket/*`):** Set `Entry`, `Target`, and `SL` directly on either index chart (with live `R:R` badge on both index & option charts). Clicking `Confirm` executes ATM `CE` (Long) / `PE` (Short) automatically in `PAPER` or `LIVE` mode (`DhanOrderClient`) without prompts, and triggers exits via real-time WebSocket intrabar tick watermarks (`_record_index_tick` / `_record_option_tick`).
