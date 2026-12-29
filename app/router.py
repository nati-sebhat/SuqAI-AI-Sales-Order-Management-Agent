"""Central Telegram update router with idempotency and role-based dispatch.


Route handler keys (for optional dependency injection / tests):
  - "channel_sync"    -> modules.channel_sync.sync.handle_channel_post
  - "onboarding"      -> modules.seller_onboarding.setup_flow.handle_onboarding_message
  - "batch_forwarded" -> modules.seller_onboarding.batch_importer.handle_forwarded_batch
  - "batch_json"      -> modules.seller_onboarding.batch_importer.handle_result_json_upload
  - "stock_menu"      -> modules.seller_ops.stock_menu.show_stock_menu
  - "seller_agent"    -> modules.seller_ops.agent.run_seller_agent
  - "handoff_relay"   -> modules.customer_agent.handoff.relay_handoff_message
  - "receipt"         -> modules.payments.receipt_handler.handle_receipt_submission
  - "buyer_orders"    -> modules.orders.fulfillment.handle_buyer_orders_command
  - "checkout"        -> modules.orders.checkout.start_checkout
  - "customer_agent"  -> modules.customer_agent.agent.run_customer_agent
"""

from __future__ import annotations

import importlib
import inspect
import logging
import re
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

from adapters.dynamodb import DynamoDBAdapter
from modules.customer_agent import waitlist
from app.callbacks import dispatch_callback
from app.config import Settings
from app.seller_shop import list_owned_shops, resolve_selected_shop, shop_is_owned_by
from app.telegram_client import TelegramClient

logger = logging.getLogger(__name__)

RouteHandler = Callable[..., Awaitable[Any]]

_SESSION_SHOP_ID = "SYS#SESSION"
_QUOTA_SHOP_PREFIX = "QUOTA#"
_SESSION_TTL_SECONDS = 7 * 24 * 3600  # 7 days
_SESSION_SAVE_ATTEMPTS = 3
_SHOP_SELECTION_TOKEN_LENGTH = 12
_QUOTA_TTL_SECONDS = 2 * 24 * 3600  # 48 hours

_START_PARAM_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_PAYMENT_KEYWORD_RE = re.compile(
    r"(?:telebirr|cbe|abyssinia|dashen|awash|m-?pesa|receipt|transaction|tx\s*id|ref\b|ደረሰኝ|ትራንዛክሽን|ክፍያ)",
    re.IGNORECASE,
)
_TX_REF_TOKEN_RE = re.compile(r"\b(?=[A-Za-z0-9_-]{8,32}\b)(?=[A-Za-z0-9_-]*\d)[A-Za-z0-9_-]+\b")

_ROUTE_TARGETS: dict[str, tuple[str, str]] = {
    "channel_sync": ("modules.channel_sync.sync", "handle_channel_post"),
    "onboarding": ("modules.seller_onboarding.setup_flow", "handle_onboarding_message"),
    "batch_forwarded": ("modules.seller_onboarding.batch_importer", "handle_forwarded_batch"),
    "batch_json": ("modules.seller_onboarding.batch_importer", "handle_result_json_upload"),
    "stock_menu": ("modules.seller_ops.stock_menu", "show_stock_menu"),
    "seller_agent": ("modules.seller_ops.agent", "run_seller_agent"),
    "handoff_relay": ("modules.customer_agent.handoff", "relay_handoff_message"),
    "receipt": ("modules.payments.receipt_handler", "handle_receipt_submission"),
    "buyer_orders": ("modules.orders.fulfillment", "handle_buyer_orders_command"),
    "checkout": ("modules.orders.checkout", "start_checkout"),
    "customer_agent": ("modules.customer_agent.agent", "run_customer_agent"),
}


def _parse_command(text: str) -> tuple[str | None, str]:
    if not text.startswith("/"):
        return None, ""
    parts = text.split(None, 1)
    cmd = parts[0].split("@", 1)[0].lower()
    arg = parts[1].strip() if len(parts) > 1 else ""
    return cmd, arg


def _parse_start_deep_link(arg: str) -> tuple[str | None, str | None]:
    if not arg or not _START_PARAM_RE.match(arg) or not arg.startswith("shop_"):
        return None, None
    remainder = arg[5:]
    if not remainder:
        return None, None
    if "_prod_" in remainder:
        shop_id, product_id = remainder.split("_prod_", 1)
        if not shop_id or not product_id:
            return None, None
        return shop_id, product_id
    return remainder, None


def _is_forwarded(message: dict[str, Any]) -> bool:
    return bool(
        message.get("forward_origin")
        or message.get("forward_from_chat")
        or message.get("forward_date")
    )


def _is_import_document(message: dict[str, Any]) -> bool:
    doc = message.get("document")
    if not isinstance(doc, dict):
        return False
    file_name = str(doc.get("file_name") or "").lower()
    mime_type = str(doc.get("mime_type") or "").lower()
    return file_name.endswith((".json", ".zip", ".csv", ".html", ".htm")) or mime_type in (
        "application/json",
        "text/json",
        "text/html",
        "text/csv",
        "application/zip",
    )


