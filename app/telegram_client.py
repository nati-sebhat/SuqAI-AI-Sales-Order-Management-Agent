"""Thin asynchronous httpx wrapper for the Telegram Bot API.


Bot token is read from environment config; bot username is fetched dynamically via getMe.
"""

from __future__ import annotations

import html
import re

from decimal import Decimal
from typing import Any

import httpx


class TelegramAPIError(RuntimeError):
    """Raised when the Telegram Bot API returns an unsuccessful response."""


def _plain(value: Any) -> Any:
    """DynamoDB returns numbers as Decimal, which JSON cannot encode."""
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    return value


def _rich(text: str) -> tuple[str, str | None]:
    """Convert the AI's Markdown bold and bullets into what Telegram can show."""
    text = re.sub(r"(?m)^(\s*)[*-] +", "\\1\u2022 ", text)
    if not re.search(r"\*\*.+?\*\*", text):
        return text, None
    safe = html.escape(text, quote=False)
    return re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", safe), "HTML"


class TelegramClient:
    """Async Telegram Bot API client backed by httpx.AsyncClient."""

    _DEFAULT_MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024  # 20 MB Bot API standard limit

    def __init__(self, bot_token: str, timeout: float = 15.0) -> None:
        if not bot_token:
            raise ValueError("TELEGRAM_BOT_TOKEN must be set before initializing TelegramClient.")
        self._bot_token = bot_token
        self._base_url = f"https://api.telegram.org/bot{bot_token}"
        self._file_base_url = f"https://api.telegram.org/file/bot{bot_token}"
        self._timeout = timeout
        self._cached_username: str | None = None

    def _scrub_token(self, text: str) -> str:
        return text.replace(self._bot_token, "[REDACTED]")

    async def _post(
        self,
        method: str,
        payload: dict[str, Any],
        timeout: float | None = None,
    ) -> Any:
        req_timeout = self._timeout if timeout is None else timeout
        payload = _plain(payload)
        try:
            async with httpx.AsyncClient(timeout=req_timeout) as client:
                response = await client.post(f"{self._base_url}/{method}", json=payload)
        except httpx.RequestError as exc:
            raise TelegramAPIError(
                f"Telegram API {method} network error: {type(exc).__name__}"
            ) from None

        try:
            data = response.json()
        except ValueError:
            data = None

        if isinstance(data, dict):
            if not data.get("ok"):
                desc = self._scrub_token(str(data.get("description") or "unknown error"))
                raise TelegramAPIError(
                    f"Telegram API {method} failed (HTTP {response.status_code}): {desc}"
                )
            return data.get("result")

        if response.status_code >= 400:
            raise TelegramAPIError(
                f"Telegram API {method} failed (HTTP {response.status_code})."
            )
        raise TelegramAPIError(f"Telegram API {method} returned an invalid JSON response.")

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

    async def get_chat(self, chat_id: int | str) -> dict[str, Any]:
        """Fetch metadata for a user, group, or channel."""
        from decimal import Decimal

        clean_chat_id = int(chat_id) if isinstance(chat_id, Decimal) else chat_id
        result = await self._post("getChat", {"chat_id": clean_chat_id})
        if not isinstance(result, dict):
            raise TelegramAPIError("Telegram API getChat returned unexpected result.")
        return result

    async def get_chat_member(self, chat_id: int | str, user_id: int) -> dict[str, Any]:
        """Fetch a user's or bot's membership status in a channel or group."""
        from decimal import Decimal

        clean_chat_id = int(chat_id) if isinstance(chat_id, Decimal) else chat_id
        result = await self._post(
            "getChatMember",
            {"chat_id": clean_chat_id, "user_id": int(user_id)},
        )
        if not isinstance(result, dict):
            raise TelegramAPIError("Telegram API getChatMember returned unexpected result.")
        return result

    async def send_message(
        self,
        chat_id: int | str,
        text: str,
        reply_markup: dict[str, Any] | None = None,
        parse_mode: str | None = None,
        reply_to_message_id: int | None = None,
    ) -> dict[str, Any]:
        """Send a text message to a Telegram user, group, or channel."""
        if parse_mode is None:
            text, parse_mode = _rich(text)
        payload: dict[str, Any] = {"chat_id": chat_id, "text": text}
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        if parse_mode is not None:
            payload["parse_mode"] = parse_mode
        if reply_to_message_id is not None:
            payload["reply_to_message_id"] = reply_to_message_id
        return await self._post("sendMessage", payload)

    async def send_photo(
        self,
        chat_id: int | str,
        photo: str,
        caption: str | None = None,
        reply_markup: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Send a photo already on Telegram's servers, identified by file_id."""
        return await self._send_file("sendPhoto", "photo", chat_id, photo, caption, reply_markup)

    async def send_document(
        self,
        chat_id: int | str,
        document: str,
        caption: str | None = None,
        reply_markup: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Send a file (PDF or uncompressed image) already on Telegram's servers."""
        return await self._send_file("sendDocument", "document", chat_id, document, caption, reply_markup)

    async def _send_file(
        self,
        method: str,
        field: str,
        chat_id: int | str,
        file_id: str,
        caption: str | None,
        reply_markup: dict[str, Any] | None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"chat_id": chat_id, field: file_id}
        if caption:
            caption, parse_mode = _rich(caption)
            payload["caption"] = caption
            if parse_mode is not None:
                payload["parse_mode"] = parse_mode
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        return await self._post(method, payload)

    async def edit_message_caption(self, chat_id: int | str, message_id: int, caption: str) -> Any:
        """Replace a photo/file caption; this also removes its inline buttons."""
        payload = {"chat_id": chat_id, "message_id": message_id, "caption": caption}
        return await self._post("editMessageCaption", payload)

    async def upload_photo(self, chat_id: int | str, image: bytes) -> dict[str, Any]:
        """Upload image bytes; the reply holds the photo's file_id."""
        try:
            async with httpx.AsyncClient(timeout=60.0) as client:
                response = await client.post(
                    f"{self._base_url}/sendPhoto",
                    data={"chat_id": str(int(chat_id)), "disable_notification": "true"},
                    files={"photo": ("product.jpg", image)},
                )
            data = response.json()
        except (httpx.RequestError, ValueError) as exc:
            raise TelegramAPIError(f"Photo upload failed: {type(exc).__name__}") from None
        if not data.get("ok"):
            raise TelegramAPIError(f"Photo upload failed: {self._scrub_token(str(data.get('description')))}")
        return data["result"]

    async def delete_message(self, chat_id: int | str, message_id: int) -> bool:
        return bool(await self._post("deleteMessage", {"chat_id": chat_id, "message_id": message_id}))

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

    async def edit_message_reply_markup(
        self,
        chat_id: int | str,
        message_id: int,
        reply_markup: dict[str, Any] | None = None,
    ) -> dict[str, Any] | bool:
        """Update or remove the inline keyboard on a text or media message."""
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "message_id": message_id,
        }
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        return await self._post("editMessageReplyMarkup", payload)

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

    async def download_file(
        self,
        file_id: str,
        max_bytes: int | None = _DEFAULT_MAX_DOWNLOAD_BYTES,
    ) -> bytes:
        """Resolve a Telegram file_id via getFile and download its raw bytes safely."""
        file_info = await self._post("getFile", {"file_id": file_id})
        if not isinstance(file_info, dict):
            raise TelegramAPIError(f"Unexpected getFile response for file_id={file_id}")

        file_path = file_info.get("file_path")
        if not file_path:
            raise TelegramAPIError(f"Missing file_path for file_id={file_id}")

        file_size = file_info.get("file_size")
        if max_bytes is not None and isinstance(file_size, int) and file_size > max_bytes:
            raise TelegramAPIError(
                f"File exceeds maximum allowed size of {max_bytes} bytes."
            )

        url = f"{self._file_base_url}/{str(file_path).lstrip('/')}"
        try:
            async with httpx.AsyncClient(timeout=self._timeout) as client:
                async with client.stream("GET", url) as response:
                    if response.status_code >= 400:
                        raise TelegramAPIError(
                            f"Telegram file download failed (HTTP {response.status_code})."
                        )
                    if max_bytes is not None:
                        content_length = response.headers.get("content-length")
                        if (
                            content_length
                            and content_length.isdigit()
                            and int(content_length) > max_bytes
                        ):
                            raise TelegramAPIError(
                                f"File exceeds maximum allowed size of {max_bytes} bytes."
                            )
                    chunks: list[bytes] = []
                    total = 0
                    async for chunk in response.aiter_bytes():
                        total += len(chunk)
                        if max_bytes is not None and total > max_bytes:
                            raise TelegramAPIError(
                                f"File exceeds maximum allowed size of {max_bytes} bytes."
                            )
                        chunks.append(chunk)
                    return b"".join(chunks)
        except httpx.RequestError as exc:
            raise TelegramAPIError(
                f"Telegram file download network error: {type(exc).__name__}"
            ) from None

    async def get_updates(
        self,
        offset: int | None = None,
        timeout: int = 25,
    ) -> list[dict[str, Any]]:
        """Long-poll Telegram updates during APP_ENV=local development."""
        payload: dict[str, Any] = {"timeout": timeout}
        if offset is not None:
            payload["offset"] = offset
        result = await self._post("getUpdates", payload, timeout=float(timeout) + 10.0)
        return result if isinstance(result, list) else []