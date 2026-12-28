"""Deterministic buyer quotation calculator, checkout collection, and atomic stock locking.

Money rule (AGENTS.md): prices, fees and totals are always Decimal, never float,
and are computed in plain Python (no LLM math).
"""

from __future__ import annotations

import logging
import re
import uuid
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any

from app.models import CartItem, Order
from app.telegram_client import TelegramAPIError
from modules.seller_onboarding.setup_flow import is_person_name
from modules.orders.fulfillment import send_seller_order_card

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

def _payment_instructions(shop: dict[str, Any] | None) -> str:
    """List the shop's receiving accounts so the buyer knows where to pay."""
    lines = []
    for account in (shop or {}).get("payment_accounts") or []:
        lines.append(
            f"- {account.get('provider')}: {account.get('account_number')} "
            f"({account.get('account_holder_name')})"
        )
    if not lines:
        return "Ask the seller where to pay."
    return "Pay to:\n" + "\n".join(lines)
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
    state.pop("checkout", None)
    db.put_conversation_state(state)

    if telegram is not None:
        await telegram.send_message(
            buyer_telegram_id,
            f"Order {order.order_id} placed. Total: {total_amount} ETB.\n"
            f"{_payment_instructions(db.get_shop(shop_id))}\n"
            "After paying, send your receipt photo or transaction reference here.",
        )
        try:
            await send_seller_order_card(shop_id, order.order_id, db=db, telegram=telegram)
        except Exception:
            # The order is already saved; a failed notice must not undo it.
            logger.exception("Could not notify seller about order %s", order.order_id)
        


# ---------------------------------------------------------------------------
# 4. Checkout conversation: quote -> name -> phone -> address -> [Confirm Order]
#
# Progress lives in ConversationState under the "checkout" key:
#   {"step": "name" | "phone" | "address" | "confirm", "buyer_name": ..., ...}
# so a buyer who pauses can continue, and every record is scoped by shop_id.
# ---------------------------------------------------------------------------

def _ordering_closed(db: DynamoDBAdapter, shop_id: str) -> bool:
    shop = db.get_shop(shop_id) or {}
    return shop.get("status") == "paused" or not (shop.get("services") or {}).get("ordering", True)


_CLOSED_TEXT = "This shop isn't taking orders right now. Your cart is kept."

CONFIRM_PREFIX = "ord:confirm:"        # callback_data = ord:confirm:<shop_id>
CANCEL_PREFIX = "ord:cocancel:"        # callback_data = ord:cocancel:<shop_id>
_MAX_CALLBACK_BYTES = 64               # Telegram limit for callback_data

_PHONE_RE = re.compile(r"^(?:\+?251|0)?([79]\d{8})$")


def is_checkout_callback(data: str) -> bool:
    """True for ord:confirm:/ord:cocancel: buttons (used by the ord: dispatcher)."""
    return isinstance(data, str) and data.startswith((CONFIRM_PREFIX, CANCEL_PREFIX))


def _normalize_phone(raw: str) -> str | None:
    """Accept 09xxxxxxxx, 07xxxxxxxx, 2519xxxxxxxx or +2519xxxxxxxx; return +251XXXXXXXXX."""
    cleaned = re.sub(r"[\s\-().]", "", raw or "")
    match = _PHONE_RE.match(cleaned)
    return f"+251{match.group(1)}" if match else None


def _money(value: Decimal) -> str:
    return f"{value:.2f}"


def _shop_delivery_fee(db: DynamoDBAdapter, shop_id: str) -> Decimal:
    """Use the shop's numeric delivery_fee if one is stored; otherwise 0."""
    shop = db.get_shop(shop_id) or {}
    try:
        return _parse_delivery_fee({"delivery_fee": shop.get("delivery_fee", "0")})
    except InvalidCheckoutDetailsError:
        logger.warning("Shop %s has an invalid delivery_fee; using 0.", shop_id)
        return Decimal("0")


def _load_state(db: DynamoDBAdapter, shop_id: str, buyer_id: int) -> dict[str, Any]:
    state = db.get_conversation_state(shop_id, buyer_id)
    if state:
        return dict(state)
    return {"shop_id": shop_id, "buyer_telegram_id": buyer_id, "mode": "bot", "cart": [], "history": []}