def _looks_like_receipt(message: dict[str, Any], text: str) -> bool:
    if message.get("photo"):
        return True
    doc = message.get("document")
    if isinstance(doc, dict):
        mime_type = str(doc.get("mime_type") or "").lower()
        if mime_type.startswith("image/") or mime_type == "application/pdf":
            return True
    caption = message.get("caption")
    combined = (text or (caption if isinstance(caption, str) else "")).strip()
    if not combined:
        return False
    return bool(_PAYMENT_KEYWORD_RE.search(combined) or _TX_REF_TOKEN_RE.search(combined))


def _load_session(db: DynamoDBAdapter, user_id: int) -> dict[str, Any]:
    state = db.get_conversation_state(_SESSION_SHOP_ID, user_id)
    return dict(state) if isinstance(state, dict) else {}


def _save_session(
    db: DynamoDBAdapter,
    user_id: int,
    existing: dict[str, Any] | None = None,
    **updates: Any,
) -> dict[str, Any]:
    """Apply updates to the latest session, never persisting a caller's stale snapshot."""
    for _ in range(_SESSION_SAVE_ATTEMPTS):
        current = db.get_conversation_state(_SESSION_SHOP_ID, user_id)
        state = dict(current) if isinstance(current, dict) else {}
        state.setdefault("mode", "bot")
        state.setdefault("cart", [])
        state.setdefault("history", [])
        state.update(updates)
        state["shop_id"] = _SESSION_SHOP_ID
        state["buyer_telegram_id"] = user_id
        state["ttl"] = int(time.time()) + _SESSION_TTL_SECONDS
        if db.put_conversation_state_if_unchanged(state):
            return state
    raise RuntimeError("Seller session changed repeatedly; retry the operation.")


def _check_and_increment_daily_quota(
    db: DynamoDBAdapter,
    shop_id: str,
    cap: int,
) -> bool:
    """Return True and increment today's shop counter if under cap; False if capped."""
    if cap <= 0:
        return True
    day_key = int(datetime.now(timezone.utc).strftime("%Y%m%d"))
    quota_pk = f"{_QUOTA_SHOP_PREFIX}{shop_id}"
    state = db.get_conversation_state(quota_pk, day_key)
    raw_count = state.get("msg_count", 0) if isinstance(state, dict) else 0
    if isinstance(raw_count, bool) or raw_count is None:
        count = 0
    else:
        count = int(raw_count)

    if count >= cap:
        return False

    db.put_conversation_state(
        {
            "shop_id": quota_pk,
            "buyer_telegram_id": day_key,
            "mode": "quota",
            "cart": [],
            "history": [],
            "msg_count": count + 1,
            "ttl": int(time.time()) + _QUOTA_TTL_SECONDS,
        }
    )
    return True


def _find_awaiting_payment_order_id(
    db: DynamoDBAdapter,
    shop_id: str,
    buyer_id: int,
) -> str | None:
    orders = db.list_orders_by_buyer(shop_id, buyer_id)
    for order in orders:
        if not isinstance(order, dict):
            continue
        status = order.get("status")
        status_val = status.value if hasattr(status, "value") else status
        if str(status_val or "").lower() == "awaiting_payment":
            order_id = order.get("order_id")
            if isinstance(order_id, str) and order_id:
                return order_id
    return None


def _select_handler_kwargs(
    handler: RouteHandler,
    *,
    db: DynamoDBAdapter,
    telegram: TelegramClient,
    settings: Settings,
    bedrock: Any | None = None,
    vector_store: Any | None = None,
    embed_fn: Any | None = None,
    selected_shop_id: str | None = None,
) -> dict[str, Any]:
    params = inspect.signature(handler).parameters
    has_var_kw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
    allowed = {
        name
        for name, p in params.items()
        if p.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
    }
    candidates = {
        "db": db,
        "telegram": telegram,
        "settings": settings,
        "bedrock": bedrock,
        "vector_store": vector_store,
        "embed_fn": embed_fn,
        "selected_shop_id": selected_shop_id,
    }
    return {
        k: v
        for k, v in candidates.items()
        if v is not None and (has_var_kw or k in allowed)
    }


def _resolve_handler(
    route_key: str,
    handlers: Mapping[str, RouteHandler] | None,
) -> RouteHandler:
    if handlers is not None and route_key in handlers:
        return handlers[route_key]
    module_name, func_name = _ROUTE_TARGETS[route_key]
    module = importlib.import_module(module_name)
    handler = getattr(module, func_name)
    if not callable(handler):
        raise TypeError(f"{module_name}.{func_name} is not callable.")
    return handler


