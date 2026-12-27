"""Zero-token /stock quick-editor menu and inline callback handlers.

Callback prefix: stk:
  - stk:list:<page>          Paginated product list
  - stk:sel:<product_id>     Single-product stock editor
  - stk:add:<product_id>:1   Atomic +1 via restore_stock
  - stk:add:<product_id>:5   Atomic +5 via restore_stock
  - stk:zero:<product_id>    Mark Sold Out (stock_qty = 0)
  - stk:set:<product_id>     Prompt seller for an exact integer stock count
  - stk:cancel               Cancel pending Set Number input
"""

from __future__ import annotations

import logging
import re
import time
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

from adapters.dynamodb import DynamoDBAdapter
from app.telegram_client import TelegramAPIError, TelegramClient

logger = logging.getLogger(__name__)

_SESSION_SHOP_ID = "SYS#SESSION"
_SESSION_TTL_SECONDS = 7 * 24 * 3600
_SESSION_SAVE_ATTEMPTS = 3
_SET_INPUT_TTL_SECONDS = 10 * 60
_PAGE_SIZE = 5
_MAX_STOCK_QTY = 999_999
_INT_INPUT_RE = re.compile(r"^\d{1,6}$")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_stock_int(value: Any, default: int = 0) -> int:
    if value is None or isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError, InvalidOperation):
        return default


def _format_price(value: Any) -> str:
    if value is None or isinstance(value, bool):
        return "N/A"
    try:
        dec = value if isinstance(value, Decimal) else Decimal(str(value).strip())
        if not dec.is_finite():
            return "N/A"
    except (TypeError, ValueError, InvalidOperation):
        return "N/A"
    if dec == dec.to_integral_value():
        return f"{int(dec):,}"
    return f"{dec:,.2f}"


def _short_label(name: str, limit: int = 24) -> str:
    clean = " ".join(name.split())
    return clean if len(clean) <= limit else f"{clean[: limit - 1]}…"


def _sorted_products(db: DynamoDBAdapter, shop_id: str) -> list[dict[str, Any]]:
    items = db.list_products(shop_id, active_only=True)
    if not isinstance(items, list):
        return []
    products = [
        item for item in items
        if isinstance(item, dict) and str(item.get("product_id") or "").strip()
    ]
    products.sort(key=lambda p: (str(p.get("name") or "").lower(), str(p.get("product_id"))))
    return products