def _quote_text(items: list[CartItem], delivery_fee: Decimal, total: Decimal) -> str:
    lines = ["Your order:"]
    for item in items:
        lines.append(f"- {item.name} x{item.qty}: {_money(item.line_subtotal)} ETB")
    lines.append(f"Delivery: {_money(delivery_fee)} ETB")
    lines.append(f"Total: {_money(total)} ETB")
    return "\n".join(lines)


async def start_checkout(
    shop_id: str,
    buyer_telegram_id: int,
    *,
    db: DynamoDBAdapter | None = None,
    telegram: TelegramClient,
) -> None:
    """Show the quote for the buyer's cart and ask for their name."""
    db = db or _default_db()
    if _ordering_closed(db, shop_id):
        await telegram.send_message(buyer_telegram_id, _CLOSED_TEXT)
        return
    state = _load_state(db, shop_id, buyer_telegram_id)
    raw_cart = list(state.get("cart") or [])
    if not raw_cart:
        await telegram.send_message(buyer_telegram_id, "Your cart is empty. Add a product first, then send /checkout.")
        return
    if len(f"{CONFIRM_PREFIX}{shop_id}".encode()) > _MAX_CALLBACK_BYTES:
        raise ValueError("shop_id is too long for Telegram callback_data.")

    try:
        items = _price_cart_from_catalog(db, shop_id, raw_cart)
    except ProductUnavailableError as exc:
        await telegram.send_message(buyer_telegram_id, f"{exc} Please update your cart and send /checkout again.")
        return

    fee = _shop_delivery_fee(db, shop_id)
    total = calculate_quotation(items, fee)
    state["checkout"] = {"step": "name", "delivery_fee": str(fee)}
    db.put_conversation_state(state)
    await telegram.send_message(
        buyer_telegram_id,
        f"{_quote_text(items, fee, total)}\n\nTo place the order, what is your full name? (Send /cancel to stop.)",
    )


async def handle_checkout_message(
    shop_id: str,
    buyer_telegram_id: int,
    message: dict[str, Any],
    *,
    db: DynamoDBAdapter | None = None,
    telegram: TelegramClient,
) -> bool:
    """Consume a buyer message if they are mid-checkout. Returns True when handled.

    The router calls this before the sales agent; False means "not checking out".
    """
    db = db or _default_db()
    state = db.get_conversation_state(shop_id, buyer_telegram_id)
    checkout = state.get("checkout") if state else None
    if not isinstance(checkout, dict) or not checkout.get("step"):
        return False

    state = dict(state)
    checkout = dict(checkout)
    text = message.get("text")
    text = text.strip() if isinstance(text, str) else ""
    step = checkout["step"]

    if text.lower() == "/cancel":
        state.pop("checkout", None)
        db.put_conversation_state(state)
        await telegram.send_message(buyer_telegram_id, "Checkout cancelled. Your cart is kept.")
        return True

    if step == "confirm":
        await telegram.send_message(buyer_telegram_id, "Please tap [Confirm Order] or [Cancel] above, or send /cancel.")
        return True

    if step == "name":
        if not is_person_name(text):
            await telegram.send_message(buyer_telegram_id, "Please send your name in letters, without numbers.")
            return True
        checkout.update(buyer_name=text, step="phone")
        reply = "Thanks. What is your phone number? (e.g. 0911234567)"
    elif step == "phone":
        phone = _normalize_phone(text)
        if phone is None:
            await telegram.send_message(
                buyer_telegram_id, "That doesn't look like an Ethiopian mobile number. Try 09XXXXXXXX or +2519XXXXXXXX."
            )
            return True
        checkout.update(buyer_phone=phone, step="address")
        reply = "And your delivery address? (area, street, landmark)"
    elif step == "address":
        if not 5 <= len(text) <= 200:
            await telegram.send_message(buyer_telegram_id, "Please send a delivery address (5-200 characters).")
            return True
        checkout.update(delivery_address=text, step="confirm")
        state["checkout"] = checkout
        db.put_conversation_state(state)
        await _send_summary(shop_id, buyer_telegram_id, state, checkout, db=db, telegram=telegram)
        return True
    else:  # unknown step: reset rather than trap the buyer
        state.pop("checkout", None)
        db.put_conversation_state(state)
        return False

    state["checkout"] = checkout
    db.put_conversation_state(state)
    await telegram.send_message(buyer_telegram_id, reply)
    return True