async def _invoke_route_handler(
    route_key: str,
    *args: Any,
    db: DynamoDBAdapter,
    telegram: TelegramClient,
    settings: Settings,
    bedrock: Any | None = None,
    vector_store: Any | None = None,
    embed_fn: Any | None = None,
    selected_shop_id: str | None = None,
    handlers: Mapping[str, RouteHandler] | None = None,
    notify_chat_id: int | None = None,
    unimplemented_text: str | None = None,
) -> dict[str, Any]:
    module_name, _ = _ROUTE_TARGETS[route_key]
    try:
        handler = _resolve_handler(route_key, handlers)
        kwargs = _select_handler_kwargs(
            handler,
            db=db,
            telegram=telegram,
            settings=settings,
            bedrock=bedrock,
            vector_store=vector_store,
            embed_fn=embed_fn,
            selected_shop_id=selected_shop_id,
        )
        await handler(*args, **kwargs)
    except NotImplementedError:
        logger.info("Handler for route '%s' is not implemented yet.", route_key)
        if notify_chat_id is not None and unimplemented_text:
            await telegram.send_message(notify_chat_id, unimplemented_text)
        return {"status": "unimplemented", "route": route_key}
    except ModuleNotFoundError as exc:
        if exc.name != module_name:
            raise
        logger.info("Module '%s' for route '%s' is not available yet.", module_name, route_key)
        if notify_chat_id is not None and unimplemented_text:
            await telegram.send_message(notify_chat_id, unimplemented_text)
        return {"status": "unimplemented", "route": route_key}
    return {"status": "ok", "route": route_key}


async def _prompt_seller_shop_selection(
    db: DynamoDBAdapter,
    telegram: TelegramClient,
    owner_telegram_id: int,
    shops: list[dict[str, Any]],
) -> None:
    token = uuid.uuid4().hex[:_SHOP_SELECTION_TOKEN_LENGTH]
    shop_ids = [str(shop["shop_id"]) for shop in shops]
    _save_session(
        db,
        owner_telegram_id,
        seller_shop_selection_token=token,
        seller_shop_choices=shop_ids,
    )
    rows = []
    for index, shop in enumerate(shops):
        shop_id = str(shop["shop_id"])
        name = " ".join(str(shop.get("shop_name") or shop_id).split())
        if len(name) > 48:
            name = name[:47] + "…"
        rows.append(
            [{"text": name, "callback_data": f"sls:{token}:{index}"}]
        )
    await telegram.send_message(
        owner_telegram_id,
        "You manage multiple shops. Choose which shop to use:",
        reply_markup={"inline_keyboard": rows},
    )


async def handle_seller_shop_callback(
    callback_query: dict[str, Any],
    *,
    db: DynamoDBAdapter,
    telegram: TelegramClient,
) -> None:
    """Persist an authorized seller's shop choice from the current selection menu."""
    callback_id = str(callback_query.get("id") or "")
    data = callback_query.get("data")
    sender_id = (callback_query.get("from") or {}).get("id")

    async def answer(text: str, *, show_alert: bool = False) -> None:
        if callback_id:
            await telegram.answer_callback_query(
                callback_id,
                text=text,
                show_alert=show_alert,
            )

    if (
        not isinstance(data, str)
        or not isinstance(sender_id, int)
        or isinstance(sender_id, bool)
        or sender_id <= 0
    ):
        await answer("Invalid shop selection.", show_alert=True)
        return
    parts = data.split(":")
    if (
        len(parts) != 3
        or parts[0] != "sls"
        or len(parts[1]) != _SHOP_SELECTION_TOKEN_LENGTH
        or not parts[1].isalnum()
        or not parts[2].isdigit()
    ):
        await answer("Invalid shop selection.", show_alert=True)
        return

    session = _load_session(db, sender_id)
    if session.get("seller_shop_selection_token") != parts[1]:
        await answer("This shop menu has expired. Send /shops to choose again.", show_alert=True)
        return
    choices = session.get("seller_shop_choices")
    index = int(parts[2])
    if not isinstance(choices, list) or index >= len(choices):
        await answer("Invalid shop selection.", show_alert=True)
        return
    shop_id = choices[index]
    if not isinstance(shop_id, str) or not shop_id.strip():
        await answer("Invalid shop selection.", show_alert=True)
        return
    shop = db.get_shop(shop_id)
    if not shop_is_owned_by(shop, sender_id) or shop.get("closed"):
        await answer("You are not authorized to use this shop.", show_alert=True)
        return

    _save_session(
        db,
        sender_id,
        selected_seller_shop_id=shop_id,
        seller_shop_selection_token=None,
        seller_shop_choices=[],
        testbuyer_mode=False,
        active_shop_id=None,
        pending_product_id=None,
        pending_stock_product_id=None,
        pending_stock_shop_id=None,
        pending_stock_expires_at=None,
        pending_stock_revision=None,
        pending_stock_qty=None,
    )
    await answer(f"Selected {shop.get('shop_name') or shop_id}.")
    await telegram.send_message(
        sender_id,
        f"Seller commands will now use {shop.get('shop_name') or shop_id}. Send /shops to switch shops.",
    )


def _format_price(value: Any) -> str:
    if value is None or isinstance(value, bool):
        return ""
    try:
        dec = value if isinstance(value, Decimal) else Decimal(str(value).strip())
        if not dec.is_finite():
            return str(value)
    except (TypeError, ValueError, InvalidOperation):
        return str(value)
    if dec == dec.to_integral_value():
        return f"{int(dec):,}"
    return f"{dec:,.2f}"


