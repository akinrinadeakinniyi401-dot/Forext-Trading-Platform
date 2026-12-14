# Update — MT5 "EA not responding / no_result" root-cause fix, EA handshake, preserved diagnostics, safe probe

## Root cause (from the code, matching your facts)
Facts: the terminal starts and can log in, the EA `.ex5` exists, the startup config contains `[StartUp] Expert=ForexExecutionAgent`, yet no PING is answered.
The only link between "terminal running" and "EA running" is the **startup chart**: MetaTrader attaches the EA by opening a chart for `[StartUp] Symbol`.
`TerminalInstance.write_startup_config` hard-coded **`Symbol=EURUSD`**. Exness accounts use suffixed symbols (e.g. `EURUSDm`), so that chart can never open,
the EA is never attached, `OnTimer` never runs, and the bridge stays silent for ever. Everything else in the chain (files, paths, `/portable`, `/config`)
was consistent. The code then made it impossible to diagnose: when PING timed out the worker gathered **no evidence** (journal reading only ran after a PING reply),
it only compared the *login* (never that the EA was the right build in the right folder), and a failure led to `stop_wipe` that deleted the terminal folder and its logs.
A second, independent risk is a terminal started in Windows **session 0** (no desktop); the new diagnostics detect and report it.
I cannot see your VPS, so the fix is built to prove itself: if this is not the cause the failure now names the real one with evidence.

## What changed
**Fix**
* Startup chart symbol is chosen per broker/server: remembered working symbol → symbols found in the terminal's own `Bases/<server>/history` → broker defaults
  (`EURUSDm, EURUSD, EURUSDz, EURUSDc …`) → finally no symbol at all. If the EA does not answer within 75 s *and the logs show it never loaded*, the terminal is
  restarted on the next candidate (previous process killed first - never two sessions). The working symbol is cached in `C:\ProgramData\TradingAgent\symbol_cache.json`.
* The account is ACTIVE only after an **EA handshake**: PING must return `ea_version` ≥ 1.1.0 and a `data_path` equal to this terminal's folder, then login + real account data.
  The backend (agents ≥ 1.1.0) refuses to mark an account ACTIVE without `ea.ok`.
* EA 1.1.0 (MT4 + MT5): creates its bridge folders itself, writes `bridge/status.txt` every second (version, data path, symbol, login, connected, algo-trading), prints
  `FEA init ok …` / `FEA request …` / `FEA init FAILED` to the Experts log, and returns the handshake in PING.

**Diagnostics (all failures)**
* New precise classes: `ea_not_attached`, `ea_bridge_silent`, `ea_path_mismatch`, `ea_version_mismatch`, `terminal_exited` (with exit code), `template_missing`,
  plus the existing credential/server classes. Users see an honest message ("technical fault on our server, not your login"); the admin gets attempts, evidence and the bundle path.
