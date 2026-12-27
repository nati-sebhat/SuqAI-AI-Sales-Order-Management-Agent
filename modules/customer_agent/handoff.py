"""Two-way human handoff relay between buyer and seller.


Callback prefix: cust:
"""

from __future__ import annotations

import logging
import time
import uuid
from decimal import Decimal
from typing import Any

from adapters.dynamodb import DynamoDBAdapter
from app.config import Settings, get_settings
from app.telegram_client import TelegramAPIError, TelegramClient

logger = logging.getLogger(__name__)

_SESSION_SHOP_ID = "SYS#SESSION"
_SESSION_TTL_SECONDS = 7 * 24 * 60 * 60
_SUMMARY_HISTORY_LIMIT = 6


def _resolve_deps(
    db: DynamoDBAdapter | None,
    telegram: TelegramClient | None,
    settings: Settings | None,
) -> tuple[DynamoDBAdapter, TelegramClient, Settings]:
    active_settings = settings or get_settings()
    db_adapter = db or DynamoDBAdapter(
        region_name=active_settings.aws_region,
        table_prefix=active_settings.dynamodb_table_prefix,
    )
    tg_client = telegram or TelegramClient(active_settings.telegram_bot_token)
    return db_adapter, tg_client, active_settings


def _resume_keyboard(owner_telegram_id: int, handoff_session_id: str) -> dict[str, Any]:
    callback_data = f"cust:resume:{owner_telegram_id}:{handoff_session_id}"
    if len(callback_data.encode("utf-8")) > 64:
        raise ValueError("Resume Bot callback exceeds Telegram's 64-byte limit.")
    return {
        "inline_keyboard": [
            [
                {
                    "text": "Resume Bot",
                    "callback_data": callback_data,
                }
            ]
        ]
    }


def _is_handoff_session_id(value: str) -> bool:
    return len(value) == 32 and all(char in "0123456789abcdef" for char in value)


def _extract_relay_text(message: dict[str, Any]) -> str:
    text = message.get("text")
    if isinstance(text, str) and text.strip():
        return text.strip()
    caption = message.get("caption")
    if isinstance(caption, str) and caption.strip():
        return caption.strip()
    if message.get("photo"):
        return "[Buyer/Seller sent a photo]"
    if message.get("document"):
        return "[Attachment sent]"
    return ""


def _is_amharic(text: str) -> bool:
    return any("\u1200" <= char <= "\u137F" for char in text)


async def _send_handoff_message(
    telegram: TelegramClient,
    chat_id: int,
    text: str,
    *,
    reply_markup: dict[str, Any] | None = None,
) -> None:
    try:
        await telegram.send_message(chat_id, text, reply_markup=reply_markup)
    except TelegramAPIError:
        logger.exception(
            "Telegram delivery failed for handoff chat_id=%s; persisted handoff state retained",
            chat_id,
        )
        raise


def _build_seller_summary(
    shop: dict[str, Any],
    buyer_telegram_id: int,
    reason: str,
    conv_state: dict[str, Any] | None,
    current_message: str | None = None,
) -> str:
    shop_name = str(shop.get("shop_name") or shop.get("shop_id") or "Shop")
    clean_reason = reason.strip() if isinstance(reason, str) and reason.strip() else "Customer requested human assistance."

    lines = [
        f"Human Handoff Request — {shop_name}",
        f"Buyer ID: {buyer_telegram_id}",
        f"Reason: {clean_reason}",
    ]
    if isinstance(current_message, str) and current_message.strip():
        lines.append(f"Current buyer message: {current_message.strip()[:500]}")

    cart = list(conv_state.get("cart") or []) if isinstance(conv_state, dict) else []
    if cart:
        subtotal = Decimal("0")
        cart_parts: list[str] = []
        for item in cart:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or item.get("product_id") or "Item")
            qty = int(item.get("qty") or 0)
            unit_price = Decimal(str(item.get("unit_price") or "0"))
            subtotal += unit_price * Decimal(qty)
            cart_parts.append(f"{name} x{qty}")
        lines.append(f"Cart ({subtotal} ETB): {', '.join(cart_parts)}")
    else:
        lines.append("Cart: Empty")

    history = list(conv_state.get("history") or []) if isinstance(conv_state, dict) else []
    recent = [
        entry
        for entry in history[-_SUMMARY_HISTORY_LIMIT:]
        if isinstance(entry, dict) and isinstance(entry.get("text"), str) and entry["text"].strip()
    ]
    if recent:
        lines.append("Recent chat:")
        for entry in recent:
            speaker = "Buyer" if entry.get("role") == "user" else "Bot"
            snippet = entry["text"].strip().replace("\n", " ")[:180]
            lines.append(f"- {speaker}: {snippet}")

    lines.append("Reply here to message the buyer directly, or tap Resume Bot when finished.")
    return "\n".join(lines)[:3900]