async def _handle_buyer_start_deep_link(
    *,
    shop_id: str,
    product_id: str | None,
    sender_id: int,
    session: dict[str, Any],
    is_seller: bool,
    db: DynamoDBAdapter,
    telegram: TelegramClient,
) -> dict[str, Any]:
    target_shop = db.get_shop(shop_id)
    if not isinstance(target_shop, dict):
        await telegram.send_message(
            sender_id,
            "Sorry, that shop link isn't active right now.",
        )
        return {"status": "ignored", "reason": "shop_not_found", "shop_id": shop_id}

    if target_shop.get("closed"):
        await telegram.send_message(sender_id, "Sorry, this shop has closed.")
        return {"status": "ignored", "reason": "shop_closed", "shop_id": shop_id}

    session_updates: dict[str, Any] = {
        "active_shop_id": shop_id,
        "pending_product_id": product_id,
    }
    if is_seller:
        session_updates["testbuyer_mode"] = True
    _save_session(db, sender_id, existing=session, **session_updates)

    shop_name = str(target_shop.get("shop_name") or shop_id)
    currency = str(target_shop.get("currency") or "ETB")
    lines = [f"Welcome to {shop_name}!"]

    if product_id:
        product = db.get_product(shop_id, product_id)
        if isinstance(product, dict) and product.get("is_active", True):
            name = str(product.get("name") or product_id)
            price = product.get("price")
            if price is not None:
                lines.append(f"Selected item: {name} — {_format_price(price)} {currency}")
            else:
                lines.append(f"Selected item: {name}")

    title = f"SUQ AI · {shop_name}"
    if (db.get_shop(shop_id) or {}).get("logo_file_id"):
        try:
            await telegram.send_photo(sender_id, db.get_shop(shop_id)["logo_file_id"], caption=title)
        except Exception:
            logger.warning("Could not send the shop picture.", exc_info=True)
    else:
        lines.insert(0, f"**{title}**")
    lines.append(f"I am the {shop_name} Assistant, an AI. Ask about products, send /checkout to order, /orders to track, or /human to reach the seller.")
    if is_seller:
        lines.append("(Preview mode active — send /testbuyer to return to seller mode.)")

    await telegram.send_message(sender_id, "\n".join(lines), reply_markup={"keyboard": [["/menu", "/checkout"], ["/cart", "/orders"]], "resize_keyboard": True})
    return {
        "status": "ok",
        "route": "buyer_deep_link",
        "shop_id": shop_id,
        "product_id": product_id,
    }


_PROMPTS = {
    "/review": "Write your review and send it.",
    "/shopname": "Write the new shop name and send it.",
    "/deliveryfee": "Write the delivery fee in birr (0 if free) and send it.",
}
_PROMPT_COMMANDS = {question: name for name, question in _PROMPTS.items()}
_MAX_SHOPS_PER_SELLER = 5


async def _start_new_shop(db, telegram, sender_id, args, kwargs):
    """/newshop: open another shop for a seller who already has one, and select it."""
    shops = list_owned_shops(db, sender_id)
    if not shops:
        await telegram.send_message(sender_id, "Send /start to register your first shop.")
        return
    unfinished = next((s for s in shops if s.get("status") == "setup"), None)
    if unfinished is None and len(shops) >= _MAX_SHOPS_PER_SELLER:
        await telegram.send_message(sender_id, f"You can have up to {_MAX_SHOPS_PER_SELLER} shops.")
        return
    shop = unfinished or {
        "shop_id": uuid.uuid4().hex[:8], "owner_telegram_id": sender_id, "status": "setup",
        "setup_step": "name", "currency": "ETB", "payment_accounts": [], "daily_msg_count": 0,
    }
    if unfinished is None:
        db.put_shop(shop)
    _save_session(
        db, sender_id, selected_seller_shop_id=shop["shop_id"], testbuyer_mode=False,
        active_shop_id=None, pending_product_id=None, pending_stock_product_id=None,
        pending_stock_shop_id=None,
    )
    await telegram.send_message(
        sender_id,
        "Let's set up your new shop. It needs its own Telegram channel. "
        "Send /shops to switch between shops.",
    )
    from modules.seller_onboarding.bridge import build_ports
    from modules.seller_onboarding.setup_flow import SetupFlow

    db_port, vec_port = build_ports(db, vector_store=kwargs.get("vector_store"), embed_fn=kwargs.get("embed_fn"))
    await SetupFlow(telegram, db_port, vec_port).ask(shop, sender_id)


_UNFINISHED_ORDERS = {"payment_review", "paid", "accepted", "out_for_delivery"}


def _unfinished_orders(db, shop_id):
    return sum(str(o.get("status")) in _UNFINISHED_ORDERS for o in db.list_orders_by_shop(shop_id))


async def _ask_close_shop(db, telegram, sender_id):
    shop = resolve_selected_shop(db, sender_id)
    if shop is None:
        text = "Send /shops and choose the shop first." if list_owned_shops(db, sender_id) else "You have no open shop."
        await telegram.send_message(sender_id, text)
        return
    name = shop.get("shop_name") or shop["shop_id"]
    open_count = _unfinished_orders(db, shop["shop_id"])
    if open_count:
        await telegram.send_message(
            sender_id,
            f"{name} has {open_count} unfinished paid or in-review order(s). Finish them first (see /orders).",
        )
        return
    await telegram.send_message(
        sender_id,
        f"Close {name}? Buyers can no longer order and its channel is freed. "
        "Past orders are kept. You can't reopen it.",
        reply_markup={"inline_keyboard": [[
            {"text": "Yes, close it", "callback_data": f"cls:{shop['shop_id']}"},
            {"text": "Keep it", "callback_data": "cls:no"},
        ]]},
    )


