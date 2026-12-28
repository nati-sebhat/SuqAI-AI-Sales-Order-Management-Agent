"""Bilingual (English/Amharic) Telegram Desktop export guide for sellers.

Callback prefix: ing:exhelp:
  - ing:exhelp:open -> send the guide as a new message (starts in English)
  - ing:exhelp:am   -> edit the guide message to Amharic
  - ing:exhelp:en   -> edit the guide message to English
"""

from __future__ import annotations

import logging
from typing import Any

from app.telegram_client import TelegramAPIError

logger = logging.getLogger(__name__)

OPEN_DATA = "ing:exhelp:open"
LANG_EN_DATA = "ing:exhelp:en"
LANG_AM_DATA = "ing:exhelp:am"

EXPORT_GUIDE_BUTTON: dict[str, Any] = {
    "inline_keyboard": [
        [{"text": "How to export / እንዴት?", "callback_data": OPEN_DATA}]
    ]
}

_TO_AM_MARKUP: dict[str, Any] = {
    "inline_keyboard": [[{"text": "አማርኛ", "callback_data": LANG_AM_DATA}]]
}

_TO_EN_MARKUP: dict[str, Any] = {
    "inline_keyboard": [[{"text": "English", "callback_data": LANG_EN_DATA}]]
}

GUIDE_EN = (
    "Export channel history (Telegram Desktop only)\n\n"
    "1. Open Telegram Desktop and go to your channel.\n"
    "2. Click ⋮ (top right) → Export chat history.\n"
    "3. Format: choose JSON (HTML won't work).\n"
    "4. Media:\n"
    "   • With photos: check Photos only (uncheck Videos, Voice, Files, etc.).\n"
    "   • Text only: uncheck all media.\n"
    "5. Select the last 60 days and click Export.\n"
    "6. Send either the exported folder as a normal .zip (no password, with photos) "
    "or just result.json (text only).\n\n"
    "Limits: .zip max 20 MB (each photo max 8 MB) · result.json max 2 MB · "
    "last 60 days · up to 40 products.\n"
    "Also accepted: .csv with first line name,price,stock,description (max 2 MB, 40 rows).\n"
    "Note: Old posts imported this way don't get Ask / Order buttons on the channel.\n"
    "Phone only? Forward recent product posts from your channel straight to me instead."
)

GUIDE_AM = (
    "የቻናል ታሪክን Export ማድረግ (Telegram Desktop ብቻ)\n\n"
    "1. Telegram Desktop ይክፈቱ እና ቻናልዎን ይምረጡ።\n"
    "2. ከላይ በቀኝ በኩል ያሉትን ሶስት ነጥቦች (⋮) ይጫኑ → Export chat history።\n"
    "3. Format: JSON ይምረጡ (HTML አይሰራም)።\n"
    "4. Media:\n"
    "   • ከፎቶ ጋር: Photos ብቻ ይምረጡ (Videos, Voice, Files ወዘተ ያጥፉ)።\n"
    "   • ጽሁፍ ብቻ: ሁሉንም ሚዲያ ያጥፉ።\n"
    "5. ያለፉትን 60 ቀናት ይምረጡና Export ይጫኑ።\n"
    "6. የወጣውን ፎልደር ያለ ፓስወርድ .zip አድርገው (ከፎቶ ጋር) "
    "ወይም result.json ብቻ (ጽሁፍ ብቻ) ወደዚህ ቦት ይላኩ።\n\n"
    "ገደቦች፡ .zip እስከ 20 MB (አንድ ፎቶ እስከ 8 MB) · result.json እስከ 2 MB · "
    "ያለፉት 60 ቀናት · እስከ 40 ምርቶች።\n"
    "ሌላ አማራጭ፡ የመጀመሪያ መስመሩ name,price,stock,description የሆነ .csv ፋይል "
    "(እስከ 2 MB፣ 40 ምርቶች)።\n"
    "ማሳሰቢያ፡ በዚህ መንገድ በሚገቡ የድሮ ፖስቶች ላይ Ask / Order ቁልፍ አይታከልም።\n"
    "ስልክ ብቻ የሚጠቀሙ ከሆነ? የቅርብ ጊዜ የምርት ፖስቶችዎን ከቻናልዎ ወደዚህ forward ያድርጉ።"
)


def _is_chat_id(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


async def handle_export_guide_callback(
    callback_query: dict[str, Any],
    *,
    telegram: Any,
) -> None:
    """Handle ing:exhelp:open / ing:exhelp:am / ing:exhelp:en buttons."""
    callback_id = str(callback_query.get("id") or "")
    data = str(callback_query.get("data") or "")
    action = data.removeprefix("ing:exhelp:")

    async def answer(text: str | None = None) -> None:
        if not callback_id:
            return
        try:
            await telegram.answer_callback_query(callback_id, text=text)
        except TelegramAPIError as exc:
            logger.debug("Could not answer export guide callback %s: %s", callback_id, exc)

    if action not in ("open", "en", "am"):
        await answer("Unsupported action.")
        return

    message = callback_query.get("message") or {}
    chat_id = (message.get("chat") or {}).get("id")
    if not _is_chat_id(chat_id):
        chat_id = (callback_query.get("from") or {}).get("id")
    if not _is_chat_id(chat_id):
        await answer()
        return

    await answer()

    if action == "open":
        await telegram.send_message(chat_id, GUIDE_EN, reply_markup=_TO_AM_MARKUP)
        return

    text, markup = (GUIDE_AM, _TO_EN_MARKUP) if action == "am" else (GUIDE_EN, _TO_AM_MARKUP)
    message_id = message.get("message_id")
    if isinstance(message_id, int) and not isinstance(message_id, bool):
        try:
            await telegram.edit_message_text(chat_id, message_id, text, reply_markup=markup)
        except TelegramAPIError as exc:
            logger.debug("Could not edit export guide message %s: %s", message_id, exc)
    else:
        await telegram.send_message(chat_id, text, reply_markup=markup)
