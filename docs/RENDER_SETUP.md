# Render setup (reference)

Architecture: **one** Render Web Service (paid) + **one** Persistent Disk mounted at `/var/data`. No Background Worker. No Render PostgreSQL.

* The FastAPI app, Telegram bot and every continuous task run inside one process. Tasks are started and stopped by the application lifespan
  (`app/jobs/supervisor.py`): jobs, strategy scheduling, VPS monitoring, pending-connection processing, command expiry, reconciliation,
  subscription expiry, housekeeping, backups, webhook registration.
* Persistent job queue: table `jobs` in SQLite (leases, retries, de-duplication, recovery of jobs interrupted by a restart).
* Trade commands are persistent state machines (`trade_commands`): `QUEUED → DISPATCHED → EXECUTED/FAILED/EXPIRED/UNKNOWN`.
* Start command (single process, one worker): `uvicorn app.main:app --host 0.0.0.0 --port $PORT --workers 1`
* **Never** set instances > 1 and never run a second process against `/var/data/trading_bot.db`.

Disk limitations to remember
* Only one instance can use the disk; no horizontal scaling.
* Deploys cause a short interruption; the agents keep retrying and terminals keep their broker-side Stop Loss/Take Profit.
* Anything outside `/var/data` is lost on every deploy.
* Backups must be application-consistent: the app uses SQLite's online backup API into `/var/data/backups` (every 6 h, 28 kept, integrity-checked).
  Keep an **off-site** copy too — a backup on the same disk does not protect against losing the disk.

Environment variables: see `.env.example` and `BEGINNER_SETUP_GUIDE.md` Guide C4.

Moving to PostgreSQL later: all database access goes through SQLAlchemy sessions (`app/database/session.py`) and plain functions that take a
`Session`; the strategy, risk and execution logic does not import SQLite specifics. Replace `init_engine`, the PRAGMA listener and the
single-writer lock, point Alembic at the new URL, and migrate the data.