async def _handle_close_callback(db, telegram, query):
    sender_id = (query.get("from") or {}).get("id")
    shop_id = str(query.get("data"))[len("cls:"):]
    message = query.get("message") or {}

    async def finish(text):
        await telegram.answer_callback_query(str(query.get("id") or ""))
        if message.get("message_id"):
            await telegram.edit_message_text(message["chat"]["id"], message["message_id"], text)
        else:
            await telegram.send_message(sender_id, text)

    if shop_id == "no":
        return await finish("Nothing was changed.")
    shop = db.get_shop(shop_id)
    if not shop_is_owned_by(shop, sender_id) or shop.get("closed"):
        return await finish("That shop is already closed or is not yours.")
    if _unfinished_orders(db, shop_id):
        return await finish("New paid orders arrived. Finish them first (see /orders).")

    channel_id = shop.get("channel_id")
    closed = {k: v for k, v in shop.items() if k not in ("channel_id", "channel_ref", "waitlist")}
    db.put_shop({**closed, "closed": True, "status": "paused"})
    if channel_id is not None:
        # An empty pointer lets another shop link this channel.
        db.put_shop({"shop_id": f"CHANNEL#{int(channel_id)}", "target_shop_id": ""})
    _save_session(
        db, sender_id, selected_seller_shop_id=None, testbuyer_mode=False,
        active_shop_id=None, pending_product_id=None, pending_stock_product_id=None,
        pending_stock_shop_id=None,
    )
    remaining = list_owned_shops(db, sender_id)
    hint = "Send /start to register a new shop." if not remaining else (
        "Send /shops to choose a shop." if len(remaining) > 1 else
        f"Commands now apply to {remaining[0].get('shop_name') or remaining[0]['shop_id']}."
    )
    await finish(f"{shop.get('shop_name') or shop_id} is closed. {hint}")


async def route_update(update, settings, db, telegram, *args, **kwargs):
    """Route one update, then message buyers whose awaited item is now in stock."""
    message = update.get("message") or {}
    sender = ((message or update.get("callback_query") or {}).get("from") or {}).get("id")
    if (message.get("caption") or "").strip() == "/logo" and message.get("photo"):
        own = resolve_selected_shop(db, sender) if sender else None
        if own:
            db.put_shop({**own, "logo_file_id": message["photo"][-1]["file_id"]})
            await telegram.send_message(sender, "Shop picture updated.")
            return {"status": "ok", "route": "logo"}
    name, arg = _parse_command(str(message.get("text") or "").strip())
    private = (message.get("chat") or {}).get("type") == "private"
    query = update.get("callback_query") or {}
    if str(query.get("data") or "").startswith("cls:"):
        await _handle_close_callback(db, telegram, query)
        return {"status": "handled", "route": "close_shop"}
    if name == "/closeshop" and sender and private:
        await _ask_close_shop(db, telegram, sender)
        return {"status": "ok", "route": "close_shop"}
    if name == "/newshop" and sender and private:
        await _start_new_shop(db, telegram, sender, args, kwargs)
        return {"status": "ok", "route": "new_shop"}
    if name in _PROMPTS and not arg and (name == "/review" or (sender and list_owned_shops(db, sender))):
        if (message.get("chat") or {}).get("type") == "private":
            await telegram.send_message(sender, _PROMPTS[name], reply_markup={"force_reply": True})
            return {"status": "ok", "route": "prompt"}
    result = await _route_update(update, settings, db, telegram, *args, **kwargs)
    try:
        owned = list_owned_shops(db, sender) if sender and result.get("route") != "handoff_relay" else []
        for own in owned:
            if (db.get_shop(own["shop_id"]) or {}).get("waitlist"):
                await waitlist.notify(db, telegram, own["shop_id"])
    except Exception:
        logger.warning("Back-in-stock check failed.", exc_info=True)
    return result


