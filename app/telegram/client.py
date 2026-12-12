"""Minimal async Telegram Bot API client (httpx). The token is never logged."""
from __future__ import annotations

import asyncio
import hashlib
from typing import Any, Optional

import httpx

from app.core.config import get_settings
from app.core.logging import get_logger

log = get_logger("telegram")


class TelegramError(Exception):
    def __init__(self, method: str, description: str, code: int | None = None):
        super().__init__(f"Telegram {method} failed: {description}")
        self.description = description
        self.code = code


class TelegramClient:
    def __init__(self, token: str, client: httpx.AsyncClient | None = None):
        self._token = token
        self._client = client or httpx.AsyncClient(timeout=httpx.Timeout(35.0, connect=10.0))

    async def call(self, method: str, **params: Any) -> Any:
        url = f"https://api.telegram.org/bot{self._token}/{method}"
        for attempt in range(3):
            try:
                resp = await self._client.post(url, json=params)
            except httpx.HTTPError as exc:
                if attempt == 2:
                    raise TelegramError(method, type(exc).__name__) from None
                await asyncio.sleep(1 + attempt)
                continue
            data = resp.json() if resp.content else {}
            if data.get("ok"):
                return data.get("result")
            if resp.status_code == 429:
                await asyncio.sleep(min(data.get("parameters", {}).get("retry_after", 2), 30))
                continue
            raise TelegramError(method, str(data.get("description", "unknown")), resp.status_code)
        raise TelegramError(method, "rate limited")

    async def send_message(self, chat_id: int, text: str, buttons: Optional[list[list[dict]]] = None,
                           parse_mode: Optional[str] = None) -> int:
        params: dict[str, Any] = {"chat_id": chat_id, "text": text[:4096], "disable_web_page_preview": True}
        if buttons:
            params["reply_markup"] = {"inline_keyboard": buttons}
        if parse_mode:
            params["parse_mode"] = parse_mode
        res = await self.call("sendMessage", **params)
        return res["message_id"]

    async def edit_message(self, chat_id: int, message_id: int, text: str,
                           buttons: Optional[list[list[dict]]] = None) -> None:
        params: dict[str, Any] = {"chat_id": chat_id, "message_id": message_id, "text": text[:4096],
                                  "disable_web_page_preview": True}
        if buttons:
            params["reply_markup"] = {"inline_keyboard": buttons}
        try:
            await self.call("editMessageText", **params)
        except TelegramError as exc:
            if "not modified" not in exc.description:
                raise

    async def delete_message(self, chat_id: int, message_id: int) -> bool:
        """Returns True only if Telegram confirmed deletion."""
        try:
            return bool(await self.call("deleteMessage", chat_id=chat_id, message_id=message_id))
        except TelegramError:
            return False

    async def answer_callback(self, callback_id: str, text: str = "") -> None:
        try:
            await self.call("answerCallbackQuery", callback_query_id=callback_id, text=text[:200])
        except TelegramError:
            pass

    async def set_webhook(self, url: str, secret: str) -> None:
        await self.call("setWebhook", url=url, secret_token=secret, allowed_updates=["message", "callback_query"],
                        drop_pending_updates=False)

    async def set_commands(self, commands: list[tuple[str, str]], chat_id: Optional[int] = None) -> None:
        """Publish the "/" command menu (for everyone, or only for one chat such as the administrator)."""
        params: dict[str, Any] = {"commands": [{"command": c, "description": d} for c, d in commands]}
        if chat_id is not None:
            params["scope"] = {"type": "chat", "chat_id": chat_id}
        await self.call("setMyCommands", **params)

    async def delete_webhook(self) -> None:
        await self.call("deleteWebhook", drop_pending_updates=False)

    async def get_updates(self, offset: int, timeout: int = 25) -> list[dict]:
        return await self.call("getUpdates", offset=offset, timeout=timeout, allowed_updates=["message", "callback_query"])

    async def get_me(self) -> dict:
        return await self.call("getMe")

    async def aclose(self) -> None:
        await self._client.aclose()


_instance: Any = None


def get_telegram() -> Any:
    global _instance
    if _instance is None:
        _instance = TelegramClient(get_settings().telegram_bot_token)
    return _instance


def set_telegram(client: Any) -> None:
    """Replace the client (used by tests)."""
    global _instance
    _instance = client


def derive_webhook_secret() -> str:
    s = get_settings()
    if s.telegram_webhook_secret:
        return s.telegram_webhook_secret
    return hashlib.sha256(("wh:" + s.telegram_bot_token).encode()).hexdigest()[:48]
