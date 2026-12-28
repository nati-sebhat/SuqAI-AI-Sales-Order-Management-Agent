"""Deterministic buyer quotation calculator, checkout collection, and atomic stock locking.

Money rule (AGENTS.md): prices, fees and totals are always Decimal, never float,
and are computed in plain Python (no LLM math).
"""

from __future__ import annotations

import logging
import re
import uuid
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any, Callable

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


class CheckoutPriceChangedError(CheckoutError):
    """A quoted catalog price changed before the buyer's order was committed."""


class InsufficientStockError(CheckoutError):
    """Another buyer took the stock first (or there was never enough)."""

    def __init__(self, product_name: str) -> None:
        super().__init__(f"Not enough stock for {product_name}.")
        self.product_name = product_name


class CheckoutInProgressError(CheckoutError):
    """A confirmation for this checkout is already being processed."""


class CheckoutRecoveryPendingError(CheckoutError):
    """An existing order is verified but its legacy checkout state still needs finalizing."""


class CheckoutStateChangedError(CheckoutError):
    """Checkout state changed before the requested transition could be saved."""


_CHECKOUT_STATE_RETRIES = 5
_CONFIRMATION_VERSION = 3
_DYNAMODB_MAX_TRANSACTION_ITEMS = 100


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


def _quote_snapshot(items: list[CartItem]) -> list[dict[str, Any]]:
    return [
        {
            "product_id": item.product_id,
            "name": item.name,
            "qty": item.qty,
            "unit_price": item.unit_price,
        }
        for item in items
    ]


def _items_from_quote_snapshot(
    quote_snapshot: Any,
    cart_snapshot: list[dict[str, Any]],
) -> list[CartItem]:
    if not isinstance(quote_snapshot, list) or len(quote_snapshot) != len(cart_snapshot):
        raise CheckoutPriceChangedError("This checkout quote is no longer available.")

    items: list[CartItem] = []
    for quoted_line, cart_line in zip(quote_snapshot, cart_snapshot):
        if not isinstance(quoted_line, dict) or not isinstance(cart_line, dict):
            raise CheckoutPriceChangedError("This checkout quote is no longer available.")
        try:
            product_id = str(cart_line.get("product_id", "")).strip()
            cart_qty = int(cart_line.get("qty", 0))
            item = CartItem(
                product_id=str(quoted_line["product_id"]),
                name=str(quoted_line["name"]),
                qty=int(quoted_line["qty"]),
                unit_price=Decimal(str(quoted_line["unit_price"])),
            )
        except (KeyError, TypeError, ValueError, InvalidOperation):
            raise CheckoutPriceChangedError("This checkout quote is no longer available.") from None
        if item.product_id != product_id or item.qty != cart_qty:
            raise CheckoutPriceChangedError("This checkout quote no longer matches your cart.")
        items.append(item)
    return items