async def _route_update(
    update: dict[str, Any],
    settings: Settings,
    db: DynamoDBAdapter,
    telegram: TelegramClient,
    *,
    bedrock: Any | None = None,
    vector_store: Any | None = None,
    embed_fn: Any | None = None,
    handlers: Mapping[str, RouteHandler] | None = None,
) -> dict[str, Any]:
    """Process one Telegram Update payload with ProcessedUpdates idempotency."""
    update_id = update.get("update_id")
    if update_id is not None and not isinstance(update_id, bool):
        is_new = db.mark_update_processed(update_id)
        if not is_new:
            logger.info("Duplicate update_id=%s ignored.", update_id)
            return {"status": "duplicate", "update_id": update_id}

    # 1. Zero-token inline button callbacks
    callback_query = update.get("callback_query")
    if isinstance(callback_query, dict):
        result = await dispatch_callback(
            callback_query,
            telegram,
            db=db,
            settings=settings,
            bedrock=bedrock,
            vector_store=vector_store,
            embed_fn=embed_fn,
        )
        return {"status": result.get("status", "ok"), "route": "callback_query"}

    # 2. Connected Telegram channel posts (new or edited)
    if "channel_post" in update or "edited_channel_post" in update:
        is_edited = "edited_channel_post" in update and "channel_post" not in update
        post = update.get("channel_post") if "channel_post" in update else update.get("edited_channel_post")
        if not isinstance(post, dict):
            return {"status": "ignored", "reason": "invalid_channel_post"}
        result = await _invoke_route_handler(
            "channel_sync",
            post,
            db=db,
            telegram=telegram,
            settings=settings,
            bedrock=bedrock,
            vector_store=vector_store,
            embed_fn=embed_fn,
            handlers=handlers,
        )
        result["edited"] = is_edited
        return result

    # 3. Private direct messages (seller DM, /testbuyer preview, active handoff, or buyer DM)
    message = update.get("message")
    if not isinstance(message, dict):
        return {"status": "ignored", "reason": "unsupported_update_type"}

    chat = message.get("chat") or {}
    if chat.get("type") != "private":
        return {"status": "ignored", "reason": "non_private_chat"}

    sender_id = (message.get("from") or {}).get("id")
    if isinstance(sender_id, bool) or not isinstance(sender_id, int) or sender_id <= 0:
        return {"status": "ignored", "reason": "missing_sender_id"}

    raw_text = message.get("text")
    text = raw_text.strip() if isinstance(raw_text, str) else ""
    command, cmd_arg = _parse_command(text)
    # A command sent alone asks a question; the reply to it is the argument.
    asked = str((message.get("reply_to_message") or {}).get("text") or "")
    if not command and text and asked in _PROMPT_COMMANDS:
        command, cmd_arg = _PROMPT_COMMANDS[asked], text

    session = _load_session(db, sender_id)
    if session.get("mode") == "handoff":
        handoff_shop_id = session.get("handoff_shop_id")
        handoff_shop = (
            db.get_shop(handoff_shop_id)
            if isinstance(handoff_shop_id, str) and handoff_shop_id.strip()
            else None
        )
        handoff_owner_id = (
            handoff_shop.get("owner_telegram_id")
            if isinstance(handoff_shop, dict)
            else None
        )
        raw_handoff_buyer_id = session.get("handoff_buyer_id")
        try:
            is_active_handoff_owner = (
                not isinstance(handoff_owner_id, bool)
                and not isinstance(raw_handoff_buyer_id, bool)
                and int(handoff_owner_id) == sender_id
                and int(raw_handoff_buyer_id) > 0
            )
        except (TypeError, ValueError):
            is_active_handoff_owner = False

        if not is_active_handoff_owner:
            logger.warning(
                "Seller handoff session has an invalid shop or buyer: owner=%s shop_id=%s",
                sender_id,
                handoff_shop_id,
            )
            await telegram.send_message(
                sender_id,
                "The active handoff session could not be verified. Please contact support.",
            )
            return {"status": "ignored", "reason": "invalid_handoff_session"}

        return await _invoke_route_handler(
            "handoff_relay",
            handoff_shop_id,
            sender_id,
            message,
            db=db,
            telegram=telegram,
            settings=settings,
            bedrock=bedrock,
            vector_store=vector_store,
            embed_fn=embed_fn,
            handlers=handlers,
            notify_chat_id=sender_id,
            unimplemented_text="Human handoff relay is not available yet.",
        )

    owned_shops = list_owned_shops(db, sender_id)
    is_seller = bool(owned_shops)
    seller_shop_id = ""
    testbuyer_mode = bool(session.get("testbuyer_mode", False))
    seller_shop = resolve_selected_shop(
        db,
        sender_id,
        session=session,
        owned_shops=owned_shops,
    ) if is_seller else None
    if is_seller:
        if command == "/shops" and len(owned_shops) == 1:
            only_shop = resolve_selected_shop(
                db,
                sender_id,
                owned_shops=owned_shops,
            )
            if only_shop is not None:
                await telegram.send_message(
                    sender_id,
                    f"You have one shop: {only_shop.get('shop_name') or only_shop['shop_id']}.",
                )
                return {"status": "ok", "route": "seller_shop_selection"}
        if len(owned_shops) > 1 and (command == "/shops" or seller_shop is None):
            await _prompt_seller_shop_selection(db, telegram, sender_id, owned_shops)
            return {"status": "ok", "route": "seller_shop_selection"}
        if seller_shop is None:
            logger.warning("Seller shop context could not be verified for owner=%s", sender_id)
            await telegram.send_message(
                sender_id,
                "Your selected shop could not be verified. Send /shops to choose an owned shop.",
            )
            return {"status": "ignored", "reason": "invalid_seller_shop"}
        seller_shop_id = str(seller_shop["shop_id"])

    active_shop_id = session.get("active_shop_id")
    conv_state: dict[str, Any] | None = None
    if (
        (not is_seller or testbuyer_mode)
        and isinstance(active_shop_id, str)
        and active_shop_id.strip()
    ):
        active_shop_id = active_shop_id.strip()
        conv_state = db.get_conversation_state(active_shop_id, sender_id)
        if isinstance(conv_state, dict) and conv_state.get("mode") == "handoff":
            return await _invoke_route_handler(
                "handoff_relay",
                active_shop_id,
                sender_id,
                message,
                db=db,
                telegram=telegram,
                settings=settings,
                bedrock=bedrock,
                vector_store=vector_store,
                embed_fn=embed_fn,
                handlers=handlers,
                notify_chat_id=sender_id,
                unimplemented_text="Your message couldn't be relayed right now.",
            )

    # a) Seller /testbuyer toggle
    if command == "/testbuyer":
        if not is_seller:
            await telegram.send_message(
                sender_id,
                "Only registered shop owners can use /testbuyer.",
            )
            return {"status": "ignored", "reason": "not_a_seller"}
        new_mode = not testbuyer_mode
        if new_mode:
            _save_session(
                db,
                sender_id,
                existing=session,
                testbuyer_mode=True,
                active_shop_id=seller_shop_id,
                pending_product_id=None,
            )
            await telegram.send_message(
                sender_id,
                "Buyer preview mode enabled. You are now chatting as a buyer in your shop. Send /testbuyer again to return to seller mode.",
                reply_markup={"keyboard": [["/menu", "/cart"], ["/checkout", "/testbuyer"]], "resize_keyboard": True},
            )
        else:
            _save_session(
                db,
                sender_id,
                existing=session,
                testbuyer_mode=False,
                pending_product_id=None,
            )
            await telegram.send_message(
                sender_id,
                "Exited buyer preview mode. You are back in seller mode.",
                reply_markup=__import__("modules.seller_ops.commands", fromlist=["MENU"]).MENU,
            )
        return {"status": "ok", "route": "testbuyer_toggle", "testbuyer_mode": new_mode}

    # b) Buyer /start shop_<id>[_prod_<prod_id>] deep link (works for buyers & seller preview)
    if command == "/start":
        shop_id, product_id = _parse_start_deep_link(cmd_arg)
        if shop_id is not None:
            return await _handle_buyer_start_deep_link(
                shop_id=shop_id,
                product_id=product_id,
                sender_id=sender_id,
                session=session,
                is_seller=is_seller,
                db=db,
                telegram=telegram,
            )

    # c) Seller DM (unless in /testbuyer mode)
    if is_seller and not testbuyer_mode:
        if command == "/start":
            return await _invoke_route_handler(
                "onboarding",
                sender_id,
                message,
                db=db,
                telegram=telegram,
                settings=settings,
                bedrock=bedrock,
                vector_store=vector_store,
                embed_fn=embed_fn,
                selected_shop_id=seller_shop_id,
                handlers=handlers,
                notify_chat_id=sender_id,
                unimplemented_text="Seller onboarding wizard is not available yet.",
            )
        if seller_shop.get("status") == "setup":
            return await _invoke_route_handler(
                "onboarding",
                sender_id,
                message,
                db=db,
                telegram=telegram,
                settings=settings,
                bedrock=bedrock,
                vector_store=vector_store,
                embed_fn=embed_fn,
                selected_shop_id=seller_shop_id,
                handlers=handlers,
                notify_chat_id=sender_id,
                unimplemented_text="Seller onboarding wizard is not available yet.",
            )
        from modules.seller_ops.commands import handle_seller_command

        if await handle_seller_command(seller_shop, sender_id, command, cmd_arg, db=db, telegram=telegram):
            return {"status": "ok", "route": "seller_command"}
        if command == "/stock":
            return await _invoke_route_handler(
                "stock_menu",
                seller_shop_id,
                sender_id,
                db=db,
                telegram=telegram,
                settings=settings,
                bedrock=bedrock,
                vector_store=vector_store,
                embed_fn=embed_fn,
                handlers=handlers,
                notify_chat_id=sender_id,
                unimplemented_text="The /stock quick-editor is not available yet.",
            )
        if (
            session.get("pending_stock_product_id")
            and text
            and not _is_forwarded(message)
            and not _is_import_document(message)
        ):
            from modules.seller_ops.stock_menu import handle_stock_text_input

            if await handle_stock_text_input(
                seller_shop_id,
                sender_id,
                text,
                db=db,
                telegram=telegram,
            ):
                return {"status": "ok", "route": "stock_set_input"}
        if _is_import_document(message):
            return await _invoke_route_handler(
                "batch_json",
                seller_shop_id,
                sender_id,
                message["document"],
                db=db,
                telegram=telegram,
                settings=settings,
                bedrock=bedrock,
                vector_store=vector_store,
                embed_fn=embed_fn,
                handlers=handlers,
                notify_chat_id=sender_id,
                unimplemented_text="Catalog JSON import is not available yet.",
            )
        if _is_forwarded(message):
            return await _invoke_route_handler(
                "batch_forwarded",
                seller_shop_id,
                sender_id,
                [message],
                db=db,
                telegram=telegram,
                settings=settings,
                bedrock=bedrock,
                vector_store=vector_store,
                embed_fn=embed_fn,
                handlers=handlers,
                notify_chat_id=sender_id,
                unimplemented_text="Forwarded batch import is not available yet.",
            )
        if text and not command:
            from modules.seller_onboarding.bridge import handle_import_text_edit

            if await handle_import_text_edit(
                seller_shop_id,
                sender_id,
                text,
                db=db,
                telegram=telegram,
            ):
                return {"status": "ok", "route": "batch_edit"}
        return await _invoke_route_handler(
            "seller_agent",
            seller_shop_id,
            sender_id,
            message,
            db=db,
            telegram=telegram,
            settings=settings,
            bedrock=bedrock,
            vector_store=vector_store,
            embed_fn=embed_fn,
            handlers=handlers,
            notify_chat_id=sender_id,
            unimplemented_text="Seller assistant is not available yet. Try /stock or /testbuyer.",
        )

    # d) New non-seller /start (without shop_ deep link) -> seller onboarding
    if command == "/start":
        return await _invoke_route_handler(
            "onboarding",
            sender_id,
            message,
            db=db,
            telegram=telegram,
            settings=settings,
            bedrock=bedrock,
            vector_store=vector_store,
            embed_fn=embed_fn,
            handlers=handlers,
            notify_chat_id=sender_id,
            unimplemented_text="Welcome to SuqAI! Open a shop link to browse products, or check back soon to register your shop.",
        )

    if not isinstance(active_shop_id, str) or not active_shop_id.strip():
        return await _invoke_route_handler(
            "onboarding",
            sender_id,
            message,
            db=db,
            telegram=telegram,
            settings=settings,
            bedrock=bedrock,
            vector_store=vector_store,
            embed_fn=embed_fn,
            handlers=handlers,
            notify_chat_id=sender_id,
            unimplemented_text="Open a shop's Telegram link to browse products, or send /start to set up your own shop.",
        )
    active_shop_id = active_shop_id.strip()

    # e) Buyer /orders lookup (exempt from daily AI cap)
    if command == "/orders":
        return await _invoke_route_handler(
            "buyer_orders",
            active_shop_id,
            sender_id,
            db=db,
            telegram=telegram,
            settings=settings,
            bedrock=bedrock,
            vector_store=vector_store,
            embed_fn=embed_fn,
            handlers=handlers,
            notify_chat_id=sender_id,
            unimplemented_text="Order tracking is not available yet.",
        )

    if command in ("/human", "/review", "/menu", "/cart", "/clearcart", "/howtopay"):
        from modules.customer_agent.commands import handle_buyer_command

        await handle_buyer_command(active_shop_id, sender_id, command, cmd_arg, db=db, telegram=telegram)
        return {"status": "ok", "route": "buyer_command"}

    # e2) Buyer /checkout command (exempt from daily AI cap)
    if command == "/checkout":
        return await _invoke_route_handler(
            "checkout",
            active_shop_id,
            sender_id,
            db=db,
            telegram=telegram,
            settings=settings,
            bedrock=bedrock,
            vector_store=vector_store,
            embed_fn=embed_fn,
            handlers=handlers,
            notify_chat_id=sender_id,
            unimplemented_text="Checkout is not available yet.",
        )

    # f2) Active guided checkout step (zero-LLM; runs before receipt keyword matching)
    if (
        isinstance(conv_state, dict)
        and isinstance(conv_state.get("checkout"), dict)
        and conv_state["checkout"].get("step")
    ):
        from modules.orders.checkout import handle_checkout_message

        if await handle_checkout_message(
            active_shop_id,
            sender_id,
            message,
            db=db,
            telegram=telegram,
        ):
            return {"status": "ok", "route": "checkout_step"}

    # g) Receipt photo or transaction reference for awaiting_payment orders (exempt from AI cap)
    if _looks_like_receipt(message, text):
        awaiting_order_id = _find_awaiting_payment_order_id(db, active_shop_id, sender_id)
        if awaiting_order_id is not None:
            return await _invoke_route_handler(
                "receipt",
                message,
                active_shop_id,
                awaiting_order_id,
                db=db,
                telegram=telegram,
                settings=settings,
                bedrock=bedrock,
                vector_store=vector_store,
                embed_fn=embed_fn,
                handlers=handlers,
                notify_chat_id=sender_id,
                unimplemented_text="Receipt verification is not available yet.",
            )

    # h) Daily per-shop AI message cap before invoking buyer agent
    if not _check_and_increment_daily_quota(db, active_shop_id, settings.daily_shop_msg_cap):
        await telegram.send_message(
            sender_id,
            "This shop has reached its daily automated reply limit. Please try again tomorrow or wait for the shop owner.",
        )
        return {"status": "rate_limited", "route": "customer_agent", "shop_id": active_shop_id}

    return await _invoke_route_handler(
        "customer_agent",
        active_shop_id,
        sender_id,
        message,
        db=db,
        telegram=telegram,
        settings=settings,
        bedrock=bedrock,
        vector_store=vector_store,
        embed_fn=embed_fn,
        handlers=handlers,
        notify_chat_id=sender_id,
        unimplemented_text="Automated sales replies are not available yet.",
    )