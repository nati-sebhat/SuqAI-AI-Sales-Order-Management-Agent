"""Thin asynchronous httpx wrapper for the Telegram Bot API.


Bot token is read from environment config; bot username is fetched dynamically via getMe.
"""

from __future__ import annotations

from typing import Any

import httpx


class TelegramAPIError(RuntimeError):
    """Raised when the Telegram Bot API returns an unsuccessful response."""


class TelegramClient:
    """Async Telegram Bot API client backed by httpx.AsyncClient."""

    def __init__(self, bot_token: str, timeout: float = 15.0) -> None:
        if not bot_token:
            raise ValueError("TELEGRAM_BOT_TOKEN must be set before initializing TelegramClient.")
        self._bot_token = bot_token
        self._base_url = f"https://api.telegram.org/bot{bot_token}"
        self._file_base_url = f"https://api.telegram.org/file/bot{bot_token}"
        self._timeout = timeout
        self._cached_username: str | None = None

    async def _post(self, method: str, payload: dict[str, Any]) -> Any:
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            response = await client.post(f"{self._base_url}/{method}", json=payload)
            response.raise_for_status()
            data = response.json()
        if not data.get("ok"):
            raise TelegramAPIError(f"Telegram API {method} failed: {data.get('description')}")
        return data.get("result")

    async def get_me(self) -> dict[str, Any]:
        """Fetch bot identity from Telegram and cache its username dynamically."""
        result = await self._post("getMe", {})
        if isinstance(result, dict) and result.get("username"):
            self._cached_username = str(result["username"])
        return result

    async def get_bot_username(self) -> str:
        """Return the bot's Telegram username, calling getMe if not yet cached."""
        if not self._cached_username:
            me = await self.get_me()
            username = me.get("username") if isinstance(me, dict) else None
            if not username:
                raise TelegramAPIError("Telegram getMe did not return a bot username.")
            self._cached_username = str(username)
        return self._cached_username

    async def send_message(
        self,
        chat_id: int | str,
        text: str,
        reply_markup: dict[str, Any] | None = None,
        parse_mode: str | None = None,
        reply_to_message_id: int | None = None,
    ) -> dict[str, Any]:
        """Send a text message to a Telegram user, group, or channel."""
        payload: dict[str, Any] = {"chat_id": chat_id, "text": text}
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        if parse_mode is not None:
            payload["parse_mode"] = parse_mode
        if reply_to_message_id is not None:
            payload["reply_to_message_id"] = reply_to_message_id
        return await self._post("sendMessage", payload)

    async def edit_message_text(
        self,
        chat_id: int | str,
        message_id: int,
        text: str,
        reply_markup: dict[str, Any] | None = None,
        parse_mode: str | None = None,
    ) -> dict[str, Any] | bool:
        """Edit an existing message's text and optional inline keyboard."""
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": text,
        }
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        if parse_mode is not None:
            payload["parse_mode"] = parse_mode
        return await self._post("editMessageText", payload)

    async def answer_callback_query(
        self,
        callback_query_id: str,
        text: str | None = None,
        show_alert: bool = False,
    ) -> bool:
        """Acknowledge an inline keyboard callback_query to clear Telegram's spinner."""
        payload: dict[str, Any] = {
            "callback_query_id": callback_query_id,
            "show_alert": show_alert,
        }
        if text is not None:
            payload["text"] = text
        return bool(await self._post("answerCallbackQuery", payload))

    async def download_file(self, file_id: str) -> bytes:
        """Resolve a Telegram file_id via getFile and download its raw bytes."""
        file_info = await self._post("getFile", {"file_id": file_id})
        file_path = file_info.get("file_path") if isinstance(file_info, dict) else None
        if not file_path:
            raise TelegramAPIError(f"Missing file_path for file_id={file_id}")

        async with httpx.AsyncClient(timeout=self._timeout) as client:
            response = await client.get(f"{self._file_base_url}/{file_path}")
            response.raise_for_status()
            return response.content

    async def get_updates(
        self,
        offset: int | None = None,
        timeout: int = 25,
    ) -> list[dict[str, Any]]:
        """Long-poll Telegram updates during APP_ENV=local development."""
        payload: dict[str, Any] = {"timeout": timeout}
        if offset is not None:
            payload["offset"] = offset
        async with httpx.AsyncClient(timeout=float(timeout) + 10.0) as client:
            response = await client.post(f"{self._base_url}/getUpdates", json=payload)
            response.raise_for_status()
            data = response.json()
        if not data.get("ok"):
            raise TelegramAPIError(f"Telegram API getUpdates failed: {data.get('description')}")
        result = data.get("result")
        return result if isinstance(result, list) else []
