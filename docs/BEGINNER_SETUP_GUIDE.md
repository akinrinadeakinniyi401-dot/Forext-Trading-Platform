# Beginner Setup Guide

This guide takes you from nothing to a working **demo** system. Follow the parts in order. You never need to edit Python or MQL code.

> **Read first.** The system starts in **DEMO mode** (`TRADING_MODE=demo`). Real-money accounts are blocked until you deliberately change that
> (see `docs/SECURITY.md`, "Going live"). Offering account-execution services to other people can be a regulated activity. **Get legal and
> regulatory advice before you accept real customers.** Nothing in this project promises profit.

What you will set up:

| Piece | What it does | Where it lives |
|---|---|---|
| Telegram bot | the only user interface | Telegram |
| Application (web service) | bot, strategy engine, risk engine, database, admin | Render (one Web Service + one Persistent Disk) |
| VPS agent + MetaTrader terminals | actually place trades | One or more Windows VPS servers you buy |

Keep a notes file (in a password manager, not in a chat) for: bot token, your Telegram ID, the three generated secrets, Render login, VPS login.

---

## Guide A — Create the Telegram bot

1. Open Telegram and search for **@BotFather** (the one with the blue verified tick). Press **Start**.
2. Send `/newbot`.
3. Send the **bot name** (shown to users), e.g. `My Auto Trader`.
4. Send the **bot username**. It must end in `bot`, e.g. `my_auto_trader_bot`.
5. BotFather replies with an **HTTP API token** like `123456789:AAH...`. Copy it. This is `TELEGRAM_BOT_TOKEN`.
6. **Protect the token.** Anyone with it controls your bot. Never paste it into GitHub, screenshots or chats. If it leaks, message BotFather:
   `/revoke`, pick the bot, and put the new token into Render.
7. **Find your numeric Telegram user ID** (this makes you the administrator): open **@userinfobot** (or any "get my ID" bot), press Start, and copy the
   number it shows (e.g. `987654321`). This is `ADMIN_TELEGRAM_ID`. It is a number, not your @username.
8. You will enter both values in Render in Guide C.

Optional in BotFather: `/setdescription`, `/setuserpic`, and `/setcommands` with:
```
start - Main menu
help - Help and support
cancel - Cancel the current step
```
(Admin commands such as /admin are not shown to others and are refused for anyone but you.)

---

## Guide B — GitHub

You need your code in a **private** GitHub repository so Render can deploy it.

1. Create a free account at <https://github.com>.
2. Install **GitHub Desktop** from <https://desktop.github.com> and sign in.
3. Unzip the project ZIP to a folder, e.g. `Documents\forex-platform`.
4. In GitHub Desktop: **File → Add local repository…** → choose that folder. If it says it is not a repository, click **create a repository**.
5. Make sure the repository is **Private** when you publish. Check that no `.env` file exists in the folder (`.gitignore` already excludes it).
6. Type a summary such as `Initial version` and click **Commit to main**.
7. Click **Publish repository**, keep **Keep this code private** ticked.
8. **Updating later:** replace changed files in the folder with the new release, open GitHub Desktop, review the changes, **Commit**, then **Push origin**.
   Render redeploys automatically (Guide C, step 14).

Never commit secrets. If you ever do, treat them as leaked: generate new ones (Guide G, "Rotating keys") and change the bot token.

---

## Guide C — Render deployment (one Web Service + one Persistent Disk)

This project uses **one paid Web Service** and **one Persistent Disk** (SQLite database). It does **not** use a Render PostgreSQL database or a
background worker. Persistent disks need a paid instance (Starter is enough to begin).

### C1. Generate your secrets
On your computer (Python installed) run `python scripts/generate_secrets.py`, or use any password manager's random generator. You need:

| Variable | What to put |
|---|---|
| `MASTER_ENCRYPTION_KEY` | 32 random bytes, base64 (the script prints a valid one). **Back it up** — without it, stored credentials cannot be read. |
| `VPS_AGENT_SIGNING_SECRET` | long random string (script prints one) |
| `ENROLLMENT_TOKEN_SECRET` | another long random string |

