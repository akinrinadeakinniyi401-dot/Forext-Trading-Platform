"""Re-encrypt all stored credentials with a NEW master key.

Procedure (see docs/BEGINNER_SETUP_GUIDE.md, Guide G):
 1. Generate a new key:            python scripts/generate_secrets.py
 2. In Render set  MASTER_ENCRYPTION_KEY_PREVIOUS = <old key>  and  MASTER_ENCRYPTION_KEY = <new key>, deploy.
    (The app can now read old records and writes new ones with the new key.)
 3. Open the Render Shell and run:  python scripts/rotate_encryption_key.py
 4. When it reports 0 records remaining on the old key, delete MASTER_ENCRYPTION_KEY_PREVIOUS and redeploy.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from sqlalchemy import select  # noqa: E402

from app.core.config import get_settings  # noqa: E402
from app.core.security import CredentialCipher, get_cipher  # noqa: E402
from app.database.models import EncryptedCredential  # noqa: E402
from app.database.session import init_engine, run_sync  # noqa: E402
from app.monitoring.backup import backup_database  # noqa: E402


def rotate(s) -> tuple[int, int]:
    cipher = get_cipher()
    done = left = 0
    for row in s.scalars(select(EncryptedCredential).where(EncryptedCredential.revoked_at.is_(None), EncryptedCredential.ciphertext != "")):
        if CredentialCipher.key_id_of(row.ciphertext) == cipher.current_key_id:
            continue
        plain = cipher.decrypt(row.ciphertext, aad=row.account_id)
        row.ciphertext = cipher.encrypt(plain, aad=row.account_id)
        row.key_id = cipher.current_key_id
        from app.database.session import utcnow
        row.rotated_at = utcnow()
        done += 1
    left = sum(1 for r in s.scalars(select(EncryptedCredential).where(EncryptedCredential.revoked_at.is_(None), EncryptedCredential.ciphertext != ""))
               if CredentialCipher.key_id_of(r.ciphertext) != cipher.current_key_id)
    return done, left


if __name__ == "__main__":
    st = get_settings()
    init_engine(st.db_path)
    print("Backup before rotation:", backup_database(st.db_path, st.backups_path, st.backup_retention))
    done, left = run_sync(rotate)
    print(f"Re-encrypted {done} record(s). Records remaining on an old key: {left}")
