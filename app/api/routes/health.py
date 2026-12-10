from __future__ import annotations

from fastapi import APIRouter

from app.core.config import get_settings
from app.database.session import integrity_check, run_db

router = APIRouter()


@router.get("/health")
async def health():
    try:
        db = await run_db(lambda s: s.connection().exec_driver_sql("SELECT 1").scalar(), write=False)
        db_ok = db == 1
    except Exception:  # noqa: BLE001
        db_ok = False
    st = get_settings()
    return {"status": "ok" if db_ok else "degraded", "database": db_ok, "mode": st.trading_mode,
            "environment": st.environment, "missing_config": st.missing_required()}
