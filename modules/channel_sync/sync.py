"""Live Telegram channel post ingestion and Ask/Order deep-link attachment.


"""

from __future__ import annotations

import logging
import re
import time
import uuid
from decimal import Decimal, InvalidOperation
from typing import Any

from adapters.dynamodb import DynamoDBAdapter
from app.models import PendingAction
from app.telegram_client import TelegramClient

logger = logging.getLogger(__name__)

_PENDING_ACTION_TTL_SECONDS = 30 * 60  # 30 minutes
_START_PARAM_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

_CURRENCY_AFTER_RE = re.compile(
    r"(?<![A-Za-z0-9.,])(\d{1,3}(?:,\d{3})*(?:\.\d{1,2})?|\d+(?:\.\d{1,2})?)"
    r"\s*(?:etb|birr|br\.?|ብር)(?=$|\s|[,.;:!?)/])",
    re.IGNORECASE,
)
_CURRENCY_BEFORE_RE = re.compile(
    r"(?<![A-Za-z])(?:etb|birr|br\.?)\s*"
    r"(\d{1,3}(?:,\d{3})*(?:\.\d{1,2})?|\d+(?:\.\d{1,2})?)(?=$|[^\d.])",
    re.IGNORECASE,
)
_PRICE_LABEL_RE = re.compile(
    r"(?:price|ዋጋ)\s*[:=\-]?\s*(?:etb|birr|br\.?)?\s*"
    r"(\d{1,3}(?:,\d{3})*(?:\.\d{1,2})?|\d+(?:\.\d{1,2})?)(?=$|[^\d.])",
    re.IGNORECASE,
)
_STOCK_RE = re.compile(
    r"(?:stock|qty|quantity|ብዛት)\s*[:=\-]?\s*(\d{1,5})(?=$|[^\d])",
    re.IGNORECASE,
)
_PRICE_ONLY_LINE_RE = re.compile(
    r"(?:price|ዋጋ|etb|birr|br\.?|ብር|[\d,.\s:\-=/+•*#])+",
    re.IGNORECASE,
)


def get_shop_by_channel(db: DynamoDBAdapter, channel_id: int) -> dict[str, Any] | None:
    """Resolve a connected Telegram channel_id to its Shop record via Shops pointer row."""
    pointer = db.get_shop(f"CHANNEL#{channel_id}")
    if not isinstance(pointer, dict):
        return None
    target_shop_id = pointer.get("target_shop_id")
    if not isinstance(target_shop_id, str) or not target_shop_id.strip():
        return None
    return db.get_shop(target_shop_id.strip())


def _parse_positive_decimal(raw_value: str) -> Decimal | None:
    cleaned = raw_value.replace(",", "").strip()
    if not cleaned:
        return None
    try:
        amount = Decimal(cleaned)
    except InvalidOperation:
        return None
    if not amount.is_finite() or amount <= Decimal("0"):
        return None
    return amount


def _extract_price(text: str) -> Decimal | None:
    for pattern in (_CURRENCY_AFTER_RE, _CURRENCY_BEFORE_RE, _PRICE_LABEL_RE):
        match = pattern.search(text)
        if match:
            price = _parse_positive_decimal(match.group(1))
            if price is not None:
                return price
    return None


def _extract_stock(text: str) -> tuple[int, bool]:
    match = _STOCK_RE.search(text)
    if not match:
        return 0, False
    return int(match.group(1)), True


def _extract_name(text: str) -> str:
    lines = [line.strip(" -*:•#") for line in text.splitlines()]
    non_empty = [line for line in lines if line]
    for line in non_empty:
        if not _PRICE_ONLY_LINE_RE.fullmatch(line):
            return line[:120]
    return non_empty[0][:120] if non_empty else "Untitled product"


def _largest_photo_file_id(post: dict[str, Any]) -> str | None:
    photos = post.get("photo")
    if not isinstance(photos, list) or not photos:
        return None
    valid = [p for p in photos if isinstance(p, dict) and isinstance(p.get("file_id"), str)]
    if not valid:
        return None
    has_dims = any(
        isinstance(p.get("width"), int)
        or isinstance(p.get("height"), int)
        or isinstance(p.get("file_size"), int)
        for p in valid
    )
    if has_dims:
        best = max(
            valid,
            key=lambda p: (
                int(p.get("width") or 0) * int(p.get("height") or 0),
                int(p.get("file_size") or 0),
            ),
        )
        return str(best["file_id"])
    return str(valid[-1]["file_id"])


def extract_product_draft(text: str) -> dict[str, Any] | None:
    """Parse a channel caption or post body into a product draft dict, or None if no price."""
    cleaned = text.strip()
    if not cleaned:
        return None
    price = _extract_price(cleaned)
    if price is None:
        return None
    stock_qty, _ = _extract_stock(cleaned)
    return {
        "name": _extract_name(cleaned),
        "description": cleaned[:1000],
        "price": str(price),
        "stock_qty": stock_qty,
        "unit": "piece",
    }