def _verify_quote_prices(
    db: DynamoDBAdapter,
    shop_id: str,
    items: list[CartItem],
) -> None:
    for item in items:
        product = db.get_product(shop_id, item.product_id)
        if not product or not product.get("is_active", True):
            raise ProductUnavailableError(f"{item.name} is no longer available.")
        try:
            current_price = Decimal(str(product["price"]))
        except (KeyError, TypeError, ValueError, InvalidOperation):
            raise ProductUnavailableError(f"{item.name} no longer has a valid catalog price.") from None
        if (
            not current_price.is_finite()
            or current_price < Decimal("0")
            or current_price != item.unit_price
        ):
            raise CheckoutPriceChangedError(
                f"The price for {item.name} changed after your quote."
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


def _update_checkout_state(
    db: DynamoDBAdapter,
    shop_id: str,
    buyer_telegram_id: int,
    checkout_id: str | None,
    expected_step: str | tuple[str, ...] | None,
    update: Callable[[dict[str, Any]], None],
) -> dict[str, Any] | None:
    """Apply a checkout-only change to the latest state using revision CAS."""
    for _ in range(_CHECKOUT_STATE_RETRIES):
        state = _load_state(db, shop_id, buyer_telegram_id)
        checkout = state.get("checkout")
        if not isinstance(checkout, dict) or checkout.get("checkout_id") != checkout_id:
            return None
        if expected_step is not None:
            allowed_steps = (expected_step,) if isinstance(expected_step, str) else expected_step
            if checkout.get("step") not in allowed_steps:
                return None

        updated_state = dict(state)
        updated_checkout = dict(checkout)
        updated_state["checkout"] = updated_checkout
        update(updated_state)
        if db.put_conversation_state_if_unchanged(updated_state):
            return updated_state
    return None


def _claim_checkout(
    db: DynamoDBAdapter,
    shop_id: str,
    buyer_telegram_id: int,
    delivery_fee: Decimal,
    *,
    expected_checkout_id: str | None,
    require_checkout_match: bool,
) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]] | None, str | None]:
    """Fence duplicate confirmations and freeze the cart snapshot being ordered."""
    for _ in range(_CHECKOUT_STATE_RETRIES):
        state = _load_state(db, shop_id, buyer_telegram_id)
        checkout_value = state.get("checkout")
        checkout = dict(checkout_value) if isinstance(checkout_value, dict) else None

        if require_checkout_match and (
            checkout is None
            or checkout.get("checkout_id") != expected_checkout_id
            or checkout.get("step") not in ("confirm", "processing")
        ):
            raise CheckoutStateChangedError("This checkout is no longer active.")
        if checkout is not None:
            if checkout.get("step") == "processing":
                checkout_id = checkout.get("checkout_id")
                if not isinstance(checkout_id, str):
                    raise CheckoutInProgressError("This order is already being processed.")
                snapshot_value = checkout.get("cart_snapshot")
                raw_cart = snapshot_value if isinstance(snapshot_value, list) else state.get("cart", [])
                if not isinstance(raw_cart, list) or not raw_cart:
                    raise EmptyCartError("Your cart is empty.")
                original_step = (
                    "confirm"
                    if checkout.get("confirmation_version") == _CONFIRMATION_VERSION
                    else "legacy_processing"
                )
                quoted_items = checkout.get("quoted_items")
                if original_step == "confirm" and not isinstance(quoted_items, list):
                    raise CheckoutPriceChangedError("This checkout quote needs to be refreshed.")
                return (
                    checkout_id,
                    [dict(line) for line in raw_cart],
                    [dict(line) for line in quoted_items] if isinstance(quoted_items, list) else None,
                    original_step,
                )
            if checkout.get("step") != "confirm":
                raise CheckoutStateChangedError("This checkout is not ready to confirm.")
            snapshot_value = checkout.get("cart_snapshot")
            raw_cart = snapshot_value if isinstance(snapshot_value, list) else state.get("cart", [])
            quoted_items = checkout.get("quoted_items")
            if not isinstance(quoted_items, list):
                raise CheckoutPriceChangedError("This checkout quote needs to be refreshed.")
            original_step: str | None = "confirm"
        else:
            raw_cart = state.get("cart", [])
            original_step = None

        if not isinstance(raw_cart, list) or not raw_cart:
            raise EmptyCartError("Your cart is empty.")
        cart_snapshot = [dict(line) for line in raw_cart]
        if checkout is None:
            quoted_items = _quote_snapshot(
                _price_cart_from_catalog(db, shop_id, cart_snapshot)
            )
        checkout_id = (
            checkout.get("checkout_id")
            if checkout and isinstance(checkout.get("checkout_id"), str)
            else uuid.uuid4().hex
        )
        claimed_checkout = checkout or {}
        claimed_checkout.update(
            step="processing",
            checkout_id=checkout_id,
            cart_snapshot=cart_snapshot,
            delivery_fee=str(delivery_fee),
            confirmation_version=_CONFIRMATION_VERSION,
            quoted_items=quoted_items,
        )
        updated_state = dict(state)
        updated_state["checkout"] = claimed_checkout
        if db.put_conversation_state_if_unchanged(updated_state):
            return checkout_id, cart_snapshot, quoted_items, original_step

    raise CheckoutStateChangedError("Checkout changed while confirmation was starting. Please try again.")


