# Update — `ea_bridge_silent`: file-bridge fix (EA 1.2.0), bridge self-test, Experts-log capture

## What the evidence shows
Login works, EA 1.1.0 is loaded, `bridge\status.txt` is written (so `OnTimer` runs and the agent and the EA use the same `MQL5\Files`), the agent writes
`bridge\in\<id>.cmd`, and no `.res` ever appears. The loss is therefore between *"a request file exists"* and *"a response file exists"* inside the EA.

## Defects found in EA 1.1.0 (all fail silently)
1. **Exclusive, text-mode open of the request file.** `FileOpen(path, FILE_READ|FILE_TXT|FILE_ANSI)` has no `FILE_SHARE_*` flags, which in MQL5 means an exclusive open.
   Any other handle on the file (antivirus, indexer, the agent) makes it fail; the code did `return false` with no log and retried for ever.
2. **Trusted the name returned by `FileFindFirst` as a bare file name** and rebuilt `bridge\in\<name>`; a returned path prefix makes every open fail, silently.
3. **Response name came from the parsed contents** (`id=…`). Any parsing problem (text mode, BOM, CRLF) produced a `.res` the agent never looks for.
4. Responses were written in place with an exclusive handle (readers could see half-written files).
5. PING was deliberately never logged and there was no EA-side log at all; the diagnostic collector copied logs after a hard kill (unflushed Experts output lost)
   and swallowed read errors.
I cannot execute MetaTrader here, so I cannot say which of 1–3 fires on your VPS. EA 1.2.0 removes all of them and the new self-test tells you if anything remains.

## EA 1.2.0 (MT5 and MT4)
* Request files are read as **binary with `FILE_SHARE_READ|FILE_SHARE_WRITE`**, parsed from UTF-8 bytes (BOM/CRLF/LF tolerant); failures are logged **with the error code**.
* The response file name is the **request file name** (`<id>.cmd` → `<id>.res`); every response carries `req_id`; responses are written to `<name>.res.tmp` and **renamed with `FileMove`**.
* Directory enumeration tolerates a returned path prefix, **and** the fixed-name file `bridge\in\slot_0.cmd` is checked directly with `FileIsExist` (works even if `FileFindFirst` is broken on that machine).
* **Probe mailbox** `bridge\probe_in.txt → probe_out.txt` (no enumeration, no request parsing): the EA reports what it sees (`find_err`, `found_count`, `open_fail_total`, `last_open_err`, listing of `bridge\in`).
* **`bridge\ea_log.txt`** (also mirrored to the Experts log): init facts (terminal path, data path, portable flag), every request discovered/opened/parsed (op, id, bytes, keys),
  every response written and every failure with its error code. PING is logged for the first 60 routine requests (then suppressed to avoid flooding).
* PING returns `ea_version`, `data_path`, `chart_symbol` and **echoes `nonce`**; `status.txt` adds `portable`, `find_err`, `found_count`, `open_fail_total`.
* Trading operations, Stop-Loss refusal and idempotency (`done\<cmd_id>.res` replay, comment duplicate guard) are unchanged and re-tested through the new transport.

## Agent 1.2.0
* Requests are written as exact bytes; responses are accepted only if they echo the right `req_id`; PING must echo its nonce.
* **Bridge self-test** (also run automatically when the EA is alive but silent for 15 s): PING → probe (with a request left in place) → slot-transport PING. Verdicts:
  `ok`, `slots_ok` (enumeration is broken in MetaTrader: the agent **switches to the slot transport and carries on**, reported as a warning),
  `request_path_failed` (class `ea_bridge_request_failed`, with the EA's own numbers), `ea_not_servicing_bridge` (class `ea_bridge_silent`).
* New classes: `ea_bridge_request_failed`, `ea_not_portable` (status `portable=0`, or the EA's status file found under `%APPDATA%\MetaQuotes\Terminal\…`).
* **Experts log capture**: the terminal is closed gracefully (`taskkill` without `/F`, WM_CLOSE) so MetaTrader flushes its logs before the bundle is written; logs are read with a
  fallback chain (read → copy → `esentutl /y`); `report.json` records for every file the bytes captured or the error, `mql_experts_log_captured`, and `mql_logs\directory_listing.txt`;
  `bridge\ea_log.txt` and `status.txt` are always in the bundle. The admin message now shows the newest evidence (bridge log + self-test verdict).
* `python -m agent bridgetest --files-dir <terminal>\MQL5\Files` — read-only end-to-end PING of a running terminal with a printed verdict.

## What the tests prove (and what they cannot)
`tests/execution/test_bridge_end_to_end.py` (22 tests) runs the **real Python Bridge** against a model of the EA that mirrors `ForexExecutionAgent.mq5` step by step:
PING round trip with nonce echo and EA log entries; all operations and idempotent replay; CRLF/BOM/LF/no-id requests; the 1.1.0 algorithm going silent under an open handle and a path prefix
while 1.2.0 answers; enumeration failure → slot transport; request-path failure diagnostics; muted EA; stale/incomplete responses; the CLI; the worker path (ACTIVE through the slot transport,
precise failure classes, evidence kept, no password in bundles); non-portable detection; log-capture fallbacks; graceful stop; and structural checks that the `.mq5/.mq4` sources implement exactly
the protocol the model and Python use. **They cannot execute MetaTrader's own file functions, and the EA source has not been compiled here.** The proof that PING works on your VPS is
step 4 below — do not treat the issue as fixed until it prints `verdict : ok`.

## Deployment
1. **Render**: copy `app/monitoring/agent_sync.py` from the patch → commit → push. No variables, no migration.
2. **VPS** (Administrator PowerShell; adjust paths):
   ```powershell
   Stop-ScheduledTask -TaskName TradingAgentBackground
   # copy windows_agent\agent\*.py -> C:\TradingAgent\agent\agent\ ; mt5\*.mq5 + mt4\*.mq4 -> C:\TradingAgent\ea\mt5\ and \mt4\ ; scripts\*.ps1 -> C:\TradingAgent\scripts\
   cd C:\TradingAgent\scripts
   .\prepare_terminal_template.ps1 -Platform MT5 -Broker exness -SourceDir "<your source Exness MT5 folder>"   # MUST print: Compiled EA contains version 1.2.0
   Start-ScheduledTask -TaskName TradingAgentBackground
   ```
3. `.\diagnose_terminal.ps1 -Server Exness-MT5Trial10` → section 5 must show *EA version 1.2.0 inside: True*.
4. **Prove the bridge on the real EA** (no Telegram, never trades):
   ```powershell
   cd C:\TradingAgent\agent; $env:PYTHONPATH="C:\TradingAgent\agent"; $env:AGENT_HOME="C:\ProgramData\TradingAgent"
   C:\TradingAgent\venv\Scripts\python.exe -m agent probe --platform MT5 --broker exness --login <DEMO_LOGIN> --server Exness-MT5Trial10
   ```
   Success prints `EA handshake OK` and `RESULT: OK`. If it fails, the failure now names the class and the bundle (`C:\TradingAgent\diagnostics\…`) contains `bridge\ea_log.txt`,
   `mql_logs\`, `report.json` (incl. `evidence.bridge_selftest`). For a terminal that is already running: `python -m agent bridgetest --files-dir C:\TradingAgent\terminals\<id>\MQL5\Files`.
5. Then link the demo account from Telegram. `Render → Logs` shows `bridge self-test verdict=…` and, if the slot transport was needed, `bridge is using the SLOT transport`.
