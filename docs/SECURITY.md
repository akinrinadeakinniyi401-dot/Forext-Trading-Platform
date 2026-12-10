# Security

## Credentials
* Only MT4/MT5 trading credentials are requested; the bot refuses the idea of main-account/withdrawal credentials in its prompts.
* Accepted only in a **private** chat. Each credential message is deleted immediately (`deleteMessage`); failure is reported to the user, never hidden. Telegram deletion is not secure erasure — disclosed in the Terms.
* At rest: **AES-256-GCM**, per-record random nonce, the account id as associated data (a ciphertext cannot be moved to another account). Format `v1.<key id>.<blob>`.
* Key: `MASTER_ENCRYPTION_KEY` lives only in Render environment variables, never in the database or code. Key rotation is supported (`MASTER_ENCRYPTION_KEY_PREVIOUS` + `scripts/rotate_encryption_key.py`).
* Decryption happens only in `get_credentials_for_terminal`, for the **assigned** VPS, over TLS, with `Cache-Control: no-store`, and is audited (`system_events`, no values).
* Administrators cannot see credentials: no admin screen reads them.
* Disconnect/auth failure blanks the ciphertext. Account number is stored masked + as a keyed hash (to stop duplicate links).
* Logs: JSON logging with a redaction filter (passwords, tokens, secrets, bot token pattern, enrollment tokens, exception text). `httpx` request logging (which contains the bot token in URLs) is disabled. Tests assert credentials never reach logs, files or the database in plaintext.
* On the VPS the password exists in a startup config only between launch and the first successful EA handshake, then the file is overwritten and deleted. The EA never receives credentials.

## Authentication and authorisation
* Admin = the numeric `ADMIN_TELEGRAM_ID` from the environment; checked in the dispatcher and again inside each admin function. Admin actions are written to `admin_audit_logs`.
* Telegram webhook: secret header, constant-time comparison.
* VPS agents: unique enrollment token (HMAC-hashed in the database, 30-minute expiry, **single use** via atomic compare-and-set) → per-server secret derived from `VPS_AGENT_SIGNING_SECRET`.
  Every request is signed (`HMAC-SHA256` over method, path, timestamp, nonce, body hash), timestamp must be within 60 s, nonces cannot be replayed. HTTPS is mandatory in the agent client.
  The agent opens no inbound ports. Rate limits on enrollment/package endpoints.
* Account isolation: every user action resolves accounts through an ownership check; commands are validated against account, terminal, server, status and subscription at queue time and dispatch time, and again on the VPS; reports from a server about terminals that are not its own are ignored.

## Trading safety
* `TRADING_MODE=demo` by default: real accounts are blocked. Live needs `TRADING_MODE=live`, per-user explicit live consent, strategy `ACTIVE` + backtest `PASSED`.
* Mandatory Stop Loss: the engine refuses entries without one, the EAs refuse to open without one, the reconciler repairs any position of ours found without a stop, and strategy modifications can never remove or loosen a stop.
* Idempotent commands (unique key + EA replay store + EA comment guard). Timeouts never mean "failed": unknown outcomes are looked up at the broker.
* Emergency suspension: `/trading_status` blocks all new entries platform-wide (existing positions keep broker-side SL/TP and normal management). Auto-suspension per account on daily-loss/drawdown.
* Expiry policy (admin-configurable, disclosed to users): `STOP_NEW_ONLY`, `BROKER_SIDE_ONLY`, `CLOSE_AFTER_GRACE`.

## Operational hygiene
* Never commit `.env`/secrets (`.gitignore` covers them). Use different secrets for development and production.
* Keep Render and VPS accounts on strong unique passwords + 2FA. Restrict RDP to your IP. Apply Windows updates.
* Back up the database off-site and test a restore (Guide G).
* If a secret leaks: rotate it (bot token via BotFather; encryption key via the rotation procedure; signing secret by re-enrolling servers).

## Going live (only after all of this)
1. Strategy specification complete; unit tests, backtests and several weeks of demo trading with failure drills (restart VPS, restart Render, broker disconnects, invalid credentials, rejected orders, duplicate delivery, capacity exhaustion).
2. A security review of your deployment and a restore drill.
3. Legal and regulatory advice for offering managed execution to others in your jurisdiction; final Terms text approved by your lawyer.
4. Set `TRADING_MODE=live`; promote strategies in `/strategies`; each user must give live consent; start with tiny sizes.

## Known limits
Telegram is not an end-to-end-encrypted channel for secrets. Anyone with access to Render's environment can read the encryption key; protect that account. A compromised VPS can read the credentials of its own terminals.