def _build_list_view(
    products: list[dict[str, Any]],
    page: int,
    currency: str = "ETB",
) -> tuple[str, dict[str, Any]]:
    if not products:
        return (
            "No active products found yet. Forward product posts to add items first.",
            {"inline_keyboard": []},
        )

    total_pages = max(1, (len(products) + _PAGE_SIZE - 1) // _PAGE_SIZE)
    page = max(0, min(page, total_pages - 1))
    start = page * _PAGE_SIZE
    slice_items = products[start : start + _PAGE_SIZE]

    lines = [f"Stock Quick-Editor ({page + 1}/{total_pages}) — tap an item to adjust:"]
    rows: list[list[dict[str, str]]] = []
    for idx, item in enumerate(slice_items, start=start + 1):
        pid = str(item["product_id"])
        name = str(item.get("name") or pid)
        price_str = _format_price(item.get("price"))
        qty = _parse_stock_int(item.get("stock_qty"))
        stock_tag = "SOLD OUT" if qty == 0 else str(qty)
        lines.append(f"{idx}. {name} — {price_str} {currency} | stock: {stock_tag}")
        rows.append([{"text": f"{_short_label(name)} ({stock_tag})", "callback_data": f"stk:sel:{pid}"}])

    nav: list[dict[str, str]] = []
    if page > 0:
        nav.append({"text": "◀ Prev", "callback_data": f"stk:list:{page - 1}"})
    if page < total_pages - 1:
        nav.append({"text": "Next ▶", "callback_data": f"stk:list:{page + 1}"})
    if nav:
        rows.append(nav)

    return "\n".join(lines), {"inline_keyboard": rows}


def _build_detail_view(product: dict[str, Any], currency: str = "ETB") -> tuple[str, dict[str, Any]]:
    pid = str(product["product_id"])
    name = str(product.get("name") or pid)
    price_str = _format_price(product.get("price"))
    qty = _parse_stock_int(product.get("stock_qty"))
    unit = str(product.get("unit") or "piece")
    stock_line = "SOLD OUT (0)" if qty == 0 else f"{qty} {unit}"

    text = "\n".join(
        [
            f"Product: {name}",
            f"Price: {price_str} {currency}",
            f"Stock: {stock_line}",
        ]
    )
    keyboard = {
        "inline_keyboard": [
            [
                {"text": "+1", "callback_data": f"stk:add:{pid}:1"},
                {"text": "+5", "callback_data": f"stk:add:{pid}:5"},
            ],
            [
                {"text": "Set Number", "callback_data": f"stk:set:{pid}"},
                {"text": "Sold Out (0)", "callback_data": f"stk:zero:{pid}"},
            ],
            [{"text": "◀ Back to Stock", "callback_data": "stk:list:0"}],
        ]
    }
    return text, keyboard


def _load_session(db: DynamoDBAdapter, user_id: int) -> dict[str, Any]:
    state = db.get_conversation_state(_SESSION_SHOP_ID, user_id)
    return dict(state) if isinstance(state, dict) else {}


def _save_session(
    db: DynamoDBAdapter,
    user_id: int,
    *,
    updates: dict[str, Any] | None = None,
    remove_fields: tuple[str, ...] = (),
    expected_fields: dict[str, tuple[bool, Any]] | None = None,
) -> bool:
    for _ in range(_SESSION_SAVE_ATTEMPTS):
        current = db.get_conversation_state(_SESSION_SHOP_ID, user_id)
        payload = dict(current) if isinstance(current, dict) else {}
        if expected_fields and any(
            (key in payload, payload.get(key)) != expected
            for key, expected in expected_fields.items()
        ):
            return False
        payload.setdefault("mode", "bot")
        payload.setdefault("cart", [])
        payload.setdefault("history", [])
        payload.update(updates or {})
        for key in remove_fields:
            payload.pop(key, None)
        payload["shop_id"] = _SESSION_SHOP_ID
        payload["buyer_telegram_id"] = user_id
        payload["ttl"] = int(time.time()) + _SESSION_TTL_SECONDS
        if db.put_conversation_state_if_unchanged(payload):
            return True
    raise RuntimeError("Seller session changed repeatedly; retry the stock edit.")


def _clear_pending_stock_edit(db: DynamoDBAdapter, user_id: int, session: dict[str, Any]) -> None:
    pending_fields = (
        "pending_stock_product_id",
        "pending_stock_shop_id",
        "pending_stock_expires_at",
    )
    expected_fields = {key: (key in session, session.get(key)) for key in pending_fields}
    changed = any(key in session for key in pending_fields)
    for key in pending_fields:
        session.pop(key, None)
    if changed:
        _save_session(
            db,
            user_id,
            remove_fields=pending_fields,
            expected_fields=expected_fields,
        )


def _set_product_stock_qty(
    db: DynamoDBAdapter,
    shop_id: str,
    product: dict[str, Any],
    new_qty: int,
) -> dict[str, Any]:
    updated = dict(product)
    updated["shop_id"] = shop_id
    updated["stock_qty"] = max(0, min(int(new_qty), _MAX_STOCK_QTY))
    updated["updated_at"] = _utc_now_iso()
    db.put_product(updated)
    return updated


def _get_owned_product(db: DynamoDBAdapter, shop_id: str, product_id: str) -> dict[str, Any] | None:
    product = db.get_product(shop_id, product_id)
    if not isinstance(product, dict):
        return None
    if str(product.get("shop_id") or "") != shop_id:
        return None
    return product


async def _edit_or_send(
    telegram: TelegramClient,
    chat_id: int,
    message_id: int | None,
    text: str,
    reply_markup: dict[str, Any] | None = None,
) -> None:
    if message_id is not None:
        try:
            await telegram.edit_message_text(chat_id, message_id, text, reply_markup=reply_markup)
            return
        except TelegramAPIError as exc:
            if "message is not modified" in str(exc).lower():
                return
            logger.debug("edit_message_text failed (chat=%s msg=%s): %s", chat_id, message_id, exc)
    await telegram.send_message(chat_id, text, reply_markup=reply_markup)


async def show_stock_menu(
    shop_id: str,
    seller_telegram_id: int,
    *,
    db: DynamoDBAdapter,
    telegram: TelegramClient,
    page: int = 0,
) -> None:
    """Display shop products with inline buttons to open the zero-token stock editor."""
    shop = db.get_shop(shop_id)
    currency = str(shop.get("currency") or "ETB") if isinstance(shop, dict) else "ETB"
    products = _sorted_products(db, shop_id)
    text, keyboard = _build_list_view(products, page=page, currency=currency)
    await telegram.send_message(seller_telegram_id, text, reply_markup=keyboard)


async def handle_stock_callback(
    callback_query: dict[str, Any],
    *,
    db: DynamoDBAdapter,
    telegram: TelegramClient,
) -> None:
    """Handle stk: inline stock adjustments deterministically without invoking an LLM."""
    callback_id = str(callback_query.get("id") or "")
    raw_data = callback_query.get("data")
    data = raw_data if isinstance(raw_data, str) else ""
    sender_id = (callback_query.get("from") or {}).get("id")
    message = callback_query.get("message") or {}
    chat_id = (message.get("chat") or {}).get("id") or sender_id
    message_id = message.get("message_id")
    if not isinstance(message_id, int) or isinstance(message_id, bool):
        message_id = None

    answered = False

    async def answer(text: str | None = None, *, show_alert: bool = False) -> None:
        nonlocal answered
        if answered or not callback_id:
            return
        answered = True
        try:
            await telegram.answer_callback_query(callback_id, text=text, show_alert=show_alert)
        except TelegramAPIError as exc:
            logger.debug("answer_callback_query failed for stk: %s", exc)

    if isinstance(sender_id, bool) or not isinstance(sender_id, int) or sender_id <= 0:
        await answer("Invalid user.", show_alert=True)
        return

    shop = db.get_shop_by_owner(sender_id)
    if not isinstance(shop, dict) or not shop.get("shop_id"):
        await answer("Only the shop owner can edit stock.", show_alert=True)
        return

    shop_id = str(shop["shop_id"])
    currency = str(shop.get("currency") or "ETB")
    parts = data.split(":")
    action = parts[1] if len(parts) >= 2 else ""

    if action == "cancel":
        session = _load_session(db, sender_id)
        _clear_pending_stock_edit(db, sender_id, session)
        await answer("Cancelled.")
        await _edit_or_send(telegram, chat_id, message_id, "Stock edit cancelled.")
        return

    if action == "list":
        raw_page = parts[2] if len(parts) >= 3 else "0"
        page = int(raw_page) if raw_page.isdigit() else 0
        await answer()
        products = _sorted_products(db, shop_id)
        text, keyboard = _build_list_view(products, page=page, currency=currency)
        await _edit_or_send(telegram, chat_id, message_id, text, reply_markup=keyboard)
        return

    if action == "sel" and len(parts) == 3:
        product = _get_owned_product(db, shop_id, parts[2])
        if product is None:
            await answer("Product not found.", show_alert=True)
            return
        await answer()
        text, keyboard = _build_detail_view(product, currency=currency)
        await _edit_or_send(telegram, chat_id, message_id, text, reply_markup=keyboard)
        return

    if action == "add" and len(parts) == 4:
        product_id, raw_delta = parts[2], parts[3]
        if raw_delta not in ("1", "5"):
            await answer("Unsupported increment.", show_alert=True)
            return
        delta = int(raw_delta)
        product = _get_owned_product(db, shop_id, product_id)
        if product is None:
            await answer("Product not found.", show_alert=True)
            return
        updated = db.restore_stock(shop_id, product_id, delta)
        if not isinstance(updated, dict):
            updated = _get_owned_product(db, shop_id, product_id) or product
        new_qty = _parse_stock_int(updated.get("stock_qty"))
        await answer(f"+{delta} applied (stock: {new_qty})")
        text, keyboard = _build_detail_view(updated, currency=currency)
        await _edit_or_send(telegram, chat_id, message_id, text, reply_markup=keyboard)
        return

    if action == "zero" and len(parts) == 3:
        product_id = parts[2]
        product = _get_owned_product(db, shop_id, product_id)
        if product is None:
            await answer("Product not found.", show_alert=True)
            return
        updated = _set_product_stock_qty(db, shop_id, product, 0)
        await answer("Marked sold out (0).")
        text, keyboard = _build_detail_view(updated, currency=currency)
        await _edit_or_send(telegram, chat_id, message_id, text, reply_markup=keyboard)
        return

    if action == "set" and len(parts) == 3:
        product_id = parts[2]
        product = _get_owned_product(db, shop_id, product_id)
        if product is None:
            await answer("Product not found.", show_alert=True)
            return
        session = _load_session(db, sender_id)
        _save_session(
            db,
            sender_id,
            updates={
                "pending_stock_product_id": product_id,
                "pending_stock_shop_id": shop_id,
                "pending_stock_expires_at": int(time.time()) + _SET_INPUT_TTL_SECONDS,
            },
        )
        await answer()
        name = str(product.get("name") or product_id)
        current_qty = _parse_stock_int(product.get("stock_qty"))
        cancel_kb = {"inline_keyboard": [[{"text": "Cancel", "callback_data": "stk:cancel"}]]}
        await telegram.send_message(
            chat_id,
            f"Send the new stock quantity for {name} (current: {current_qty}).\n"
            f"Enter a whole number from 0 to {_MAX_STOCK_QTY}, or send /cancel.",
            reply_markup=cancel_kb,
        )
        return

    await answer("Unknown stock action.", show_alert=True)


async def handle_stock_text_input(
    shop_id: str,
    seller_telegram_id: int,
    text: str,
    *,
    db: DynamoDBAdapter,
    telegram: TelegramClient,
) -> bool:
    """Consume a pending Set Number reply stored in SYS#SESSION. Returns True if handled."""
    session = _load_session(db, seller_telegram_id)
    product_id = session.get("pending_stock_product_id")
    if not isinstance(product_id, str) or not product_id.strip():
        return False

    expires_at = _parse_stock_int(session.get("pending_stock_expires_at"), default=0)
    if expires_at and expires_at < int(time.time()):
        _clear_pending_stock_edit(db, seller_telegram_id, session)
        return False

    if str(session.get("pending_stock_shop_id") or "") != shop_id:
        _clear_pending_stock_edit(db, seller_telegram_id, session)
        return False

    stripped = text.strip()
    if stripped.lower() == "/cancel":
        _clear_pending_stock_edit(db, seller_telegram_id, session)
        await telegram.send_message(seller_telegram_id, "Stock edit cancelled.")
        return True

    if not _INT_INPUT_RE.match(stripped):
        await telegram.send_message(
            seller_telegram_id,
            f"Please send a whole number from 0 to {_MAX_STOCK_QTY}, or /cancel.",
        )
        return True

    product = _get_owned_product(db, shop_id, product_id)
    _clear_pending_stock_edit(db, seller_telegram_id, session)
    if product is None:
        await telegram.send_message(seller_telegram_id, "That product is no longer available.")
        return True

    new_qty = int(stripped)
    updated = _set_product_stock_qty(db, shop_id, product, new_qty)
    shop = db.get_shop(shop_id)
    currency = str(shop.get("currency") or "ETB") if isinstance(shop, dict) else "ETB"
    card_text, keyboard = _build_detail_view(updated, currency=currency)
    await telegram.send_message(
        seller_telegram_id,
        f"Stock updated to {new_qty}.\n\n{card_text}",
        reply_markup=keyboard,
    )
    return True