def _restore_checkout_claim(
    db: DynamoDBAdapter,
    shop_id: str,
    buyer_telegram_id: int,
    checkout_id: str,
    original_step: str | None,
) -> None:
    def restore(state: dict[str, Any]) -> None:
        if original_step is None:
            state.pop("checkout", None)
        elif isinstance(state.get("checkout"), dict):
            state["checkout"]["step"] = original_step

    if _update_checkout_state(
        db, shop_id, buyer_telegram_id, checkout_id, "processing", restore
    ) is None:
        logger.error(
            "Could not release failed checkout claim: shop_id=%s buyer=%s checkout_id=%s",
            shop_id,
            buyer_telegram_id,
            checkout_id,
        )


def _complete_checkout_state(
    db: DynamoDBAdapter,
    shop_id: str,
    buyer_telegram_id: int,
    checkout_id: str,
    cart_snapshot: list[dict[str, Any]],
) -> bool:
    def complete(state: dict[str, Any]) -> None:
        if state.get("cart") == cart_snapshot:
            state["cart"] = []
        state.pop("checkout", None)

    return _update_checkout_state(
        db, shop_id, buyer_telegram_id, checkout_id, "processing", complete
    ) is not None


def _find_existing_checkout_order(
    db: DynamoDBAdapter,
    shop_id: str,
    buyer_telegram_id: int,
    checkout_id: str,
) -> dict[str, Any] | None:
    order = db.get_order(
        shop_id, f"ord_{checkout_id}", consistent_read=True
    )
    if order is None:
        return None
    try:
        order_buyer_id = int(order.get("buyer_telegram_id", -1))
    except (TypeError, ValueError):
        order_buyer_id = -1
    if (
        order.get("shop_id") != shop_id
        or order.get("order_id") != f"ord_{checkout_id}"
        or order_buyer_id != buyer_telegram_id
    ):
        raise CheckoutStateChangedError(
            "An order with this checkout identifier already exists for a different buyer."
        )
    return order


def _finish_existing_checkout_order(
    db: DynamoDBAdapter,
    shop_id: str,
    buyer_telegram_id: int,
    checkout_id: str,
    cart_snapshot: list[dict[str, Any]],
) -> bool:
    state = _load_state(db, shop_id, buyer_telegram_id)
    checkout = state.get("checkout")
    if isinstance(checkout, dict) and checkout.get("checkout_id") == checkout_id:
        if checkout.get("step") == "processing":
            if not _complete_checkout_state(
                db, shop_id, buyer_telegram_id, checkout_id, cart_snapshot
            ):
                latest_state = _load_state(db, shop_id, buyer_telegram_id)
                latest_checkout = latest_state.get("checkout")
                if (
                    isinstance(latest_checkout, dict)
                    and latest_checkout.get("checkout_id") == checkout_id
                    and latest_checkout.get("step") == "processing"
                ):
                    logger.warning(
                        "Order exists but checkout state remains recoverable: "
                        "shop_id=%s buyer=%s checkout_id=%s",
                        shop_id,
                        buyer_telegram_id,
                        checkout_id,
                    )
                    return False
    return True