* **Evidence is preserved before any wipe**: `C:\TradingAgent\diagnostics\<time>_<terminal>_<class>\` with `report.json` (attempts, symbols tried, process facts incl. Windows session and exit code,
  bridge paths, EA status file, `servers.dat` hash), `startup.redacted.ini`, `terminal_journal/`, `mql_logs/` (EA output), `bridge/`, `config/*.ini`, `listing.txt` (+ sha256 of the `.ex5`).
  **Never copied:** `accounts.dat`, the real `startup.ini`, `Bases/`. Every text file is scrubbed for the known password and any `password=…`, and the finished bundle is re-scanned (offending files are deleted).
  Last 8 bundles / 14 days are kept. Normal disconnects of working accounts still wipe fully with no bundle.
* Render logs: `launching terminal … attempt=N/M chart_symbol=…`, `EA not attached with chart symbol …; trying the next candidate`, `terminal … FAILED class=…`,
  `terminal … ACTIVE: EA handshake ok …`, `diagnostics bundle written: …`, and on the backend `LOGIN FAILED … attempts=[…] bundle=…` / `… | EA handshake: version=… chart=…`.
* `scripts/diagnose_terminal.ps1` (read-only) now also checks the compiled EA version, live EA status files, Windows sessions and recent bundles.
* `scripts/prepare_terminal_template.ps1` verifies the freshly compiled EA contains version 1.1.0.
* Safety net: a terminal stuck CONNECTING is failed after 10 minutes (was 6) because several symbol attempts may legitimately take a few minutes.

Unchanged: Telegram flow, encrypted credentials, reservations, subscriptions, admin functions, Render architecture, DEMO-only trading (no live trading is enabled anywhere; the probe never sends orders).

## Deployment (one procedure)
1. **Render**: copy the changed `app/` files from the patch → commit → push (GitHub Desktop). No variables, no migration. Wait for *Live*.
2. **VPS** (Administrator PowerShell). Adjust paths if your agent folder differs.
   ```powershell
   Stop-ScheduledTask -TaskName TradingAgentBackground
   # copy from the patch (keep names):  windows_agent\agent\*.py  ->  C:\TradingAgent\agent\agent\
   #                                    mt5\ForexExecutionAgent.mq5, mt4\ForexExecutionAgent.mq4  ->  C:\TradingAgent\ea\mt5\ and \mt4\
   #                                    scripts\*.ps1 -> C:\TradingAgent\scripts\
   cd C:\TradingAgent\scripts
   # RECOMPILE THE EA INTO THE TEMPLATE (required - the agent rejects the old 1.0.0 EA):
   .\prepare_terminal_template.ps1 -Platform MT5 -Broker exness -SourceDir "<your source Exness MT5 folder>"
   #   must print: "Compiled EA contains version 1.1.0" and list Exness-MT5Trial servers
   Start-ScheduledTask -TaskName TradingAgentBackground
   ```
3. Run the read-only check: `.\diagnose_terminal.ps1 -Server Exness-MT5Trial10` (section 5 must show *EA version 1.1.0 inside: True*).

## Safe test of ONE Exness demo account (no Telegram, no Render, never trades)
```powershell
cd C:\TradingAgent\agent
$env:PYTHONPATH = "C:\TradingAgent\agent"; $env:AGENT_HOME = "C:\ProgramData\TradingAgent"
C:\TradingAgent\venv\Scripts\python.exe -m agent probe --platform MT5 --broker exness --login <DEMO_LOGIN> --server Exness-MT5Trial10
```
* It asks for the **demo** trading password (hidden, never saved, scrubbed from every file), launches a throw-away terminal through the production code path,
  prints progress (attempt, chart symbol, evidence), checks the EA handshake, reads account/positions/symbols/bars **read-only**, aborts if the account is not a demo account,
  wipes the terminal and prints the path of the scrubbed bundle. Exit code 0 = the full linking path works on this VPS.
* Stop the agent task first if you want a quiet machine (`Stop-ScheduledTask`); the probe uses its own folder and does not touch live terminals.
* If it fails, read `report.json` in the bundle: `attempts[].outcome` (what each chart symbol did), `process.terminal_session` (0 = session 0, see below),
  `evidence.mql.lines` (what the EA printed), `evidence.journal.lines` (login/network).

### If the bundle says `terminal_session: 0`
MetaTrader needs a desktop session for its charts/EAs. Run the agent in an interactive session: create a logon task for a dedicated Windows user with automatic logon (e.g. Sysinternals *Autologon*),
for example
```powershell
$a = New-ScheduledTaskAction -Execute "C:\TradingAgent\venv\Scripts\python.exe" -Argument "-m agent run" -WorkingDirectory "C:\TradingAgent\agent"
$t = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$p = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Highest
Register-ScheduledTask -TaskName TradingAgentInteractive -Action $a -Trigger $t -Principal $p -Force
```
(disable `TradingAgentBackground` so only one agent runs) and re-run the probe.
