"""SQLite engine/session management (WAL, foreign keys, busy timeout, single write path)."""
from __future__ import annotations

import asyncio
import os
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Callable, Iterator, TypeVar

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

T = TypeVar("T")

_engine: Engine | None = None
_SessionLocal: sessionmaker | None = None
# SQLite permits one writer. We serialise writers in-process so transactions stay short
# and never wait on each other inside SQLite itself.
_write_lock = threading.RLock()


def utcnow() -> datetime:
    """Naive UTC timestamp (SQLite does not store tz information)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _set_pragmas(dbapi_conn: sqlite3.Connection, _record: Any) -> None:
    cur = dbapi_conn.cursor()
    cur.execute("PRAGMA journal_mode=WAL")
    cur.execute("PRAGMA foreign_keys=ON")
    cur.execute("PRAGMA busy_timeout=15000")
    cur.execute("PRAGMA synchronous=NORMAL")
    cur.close()


def init_engine(db_path: str) -> Engine:
    global _engine, _SessionLocal
    if _engine is not None:
        _engine.dispose()
    if db_path != ":memory:":
        os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
    _engine = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False, "timeout": 15},
        pool_pre_ping=True,
    )
    event.listen(_engine, "connect", _set_pragmas)
    _SessionLocal = sessionmaker(bind=_engine, expire_on_commit=False, autoflush=True)
    return _engine


def get_engine() -> Engine:
    if _engine is None:
        raise RuntimeError("Database engine not initialised")
    return _engine


@contextmanager
def session_scope(write: bool = True) -> Iterator[Session]:
    """Short transaction. Never perform network I/O inside this block."""
    if _SessionLocal is None:
        raise RuntimeError("Database engine not initialised")
    if write:
        _write_lock.acquire()
    session = _SessionLocal()
    try:
        yield session
        if write:
            session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
        if write:
            _write_lock.release()


def run_sync(fn: Callable[..., T], *args: Any, write: bool = True, **kwargs: Any) -> T:
    """Run ``fn(session, *args)`` inside a transaction."""
    with session_scope(write=write) as s:
        return fn(s, *args, **kwargs)


async def run_db(fn: Callable[..., T], *args: Any, write: bool = True, **kwargs: Any) -> T:
    """Async helper: run ``fn(session, *args)`` in a worker thread inside a short transaction."""
    return await asyncio.to_thread(run_sync, fn, *args, write=write, **kwargs)


def integrity_check() -> str:
    with session_scope(write=False) as s:
        return s.connection().exec_driver_sql("PRAGMA integrity_check").scalar() or "unknown"