async def _send_order_placed(
    order: dict[str, Any],
    buyer_telegram_id: int,
    telegram: TelegramClient | None,
    *,
    db: DynamoDBAdapter,
) -> None:
    if telegram is not None:
        shop_id = str(order.get("shop_id") or "")
        await telegram.send_message(
            buyer_telegram_id,
            f"Order {order['order_id']} placed. Total: {order['total_amount']} ETB.\n"
            f"{_payment_instructions(db.get_shop(shop_id))}\n"
            "After paying, send your receipt photo or transaction reference here.",
        )
        try:
            await send_seller_order_card(
                shop_id,
                str(order["order_id"]),
                db=db,
                telegram=telegram,
            )
        except Exception:
            logger.exception(
                "Could not notify seller about order %s",
                order.get("order_id"),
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
    expected_checkout_id: str | None = None,
    require_checkout_match: bool = False,
) -> None:
    """Reserve stock, create one Order for the claimed checkout, and preserve newer carts.

    ``checkout_payload`` carries only what the buyer typed:
        buyer_name, buyer_phone, delivery_address, and optionally delivery_fee.
    The claimed checkout snapshot is priced from the live catalog.

    A revision-checked processing claim prevents concurrent confirmations. On success,
    only an unchanged cart snapshot is cleared; newer cart edits are retained.
    """
    db = db or _default_db()

    buyer_name = _clean_text(checkout_payload, "buyer_name")
    buyer_phone = _clean_text(checkout_payload, "buyer_phone")
    delivery_address = _clean_text(checkout_payload, "delivery_address")
    delivery_fee = _parse_delivery_fee(checkout_payload)
    checkout_id, raw_cart, quoted_items, original_step = _claim_checkout(
        db,
        shop_id,
        buyer_telegram_id,
        delivery_fee,
        expected_checkout_id=expected_checkout_id,
        require_checkout_match=require_checkout_match,
    )

    if original_step == "legacy_processing":
        existing_order = _find_existing_checkout_order(
            db, shop_id, buyer_telegram_id, checkout_id
        )
        if existing_order is None:
            raise CheckoutInProgressError(
                "This older checkout may have already reserved stock. Please contact the shop."
            )
        if not _finish_existing_checkout_order(
            db, shop_id, buyer_telegram_id, checkout_id, raw_cart
        ):
            raise CheckoutRecoveryPendingError(
                "The order is already placed; checkout cleanup will retry."
            )
        await _send_order_placed(existing_order, buyer_telegram_id, telegram, db=db)
        return

    transaction_outcome_unknown = False
    try:
        if quoted_items is None:
            items = _price_cart_from_catalog(db, shop_id, raw_cart)
        else:
            items = _items_from_quote_snapshot(quoted_items, raw_cart)
        _verify_quote_prices(db, shop_id, items)
        total_amount = calculate_quotation(items, delivery_fee)
        order = Order(
            shop_id=shop_id,
            order_id=f"ord_{checkout_id}",
            buyer_telegram_id=buyer_telegram_id,
            buyer_name=buyer_name,
            buyer_phone=buyer_phone,
            delivery_address=delivery_address,
            items=items,
            delivery_fee=delivery_fee,
            total_amount=total_amount,
        )
        order_data = order.model_dump(mode="python")
        if len({item.product_id for item in items}) + 2 > _DYNAMODB_MAX_TRANSACTION_ITEMS:
            raise CheckoutError(
                "This cart has too many different products to confirm in one safe transaction."
            )

        existing_order = _find_existing_checkout_order(
            db, shop_id, buyer_telegram_id, checkout_id
        )
        if existing_order is not None:
            if not _finish_existing_checkout_order(
                db, shop_id, buyer_telegram_id, checkout_id, raw_cart
            ):
                raise CheckoutRecoveryPendingError(
                    "The order is already placed; checkout cleanup will retry."
                )
            await _send_order_placed(existing_order, buyer_telegram_id, telegram, db=db)
            return

        completed = False
        for _ in range(_CHECKOUT_STATE_RETRIES):
            current_state = _load_state(db, shop_id, buyer_telegram_id)
            current_checkout = current_state.get("checkout")
            if (
                not isinstance(current_checkout, dict)
                or current_checkout.get("checkout_id") != checkout_id
                or current_checkout.get("step") != "processing"
            ):
                existing_order = _find_existing_checkout_order(
                    db, shop_id, buyer_telegram_id, checkout_id
                )
                if existing_order is not None:
                    await _send_order_placed(existing_order, buyer_telegram_id, telegram, db=db)
                    return
                raise CheckoutStateChangedError("Checkout changed before it could be completed.")

            if current_checkout.get("confirmation_version") != _CONFIRMATION_VERSION:
                raise CheckoutInProgressError(
                    "This older checkout may have already reserved stock. Please contact the shop."
                )

            transaction_outcome_unknown = True
            result, failed_product_id = db.complete_checkout_transaction(
                shop_id,
                buyer_telegram_id,
                checkout_id,
                current_state.get("state_revision"),
                order_data,
                clear_cart=current_state.get("cart") == raw_cart,
            )
            transaction_outcome_unknown = False

            if result == "committed":
                completed = True
                break
            if result == "stock_unavailable":
                product_name = next(
                    (item.name for item in items if item.product_id == failed_product_id),
                    str(failed_product_id or "a product"),
                )
                raise InsufficientStockError(product_name)
            if result == "price_changed":
                raise CheckoutPriceChangedError(
                    "A product's price changed after your quote."
                )
            if result == "order_exists":
                existing_order = _find_existing_checkout_order(
                    db, shop_id, buyer_telegram_id, checkout_id
                )
                if existing_order is not None:
                    if not _finish_existing_checkout_order(
                        db, shop_id, buyer_telegram_id, checkout_id, raw_cart
                    ):
                        raise CheckoutRecoveryPendingError(
                            "The order is already placed; checkout cleanup will retry."
                        )
                    await _send_order_placed(existing_order, buyer_telegram_id, telegram, db=db)
                    return
                raise CheckoutStateChangedError("Checkout order could not be verified.")
            if result != "state_changed":
                raise RuntimeError(f"Unknown checkout transaction result: {result}")

        if not completed:
            raise CheckoutStateChangedError(
                "Checkout changed while the order was being finalized. Please try again."
            )
    except Exception:
        if not transaction_outcome_unknown and original_step != "legacy_processing":
            _restore_checkout_claim(
                db, shop_id, buyer_telegram_id, checkout_id, original_step
            )
        raise

    await _send_order_placed(
        order.model_dump(mode="python"),
        buyer_telegram_id,
        telegram,
        db=db,
    )