### C2. Create the web service
1. Create an account at <https://render.com> and add a payment method.
2. **New → Web Service → Build and deploy from a Git repository →** connect GitHub and choose your private repository.
3. **Name:** anything. **Region:** choose one near you (the disk is tied to the region). **Branch:** `main`.
4. **Runtime:** `Python 3`.
5. **Build Command:** `pip install -r requirements.txt`
6. **Start Command:** `uvicorn app.main:app --host 0.0.0.0 --port $PORT --workers 1`
7. **Instance type:** *Starter* or higher. **Instances: 1. Never scale to 2** (SQLite on one disk cannot be shared).
8. **Health Check Path** (Advanced): `/health`.

(Alternatively use the included `render.yaml` Blueprint: **New → Blueprint**. You still enter the secret values by hand.)

### C3. Attach the Persistent Disk
Advanced → **Add Disk**: Name `trading-data`, **Mount Path `/var/data`**, size 5 GB (you can grow it later, not shrink it).
Everything the app stores lives under `/var/data` (`trading_bot.db`, `backups/`).

### C4. Environment variables (Environment tab)
| Key | Value | Where it comes from |
|---|---|---|
| `ADMIN_TELEGRAM_ID` | your numeric ID | Guide A step 7 |
| `TELEGRAM_BOT_TOKEN` | the BotFather token | Guide A step 5 |
| `MASTER_ENCRYPTION_KEY` | generated key | C1 |
| `VPS_AGENT_SIGNING_SECRET` | generated secret | C1 |
| `ENROLLMENT_TOKEN_SECRET` | generated secret | C1 |
| `TRADING_MODE` | `demo` | keep `demo` for now |
| `ENVIRONMENT` | `production` | |
| `LOG_LEVEL` | `INFO` | |
| `DATA_DIR` | `/var/data` | |
| `PYTHON_VERSION` | `3.12.8` | |

Render sets `PORT` and `RENDER_EXTERNAL_URL` automatically; the app uses the latter to register the Telegram webhook. Do **not** add VPS-specific
variables later — adding servers never needs a Render change.

### C5. Deploy and verify
1. Click **Create Web Service** and wait for **Live**. (Deploys with a disk cause a short interruption — normal.)
2. Open **Logs**: you should see `Running upgrade -> 0001`, `started in DEMO mode` and `supervisor started`. No secret values should appear.
3. Open `https://<your-service>.onrender.com/health` → `{"status":"ok","database":true,...,"missing_config":[]}`. If `missing_config` lists names,
   add those variables.
4. **Verify the database exists:** Render dashboard → your service → **Shell** → `ls -l /var/data` → you should see `trading_bot.db`.
5. **Verify persistence:** note a fact (e.g. in Telegram send `/start`, accept the terms), then **Manual Deploy → Restart**. After restart, `/start` should
   **not** ask for the terms again.
6. **Verify the bot:** in Telegram open your bot, press Start → welcome + terms. Send `/admin` — you should see **ADMIN CONTROL PANEL**.
   Someone else sending `/admin` gets "Not authorised".

### C6. Restarting and redeploying safely
* Prefer deploying when no one is mid-way through a trade-heavy period; open positions keep their broker-side Stop Loss/Take Profit during restarts.
* After a restart the app recovers pending jobs, expires/re-checks commands, and reconciles positions from the broker on the next agent sync.
* **Manual Deploy → Deploy latest commit** to redeploy; **Restart** to restart without new code. Never create a second instance.

---

## Guide D — Your first Windows VPS (VPS-Mart or any provider)

Any provider offering a **Windows Server 2022/2025** VPS with Remote Desktop works. The labels below follow a typical VPS-Mart checkout; screens may
look different — match the intent.

