"""Application-consistent SQLite backups (online backup API) with integrity checks and retention."""
from __future__ import annotations

import glob
import os
import shutil
import sqlite3
from datetime import datetime, timezone


def backup_database(db_path: str, backup_dir: str, retention: int = 28) -> str:
    os.makedirs(backup_dir, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    dest = os.path.join(backup_dir, f"trading_bot_{stamp}.db")
    tmp = dest + ".partial"
    src = sqlite3.connect(db_path, timeout=30)
    dst = sqlite3.connect(tmp)
    try:
        src.backup(dst)           # consistent snapshot even while the app is writing
        dst.execute("PRAGMA journal_mode=DELETE")   # make the copy a single self-contained file (no -wal/-shm sidecars)
        dst.commit()
    finally:
        dst.close()
        src.close()
    check = sqlite3.connect(tmp)
    try:
        result = check.execute("PRAGMA integrity_check").fetchone()[0]
    finally:
        check.close()
    if result != "ok":
        os.remove(tmp)
        raise RuntimeError(f"Backup failed integrity check: {result}")
    os.replace(tmp, dest)
    for old in sorted(glob.glob(os.path.join(backup_dir, "trading_bot_*.db")))[:-retention]:
        os.remove(old)
    return dest


def verify_backup(path: str) -> bool:
    if not os.path.isfile(path):
        return False          # never let sqlite create an empty database for a missing file
    con = sqlite3.connect(path)
    try:
        return con.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        con.close()


def restore_database(backup_path: str, db_path: str) -> None:
    """Restore a backup. The application MUST be stopped first (see docs/BEGINNER_SETUP_GUIDE.md)."""
    if not verify_backup(backup_path):
        raise RuntimeError("Backup file failed integrity check; refusing to restore")
    if os.path.exists(db_path):
        shutil.copy2(db_path, db_path + ".before_restore")
    for ext in ("-wal", "-shm"):
        if os.path.exists(db_path + ext):
            os.remove(db_path + ext)
    shutil.copy2(backup_path, db_path)