def _save_buyer_mode(
    db: DynamoDBAdapter,
    shop_id: str,
    buyer_telegram_id: int,
    mode: str,
    existing_state: dict[str, Any] | None = None,
) -> bool:
    state: dict[str, Any] = dict(existing_state) if isinstance(existing_state, dict) else {}
    state["shop_id"] = shop_id
    state["buyer_telegram_id"] = buyer_telegram_id
    state["mode"] = mode
    if mode != "handoff":
        state.pop("handoff_session_id", None)
    state.setdefault("cart", [])
    state.setdefault("history", [])
    state["ttl"] = int(time.time()) + _SESSION_TTL_SECONDS
    return db.put_conversation_state_if_unchanged(state)


async def handoff_to_human(
    shop_id: str,
    buyer_telegram_id: int,
    reason: str,
    *,
    current_message: str | None = None,
    notify_buyer: bool = True,
    db: DynamoDBAdapter | None = None,
    telegram: TelegramClient | None = None,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Persist a handoff, notify the seller, and optionally notify the buyer."""
    if not isinstance(shop_id, str) or not shop_id.strip():
        return {"ok": False, "status": "invalid_context", "error": "A valid shop context is required."}
    if (
        isinstance(buyer_telegram_id, bool)
        or not isinstance(buyer_telegram_id, int)
        or buyer_telegram_id <= 0
    ):
        return {"ok": False, "status": "invalid_context", "error": "A valid buyer context is required."}

    db_adapter, tg_client, _ = _resolve_deps(db, telegram, settings)

    shop = db_adapter.get_shop(shop_id)
    if not isinstance(shop, dict) or shop.get("owner_telegram_id") is None:
        logger.warning("handoff_to_human aborted: shop_id=%s missing or has no owner", shop_id)
        if notify_buyer:
            await _send_handoff_message(
                tg_client,
                buyer_telegram_id,
                (
                    "ይቅርታ፣ የሱቁን ባለቤት አሁን ማግኘት አልተቻለም።"
                    if isinstance(current_message, str) and _is_amharic(current_message)
                    else "Sorry, the shop owner could not be reached right now."
                ),
            )
        return {"ok": False, "status": "unavailable", "error": "Shop owner is unavailable."}

    owner_id = int(shop["owner_telegram_id"])
    if owner_id <= 0:
        return {"ok": False, "status": "unavailable", "error": "Shop owner is unavailable."}

    handoff_session_id = uuid.uuid4().hex
    resume_keyboard = _resume_keyboard(owner_id, handoff_session_id)
    if not db_adapter.start_handoff_session(
        owner_id,
        shop_id,
        buyer_telegram_id,
        handoff_session_id,
    ):
        seller_session = db_adapter.get_conversation_state(_SESSION_SHOP_ID, owner_id)
        buyer_state = db_adapter.get_conversation_state(shop_id, buyer_telegram_id)
        if (
            isinstance(seller_session, dict)
            and seller_session.get("mode") == "handoff"
            and seller_session.get("handoff_shop_id") == shop_id
            and str(seller_session.get("handoff_buyer_id")) == str(buyer_telegram_id)
            and isinstance(buyer_state, dict)
            and buyer_state.get("mode") == "handoff"
            and seller_session.get("handoff_session_id")
            == buyer_state.get("handoff_session_id")
        ):
            return {"ok": True, "status": "already_active"}

        logger.info(
            "handoff_to_human rejected: owner=%s already has an active handoff",
            owner_id,
        )
        if notify_buyer:
            await _send_handoff_message(
                tg_client,
                buyer_telegram_id,
                (
                    "የሱቁ ባለቤት አሁን ሌላ ደንበኛን እየረዳ ነው። እባክዎ ቆይተው እንደገና ይሞክሩ።"
                    if isinstance(current_message, str) and _is_amharic(current_message)
                    else "The shop owner is currently helping another customer. Please try again shortly."
                ),
            )
        return {"ok": False, "status": "busy", "error": "The shop owner is busy."}

    conv_state = db_adapter.get_conversation_state(shop_id, buyer_telegram_id)
    summary_text = _build_seller_summary(
        shop,
        buyer_telegram_id,
        reason,
        conv_state,
        current_message=current_message,
    )
    await _send_handoff_message(
        tg_client,
        owner_id,
        summary_text,
        reply_markup=resume_keyboard,
    )

    shop_name = str(shop.get("shop_name") or shop_id)
    if notify_buyer:
        await _send_handoff_message(
            tg_client,
            buyer_telegram_id,
            (
                f"ከ{shop_name} ባለቤት ጋር እያገናኘሁዎት ነው። መልዕክትዎን እዚህ ይላኩ፤ ባለቤቱም በቀጥታ ይመልስልዎታል።"
                if isinstance(current_message, str) and _is_amharic(current_message)
                else f"Connecting you with the {shop_name} owner now. Please send your message here and they will reply directly."
            ),
        )
    return {"ok": True, "status": "started"}


async def relay_handoff_message(
    shop_id: str,
    sender_telegram_id: int,
    message: dict[str, Any],
    *,
    db: DynamoDBAdapter | None = None,
    telegram: TelegramClient | None = None,
    settings: Settings | None = None,
) -> None:
    """Relay messages two-way between buyer and seller while mode == 'handoff'."""
    db_adapter, tg_client, _ = _resolve_deps(db, telegram, settings)

    shop = db_adapter.get_shop(shop_id)
    if not isinstance(shop, dict) or shop.get("owner_telegram_id") is None:
        logger.warning("relay_handoff_message: shop_id=%s not found", shop_id)
        return

    owner_id = int(shop["owner_telegram_id"])
    shop_name = str(shop.get("shop_name") or shop_id)
    relay_text = _extract_relay_text(message)
    if not relay_text:
        await _send_handoff_message(
            tg_client,
            sender_telegram_id,
            "Please send a text message to continue the conversation.",
        )
        return

    # Seller replying to the active handoff buyer
    if sender_telegram_id == owner_id:
        seller_session = db_adapter.get_conversation_state(_SESSION_SHOP_ID, owner_id)
        raw_buyer_id = seller_session.get("handoff_buyer_id") if isinstance(seller_session, dict) else None
        session_shop_id = seller_session.get("handoff_shop_id") if isinstance(seller_session, dict) else None
        if (
            not isinstance(seller_session, dict)
            or seller_session.get("mode") != "handoff"
            or raw_buyer_id is None
            or session_shop_id != shop_id
        ):
            await _send_handoff_message(
                tg_client,
                owner_id,
                "No active buyer handoff session was found for this shop.",
            )
            return

        try:
            target_buyer_id = int(raw_buyer_id)
        except (TypeError, ValueError):
            logger.warning("Invalid buyer id in seller handoff session for owner=%s", owner_id)
            await _send_handoff_message(
                tg_client,
                owner_id,
                "The active handoff session is invalid. Please ask the buyer to reconnect.",
            )
            return

        if target_buyer_id <= 0:
            await _send_handoff_message(
                tg_client,
                owner_id,
                "The active handoff session is invalid. Please ask the buyer to reconnect.",
            )
            return

        buyer_state = db_adapter.get_conversation_state(shop_id, target_buyer_id)
        if not isinstance(buyer_state, dict) or buyer_state.get("mode") != "handoff":
            db_adapter.release_handoff_session(
                owner_id,
                shop_id,
                target_buyer_id,
                seller_session.get("handoff_session_id"),
            )
            await _send_handoff_message(
                tg_client,
                owner_id,
                "This handoff session has already ended. Returned to normal seller mode.",
            )
            return

        if buyer_state.get("handoff_session_id") != seller_session.get("handoff_session_id"):
            await _send_handoff_message(
                tg_client,
                owner_id,
                "This handoff session has changed. Please use the latest Resume Bot button.",
            )
            return

        await _send_handoff_message(
            tg_client,
            target_buyer_id,
            f"[{shop_name} Owner]: {relay_text}",
        )
        return

    # Buyer messaging the seller during active handoff
    buyer_state = db_adapter.get_conversation_state(shop_id, sender_telegram_id)
    if not isinstance(buyer_state, dict) or buyer_state.get("mode") != "handoff":
        logger.info(
            "relay_handoff_message ignored: shop_id=%s buyer=%s not in handoff mode",
            shop_id,
            sender_telegram_id,
        )
        return

    seller_session = db_adapter.get_conversation_state(_SESSION_SHOP_ID, owner_id)
    if (
        not isinstance(seller_session, dict)
        or seller_session.get("mode") != "handoff"
        or seller_session.get("handoff_shop_id") != shop_id
        or str(seller_session.get("handoff_buyer_id")) != str(sender_telegram_id)
    ):
        logger.warning(
            "Stale handoff state: shop_id=%s buyer=%s has no matching seller session",
            shop_id,
            sender_telegram_id,
        )
        mode_restored = _save_buyer_mode(
            db_adapter,
            shop_id,
            sender_telegram_id,
            "bot",
            existing_state=buyer_state,
        )
        if not mode_restored:
            logger.info(
                "Buyer handoff state changed before stale-session cleanup: shop_id=%s buyer=%s",
                shop_id,
                sender_telegram_id,
            )
        await _send_handoff_message(
            tg_client,
            sender_telegram_id,
            (
                "This handoff session is no longer active. The AI assistant is available again."
                if mode_restored
                else "Your handoff state changed while processing. Please send your message again."
            ),
        )
        return

    if buyer_state.get("handoff_session_id") != seller_session.get("handoff_session_id"):
        await _send_handoff_message(
            tg_client,
            sender_telegram_id,
            "Your handoff session changed. Please send your message again.",
        )
        return

    await _send_handoff_message(
        tg_client,
        owner_id,
        f"[Buyer {sender_telegram_id}]: {relay_text}",
        reply_markup=(
            _resume_keyboard(owner_id, seller_session["handoff_session_id"])
            if isinstance(seller_session.get("handoff_session_id"), str)
            else None
        ),
    )


async def handle_customer_callback(
    callback_query: dict[str, Any],
    *,
    db: DynamoDBAdapter | None = None,
    telegram: TelegramClient | None = None,
    settings: Settings | None = None,
) -> None:
    """Handle cust: inline callbacks (including [ Resume Bot ])."""
    db_adapter, tg_client, _ = _resolve_deps(db, telegram, settings)

    callback_id = str(callback_query.get("id") or "")
    actor_id = (callback_query.get("from") or {}).get("id")
    data = str(callback_query.get("data") or "")

    parts = data.split(":", 3)
    if len(parts) != 4 or parts[0] != "cust" or parts[1] != "resume":
        if callback_id:
            await tg_client.answer_callback_query(callback_id, text="Unsupported action.")
        return

    callback_owner = parts[2].strip()
    callback_reference = parts[3].strip()
    is_generation_callback = _is_handoff_session_id(callback_reference)
    if is_generation_callback:
        try:
            owner_id = int(callback_owner)
        except ValueError:
            owner_id = 0
        if owner_id <= 0:
            if callback_id:
                await tg_client.answer_callback_query(callback_id, text="Invalid owner reference.")
            return
        handoff_session_id: str | None = callback_reference
        shop_id: str | None = None
        buyer_telegram_id: int | None = None
    else:
        shop_id = callback_owner
        try:
            buyer_telegram_id = int(callback_reference)
        except ValueError:
            if callback_id:
                await tg_client.answer_callback_query(callback_id, text="Invalid buyer reference.")
            return
        if not shop_id or buyer_telegram_id <= 0:
            if callback_id:
                await tg_client.answer_callback_query(callback_id, text="Invalid handoff reference.")
            return
        handoff_session_id = None
        shop = db_adapter.get_shop(shop_id)
        if not isinstance(shop, dict) or shop.get("owner_telegram_id") is None:
            if callback_id:
                await tg_client.answer_callback_query(callback_id, text="Shop not found.", show_alert=True)
            return
        try:
            owner_id = int(shop["owner_telegram_id"])
        except (TypeError, ValueError):
            owner_id = 0

    if isinstance(actor_id, bool) or not isinstance(actor_id, int) or actor_id != owner_id:
        logger.warning(
            "Unauthorized cust:resume attempt by user=%s for owner=%s",
            actor_id,
            owner_id,
        )
        if callback_id:
            await tg_client.answer_callback_query(
                callback_id,
                text="Only the shop owner can resume the bot.",
                show_alert=True,
            )
        return

    seller_session = db_adapter.get_conversation_state(_SESSION_SHOP_ID, owner_id)
    if not isinstance(seller_session, dict) or seller_session.get("mode") != "handoff":
        if callback_id:
            await tg_client.answer_callback_query(
                callback_id,
                text="This handoff session is no longer active.",
                show_alert=True,
            )
        return

    if is_generation_callback:
        if seller_session.get("handoff_session_id") != handoff_session_id:
            if callback_id:
                await tg_client.answer_callback_query(
                    callback_id,
                    text="This handoff session is no longer active.",
                    show_alert=True,
                )
            return
        shop_id = seller_session.get("handoff_shop_id")
        try:
            buyer_telegram_id = int(seller_session.get("handoff_buyer_id"))
        except (TypeError, ValueError):
            buyer_telegram_id = 0
    elif (
        seller_session.get("handoff_session_id") is not None
        or seller_session.get("handoff_shop_id") != shop_id
        or str(seller_session.get("handoff_buyer_id")) != str(buyer_telegram_id)
    ):
        if callback_id:
            await tg_client.answer_callback_query(
                callback_id,
                text="This handoff session is no longer active.",
                show_alert=True,
            )
        return

    if (
        not isinstance(shop_id, str)
        or not shop_id.strip()
        or isinstance(buyer_telegram_id, bool)
        or not isinstance(buyer_telegram_id, int)
        or buyer_telegram_id <= 0
    ):
        if callback_id:
            await tg_client.answer_callback_query(callback_id, text="Invalid handoff reference.", show_alert=True)
        return

    shop = db_adapter.get_shop(shop_id)
    if not isinstance(shop, dict) or shop.get("owner_telegram_id") is None:
        if callback_id:
            await tg_client.answer_callback_query(callback_id, text="Shop not found.", show_alert=True)
        return
    try:
        current_owner_id = int(shop["owner_telegram_id"])
    except (TypeError, ValueError):
        current_owner_id = 0
    if current_owner_id != owner_id:
        if callback_id:
            await tg_client.answer_callback_query(
                callback_id,
                text="Only the shop owner can resume the bot.",
                show_alert=True,
            )
        return

    existing_buyer_state = db_adapter.get_conversation_state(shop_id, buyer_telegram_id)
    if not isinstance(existing_buyer_state, dict) or existing_buyer_state.get("mode") != "handoff":
        db_adapter.release_handoff_session(
            owner_id,
            shop_id,
            buyer_telegram_id,
            handoff_session_id,
        )
        if callback_id:
            await tg_client.answer_callback_query(
                callback_id,
                text="This handoff session has already ended.",
                show_alert=True,
            )
        return
    if existing_buyer_state.get("handoff_session_id") != handoff_session_id:
        if callback_id:
            await tg_client.answer_callback_query(
                callback_id,
                text="This handoff session is no longer active.",
                show_alert=True,
            )
        return

    if not db_adapter.finish_handoff_session(
        owner_id,
        shop_id,
        buyer_telegram_id,
        handoff_session_id,
    ):
        if callback_id:
            await tg_client.answer_callback_query(
                callback_id,
                text="This handoff session is no longer active.",
                show_alert=True,
            )
        return

    if callback_id:
        await tg_client.answer_callback_query(callback_id, text="AI assistant resumed.")

    cb_message = callback_query.get("message")
    if isinstance(cb_message, dict):
        chat_id = (cb_message.get("chat") or {}).get("id")
        message_id = cb_message.get("message_id")
        if chat_id is not None and isinstance(message_id, int):
            try:
                await tg_client.edit_message_reply_markup(chat_id, message_id, reply_markup=None)
            except TelegramAPIError as exc:
                logger.debug("Could not clear Resume Bot button: %s", exc)

    shop_name = str(shop.get("shop_name") or shop_id)
    await _send_handoff_message(
        tg_client,
        owner_id,
        f"AI assistant resumed for buyer {buyer_telegram_id}.",
    )
    await _send_handoff_message(
        tg_client,
        buyer_telegram_id,
        f"The {shop_name} AI assistant is back to help you with products, stock, and orders.",
    )
