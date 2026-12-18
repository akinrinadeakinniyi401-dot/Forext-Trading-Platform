# Troubleshooting

| Symptom | Likely cause / action |
|---|---|
| `/health` shows `missing_config` | Add the listed variables in Render → Environment, redeploy. |
| Bot does not answer | Check Render logs for `Telegram webhook`/errors; confirm `TELEGRAM_BOT_TOKEN`; the `webhook` loop retries every 10 min (restart to retry now). Make sure only **one** service uses this bot token. |
| `/admin` says "Not authorised" | `ADMIN_TELEGRAM_ID` must be your **numeric** ID (not @username), no spaces. |
| Data gone after a deploy | The disk is not mounted at `/var/data` or `DATA_DIR` is wrong. Check Shell → `ls /var/data`. |
| `database is locked` in logs | More than one process/instance is using the database. Keep instances = 1 and `--workers 1`. |
| Installer: "Run PowerShell as Administrator" | Right-click PowerShell → Run as administrator. |
| Installer: enrollment failed | Token used, expired (30 min) or wrong URL. Generate a new one in `/servers` → Add VPS. URL must start with `https://`. |
| Server stays PENDING_APPROVAL | Open `/servers` → server → Set capacity → Approve. |
| Server shows no templates / user stays pending although slots exist | Run `prepare_terminal_template.ps1` for that platform/broker, then `Restart-Service TradingAgent`. |
| Template script: compilation failed | Open the `compile.log` it names; make sure you pointed `-SourceDir` at the real terminal folder and that `ea\mt5` / `ea\mt4` exist (run `install_vps.ps1` first). |
| Account stuck on CONNECTING → fails after 6 min | VPS offline, template missing, EA not attached/AutoTrading off, or broker slow. Check the agent log (`C:\ProgramData\TradingAgent\logs\agent.log`) and `health_check.ps1`. |
| "ACCOUNT CONNECTION FAILED" (any variant) | The message now states the real class: *refused the login* (check number/trading password/server), *could not reach broker server* (server name missing from the VPS terminal's list, esp. demo/Trial servers: see `docs/UPDATE_NOTES_2026-12-12_login_diagnostics.md`), or *no login result*. The admin receives "LOGIN FAILED (diagnostics)" with journal lines, and Render logs show `LOGIN FAILED … class=…`. Run `scripts\diagnose_terminal.ps1` on the VPS. |
| `ea_bridge_silent` / `ea_bridge_request_failed` / `ea_not_portable` | See `docs/UPDATE_NOTES_2026-12-12_bridge_fix.md`. Run `python -m agent bridgetest --files-dir <terminal>\MQL5\Files` and `scripts\diagnose_terminal.ps1` (section 5b shows `bridge\ea_log.txt`, `status.txt` incl. `portable`, and a live PING). |
| "technical fault on our trading server" / `ea_not_attached`, `ea_bridge_silent`, `ea_path_mismatch`, `ea_version_mismatch`, `terminal_exited` | The Expert Advisor never started or cannot talk to the agent. Open the scrubbed bundle named in the admin message (`C:\TradingAgent\diagnostics\…`) and follow `docs/UPDATE_NOTES_2026-12-12_ea_attach_fix.md`; run `python -m agent probe …` for a safe one-account test. |
| (older wording) "ACCOUNT CONNECTION FAILED" | Wrong login/server/trading password; Exness real vs demo server mixed up; Deriv main password used instead of the MT5 password. |
| "Expert Advisor not responding" in `/alerts` | The EA is not running: AutoTrading disabled in the terminal, EA not compiled into the template, or the terminal window needs a desktop session. See "Terminals and the Windows service" below. |
| No trades happen | Dashboard: trading status ACTIVE? subscription active? an instrument with a strategy? demo account? Strategy may output NO TRADE (normal). Check `/alerts` and Render logs for `risk rejected` / `sizing rejected` lines (spread, margin, lot minimum). |
| "Your reserved slot has expired" right after starting | Fixed in the 2026-12-12 update (see `UPDATE_NOTES_2026-12-12_slot_fix.md`). If it still happens, check `/pending` (held slots, **Release**) and `/alerts` for `Reservation reconcile` entries. |
| Slots show pending but nobody is linking | The cleanup loop frees them within 15 seconds (or 15 minutes after the last user step). Use `/pending` → **Release slot** to free one immediately. |
| Orders rejected | Broker stop level, trading hours, insufficient margin, volume limits; see the command error in the logs. |
| Position without Stop Loss | The reconciler re-applies the intended SL automatically; if it persists close the position manually and report it. |
| VPS OFFLINE alert | RDP in, check `Get-Service TradingAgent`, internet, disk full, Windows updates. `Restart-Service TradingAgent`. Accounts are not moved automatically. |
| Duplicate sessions fear | The agent kills any stray process in a terminal's folder before launching. Never log into the same account on a second terminal yourself. |

## A VPS is down (server failure procedure)
1. You receive **VPS OFFLINE**. Affected users are told that new orders are paused and broker-side SL/TP remain active.
2. Check/restart the VPS. If it comes back, terminals restart, positions are reconciled and users are told the connection is restored.
3. If it is gone for good: **make sure it can no longer trade** (stop/delete the VPS at the provider). Then ask users to *Disconnect* and *Connect* again (or disconnect them) so they get a fresh slot on another server
   (capacity is queued automatically). Risk settings and instrument/strategy configuration are kept per account **only while the account record exists**; re-linking creates a new account with defaults.
4. Review open positions at the broker with the MetaTrader mobile app.

## Terminals and the Windows service
MetaTrader terminals are desktop programs. The installer defaults to a Windows **service**; if your demo tests show that terminals started from the service do not run their EAs (symptom: *EA not responding*),
re-run the installer with `-RunMode Task` and configure automatic Windows logon for a dedicated account, or ask for the interactive-session variant. This is the first thing to verify on a real VPS (see `VERIFICATION_STATUS.md`).

## Useful commands
Render Shell: `python scripts/backup_restore.py backup` · `ls -l /var/data /var/data/backups` · `sqlite3 /var/data/trading_bot.db "pragma integrity_check;"`
VPS: `Get-Service TradingAgent` · `Restart-Service TradingAgent` · `Get-Content C:\ProgramData\TradingAgent\logs\agent.log -Tail 50` · `scripts\health_check.ps1`