1. Open the provider site (VPS-Mart) and log in or register.
2. Choose **Windows VPS** (not Linux).
3. Pick a plan. **Do not guess capacity:** start with a modest plan (e.g. 2–4 vCPU, 4–8 GB RAM, SSD). Every MetaTrader terminal uses memory/CPU; you
   will set the real terminal limit by load testing (Guide G).
4. Choose **Windows Server 2022 or 2025** as the operating system.
5. Complete payment. The provider emails (or shows) the **IP address**, **username** (usually `Administrator`) and **password**.
6. **Connect with Remote Desktop:** on Windows press *Start*, type `mstsc`, enter the IP, then the username/password. On Mac use *Microsoft Remote
   Desktop*; on phones the *RD Client* app.
7. You now see the VPS desktop. **Change the Administrator password** immediately (Ctrl+Alt+End → Change a password).
8. **Restrict Remote Desktop** (important): find your own public IP (search "what is my IP") and later pass it to the installer with `-RdpAllowedIp`.
   Never leave RDP open to the whole internet longer than necessary.
9. Inside the VPS, open a browser and **download the project ZIP** (or copy it over RDP), extract it to `C:\forex-platform`.
10. Create an enrollment token: in Telegram send `/servers` → **➕ Add VPS** → send a name like `Forex-VPS-01`. The bot shows a **one-time token**
    (valid 30 minutes) and the exact commands.
11. In the VPS: **Start → type PowerShell → right-click → Run as administrator**.
12. Run (replace the values):
    ```powershell
    cd C:\forex-platform\scripts
    powershell -ExecutionPolicy Bypass -File .\install_vps.ps1 -BackendUrl https://YOUR-SERVICE.onrender.com -Token ENR-xxxxxxxx -RdpAllowedIp YOUR.PUBLIC.IP
    ```
    The script installs Python and the agent, enrolls the server, installs a Windows service and runs a health check. It is safe to re-run.
13. **Prepare MetaTrader terminal templates** (one time per broker/platform; see `docs/VPS_SETUP.md`, section 4). Install the broker's own MT5
    (and/or MT4) terminal from the broker's website, close it, then run
    `.\prepare_terminal_template.ps1 -Platform MT5 -Broker exness -SourceDir "<install folder>"`. Then `Restart-Service TradingAgent`.
14. **Verify in Telegram:** `/servers` shows your server as **PENDING_APPROVAL** with CPU/RAM and the templates it found.
    Open it → **Set capacity** (start low, e.g. 2) → **✅ Approve**. It now shows AVAILABLE.

You do not install Python, dependencies or MetaTrader EAs by hand — the scripts do it.

---

## Guide E — Adding a second, third… VPS

The process is identical every time and needs **no Render changes**:

1. Buy another Windows VPS (Guide D steps 1–9).
2. Connect with Remote Desktop and extract the project ZIP.
3. In Telegram `/servers` → **➕ Add VPS** → new name → copy the **new** token.
4. Run the **same** `install_vps.ps1` with the new token in an Administrator PowerShell.
5. Prepare the terminal templates on this VPS too (`prepare_terminal_template.ps1`).
6. Wait for the success message; in Telegram open the server → **Set capacity** → **✅ Approve**.
7. Waiting users (see `/pending`) are assigned automatically in first-come order, and you can also assign them manually.

When any server becomes FULL you receive a **VPS CAPACITY ALERT**. New users who try to connect while everything is full are told their request is
**pending**; no password is requested from them until a slot exists.

---

## Guide F — Connecting demo accounts

Use **demo** accounts first.

**Exness (MT5 or MT4)**
1. Open an Exness demo account in your Exness Personal Area (choose MT5 or MT4).
2. In *My Accounts* open the account's details: you need the **account number (login)**, the **server name** (e.g. a name like `Exness-MT5Trial…`) and
   the **trading password** you set when creating it. (Exness help: *Trading account login and server details*.)
3. **Never** use your Personal Area password. If you forgot the trading password, set a new one from the account's menu in the Personal Area.

