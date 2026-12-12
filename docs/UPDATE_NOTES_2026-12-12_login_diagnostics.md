# Update — MT5 login diagnostics, honest failure messages, Render log visibility

## What was wrong
* The agent has **no server discovery**. It writes the server text you typed into `startup.ini` and the MT5 terminal resolves it using its own
  `Config\servers.dat`, which is a copy of whatever the source Exness terminal knew when the template was prepared.
  A server that is not in that list (e.g. `Exness-MT5Trial9`) can never log in.
* `login == 0` after 90 s was reported as *"The broker did not accept the login"* even when the real cause was an unknown server, a blocked
  network, a slow first start or a dialog. The terminal folder (including its journal) was then wiped, destroying the evidence.
* Nothing compared the server requested with the server the terminal actually used.
* The template script could copy the installer's saved account list (`accounts.dat`) into the template.

## What changed
* **Agent** (`windows_agent/agent/journal.py` new, `worker.py`): reads only the terminal-journal text written *after* launch, classifies it
  (`invalid_credentials`, `account_blocked`, `server_unreachable`, `no_result`), masks the account number, and sends the evidence with the failure
  report *before* the folder is wiped. Explicit "Invalid account" fails at once; "no connection" fails after 60 s; no evidence fails after 150 s
  (previously 90 s) with an honest `no_result`.
* **Backend**: the user message now names the server used and the real class of problem; the **admin gets "LOGIN FAILED (diagnostics)"** with the
  journal lines; a **SERVER MISMATCH** alert/log appears if the terminal reports a different server than requested.
* **Render logs** (no passwords, account numbers masked):
  `link submitted … requested_server=…` · `credentials released to VPS=… requested_server=…` · `agent sync server=… sent: terminals=[…] … answered: actions=[…]`
  (on change, otherwise once a minute) · `terminal … CONNECTING -> ACTIVE` · `terminal … authorised on requested server …` ·
  `LOGIN FAILED … class=… journal=…` · `SERVER MISMATCH …`.
* **Scripts**: `scripts/diagnose_terminal.ps1` (read-only report: how the agent runs, which servers each template knows, journal lines, agent log);
  `scripts/prepare_terminal_template.ps1` now removes saved accounts/old logs and prints the servers the terminal knows, warning if no demo servers exist.

Unchanged: reservation system, subscriptions, encryption/credential storage, demo-only trading gate, Render architecture, agent installer and scheduled task.

## Refreshing the server list (needed for Exness Trial/demo servers)
1. RDP into the VPS and run (read-only) `.\scripts\diagnose_terminal.ps1 -Server Exness-MT5Trial9` (use the exact server of your demo account).
   `PROBLEM: … NOT in this terminal's server list` confirms the cause.
2. Start the **source** Exness MT5 (the normal installed copy, not a template) → **File → Open an Account** → type `Exness` → wait for the broker list to
   load (this refreshes `servers.dat`). Optionally **File → Login to Trade Account**, pick the Trial server and log in once with the demo account to prove it works.
3. Close the terminal completely, then re-run `.\scripts\prepare_terminal_template.ps1 -Platform MT5 -Broker exness -SourceDir "<source folder>"`.
   It must now list `Exness-MT5Trial…` servers.
4. Restart the agent task and retry from Telegram.

## Deploy
1. **Render**: copy the changed `app/` and `tests/` files from the patch, commit and push (GitHub Desktop). No variables, no migration.
2. **VPS** (agent files only; the scheduled task is not changed): copy `windows_agent\agent\journal.py` and `windows_agent\agent\worker.py` over
   `C:\TradingAgent\agent\agent\` (adjust if your agent folder differs), copy the two `scripts\*.ps1` files, then in an Administrator PowerShell:
   `Stop-ScheduledTask -TaskName TradingAgentBackground; Start-ScheduledTask -TaskName TradingAgentBackground`.
3. Retry the demo account; then watch Render → Logs and search for `requested_server`, `LOGIN FAILED`, `agent sync`.
