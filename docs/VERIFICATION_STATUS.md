# Verification status — what is proven and what still needs a real demo run

Be honest with yourself and your users: do not claim a feature works until it is in the right-hand column of this table **for your deployment**.

## Proven by automated tests (133+ tests; run `python -m pytest`)
* Credential encryption, tamper/AAD/key-rotation behaviour; log redaction; request signing (agent and backend implementations produce identical signatures); replay/timestamp/body-tamper rejection.
* Account linking through the Telegram dispatcher with a fake Telegram: credential messages deleted **before** any reply; failed deletion reported; no plaintext in DB/WAL/logs/state; invalid input handling; pending flow without password prompts; auth-failure cleanup; disconnect/wipe/slot reassignment; user-to-user isolation; admin-only commands.
* VPS: single-use/expiring enrollment tokens, capacity accounting, FULL alerts, FIFO pending assignment, approval flow, reservation expiry, offline handling, load balancing, platform support filter.
* Execution state machine: idempotent queueing, dispatch isolation (wrong server / corrupted assignment refused), result verification (ticket/price/volume), duplicate results, unknown outcomes → lookup, expiry, mandatory SL, SL never loosened/removed.
* Risk and sizing maths (equity based, round-down, margin/exposure caps), all risk gates, daily-loss/drawdown auto-suspension, subscription expiry policies, emergency halt, demo/live gating.
* Strategy modules and selector on deterministic synthetic markets; backtest engine smoke test.
* SQLite: Alembic migrations match the models, WAL/foreign keys/busy timeout, integrity check, online backup/verify/restore, job queue (dedupe, retry, lease recovery), supervisor restart behaviour.
* The Windows agent code against a **simulated terminal** (file-bridge protocol): connect, credentials fetch, startup-config deletion, trading, redelivery without double orders, reconciliation, disconnect with wipe, auth failure, hung EA → no false failure, backend outage survival, duplicate-process protection.

## NOT verifiable without real infrastructure (must be demo-tested by you)
| Item | Why it is unproven | How to verify |
|---|---|---|
| **MQL4/MQL5 Expert Advisors compile and behave** | Written against the official docs but never compiled in MetaEditor in this project. Syntax/API details (e.g. history/position helpers, fill modes) may need small fixes. | Run `prepare_terminal_template.ps1`; read `compile.log`; fix reported lines; then place test orders on demo accounts (BUY, SELL, SL/TP, modify, partial close, close, history). |
| Terminal startup via `/portable /config:` with `Login/Password/Server` and `[StartUp] Expert=` | Behaviour depends on terminal build/broker. | Link a demo account and watch for ACCOUNT CONNECTED. Adjust `write_startup_config` in `windows_agent/agent/terminal_manager.py` if your build needs different keys. |
| Terminals launched by a **Windows service** (session 0) | GUI apps in session 0 may not run EAs fully. | Test; if needed use `-RunMode Task` with auto-logon (see TROUBLESHOOTING). |
| Exness and Deriv authentication, server names, symbol names | Requires real demo accounts. | Guide F with an Exness MT5, Exness MT4 and Deriv MT5 demo account. |
| MT4 broker terminal availability | MT4 needs the broker's own build. | Install broker MT4, prepare template. |
| `install_vps.ps1` on a fresh Windows Server | PowerShell cannot be executed in the build environment. | Run on a new demo VPS; read the transcript in `C:\ProgramData\TradingAgent\logs`. |
| Render deployment | Not deployable from the build environment. | Guide C verification steps. |
| Margin/tick-value correctness for exotic symbols (indices, synthetics, crypto) | Comes from the broker; formulas assume account-currency tick value. | Compare lot/risk output with a manual calculation per symbol class before enabling it. |
| Strategy performance | Synthetic tests prove logic, not edge. | Backtest on broker data, then weeks of demo. |
| Multi-user load on one VPS | Capacity is hardware dependent. | Load test before raising `max_terminals`. |
| Netting accounts | Netting handling is conservative (single position, multi-entry strategies blocked) but untested on a real netting account. | Test on an MT5 netting demo. |

## Not implemented (by design or scope)
* Automatic purchase/creation of VPS servers (explicitly out of scope).
* Automatic migration of an active account between VPS servers (requires manual, reconciled recovery).
* A web front-end (Telegram only).
* Payment processing (subscriptions are activated by the admin).
* Live trading is **disabled** until you follow "Going live" in `SECURITY.md`.