# ---------------------------------------------------------------------------
# 4. Checkout conversation: quote -> name -> phone -> address -> [Confirm Order]
#
# Progress lives in ConversationState under the "checkout" key:
#   {"step": ..., "checkout_id": ..., "cart_snapshot": [...], ...}
# so a buyer who pauses can continue, and every record is scoped by shop_id.
# ---------------------------------------------------------------------------

def _ordering_closed(db: DynamoDBAdapter, shop_id: str) -> bool:
    shop = db.get_shop(shop_id) or {}
    return shop.get("status") == "paused" or not (shop.get("services") or {}).get("ordering", True)


_CLOSED_TEXT = "This shop isn't taking orders right now. Your cart is kept."

CONFIRM_PREFIX = "ord:confirm:"        # callback_data = ord:confirm:<shop_id>:<checkout_id>
CANCEL_PREFIX = "ord:cocancel:"        # callback_data = ord:cocancel:<shop_id>:<checkout_id>
_MAX_CALLBACK_BYTES = 64               # Telegram limit for callback_data

_PHONE_RE = re.compile(r"^(?:\+?251|0)?([79]\d{8})$")


def is_checkout_callback(data: str) -> bool:
    """True for ord:confirm:/ord:cocancel: buttons (used by the ord: dispatcher)."""
    return isinstance(data, str) and data.startswith((CONFIRM_PREFIX, CANCEL_PREFIX))


def _checkout_callback_data(prefix: str, shop_id: str, checkout_id: str) -> str:
    data = f"{prefix}{shop_id}:{checkout_id}"
    if len(data.encode("utf-8")) > _MAX_CALLBACK_BYTES:
        raise ValueError("shop_id is too long for Telegram callback_data.")
    return data