def _find_product_by_channel_msg(
    db: DynamoDBAdapter,
    shop_id: str,
    message_id: int,
) -> dict[str, Any] | None:
    for product in db.list_products(shop_id, active_only=False):
        msg_id = product.get("channel_msg_id")
        if not isinstance(msg_id, bool) and msg_id == message_id:
            return product
    return None


def _coerce_owner_id(raw_owner_id: Any) -> int | None:
    if isinstance(raw_owner_id, bool) or raw_owner_id is None:
        return None
    try:
        return int(raw_owner_id)
    except (TypeError, ValueError):
        return None


async def handle_channel_post(
    post: dict[str, Any],
    *,
    db: DynamoDBAdapter,
    telegram: TelegramClient,
) -> dict[str, Any]:
    """Process a new or edited channel_post and stage product drafts for seller approval."""
    chat = post.get("chat") or {}
    channel_id = chat.get("id")
    message_id = post.get("message_id")
    if (
        isinstance(channel_id, bool)
        or not isinstance(channel_id, int)
        or isinstance(message_id, bool)
        or not isinstance(message_id, int)
    ):
        return {"status": "ignored", "reason": "missing_channel_or_message_id"}

    caption = post.get("caption")
    text = post.get("text")
    raw_field = caption if isinstance(caption, str) and caption.strip() else text
    raw_text = raw_field.strip() if isinstance(raw_field, str) else ""
    if not raw_text:
        return {"status": "ignored", "reason": "empty_post_text"}

    draft = extract_product_draft(raw_text)
    if draft is None:
        logger.debug("Channel post %s in %s has no price; skipping.", message_id, channel_id)
        return {"status": "ignored", "reason": "no_price_detected"}

    shop = get_shop_by_channel(db, channel_id)
    if not shop:
        logger.info("No shop linked for channel_id=%s", channel_id)
        return {"status": "ignored", "reason": "shop_not_linked"}

    shop_id = str(shop["shop_id"])
    owner_id = _coerce_owner_id(shop.get("owner_telegram_id"))
    if owner_id is None:
        logger.warning("Shop %s is missing a valid owner_telegram_id.", shop_id)
        return {"status": "ignored", "reason": "missing_owner"}

    existing = _find_product_by_channel_msg(db, shop_id, message_id)
    is_edit = existing is not None
    product_id = str(existing["product_id"]) if existing else f"prod_{uuid.uuid4().hex[:10]}"
    action_type = "update_product" if is_edit else "add_products"

    draft_product = {
        **draft,
        "shop_id": shop_id,
        "product_id": product_id,
        "photo_file_id": _largest_photo_file_id(post),
        "channel_msg_id": message_id,
        "is_active": True,
    }

    action_id = f"ch_{uuid.uuid4().hex[:12]}"
    pending = PendingAction(
        action_id=action_id,
        shop_id=shop_id,
        actor_telegram_id=owner_id,
        actor_role="seller",
        action_type=action_type,
        payload={
            "source": "channel_sync",
            "is_edit": is_edit,
            "channel_id": channel_id,
            "message_id": message_id,
            "product": draft_product,
        },
        ttl=int(time.time()) + _PENDING_ACTION_TTL_SECONDS,
    )
    db.put_pending_action(pending.model_dump())

    currency = str(shop.get("currency") or "ETB")
    heading = "Updated channel post detected" if is_edit else "New channel post detected"
    _, has_explicit_stock = _extract_stock(raw_text)
    stock_note = (
        str(draft_product["stock_qty"])
        if has_explicit_stock
        else "0 (set before buyers order)"
    )
    summary_text = (
        f"{heading}\n\n"
        f"Product: {draft_product['name']}\n"
        f"Price: {draft_product['price']} {currency}\n"
        f"Stock: {stock_note}\n\n"
        "Approve to publish this draft to your catalog and attach the order button?"
    )
    reply_markup = {
        "inline_keyboard": [
            [
                {"text": "Approve", "callback_data": f"ing:ok:{action_id}"},
                {"text": "Ignore", "callback_data": f"ing:no:{action_id}"},
            ]
        ]
    }
    await telegram.send_message(
        chat_id=owner_id,
        text=summary_text,
        reply_markup=reply_markup,
    )
    return {
        "status": "staged",
        "action_id": action_id,
        "action_type": action_type,
        "product_id": product_id,
    }


async def attach_order_button(
    channel_id: int,
    message_id: int,
    shop_id: str,
    product_id: str,
    *,
    telegram: TelegramClient,
    button_text: str = "Ask / Order",
) -> None:
    """Attach an inline [ Ask / Order ] deep-link button under an approved channel post."""
    start_param = f"shop_{shop_id}_prod_{product_id}"
    if not _START_PARAM_RE.match(start_param):
        raise ValueError(
            f"Telegram start parameter must be 1-64 chars of [A-Za-z0-9_-], got {start_param!r}"
        )

    bot_username = (await telegram.get_bot_username()).lstrip("@")
    deep_link = f"https://t.me/{bot_username}?start={start_param}"
    reply_markup = {
        "inline_keyboard": [
            [{"text": button_text, "url": deep_link}]
        ]
    }
    await telegram.edit_message_reply_markup(
        chat_id=channel_id,
        message_id=message_id,
        reply_markup=reply_markup,
    )