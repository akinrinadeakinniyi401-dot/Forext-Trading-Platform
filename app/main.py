"""FastAPI application. One process runs the web API, the Telegram bot and all managed background loops."""
from __future__ import annotations

import asyncio
import os
from contextlib import asynccontextmanager
from pathlib import Path

from alembic import command
from alembic.config import Config
from fastapi import FastAPI

from app.api.routes import agent, health, telegram
from app.bot import dispatcher
from app.brokers.registry import seed_brokers
from app.core.config import get_settings
from app.core.logging import configure_logging, get_logger
from app.database.session import init_engine, run_db
from app.orchestrator.loops import build_supervisor, polling_loop
from app.strategies.registry import sync_registry
from app.telegram.client import derive_webhook_secret, get_telegram

ROOT = Path(__file__).resolve().parents[1]
log = get_logger("main")


def _pending_migration(db_path: str, cfg: Config) -> bool:
    """True if the database exists and is behind the newest Alembic revision."""
    import sqlite3
    from alembic.script import ScriptDirectory
    if not os.path.isfile(db_path) or os.path.getsize(db_path) == 0:
        return False
    head = ScriptDirectory.from_config(cfg).get_current_head()
    con = sqlite3.connect(db_path)
    try:
        row = con.execute("SELECT version_num FROM alembic_version").fetchone()
    except sqlite3.OperationalError:
        return False                      # brand-new / unmanaged database: nothing to protect yet
    finally:
        con.close()
    return (row[0] if row else None) != head


def run_migrations() -> None:
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "alembic"))
    st = get_settings()
    if _pending_migration(st.db_path, cfg):
        # Data-changing migrations: always keep a verified, consistent copy first.
        from app.monitoring.backup import backup_database
        path = backup_database(st.db_path, st.backups_path, st.backup_retention)
        log.info("pre-migration backup written: %s", os.path.basename(path))
    command.upgrade(cfg, "head")


def bootstrap_database() -> None:
    st = get_settings()
    os.makedirs(st.data_dir if not st.database_path else os.path.dirname(st.db_path) or ".", exist_ok=True)
    run_migrations()
    init_engine(st.db_path)

    def seed(s):
        seed_brokers(s)
        sync_registry(s)
    from app.database.session import run_sync
    run_sync(seed)


@asynccontextmanager
async def lifespan(app: FastAPI):
    st = get_settings()
    configure_logging(st.log_level)
    missing = st.missing_required()
    if missing:
        log.error("Missing required configuration: %s", ", ".join(missing))
    await asyncio.to_thread(bootstrap_database)
    log.info("started in %s mode (%s)", st.trading_mode.upper(), st.environment)
    sup = build_supervisor()
    dispatcher.runtime["supervisor"] = sup
    if not st.disable_background_tasks and not missing:
        sup.start()
        tg = get_telegram()
        if st.base_url:
            log.info("Telegram webhook mode (registered by the 'webhook' loop)")
        else:
            log.warning("No PUBLIC_BASE_URL/RENDER_EXTERNAL_URL: using long polling")
            try:
                await tg.delete_webhook()
            except Exception:  # noqa: BLE001
                pass
            sup.add("telegram_polling", lambda: polling_loop(dispatcher.handle_update), 1.0)
            sup._loops["telegram_polling"].task = asyncio.create_task(sup._run("telegram_polling"))
    try:
        yield
    finally:
        await sup.stop()
        try:
            await get_telegram().aclose()
        except Exception:  # noqa: BLE001
            pass


app = FastAPI(title="Telegram MT4/MT5 Trading Platform", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.include_router(health.router)
app.include_router(telegram.router)
app.include_router(agent.router)
