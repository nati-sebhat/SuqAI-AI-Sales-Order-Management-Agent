"""Two-way human handoff relay between buyer and seller.


Callback prefix: cust:
"""

from __future__ import annotations

import logging
import time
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


def _resume_keyboard(shop_id: str, buyer_telegram_id: int) -> dict[str, Any]:
    return {
        "inline_keyboard": [
            [
                {
                    "text": "Resume Bot",
                    "callback_data": f"cust:resume:{shop_id}:{buyer_telegram_id}",
                }
            ]
        ]
    }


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


def _build_seller_summary(
    shop: dict[str, Any],
    buyer_telegram_id: int,
    reason: str,
    conv_state: dict[str, Any] | None,
) -> str:
    shop_name = str(shop.get("shop_name") or shop.get("shop_id") or "Shop")
    clean_reason = reason.strip() if isinstance(reason, str) and reason.strip() else "Customer requested human assistance."

    lines = [
        f"Human Handoff Request — {shop_name}",
        f"Buyer ID: {buyer_telegram_id}",
        f"Reason: {clean_reason}",
    ]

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
) -> dict[str, Any]:
    state: dict[str, Any] = dict(existing_state) if isinstance(existing_state, dict) else {}
    state["shop_id"] = shop_id
    state["buyer_telegram_id"] = buyer_telegram_id
    state["mode"] = mode
    state.setdefault("cart", [])
    state.setdefault("history", [])
    state["ttl"] = int(time.time()) + _SESSION_TTL_SECONDS
    db.put_conversation_state(state)
    return state


def _save_seller_handoff_session(
    db: DynamoDBAdapter,
    owner_telegram_id: int,
    *,
    mode: str,
    shop_id: str | None = None,
    buyer_telegram_id: int | None = None,
) -> None:
    existing = db.get_conversation_state(_SESSION_SHOP_ID, owner_telegram_id)
    session: dict[str, Any] = dict(existing) if isinstance(existing, dict) else {}
    session["shop_id"] = _SESSION_SHOP_ID
    session["buyer_telegram_id"] = owner_telegram_id
    session["mode"] = mode
    session.setdefault("cart", [])
    session.setdefault("history", [])
    if mode == "handoff" and buyer_telegram_id is not None:
        session["handoff_buyer_id"] = buyer_telegram_id
        if shop_id:
            session["handoff_shop_id"] = shop_id
    else:
        session.pop("handoff_buyer_id", None)
        session.pop("handoff_shop_id", None)
    session["ttl"] = int(time.time()) + _SESSION_TTL_SECONDS
    db.put_conversation_state(session)


async def handoff_to_human(
    shop_id: str,
    buyer_telegram_id: int,
    reason: str,
    *,
    db: DynamoDBAdapter | None = None,
    telegram: TelegramClient | None = None,
    settings: Settings | None = None,
) -> None:
    """Summarize chat for seller, set ConversationState.mode='handoff', and notify both sides."""
    db_adapter, tg_client, _ = _resolve_deps(db, telegram, settings)

    shop = db_adapter.get_shop(shop_id)
    if not isinstance(shop, dict) or shop.get("owner_telegram_id") is None:
        logger.warning("handoff_to_human aborted: shop_id=%s missing or has no owner", shop_id)
        await tg_client.send_message(
            buyer_telegram_id,
            "Sorry, the shop owner could not be reached right now.",
        )
        return

    owner_id = int(shop["owner_telegram_id"])
    conv_state = db_adapter.get_conversation_state(shop_id, buyer_telegram_id)

    _save_buyer_mode(db_adapter, shop_id, buyer_telegram_id, "handoff", existing_state=conv_state)
    _save_seller_handoff_session(
        db_adapter,
        owner_id,
        mode="handoff",
        shop_id=shop_id,
        buyer_telegram_id=buyer_telegram_id,
    )

    summary_text = _build_seller_summary(shop, buyer_telegram_id, reason, conv_state)
    await tg_client.send_message(
        owner_id,
        summary_text,
        reply_markup=_resume_keyboard(shop_id, buyer_telegram_id),
    )

    shop_name = str(shop.get("shop_name") or shop_id)
    await tg_client.send_message(
        buyer_telegram_id,
        f"Connecting you with the {shop_name} owner now. Please send your message here and they will reply directly.",
    )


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
        await tg_client.send_message(
            sender_telegram_id,
            "Please send a text message to continue the conversation.",
        )
        return

    # Seller replying to the active handoff buyer
    if sender_telegram_id == owner_id:
        seller_session = db_adapter.get_conversation_state(_SESSION_SHOP_ID, owner_id)
        raw_buyer_id = seller_session.get("handoff_buyer_id") if isinstance(seller_session, dict) else None
        if raw_buyer_id is None:
            _save_seller_handoff_session(db_adapter, owner_id, mode="bot")
            await tg_client.send_message(
                owner_id,
                "No active buyer handoff session was found. Returned to normal seller mode.",
            )
            return

        target_buyer_id = int(raw_buyer_id)
        buyer_state = db_adapter.get_conversation_state(shop_id, target_buyer_id)
        if not isinstance(buyer_state, dict) or buyer_state.get("mode") != "handoff":
            _save_seller_handoff_session(db_adapter, owner_id, mode="bot")
            await tg_client.send_message(
                owner_id,
                "This handoff session has already ended. Returned to normal seller mode.",
            )
            return

        await tg_client.send_message(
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

    # Ensure seller session points to this buyer so seller replies route back here
    _save_seller_handoff_session(
        db_adapter,
        owner_id,
        mode="handoff",
        shop_id=shop_id,
        buyer_telegram_id=sender_telegram_id,
    )
    await tg_client.send_message(
        owner_id,
        f"[Buyer {sender_telegram_id}]: {relay_text}",
        reply_markup=_resume_keyboard(shop_id, sender_telegram_id),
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

    shop_id = parts[2].strip()
    try:
        buyer_telegram_id = int(parts[3].strip())
    except ValueError:
        if callback_id:
            await tg_client.answer_callback_query(callback_id, text="Invalid buyer reference.")
        return

    if not shop_id or buyer_telegram_id <= 0:
        if callback_id:
            await tg_client.answer_callback_query(callback_id, text="Invalid handoff reference.")
        return

    shop = db_adapter.get_shop(shop_id)
    if not isinstance(shop, dict) or shop.get("owner_telegram_id") is None:
        if callback_id:
            await tg_client.answer_callback_query(callback_id, text="Shop not found.", show_alert=True)
        return

    owner_id = int(shop["owner_telegram_id"])
    if isinstance(actor_id, bool) or not isinstance(actor_id, int) or actor_id != owner_id:
        logger.warning(
            "Unauthorized cust:resume attempt by user=%s for shop_id=%s",
            actor_id,
            shop_id,
        )
        if callback_id:
            await tg_client.answer_callback_query(
                callback_id,
                text="Only the shop owner can resume the bot.",
                show_alert=True,
            )
        return

    existing_buyer_state = db_adapter.get_conversation_state(shop_id, buyer_telegram_id)
    _save_buyer_mode(
        db_adapter,
        shop_id,
        buyer_telegram_id,
        "bot",
        existing_state=existing_buyer_state,
    )
    _save_seller_handoff_session(db_adapter, owner_id, mode="bot")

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
    await tg_client.send_message(
        owner_id,
        f"AI assistant resumed for buyer {buyer_telegram_id}.",
    )
    await tg_client.send_message(
        buyer_telegram_id,
        f"The {shop_name} AI assistant is back to help you with products, stock, and orders.",
    )
