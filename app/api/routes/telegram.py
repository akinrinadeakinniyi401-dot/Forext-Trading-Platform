from __future__ import annotations

from fastapi import APIRouter, Header, HTTPException, Request

from app.bot.dispatcher import handle_update
from app.core.security import constant_time_eq
from app.telegram.client import derive_webhook_secret

router = APIRouter()


@router.post("/telegram/webhook")
async def webhook(request: Request, x_telegram_bot_api_secret_token: str = Header(default="")):
    if not constant_time_eq(x_telegram_bot_api_secret_token, derive_webhook_secret()):
        raise HTTPException(403, "Forbidden")
    update = await request.json()
    await handle_update(update)       # handler never raises; errors are logged
    return {"ok": True}