**Deriv MT5**
1. In Deriv, open an MT5 demo account (Trader's Hub → CFDs → Deriv MT5 → Demo).
2. Note the **MT5 login ID** and **server** from the account details and set/know the **MT5 password**. These differ from your main Deriv login.
   (Deriv help: *Deriv MT5 login is different from Deriv login*.)

**In Telegram**
1. Accept the terms. Tap **Connect Trading Account → MT5/MT4 → broker**.
2. If a slot is free the bot asks, one message at a time: account number, **exact** server name, trading password. Each message is deleted
   immediately. If the bot says it could not delete a message, delete it yourself.
3. You see "Credentials received… Nothing is connected yet". Within about 1–2 minutes you receive **ACCOUNT CONNECTED SUCCESSFULLY** (balance,
   equity, Demo/Real). If the login is rejected you get a failure message and your saved credentials are deleted.
4. As the **admin** give yourself a subscription: `/users` → your ID → **Activate/extend 30d**.
5. Open **Instrument Settings** → add e.g. `EURUSD` → choose a strategy. Open **Risk Management** and review the defaults (fixed 0.01 lot).
6. Dashboard → **Start Trading**. Watch **Open Positions** and the normal MetaTrader mobile app. **Pause Trading** stops new trades without closing
   positions; **Close All Positions** is separate and asks for confirmation.
7. **Disconnect Account** deletes the stored credentials and wipes the terminal; open positions stay at the broker (they are **not** closed).

---

## Guide G — Maintenance

| Task | How |
|---|---|
| Check VPS health | Telegram `/servers` → server details (heartbeat, CPU/RAM/disk); on the VPS run `scripts\health_check.ps1` |
| Check Render logs | Render dashboard → service → **Logs** (JSON lines; secrets are redacted) |
| Overall status | `/system_health` (loops, DB integrity, job queue, command counts) and `/alerts` |
| Restart the Windows agent | On the VPS (admin PowerShell): `Restart-Service TradingAgent`. Terminals are restarted (any old terminal process for that account is stopped first, so an account never has two sessions). |
| Restart terminals | Restart the agent; it restarts any terminal that is not running. |
| Update the agent | Extract the newer project ZIP on the VPS and re-run `install_vps.ps1` (same arguments; the existing enrollment is kept). |
| Update strategy modules | Deploy the new code to GitHub/Render. Strategy status/backtest flags are kept in the database (`/strategies`). |
| Back up PostgreSQL | **Not used.** The database is SQLite: automatic online backups every 6 h in `/var/data/backups` (28 kept); `/system_health` → **Backup now**. Also download a copy off-site regularly: Render Shell → `python scripts/backup_restore.py backup`, then copy it out (Render *Shell* + `scp`/dashboard disk snapshot). |
| Restore the database | 1) Suspend the service (Render → Suspend). 2) Open a one-off Shell/job on the same disk. 3) `python scripts/backup_restore.py verify /var/data/backups/<file>` then `python scripts/backup_restore.py restore /var/data/backups/<file>`. 4) Resume. Migrations run at startup. |
| Integrity check | `/system_health` shows `Database integrity: ok`. |
| Rotate encryption keys | See below. |
| Server failure | See `docs/TROUBLESHOOTING.md`, "A VPS is down". Accounts are **never** auto-moved. |

**Rotating the encryption key**
1. `python scripts/generate_secrets.py` → copy a new `MASTER_ENCRYPTION_KEY`.
2. In Render: set `MASTER_ENCRYPTION_KEY_PREVIOUS` = the **old** key and `MASTER_ENCRYPTION_KEY` = the **new** key. Deploy.
3. Render Shell: `python scripts/rotate_encryption_key.py` (takes a backup first, re-encrypts every credential).
4. When it prints `Records remaining on an old key: 0`, delete `MASTER_ENCRYPTION_KEY_PREVIOUS` and deploy again.

**Rotating the VPS signing secret** invalidates every agent: instead re-enroll servers with `register_vps.ps1` using fresh tokens.
