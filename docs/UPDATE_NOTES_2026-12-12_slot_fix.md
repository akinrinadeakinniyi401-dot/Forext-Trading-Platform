# Update 2026-12-12 — account-linking slot fix, subscription requests, admin menu

## Root cause (account linking)
A freshly reserved terminal has `desired_state="STOPPED"`. The agent sync told the VPS agent to `stop_wipe` every terminal in that state,
the agent confirmed with a `STOPPED` report, and the backend then **released the reservation** (leaving the pending request `SLOT_RESERVED`).
The slot therefore disappeared a few seconds after it was created, and the user's password step failed with *"Your reserved slot has expired"*.
Only a terminal that is `STOPPING` (a real disconnect) is now ever stopped/released by agent sync.

## Fixes
* `app/monitoring/agent_sync.py` — RESERVED terminals are never sent `stop_wipe`, and agent reports can never release them.
* `app/vps_manager/service.py` — `release_terminal` keeps the pending request consistent; idempotent, race-safe `reserve_slot`; sliding expiry
  (`touch_reservation`, default now 15 min, refreshed on every step); `ensure_reservation`; **`reconcile_reservations`** self-healing sweep
  (pending without terminal, orphan reservations, stuck CONNECTING, STOPPING never confirmed after 60 min, requests waiting > 7 days);
  `admin_release_pending`.
* `app/accounts/service.py` — retry-safe `begin_link`; `check_link_session` and a repaired `submit_credentials` (never stores anything for a dead reservation).
* `app/bot/dispatcher.py` — the reservation is validated at the **login and server steps**, before a password is accepted; messages are still deleted.
* `app/orchestrator/loops.py` — cleanup loop runs the reconcile sweep every 15 s; Telegram "/" command menu loop.
* `app/database/models.py` + migration `0002` — unique open request per user/platform/broker, unique reservation per request; data repair for rows
  created by the old bug (duplicates, orphan reservations); `subscription_requests` table. No accounts or credentials are modified.
* `app/main.py` + `app/monitoring/backup.py` — automatic verified backup before any pending migration; backups are single-file.

## New: subscription requests and admin menu
* Users: **Subscription → Request / Extend: 1 week / 1 month / 3 months** (one open request per user, cancel button, short cooldown after a rejection).
* Admin gets a notification with **✅ Approve / ❌ Reject** buttons; approving activates or extends the subscription and notifies the user. Decisions are idempotent and admin-only.
* Admin: **🛠 Admin Panel** and **Subscription Requests (n)** buttons on the main menu (only for `ADMIN_TELEGRAM_ID`), `/requests`, and the "/" command menu
  lists admin commands only in the admin's chat. `/subscription` opens the subscription screen for everyone.
* Admin `/pending` now shows held slots and lets you **release** a slot or cancel a waiting request.

## Deploy
1. Nothing changes on the VPS (agent and scheduled task untouched) and no Render settings/variables change.
2. Optional extra safety: in Telegram `/system_health` → **Backup now** (the app also makes an automatic pre-migration backup).
3. Copy the files from the patch ZIP over your project folder (same paths), commit and push with GitHub Desktop. Render redeploys automatically.
4. In the Render logs expect: `pre-migration backup written`, `Running upgrade 0001 -> 0002`, `started in DEMO mode`.
5. Within ~15 seconds the stale reservation is cleaned up: `/servers` should show Pending 0 / Available 1 (capacity is unchanged at 1); `/alerts` shows a
   `Reservation reconcile` entry if anything was repaired.
6. Test: Connect Trading Account → MT5 → Exness → send number, server, password. The slot now stays reserved and the account connects.
