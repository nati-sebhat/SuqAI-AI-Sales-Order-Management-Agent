"""Seller order fulfillment controls, buyer status notifications, and /orders tracking.


Callback prefix: ord:
Callback data:   ord:<action>:<shop_id>:<order_id>

Other modules call send_seller_order_card() once an order is paid.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from app.models import OrderStatus as S
from app.telegram_client import TelegramAPIError, TelegramClient

if TYPE_CHECKING:
    from adapters.dynamodb import DynamoDBAdapter

logger = logging.getLogger(__name__)

SELLER_TRANSITIONS: dict[S, tuple[S, ...]] = {
    S.AWAITING_PAYMENT: (S.CANCELLED,),
    S.PAYMENT_REVIEW: (S.CANCELLED,),
    S.PAID: (S.ACCEPTED, S.CANCELLED),
    S.ACCEPTED: (S.OUT_FOR_DELIVERY, S.CANCELLED),
    S.OUT_FOR_DELIVERY: (S.COMPLETED, S.CANCELLED),
    S.COMPLETED: (),
    S.CANCELLED: (),
}

# A buyer may cancel only before the seller accepts the order.
BUYER_CANCELLABLE = (S.AWAITING_PAYMENT, S.PAYMENT_REVIEW, S.PAID)

# Short action codes keep callback_data within Telegram's 64-byte limit.
ACTIONS = {"acc": S.ACCEPTED, "ofd": S.OUT_FOR_DELIVERY, "done": S.COMPLETED, "cxl": S.CANCELLED}
ACTION_CODES = {status: code for code, status in ACTIONS.items()}
BUTTON_LABELS = {
    S.ACCEPTED: "Accept",
    S.OUT_FOR_DELIVERY: "Out for Delivery",
    S.COMPLETED: "Completed",
    S.CANCELLED: "Cancel",
}
STATUS_LABELS = {
    S.AWAITING_PAYMENT: "Awaiting payment",
    S.PAYMENT_REVIEW: "Payment under review",
    S.PAID: "Paid",
    S.ACCEPTED: "Accepted",
    S.OUT_FOR_DELIVERY: "Out for Delivery",
    S.COMPLETED: "Completed",
    S.CANCELLED: "Cancelled",
}
MAX_ORDERS_SHOWN = 10


def can_transition(current: S | str, new: S | str, actor: str = "seller") -> bool:
    current, new = S(current), S(new)
    if actor == "seller":
        return new in SELLER_TRANSITIONS[current]
    return actor == "buyer" and new is S.CANCELLED and current in BUYER_CANCELLABLE


def build_callback(shop_id: str, order_id: str, new_status: S) -> str:
    data = f"ord:{ACTION_CODES[S(new_status)]}:{shop_id}:{order_id}"
    if ":" in shop_id or ":" in order_id or len(data.encode()) > 64:
        raise ValueError("shop_id/order_id cannot be used in callback_data")
    return data


def parse_callback(data: str) -> tuple[S, str, str]:
    parts = data.split(":")
    if len(parts) != 4 or parts[0] != "ord" or parts[1] not in ACTIONS:
        raise ValueError("not a fulfillment callback")
    return ACTIONS[parts[1]], parts[2], parts[3]


def seller_keyboard(shop_id: str, order_id: str, current: S | str) -> dict[str, Any]:
    row = [
        {"text": BUTTON_LABELS[s], "callback_data": build_callback(shop_id, order_id, s)}
        for s in SELLER_TRANSITIONS[S(current)]
    ]
    return {"inline_keyboard": [row] if row else []}


def seller_card(order: dict[str, Any], status: S | str) -> str:
    lines = [f"Order #{order['order_id']}"]
    lines += [f"- {item['qty']} x {item['name']}" for item in order.get("items", [])]
    lines += [
        f"Total: {order['total_amount']} ETB",
        f"Buyer: {order.get('buyer_name', '-')}, {order.get('buyer_phone', '-')}",
        f"Delivery: {order.get('delivery_address', '-')}",
        f"Status: {STATUS_LABELS[S(status)]}",
    ]
    return "\n".join(lines)


async def _safe_send(telegram: TelegramClient, chat_id: int, text: str, **kwargs: Any) -> None:
    """A failed message must not break an order update that is already saved."""
    try:
        await telegram.send_message(chat_id, text, **kwargs)
    except TelegramAPIError as exc:
        logger.warning("Could not send order message: %s", exc)


async def send_seller_order_card(
    shop_id: str,
    order_id: str,
    *,
    db: DynamoDBAdapter,
    telegram: TelegramClient,
) -> None:
    """Send the shop owner the order card with the buttons valid for its status."""
    shop = db.get_shop(shop_id)
    order = db.get_order(shop_id, order_id)
    if not shop or not order:
        logger.warning("No card sent: missing shop or order %s", order_id)
        return
    await _safe_send(
        telegram,
        int(shop["owner_telegram_id"]),
        seller_card(order, order["status"]),
        reply_markup=seller_keyboard(shop_id, order_id, order["status"]),
    )


def _restore_stock(db: DynamoDBAdapter, shop_id: str, order: dict[str, Any]) -> list[str]:
    """Return every line to stock. Returns the names of items that failed."""
    failed = []
    for item in order.get("items", []):
        try:
            db.restore_stock(shop_id, item["product_id"], int(item["qty"]))
        except Exception:
            logger.exception("Stock restore failed for order %s", order.get("order_id"))
            failed.append(str(item.get("name", item.get("product_id"))))
    return failed


async def handle_order_callback(
    callback_query: dict[str, Any],
    *,
    db: DynamoDBAdapter,
    telegram: TelegramClient,
) -> None:
    """Handle ord: fulfillment buttons (Accept, Out for Delivery, Completed, Cancel)."""
    callback_id = str(callback_query.get("id") or "")

    async def answer(text: str, alert: bool = False) -> None:
        try:
            await telegram.answer_callback_query(callback_id, text=text, show_alert=alert)
        except TelegramAPIError as exc:
            logger.debug("Could not answer callback: %s", exc)

    # Checkout shares the ord: prefix. Forward its taps once checkout provides handlers.
    try:
        from modules.orders.checkout import handle_checkout_callback, is_checkout_callback
    except ImportError:
        pass
    else:
        if is_checkout_callback(str(callback_query.get("data", ""))):
            await handle_checkout_callback(callback_query, db=db, telegram=telegram)
            return

    try:
        new_status, shop_id, order_id = parse_callback(str(callback_query.get("data", "")))
    except ValueError:
        await answer("Unsupported action.")
        return

    user_id = (callback_query.get("from") or {}).get("id")
    shop = db.get_shop(shop_id)
    order = db.get_order(shop_id, order_id)
    if not shop or not order or user_id is None:
        await answer("Order not found.", True)
        return

    # Never trust callback_data: check who tapped.
    if int(user_id) == int(shop["owner_telegram_id"]):
        actor = "seller"
    elif int(user_id) == int(order["buyer_telegram_id"]):
        actor = "buyer"
    else:
        await answer("Order not found.", True)
        return

    current = S(order["status"])
    if not can_transition(current, new_status, actor):
        await answer(f"Not possible: order is {STATUS_LABELS[current]}.", True)
        return

    # Conditional write: only one of two simultaneous taps can succeed.
    if not db.update_order_status(shop_id, order_id, new_status, expected_status=current):
        await answer("This order just changed. Please check it again.", True)
        return

    failed = _restore_stock(db, shop_id, order) if new_status is S.CANCELLED else []
    await answer(f"Order is now {STATUS_LABELS[new_status]}.")

    message = callback_query.get("message") or {}
    chat_id = (message.get("chat") or {}).get("id")
    message_id = message.get("message_id")
    if actor == "seller" and chat_id is not None and message_id is not None:
        try:
            await telegram.edit_message_text(
                chat_id,
                message_id,
                seller_card(order, new_status),
                reply_markup=seller_keyboard(shop_id, order_id, new_status),
            )
        except TelegramAPIError as exc:
            logger.warning("Could not update order card: %s", exc)

    notice = f"Order #{order_id} is now {STATUS_LABELS[new_status]}."
    if new_status is S.CANCELLED and current not in (S.AWAITING_PAYMENT, S.CANCELLED):
        notice += " If you already paid, please arrange the refund between buyer and seller."
    await _safe_send(telegram, int(order["buyer_telegram_id"]), notice)
    if new_status is S.COMPLETED and (shop.get("services") or {}).get("reviews", True):
        from modules.customer_agent.commands import rating_keyboard

        await _safe_send(
            telegram,
            int(order["buyer_telegram_id"]),
            "How was your order? Rate it from 1 to 5.",
            reply_markup=rating_keyboard(shop_id, order_id),
        )
    if actor == "buyer":
        await _safe_send(telegram, int(shop["owner_telegram_id"]), f"The buyer cancelled. {notice}")
    if failed:
        await _safe_send(
            telegram,
            int(shop["owner_telegram_id"]),
            f"Please fix stock by hand for order #{order_id}: {', '.join(failed)}",
        )


async def handle_buyer_orders_command(
    shop_id: str,
    buyer_telegram_id: int,
    *,
    db: DynamoDBAdapter,
    telegram: TelegramClient,
) -> None:
    """Show a buyer's recent orders in the current shop, newest first."""
    orders = db.list_orders_by_buyer(shop_id, buyer_telegram_id)[:MAX_ORDERS_SHOWN]
    if not orders:
        await telegram.send_message(buyer_telegram_id, "You have no orders in this shop yet.")
        return
    for order in orders:
        status = S(order["status"])
        order_id = order["order_id"]
        keyboard = None
        if status in BUYER_CANCELLABLE:
            button = {
                "text": "Cancel order",
                "callback_data": build_callback(shop_id, order_id, S.CANCELLED),
            }
            keyboard = {"inline_keyboard": [[button]]}
        text = f"Order #{order_id}\nTotal: {order['total_amount']} ETB\nStatus: {STATUS_LABELS[status]}"
        await telegram.send_message(buyer_telegram_id, text, reply_markup=keyboard)