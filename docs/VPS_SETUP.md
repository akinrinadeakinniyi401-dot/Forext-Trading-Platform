# Windows VPS setup (reference)

See `BEGINNER_SETUP_GUIDE.md` Guides D and E for the walkthrough. This page explains what happens and why.

## 1. Requirements
Windows Server 2019+ (2022/2025 recommended), ≥ 2 GB RAM, ≥ 10 GB free disk, outbound HTTPS to your Render URL, python.org and your broker's servers.
Remote Desktop access as Administrator.

## 2. What `scripts/install_vps.ps1` does (idempotent)
1. Verifies Windows version, Administrator rights, RAM/disk.
2. Creates `C:\TradingAgent\{agent,terminals,templates,python,venv,ea}` and `C:\ProgramData\TradingAgent` and restricts them to SYSTEM + Administrators.
3. Installs Python (official python.org installer; Authenticode signature is checked) into `C:\TradingAgent\python`, creates a venv and installs `windows_agent/requirements.txt`.
4. Copies the agent from the local project folder, or downloads it from the backend using the single-use token.
5. Enrolls with the backend (`POST /api/agent/enroll`). The backend returns a **per-server secret** which is stored only in `C:\ProgramData\TradingAgent\config.json`
   (ACL: SYSTEM + Administrators). The script itself contains **no permanent backend secret**. Re-running with an existing `config.json` keeps the enrollment.
6. Firewall: warns if any inbound *allow* rule exists for MetaTrader executables; optionally restricts the Remote Desktop rules to `-RdpAllowedIp`. The agent opens **no listening port** (outbound HTTPS only) and Windows Firewall already blocks unsolicited inbound traffic by default.
7. Installs the **Windows service `TradingAgent`** (automatic start, restart on failure). `-RunMode Task` installs a startup scheduled task instead.
8. Runs a health check (`python -m agent check`) and prints anything needing attention. Logs: `C:\ProgramData\TradingAgent\logs`.

### Restricting RDP
Run the installer with `-RdpAllowedIp <your public IP>`, and/or use your provider's firewall panel to allow TCP 3389 only from your IP. Use a long unique Administrator
password; consider changing the RDP port and enabling Network Level Authentication (default on Windows Server).

## 3. Isolation model
* One folder + one portable MetaTrader process per account (`C:\TradingAgent\terminals\<terminal-id>`), cloned from a template.
* The agent kills any stray process running from that folder before launching (no duplicate sessions for one account).
* Commands carry `terminal_id` and `account_id`; the backend checks ownership at queue time and again at dispatch; the agent checks again before executing.
* Terminals are never exposed to the network; the Expert Advisor contains no network code and no credentials.

## 4. Preparing terminal templates (once per VPS, per platform/broker)
The agent clones `C:\TradingAgent\templates\<PLATFORM>_<broker>` (or `<PLATFORM>`) for every account.
1. Install the **broker's own** terminal from the broker website (Exness MT5/MT4, Deriv MT5). MT4 in particular needs the broker build. Start it once, then close it.
2. `.\prepare_terminal_template.ps1 -Platform MT5 -Broker exness -SourceDir "C:\Program Files\MetaTrader 5 EXNESS"` copies it to the template folder, copies the
   Expert Advisor source (`mt5/ForexExecutionAgent.mq5` or `mt4/ForexExecutionAgent.mq4`), **compiles it with MetaEditor** and refuses to continue if no `.ex5/.ex4` was produced.
3. `Restart-Service TradingAgent` — the server now reports `templates: MT5:exness` etc. and only gets accounts for platforms it supports.

## 5. Capacity
`max_terminals` is **your** setting per server; the software never assumes a fixed number. Start low (the bot shows a deliberately conservative estimate), add accounts, watch CPU/RAM/disk
in `/servers` → server details and with `scripts\health_check.ps1`, and raise the number only after load testing (market open, many symbols, reconnect storms).
A server at capacity is marked FULL, you get a **VPS CAPACITY ALERT**, and new requests queue as pending.

## 6. Failure behaviour
* Agent can't reach Render → keeps retrying with backoff; terminals keep running; broker-side SL/TP stay active.
* Render stops hearing from a VPS for 90 s → server `OFFLINE`, its accounts `UNAVAILABLE` (no new orders), you and the users are alerted. **Nothing is moved automatically.**
  Before moving an account to another server, make sure the old terminal is truly stopped (stop/delete its folder via the agent or the VPS), then disconnect and reconnect the account.
* On recovery the terminal reports its state and positions are reconciled from the broker before the account resumes.

## 7. The bridge protocol
Agent ⇄ EA exchange text files in `MQL?/Files/bridge/{in,out,done}`. Commands are written atomically (`.tmp` → `.cmd`). The EA answers in `out/<id>.res` ending with `#END`.
`OPEN/MODIFY/CLOSE` results are stored in `done/<command-id>.res`; a redelivered command returns the stored result with `replayed=1` and never trades twice.
If the EA does not answer within the timeout the agent reports **nothing** (outcome unknown); the backend then issues a `LOOKUP` for the order comment instead of guessing.
