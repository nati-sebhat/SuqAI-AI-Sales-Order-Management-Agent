"""Central Telegram update router with idempotency and role-based dispatch.


"""

from __future__ import annotations

import logging
from typing import Any

from adapters.dynamodb import DynamoDBAdapter
from app.callbacks import dispatch_callback
from app.config import Settings
from app.telegram_client import TelegramClient

logger = logging.getLogger(__name__)


async def route_update(
    update: dict[str, Any],
    settings: Settings,
    db: DynamoDBAdapter,
    telegram: TelegramClient,
) -> dict[str, Any]:
    """Process one Telegram Update payload with ProcessedUpdates idempotency."""
    update_id = update.get("update_id")
    if update_id is not None:
        is_new = db.mark_update_processed(update_id)
        if not is_new:
            logger.info("Duplicate update_id=%s ignored.", update_id)
            return {"status": "duplicate", "update_id": update_id}

    # 1. Zero-token inline button callbacks
    if "callback_query" in update:
        # Dispatches to onb:, ing:, cust:, stk:, ord:, pay: handlers.
        await dispatch_callback(update["callback_query"], telegram)
        return {"status": "ok", "route": "callback_query"}

    # 2. Connected Telegram channel posts (new or edited)
    if "channel_post" in update or "edited_channel_post" in update:
        post = update.get("channel_post") or update.get("edited_channel_post") or {}
        # TODO(Natnael): Dispatch channel_post / edited_channel_post to modules.channel_sync.sync
        logger.debug("Channel post event received: chat_id=%s", (post.get("chat") or {}).get("id"))
        return {"status": "ok", "route": "channel_post"}

    # 3. Private direct messages (seller DM, /testbuyer preview, active handoff, or buyer DM)
    message = update.get("message")
    if not isinstance(message, dict):
        return {"status": "ignored", "reason": "unsupported_update_type"}

    chat = message.get("chat") or {}
    if chat.get("type") != "private":
        return {"status": "ignored", "reason": "non_private_chat"}

    sender_id = (message.get("from") or {}).get("id")
    text = (message.get("text") or "").strip()

    # TODO(Natnael): Implement role & state dispatch:
    #   a) Check Shops table (GSI on owner_telegram_id) to detect registered seller.
    #   b) Handle /testbuyer toggle so a seller can preview their own storefront as a buyer
    #      and exit back to seller mode cleanly.
    #   c) Route seller DM (unless in /testbuyer mode) to:
    #      - /start onboarding or forwarded/JSON batch import (modules/seller_onboarding)
    #      - /stock zero-token quick-editor (modules/seller_ops/stock_menu.py)
    #      - seller operations agent (modules/seller_ops/agent.py)
    #   d) Check ConversationState for active human handoff (mode == "handoff") ->
    #      relay message two-way via modules/customer_agent/handoff.py.
    #   e) Route buyer DM:
    #      - Parse /start shop_<id> or /start shop_<id>_prod_<prod_id> deep links
    #      - Enforce daily per-shop message cap (settings.daily_shop_msg_cap)
    #      - Route receipt photos / transaction references for awaiting_payment orders
    #        to modules/payments/receipt_handler.py
    #      - Route /orders lookup to modules/orders/fulfillment.py
    #      - Route buyer chat to modules/customer_agent/agent.py
    logger.debug(
        "Private message received: sender_id=%s has_text=%s",
        sender_id,
        bool(text),
    )
    return {"status": "ok", "route": "private_message"}
