# Multi-User MT4/MT5 Automated Trading Platform (Telegram)

Telegram-controlled automated trading SaaS. Users connect their MT4/MT5 demo or live accounts (Exness, Deriv MT5 initially) from Telegram; trades are executed by
isolated MetaTrader terminals running on **Windows VPS servers you buy**; the central application runs on **one Render Web Service with a Persistent Disk (SQLite)**.

> **Status: demo/paper only.** `TRADING_MODE=demo` blocks real accounts. Read `docs/VERIFICATION_STATUS.md` first: the Python application is covered by 135+
> automated tests, but the MQL Expert Advisors, the Windows installer, broker authentication and Render deployment **must be verified by you on demo accounts**.
> Nothing here promises profit. Get legal/regulatory advice before running managed execution for other people.

## Architecture
```
 Telegram users/admin ──► Render Web Service (single instance, /var/data disk)
                           ├─ FastAPI: /telegram/webhook, /api/agent/*, /health
                           ├─ Telegram bot (inline menus, admin panel)
                           ├─ SQLite (WAL) via SQLAlchemy + Alembic, persistent job queue
                           ├─ Managed async loops: jobs · strategy scheduler · VPS monitor · pending queue ·
                           │   command expiry/reconcile · subscriptions · backups · webhook
                           ├─ Strategy engine · risk engine · VPS allocator · subscription manager
                           ▲  authenticated outbound HTTPS (HMAC-signed, per-server secret)
 Windows VPS 1..n ─────────┘
   TradingAgent service ──► one worker per account ──► file bridge ──► MetaTrader terminal + MQL EA (MT4 or MT5)
```
* Market data comes from each account's own broker terminal; the analysis/strategy code is platform independent, execution is platform/broker aware (separate MQL4 and MQL5 agents).
* Telegram is the only UI. The administrator manages users, subscriptions, strategies, VPS servers, capacity and trading suspension entirely from Telegram.

## Repository layout
```
app/                    Render application
  bot/                  dispatcher, user screens, admin screens
  api/                  FastAPI routes (telegram, agent, health) + agent request authentication
  core/                 config, logging (redaction), security (AES-GCM, signing, tokens), settings store
  database/             SQLAlchemy models + SQLite session management (alembic/ holds migrations)
  accounts/ brokers/    linking & credentials, broker catalogue, symbol normalisation
  execution/            trade command lifecycle (idempotent queue, dispatch, result verification)
  strategies/ analysis/ four strategy modules, selector, registry; indicators, market cache
  risk/                 sizing + risk engine
  vps_manager/          enrollment, capacity, allocation, pending connections, health
  subscriptions/ monitoring/ notifications/ jobs/ orchestrator/ backtest/ telegram/
mt4/ForexExecutionAgent.mq4   MQL4 execution agent        mt5/ForexExecutionAgent.mq5   MQL5 execution agent
windows_agent/          VPS agent (sync client, terminal manager, worker, Windows service)
scripts/                install_vps.ps1, prepare_terminal_template.ps1, health_check.ps1, register_vps.ps1,
                        generate_secrets.py, backup_restore.py, rotate_encryption_key.py, backtest.py
tests/                  unit/, integration/, execution/ (simulated terminal)
docs/                   BEGINNER_SETUP_GUIDE.md (start here), RENDER_SETUP, TELEGRAM_SETUP, VPS_SETUP, ACCOUNT_LINKING,
                        STRATEGY_CONFIGURATION, SECURITY, TROUBLESHOOTING, VERIFICATION_STATUS
render.yaml  requirements.txt  requirements-dev.txt  .env.example  alembic.ini
```

## Quick start (local development)
```bash
python -m venv .venv && source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
python scripts/generate_secrets.py                          # copy values into a local .env (see .env.example)
python -m pytest                                            # run the test suite
DATA_DIR=./data uvicorn app.main:app --reload               # long polling is used when no public URL is set
```
Production: follow `docs/BEGINNER_SETUP_GUIDE.md` (Telegram → GitHub → Render → first VPS → more VPS → demo accounts → maintenance).

## Key behaviours (all covered by tests unless marked)
* **Linking:** slot reserved *before* any password is requested; credential messages deleted immediately; AES-256-GCM at rest; no plaintext in DB/logs; success only after real authentication (the last part needs your demo verification).
* **Pending queue:** no capacity → pending request without credentials → admin alert → automatic FIFO assignment when a server is approved/freed.
* **VPS onboarding:** one installer for every server; single-use 30-minute token; per-server signing secret; admin sets capacity and approves in Telegram; no Render changes needed.
* **Execution:** idempotency keys, ownership/terminal/server/subscription/risk checks at queue time and dispatch time, broker-verified results, lookup for unknown outcomes, mandatory Stop Loss, reconciliation from broker state.
* **Strategies:** per-instrument strategy, automatic selection with NO TRADE, DRAFT strategies blocked from live; Momentum Scalping stays DRAFT until you define the 12 missing specification items (`docs/STRATEGY_CONFIGURATION.md`).
* **Risk:** fixed/percent/automatic sizing on equity, per-trade/total risk, positions, per-instrument orders, daily loss, drawdown, spread, slippage, margin buffer, exposure, emergency suspension — enforced on the backend.
* **Subscriptions:** admin activate/extend/suspend/reactivate/history; expiry stops new entries and follows a configurable, disclosed policy for open positions.

## Support matrix
Platforms MT4, MT5 (hedging; netting handled conservatively) · Brokers Exness (MT4/MT5), Deriv (MT5) · Add brokers by inserting a row in `brokers` / `BROKER_SEEDS` and preparing a terminal template.