def _parse_checkout_callback(data: str) -> tuple[bool, str, str | None]:
    is_confirm = data.startswith(CONFIRM_PREFIX)
    prefix = CONFIRM_PREFIX if is_confirm else CANCEL_PREFIX
    payload = data[len(prefix):].strip()
    shop_id, separator, callback_checkout_id = payload.rpartition(":")
    if separator and re.fullmatch(r"[a-f0-9]{32}", callback_checkout_id):
        return is_confirm, shop_id, callback_checkout_id
    return is_confirm, payload, None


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
    _checkout_callback_data(CONFIRM_PREFIX, shop_id, "0" * 32)
    _checkout_callback_data(CANCEL_PREFIX, shop_id, "0" * 32)

    fee = _shop_delivery_fee(db, shop_id)
    for _ in range(_CHECKOUT_STATE_RETRIES):
        state = _load_state(db, shop_id, buyer_telegram_id)
        current_checkout = state.get("checkout")
        if isinstance(current_checkout, dict) and current_checkout.get("step") == "processing":
            await telegram.send_message(buyer_telegram_id, "Your order is being processed. Please wait.")
            return

        raw_cart = state.get("cart") or []
        if not isinstance(raw_cart, list) or not raw_cart:
            await telegram.send_message(
                buyer_telegram_id,
                "Your cart is empty. Add a product first, then send /checkout.",
            )
            return
        cart_snapshot = [dict(line) for line in raw_cart]
        try:
            items = _price_cart_from_catalog(db, shop_id, cart_snapshot)
        except ProductUnavailableError as exc:
            await telegram.send_message(
                buyer_telegram_id,
                f"{exc} Please update your cart and send /checkout again.",
            )
            return

        updated_state = dict(state)
        updated_state["checkout"] = {
            "step": "name",
            "checkout_id": uuid.uuid4().hex,
            "cart_snapshot": cart_snapshot,
            "quoted_items": _quote_snapshot(items),
            "delivery_fee": str(fee),
            "callback_version": _CONFIRMATION_VERSION,
        }
        if db.put_conversation_state_if_unchanged(updated_state):
            total = calculate_quotation(items, fee)
            await telegram.send_message(
                buyer_telegram_id,
                f"{_quote_text(items, fee, total)}\n\n"
                "To place the order, what is your full name? (Send /cancel to stop.)",
            )
            return

    await telegram.send_message(
        buyer_telegram_id,
        "Your cart changed while checkout was starting. Please send /checkout again.",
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

    checkout = dict(checkout)
    text = message.get("text")
    text = text.strip() if isinstance(text, str) else ""
    step = checkout["step"]
    checkout_id = checkout.get("checkout_id")
    checkout_id = checkout_id if isinstance(checkout_id, str) else None

    if step == "processing":
        await telegram.send_message(buyer_telegram_id, "Your order is being processed. Please wait.")
        return True

    if text.lower() == "/cancel":
        cancelled = _update_checkout_state(
            db,
            shop_id,
            buyer_telegram_id,
            checkout_id,
            step,
            lambda updated_state: updated_state.pop("checkout", None),
        )
        if cancelled is None:
            await telegram.send_message(
                buyer_telegram_id,
                "Checkout changed before it could be cancelled. Please try again.",
            )
            return True
        await telegram.send_message(buyer_telegram_id, "Checkout cancelled. Your cart is kept.")
        return True

    if step == "confirm":
        await telegram.send_message(buyer_telegram_id, "Please tap [Confirm Order] or [Cancel] above, or send /cancel.")
        return True

    if step == "name":
        if not is_person_name(text):
            await telegram.send_message(buyer_telegram_id, "Please send your name in letters, without numbers.")
            return True
        changes = {"buyer_name": text, "step": "phone"}
        reply = "Thanks. What is your phone number? (e.g. 0911234567)"
    elif step == "phone":
        phone = _normalize_phone(text)
        if phone is None:
            await telegram.send_message(
                buyer_telegram_id, "That doesn't look like an Ethiopian mobile number. Try 09XXXXXXXX or +2519XXXXXXXX."
            )
            return True
        changes = {"buyer_phone": phone, "step": "address"}
        reply = "And your delivery address? (area, street, landmark)"
    elif step == "address":
        if not 5 <= len(text) <= 200:
            await telegram.send_message(buyer_telegram_id, "Please send a delivery address (5-200 characters).")
            return True
        changes = {"delivery_address": text, "step": "confirm"}
        reply = None
    else:  # unknown step: reset rather than trap the buyer
        reset = _update_checkout_state(
            db,
            shop_id,
            buyer_telegram_id,
            checkout_id,
            step,
            lambda updated_state: updated_state.pop("checkout", None),
        )
        if reset is None:
            await telegram.send_message(
                buyer_telegram_id,
                "Checkout changed before it could be reset. Please try again.",
            )
            return True
        return False

    def advance(updated_state: dict[str, Any]) -> None:
        updated_checkout = updated_state.get("checkout")
        if isinstance(updated_checkout, dict):
            updated_checkout.update(changes)

    updated_state = _update_checkout_state(
        db, shop_id, buyer_telegram_id, checkout_id, step, advance
    )
    if updated_state is None:
        await telegram.send_message(
            buyer_telegram_id,
            "Checkout changed while your message was being saved. Please send it again.",
        )
        return True

    if reply is None:
        updated_checkout = updated_state.get("checkout")
        if isinstance(updated_checkout, dict):
            await _send_summary(
                shop_id,
                buyer_telegram_id,
                updated_state,
                updated_checkout,
                db=db,
                telegram=telegram,
            )
    else:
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
    active_checkout_id = checkout.get("checkout_id")
    expected_checkout_id = active_checkout_id if isinstance(active_checkout_id, str) else None
    snapshot = checkout.get("cart_snapshot")
    raw_cart = snapshot if isinstance(snapshot, list) else state.get("cart", [])
    quoted_items = checkout.get("quoted_items")
    quote_refreshed = False

    try:
        if isinstance(quoted_items, list):
            try:
                items = _items_from_quote_snapshot(quoted_items, list(raw_cart or []))
                _verify_quote_prices(db, shop_id, items)
            except CheckoutPriceChangedError:
                items = _price_cart_from_catalog(db, shop_id, list(raw_cart or []))
                quoted_items = _quote_snapshot(items)
                quote_refreshed = True
        else:
            items = _price_cart_from_catalog(db, shop_id, list(raw_cart or []))
            quoted_items = _quote_snapshot(items)
            quote_refreshed = True
    except ProductUnavailableError as exc:
        checkout_id = checkout.get("checkout_id")
        checkout_id = checkout_id if isinstance(checkout_id, str) else None
        _update_checkout_state(
            db,
            shop_id,
            buyer_telegram_id,
            checkout_id,
            "confirm",
            lambda updated_state: updated_state.pop("checkout", None),
        )
        await telegram.send_message(buyer_telegram_id, f"{exc} Please update your cart and send /checkout again.")
        return

    checkout_id = expected_checkout_id
    rotate_checkout_id = (
        not isinstance(checkout_id, str)
        or checkout.get("callback_version") != _CONFIRMATION_VERSION
        or quote_refreshed
    )
    if rotate_checkout_id:
        checkout_id = uuid.uuid4().hex

    if (
        rotate_checkout_id
        or checkout.get("quoted_items") != quoted_items
    ):
        def save_quote(updated_state: dict[str, Any]) -> None:
            active_checkout = updated_state.get("checkout")
            if isinstance(active_checkout, dict):
                active_checkout.update(
                    checkout_id=checkout_id,
                    callback_version=_CONFIRMATION_VERSION,
                    quoted_items=quoted_items,
                )

        updated_state = _update_checkout_state(
            db,
            shop_id,
            buyer_telegram_id,
            expected_checkout_id,
            "confirm",
            save_quote,
        )
        if updated_state is None:
            await telegram.send_message(
                buyer_telegram_id,
                "Checkout changed before the confirmation button could be created. Please try again.",
            )
            return
        state = updated_state
        checkout_value = state.get("checkout")
        checkout = checkout_value if isinstance(checkout_value, dict) else {}
        checkout_id = checkout.get("checkout_id")

    if not isinstance(checkout_id, str):
        raise CheckoutStateChangedError("Checkout identifier is missing.")

    fee = _parse_delivery_fee({"delivery_fee": checkout.get("delivery_fee", "0")})
    total = calculate_quotation(items, fee)
    quote_notice = (
        "A catalog price changed. Please review this updated quote.\n\n"
        if quote_refreshed
        else ""
    )
    text = (
        f"{quote_notice}{_quote_text(items, fee, total)}\n\n"
        f"Name: {checkout['buyer_name']}\n"
        f"Phone: {checkout['buyer_phone']}\n"
        f"Address: {checkout['delivery_address']}\n\n"
        "Confirm your order?"
    )
    markup = {
        "inline_keyboard": [
            [
                {
                    "text": "Confirm Order",
                    "callback_data": _checkout_callback_data(CONFIRM_PREFIX, shop_id, checkout_id),
                },
                {
                    "text": "Cancel",
                    "callback_data": _checkout_callback_data(CANCEL_PREFIX, shop_id, checkout_id),
                },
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
    """Handle checkout buttons bound to a shop and the exact checkout identifier."""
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

    is_confirm, shop_id, callback_checkout_id = _parse_checkout_callback(data)
    state = db.get_conversation_state(shop_id, buyer_id) if shop_id else None
    checkout = state.get("checkout") if state else None

    async def remove_buttons() -> None:
        message = callback_query.get("message") or {}
        chat_id = (message.get("chat") or {}).get("id", buyer_id)
        message_id = message.get("message_id")
        if isinstance(message_id, int):
            try:
                await telegram.edit_message_reply_markup(chat_id, message_id)
            except TelegramAPIError:
                logger.debug("Could not remove checkout buttons.")

    if not isinstance(checkout, dict):
        if callback_checkout_id is not None:
            order = db.get_order(
                shop_id,
                f"ord_{callback_checkout_id}",
                consistent_read=True,
            )
            if (
                order
                and order.get("shop_id") == shop_id
                and order.get("buyer_telegram_id") is not None
                and int(order["buyer_telegram_id"]) == buyer_id
            ):
                await answer("This order was already placed.")
                await remove_buttons()
                return
        await answer("This checkout is no longer active.")
        return
    active_checkout_id = checkout.get("checkout_id")
    active_checkout_id = active_checkout_id if isinstance(active_checkout_id, str) else None
    if callback_checkout_id is None:
        if checkout.get("callback_version") == _CONFIRMATION_VERSION:
            await answer("This checkout button is out of date.")
            await remove_buttons()
            return
    elif callback_checkout_id != active_checkout_id:
        await answer("This checkout button is out of date.")
        await remove_buttons()
        return

    step = checkout.get("step")
    if step != "confirm" and step != "processing":
        await answer("This checkout is no longer active.")
        await remove_buttons()
        return

    checkout_id = checkout.get("checkout_id")
    checkout_id = checkout_id if isinstance(checkout_id, str) else None

    if not is_confirm:
        if step != "confirm":
            await answer("This order is already being processed.")
            return
        cancelled = _update_checkout_state(
            db,
            shop_id,
            buyer_id,
            checkout_id,
            "confirm",
            lambda updated_state: updated_state.pop("checkout", None),
        )
        if cancelled is None:
            await answer("This checkout is no longer active.")
            return
        await remove_buttons()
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
        await confirm_order_and_reserve_stock(
            shop_id,
            buyer_id,
            payload,
            db=db,
            telegram=telegram,
            expected_checkout_id=checkout_id,
            require_checkout_match=True,
        )
        await remove_buttons()
    except CheckoutInProgressError:
        if step != "processing":
            await remove_buttons()
        await answer("Your order is already being processed.")
    except CheckoutRecoveryPendingError:
        await answer("Your order is placed; checkout is still being finalized. Please try again shortly.")
    except CheckoutPriceChangedError:
        await remove_buttons()
        await answer("A catalog price changed. Review the updated quote.")
        latest_state = _load_state(db, shop_id, buyer_id)
        latest_checkout = latest_state.get("checkout")
        if (
            isinstance(latest_checkout, dict)
            and latest_checkout.get("checkout_id") == checkout_id
            and latest_checkout.get("step") == "confirm"
        ):
            await _send_summary(
                shop_id,
                buyer_id,
                latest_state,
                latest_checkout,
                db=db,
                telegram=telegram,
            )
        else:
            await telegram.send_message(
                buyer_id,
                "The previous confirmation was not placed. Please review the active checkout or send /checkout for a new quote.",
            )
    except CheckoutStateChangedError:
        await remove_buttons()
        await answer("This checkout changed. Please start checkout again.")
    except InsufficientStockError as exc:
        _update_checkout_state(
            db,
            shop_id,
            buyer_id,
            checkout_id,
            "confirm",
            lambda updated_state: updated_state.pop("checkout", None),
        )
        await remove_buttons()
        await telegram.send_message(
            buyer_id,
            f"Sorry, {exc.product_name} just sold out or doesn't have enough stock. "
            "Your cart is unchanged - update it and send /checkout again.",
        )
    except CheckoutError as exc:
        _update_checkout_state(
            db,
            shop_id,
            buyer_id,
            checkout_id,
            "confirm",
            lambda updated_state: updated_state.pop("checkout", None),
        )
        await remove_buttons()
        await telegram.send_message(buyer_id, f"{exc} Please send /checkout to try again.")