"""Backup / verify / restore the SQLite database.

  python scripts/backup_restore.py backup                      # writes to <DATA_DIR>/backups
  python scripts/backup_restore.py verify <file>
  python scripts/backup_restore.py restore <file>              # STOP the web service first (see docs)
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app.core.config import get_settings  # noqa: E402
from app.monitoring.backup import backup_database, restore_database, verify_backup  # noqa: E402


def main() -> int:
    st = get_settings()
    if len(sys.argv) < 2:
        print(__doc__)
        return 2
    cmd = sys.argv[1]
    if cmd == "backup":
        print("Backup written:", backup_database(st.db_path, st.backups_path, st.backup_retention))
    elif cmd == "verify":
        ok = verify_backup(sys.argv[2])
        print("OK" if ok else "CORRUPT")
        return 0 if ok else 1
    elif cmd == "restore":
        restore_database(sys.argv[2], st.db_path)
        print("Restored. Start the service again; migrations run automatically at startup.")
    else:
        print(__doc__)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