async def _send_summary(
    shop_id: str,
    buyer_telegram_id: int,
    state: dict[str, Any],
    checkout: dict[str, Any],
    *,
    db: DynamoDBAdapter,
    telegram: TelegramClient,
) -> None:
    try:
        items = _price_cart_from_catalog(db, shop_id, list(state.get("cart") or []))
    except ProductUnavailableError as exc:
        state.pop("checkout", None)
        db.put_conversation_state(state)
        await telegram.send_message(buyer_telegram_id, f"{exc} Please update your cart and send /checkout again.")
        return
    fee = _parse_delivery_fee({"delivery_fee": checkout.get("delivery_fee", "0")})
    total = calculate_quotation(items, fee)
    text = (
        f"{_quote_text(items, fee, total)}\n\n"
        f"Name: {checkout['buyer_name']}\n"
        f"Phone: {checkout['buyer_phone']}\n"
        f"Address: {checkout['delivery_address']}\n\n"
        "Confirm your order?"
    )
    markup = {
        "inline_keyboard": [
            [
                {"text": "Confirm Order", "callback_data": f"{CONFIRM_PREFIX}{shop_id}"},
                {"text": "Cancel", "callback_data": f"{CANCEL_PREFIX}{shop_id}"},
            ]
        ]
    }
    await telegram.send_message(buyer_telegram_id, text, reply_markup=markup)


async def handle_checkout_callback(
    callback_query: dict[str, Any],
    *,
    db: DynamoDBAdapter | None = None,
    telegram: TelegramClient,
) -> None:
    """Handle the [Confirm Order] / [Cancel] buttons (ord:confirm:<shop> / ord:cocancel:<shop>)."""
    db = db or _default_db()
    data = str(callback_query.get("data") or "")
    callback_id = str(callback_query.get("id") or "")
    buyer_id = (callback_query.get("from") or {}).get("id")
    if not is_checkout_callback(data) or not isinstance(buyer_id, int):
        return

    async def answer(text: str | None = None) -> None:
        if callback_id:
            try:
                await telegram.answer_callback_query(callback_id, text=text)
            except TelegramAPIError:
                logger.debug("Could not answer callback %s", callback_id)

    is_confirm = data.startswith(CONFIRM_PREFIX)
    shop_id = data[len(CONFIRM_PREFIX if is_confirm else CANCEL_PREFIX):].strip()
    state = db.get_conversation_state(shop_id, buyer_id) if shop_id else None
    checkout = state.get("checkout") if state else None

    if not isinstance(checkout, dict) or checkout.get("step") != "confirm":
        await answer("This checkout is no longer active.")
        return

    # Remove the buttons right away so a second tap cannot start a second order.
    message = callback_query.get("message") or {}
    chat_id = (message.get("chat") or {}).get("id", buyer_id)
    message_id = message.get("message_id")
    if isinstance(message_id, int):
        try:
            await telegram.edit_message_reply_markup(chat_id, message_id)
        except TelegramAPIError:
            logger.debug("Could not remove checkout buttons.")

    state = dict(state)
    if not is_confirm:
        state.pop("checkout", None)
        db.put_conversation_state(state)
        await answer("Cancelled")
        await telegram.send_message(buyer_id, "Checkout cancelled. Your cart is kept.")
        return

    if _ordering_closed(db, shop_id):
        await answer("Orders are closed")
        await telegram.send_message(buyer_id, _CLOSED_TEXT)
        return

    await answer("Placing your order...")
    payload = {
        "buyer_name": checkout.get("buyer_name"),
        "buyer_phone": checkout.get("buyer_phone"),
        "delivery_address": checkout.get("delivery_address"),
        "delivery_fee": checkout.get("delivery_fee", "0"),
    }
    try:
        await confirm_order_and_reserve_stock(shop_id, buyer_id, payload, db=db, telegram=telegram)
    except InsufficientStockError as exc:
        state.pop("checkout", None)
        db.put_conversation_state(state)
        await telegram.send_message(
            buyer_id,
            f"Sorry, {exc.product_name} just sold out or doesn't have enough stock. "
            "Your cart is unchanged - update it and send /checkout again.",
        )
    except CheckoutError as exc:
        state.pop("checkout", None)
        db.put_conversation_state(state)
        await telegram.send_message(buyer_id, f"{exc} Please send /checkout to try again.")