"""Deterministic buyer quotation calculator, checkout collection, and atomic stock locking.

Money rule (AGENTS.md): prices, fees and totals are always Decimal, never float,
and are computed in plain Python (no LLM math).
"""

from __future__ import annotations

import logging
import uuid
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any

from app.models import CartItem, Order

if TYPE_CHECKING:
    from adapters.dynamodb import DynamoDBAdapter
    from app.telegram_client import TelegramClient

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Errors: the caller (button handler / agent tool) catches these and tells the
# buyer what went wrong in a friendly message.
# ---------------------------------------------------------------------------


class CheckoutError(Exception):
    """Base class for expected checkout failures."""


class InvalidCheckoutDetailsError(CheckoutError):
    """Buyer name / phone / address / delivery fee is missing or invalid."""


class EmptyCartError(CheckoutError):
    """The buyer has nothing in their cart for this shop."""


class ProductUnavailableError(CheckoutError):
    """A cart product no longer exists or was deactivated by the seller."""


class InsufficientStockError(CheckoutError):
    """Another buyer took the stock first (or there was never enough)."""

    def __init__(self, product_name: str) -> None:
        super().__init__(f"Not enough stock for {product_name}.")
        self.product_name = product_name


# ---------------------------------------------------------------------------
# 1. Quotation math
# ---------------------------------------------------------------------------


def calculate_quotation(items: list[CartItem], delivery_fee: Decimal = Decimal("0")) -> Decimal:
    """Compute exact ETB grand total using Decimal arithmetic only (never float)."""
    # sum() needs a Decimal start value; its default start is the int 0.
    subtotal = sum((item.line_subtotal for item in items), Decimal("0"))
    return subtotal + delivery_fee


# ---------------------------------------------------------------------------
# 2. Helpers
# ---------------------------------------------------------------------------


def _default_db() -> DynamoDBAdapter:
    from adapters.dynamodb import DynamoDBAdapter
    from app.config import get_settings

    settings = get_settings()
    return DynamoDBAdapter(
        region_name=settings.aws_region,
        table_prefix=settings.dynamodb_table_prefix,
    )


def _clean_text(payload: dict[str, Any], key: str) -> str:
    value = payload.get(key)
    text = value.strip() if isinstance(value, str) else ""
    if not text:
        raise InvalidCheckoutDetailsError(f"Missing {key.replace('_', ' ')}.")
    return text


def _parse_delivery_fee(payload: dict[str, Any]) -> Decimal:
    raw = payload.get("delivery_fee", "0")
    if isinstance(raw, bool):
        raise InvalidCheckoutDetailsError("Invalid delivery fee.")
    try:
        # str() first so a float never leaks binary noise into a Decimal.
        fee = Decimal(str(raw).strip())
    except (InvalidOperation, ValueError):
        raise InvalidCheckoutDetailsError("Invalid delivery fee.") from None
    if not fee.is_finite() or fee < Decimal("0"):
        raise InvalidCheckoutDetailsError("Invalid delivery fee.")
    return fee


def _price_cart_from_catalog(
    db: DynamoDBAdapter,
    shop_id: str,
    raw_cart: list[dict[str, Any]],
) -> list[CartItem]:
    """Rebuild cart lines using LIVE catalog prices for this shop.

    Prices stored in the cart may be stale (seller edited the price) and must never
    come from the buyer, so we re-read each product by (shop_id, product_id).
    """
    items: list[CartItem] = []
    for raw in raw_cart:
        product_id = str(raw.get("product_id", "")).strip()
        qty = int(raw.get("qty", 0))
        product = db.get_product(shop_id, product_id) if product_id else None
        if not product or not product.get("is_active", True):
            name = str(raw.get("name") or product_id or "an item")
            raise ProductUnavailableError(f"{name} is no longer available.")
        items.append(
            CartItem(
                product_id=product_id,
                name=str(product["name"]),
                qty=qty,
                unit_price=product["price"],
            )
        )
    return items


def _rollback_reservations(
    db: DynamoDBAdapter,
    shop_id: str,
    reserved: list[CartItem],
) -> None:
    """Put back stock for every line already reserved (all-or-nothing orders)."""
    for item in reserved:
        try:
            db.restore_stock(shop_id, item.product_id, item.qty)
        except Exception:
            # Keep going so one failure does not strand the other lines.
            logger.exception(
                "Rollback failed: shop_id=%s product_id=%s qty=%s",
                shop_id,
                item.product_id,
                item.qty,
            )


# ---------------------------------------------------------------------------
# 3. Confirm order
# ---------------------------------------------------------------------------


async def confirm_order_and_reserve_stock(
    shop_id: str,
    buyer_telegram_id: int,
    checkout_payload: dict[str, Any],
    *,
    db: DynamoDBAdapter | None = None,
    telegram: TelegramClient | None = None,
) -> None:
    """Atomically reserve stock via DynamoDB conditional writes and create Order.

    ``checkout_payload`` carries only what the buyer typed:
        buyer_name, buyer_phone, delivery_address, and optionally delivery_fee.
    The cart is read from ConversationState and prices from the live catalog.

    Success: returns None, the Order exists with status awaiting_payment, and the
    cart is cleared. Failure: raises a CheckoutError subclass and leaves stock untouched.
    """
    db = db or _default_db()

    buyer_name = _clean_text(checkout_payload, "buyer_name")
    buyer_phone = _clean_text(checkout_payload, "buyer_phone")
    delivery_address = _clean_text(checkout_payload, "delivery_address")
    delivery_fee = _parse_delivery_fee(checkout_payload)

    state = db.get_conversation_state(shop_id, buyer_telegram_id) or {}
    raw_cart = list(state.get("cart") or [])
    if not raw_cart:
        raise EmptyCartError("Your cart is empty.")

    items = _price_cart_from_catalog(db, shop_id, raw_cart)
    total_amount = calculate_quotation(items, delivery_fee)

    reserved: list[CartItem] = []
    try:
        for item in items:
            # Atomic check-and-subtract inside DynamoDB: False means someone else won.
            if not db.reserve_stock(shop_id, item.product_id, item.qty):
                raise InsufficientStockError(item.name)
            reserved.append(item)

        order = Order(
            shop_id=shop_id,
            order_id=f"ord_{uuid.uuid4().hex[:10]}",
            buyer_telegram_id=buyer_telegram_id,
            buyer_name=buyer_name,
            buyer_phone=buyer_phone,
            delivery_address=delivery_address,
            items=items,
            delivery_fee=delivery_fee,
            total_amount=total_amount,
        )
        db.put_order(order.model_dump(mode="python"))
    except Exception:
        _rollback_reservations(db, shop_id, reserved)
        raise

    # Order is saved; the cart has been converted into it.
    state["cart"] = []
    db.put_conversation_state(state)

    if telegram is not None:
        await telegram.send_message(
            buyer_telegram_id,
            f"Order {order.order_id} placed. Total: {total_amount} ETB.\n"
            "Please pay and send your receipt photo or transaction reference here.",
        )