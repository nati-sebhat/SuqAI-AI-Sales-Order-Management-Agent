"""Conversational Seller Operations Agent with staged PendingActions confirmations.

Callback prefix: ops:
  - ops:ok:<action_id>  Apply staged stock/product change
  - ops:no:<action_id>  Discard staged change
"""

from __future__ import annotations

import logging
import re
import time
import uuid
from collections.abc import Callable
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

from adapters.dynamodb import (
    DynamoDBAdapter,
    ProductStockConflictError,
    ProductUpdateConflictError,
)
from adapters.s3_vectors import S3VectorAdapter
from app.config import Settings
from app.seller_shop import resolve_selected_shop, shop_is_owned_by
from app.models import PendingAction
from app.telegram_client import TelegramAPIError, TelegramClient
from modules.seller_onboarding.bridge import build_ports

logger = logging.getLogger(__name__)

_PENDING_TTL_SECONDS = 30 * 60
_LOW_STOCK_THRESHOLD = 3
_INSIGHT_RE = re.compile(r"\b(?:insight|insights|summary|stats|low\s*stock|inventory|report)\b", re.IGNORECASE)

_SELLER_SYSTEM_PROMPT = (
    "You are SuqAI's Seller Operations Assistant for a Telegram shop owner in Ethiopia. "
    "Use the provided tools to read catalog products, compute shop insights, or STAGE "
    "stock/product edits for seller button confirmation. Never claim a change is already saved—"
    "always tell the seller to tap the confirmation button below."
)

_SELLER_TOOLS: dict[str, Any] = {
    "tools": [
        {
            "toolSpec": {
                "name": "list_products",
                "description": "List all products in the seller's catalog with price and stock.",
                "inputSchema": {"json": {"type": "object", "properties": {}, "required": []}},
            }
        },
        {
            "toolSpec": {
                "name": "get_shop_insights",
                "description": "Return catalog counts, sold-out products, and low-stock items.",
                "inputSchema": {"json": {"type": "object", "properties": {}, "required": []}},
            }
        },
        {
            "toolSpec": {
                "name": "stage_update_stock",
                "description": "Stage an exact stock_qty update for seller confirmation.",
                "inputSchema": {
                    "json": {
                        "type": "object",
                        "properties": {
                            "product_id": {"type": "string"},
                            "new_stock_qty": {"type": "integer", "minimum": 0},
                        },
                        "required": ["product_id", "new_stock_qty"],
                    }
                },
            }
        },
        {
            "toolSpec": {
                "name": "stage_update_product",
                "description": "Stage price/name/description/unit/active updates for seller confirmation.",
                "inputSchema": {
                    "json": {
                        "type": "object",
                        "properties": {
                            "product_id": {"type": "string"},
                            "name": {"type": "string"},
                            "description": {"type": "string"},
                            "price": {"type": "string", "description": "ETB decimal string"},
                            "unit": {"type": "string"},
                            "is_active": {"type": "boolean"},
                        },
                        "required": ["product_id"],
                    }
                },
            }
        },
        {
            "toolSpec": {
                "name": "stage_add_product",
                "description": "Stage creating a new catalog product for seller confirmation.",
                "inputSchema": {
                    "json": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "price": {"type": "string", "description": "ETB decimal string"},
                            "stock_qty": {"type": "integer", "minimum": 0},
                            "description": {"type": "string"},
                            "unit": {"type": "string"},
                        },
                        "required": ["name", "price"],
                    }
                },
            }
        },
    ]
}


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_decimal_price(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        dec = value if isinstance(value, Decimal) else Decimal(str(value).strip().replace(",", ""))
        if not dec.is_finite() or dec < Decimal("0"):
            return None
        return dec
    except (TypeError, ValueError, InvalidOperation):
        return None


def _coerce_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, Decimal)):
        return int(value)
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        return int(value.strip())
    return None


def _format_etb(value: Any) -> str:
    dec = _parse_decimal_price(value)
    if dec is None:
        return "N/A"
    if dec == dec.to_integral_value():
        return f"{int(dec):,}"
    return f"{dec:,.2f}"


def _compute_shop_insights(db: DynamoDBAdapter, shop_id: str) -> dict[str, Any]:
    products = db.list_products(shop_id, active_only=False)
    active = [p for p in products if isinstance(p, dict) and p.get("is_active", True)]
    sold_out = [p for p in active if (_coerce_int(p.get("stock_qty")) or 0) == 0]
    low_stock = [
        p for p in active
        if 0 < (_coerce_int(p.get("stock_qty")) or 0) <= _LOW_STOCK_THRESHOLD
    ]
    summary: dict[str, Any] = {
        "total_products": len(products),
        "active_products": len(active),
        "sold_out_count": len(sold_out),
        "sold_out_names": [str(p.get("name") or p.get("product_id")) for p in sold_out[:10]],
        "low_stock_count": len(low_stock),
        "low_stock_items": [
            {"product_id": str(p.get("product_id")), "name": str(p.get("name") or ""), "stock_qty": _coerce_int(p.get("stock_qty")) or 0}
            for p in low_stock[:10]
        ],
    }
    list_orders = getattr(db, "list_orders_by_shop", None)
    if callable(list_orders):
        orders = list_orders(shop_id) or []
        paid_total = Decimal("0")
        for order in orders:
            if str(order.get("status") or "") in {"paid", "accepted", "out_for_delivery", "completed"}:
                paid_total += _parse_decimal_price(order.get("total_amount")) or Decimal("0")
        summary["total_orders"] = len(orders)
        summary["paid_revenue_etb"] = str(paid_total)
    return summary


def _format_insights_text(insights: dict[str, Any]) -> str:
    lines = [
        "Shop Insights",
        f"Active products: {insights['active_products']} (total: {insights['total_products']})",
        f"Sold out: {insights['sold_out_count']}",
        f"Low stock (<= {_LOW_STOCK_THRESHOLD}): {insights['low_stock_count']}",
    ]
    if insights["sold_out_names"]:
        lines.append("Sold out items: " + ", ".join(insights["sold_out_names"]))
    if insights["low_stock_items"]:
        low_labels = [f"{i['name']} ({i['stock_qty']})" for i in insights["low_stock_items"]]
        lines.append("Low stock items: " + ", ".join(low_labels))
    if "total_orders" in insights:
        lines.append(f"Orders: {insights['total_orders']} | Paid revenue: {_format_etb(insights['paid_revenue_etb'])} ETB")
    return "\n".join(lines)


def _stage_action(
    db: DynamoDBAdapter,
    *,
    shop_id: str,
    seller_telegram_id: int,
    action_type: str,
    payload: dict[str, Any],
) -> tuple[str, dict[str, Any]]:
    action_id = f"ops_{uuid.uuid4().hex[:12]}"
    record = PendingAction(
        action_id=action_id,
        shop_id=shop_id,
        actor_telegram_id=seller_telegram_id,
        actor_role="seller",
        action_type=action_type,  # type: ignore[arg-type]
        payload=payload,
        ttl=int(time.time()) + _PENDING_TTL_SECONDS,
    )
    db.put_pending_action(record.model_dump())
    keyboard = {
        "inline_keyboard": [
            [
                {"text": "Confirm", "callback_data": f"ops:ok:{action_id}"},
                {"text": "Cancel", "callback_data": f"ops:no:{action_id}"},
            ]
        ]
    }
    return action_id, keyboard


def _execute_tool(
    name: str,
    tool_input: dict[str, Any],
    *,
    shop_id: str,
    seller_telegram_id: int,
    db: DynamoDBAdapter,
) -> tuple[dict[str, Any], list[tuple[str, dict[str, Any]]]]:
    confirmations: list[tuple[str, dict[str, Any]]] = []

    if name == "list_products":
        items = db.list_products(shop_id, active_only=False)
        return (
            {
                "products": [
                    {
                        "product_id": str(p.get("product_id")),
                        "name": str(p.get("name") or ""),
                        "price": str(p.get("price") or "0"),
                        "stock_qty": _coerce_int(p.get("stock_qty")) or 0,
                        "unit": str(p.get("unit") or "piece"),
                        "is_active": bool(p.get("is_active", True)),
                    }
                    for p in items
                    if isinstance(p, dict)
                ]
            },
            confirmations,
        )

    if name == "get_shop_insights":
        return _compute_shop_insights(db, shop_id), confirmations

    if name == "stage_update_stock":
        product_id = str(tool_input.get("product_id") or "").strip()
        new_qty = _coerce_int(tool_input.get("new_stock_qty"))
        if not product_id or new_qty is None or new_qty < 0:
            return {"error": "Invalid product_id or new_stock_qty."}, confirmations
        product = db.get_product(shop_id, product_id)
        if not isinstance(product, dict):
            return {"error": f"Product {product_id} not found."}, confirmations
        old_qty = _coerce_int(product.get("stock_qty"))
        raw_revision = product.get("stock_revision")
        expected_revision = None if raw_revision is None else _coerce_int(raw_revision)
        if old_qty is None or old_qty < 0 or (
            raw_revision is not None and (expected_revision is None or expected_revision < 0)
        ):
            return {"error": "Product stock data is invalid; reload the product and retry."}, confirmations
        action_id, kb = _stage_action(
            db,
            shop_id=shop_id,
            seller_telegram_id=seller_telegram_id,
            action_type="update_stock",
            payload={
                "product_id": product_id,
                "new_stock_qty": new_qty,
                "expected_stock_revision": expected_revision,
                "expected_stock_qty": old_qty,
            },
        )
        summary = f"Confirm stock change for {product.get('name') or product_id}:\n{old_qty} -> {new_qty}"
        confirmations.append((summary, kb))
        return {"staged": True, "action_id": action_id}, confirmations

    if name == "stage_update_product":
        product_id = str(tool_input.get("product_id") or "").strip()
        product = db.get_product(shop_id, product_id) if product_id else None
        if not isinstance(product, dict):
            return {"error": f"Product {product_id} not found."}, confirmations
        changes: dict[str, Any] = {}
        for field in ("name", "description", "unit"):
            if tool_input.get(field) is not None:
                changes[field] = str(tool_input[field]).strip()
        if tool_input.get("price") is not None:
            dec_price = _parse_decimal_price(tool_input["price"])
            if dec_price is None:
                return {"error": "Invalid price."}, confirmations
            changes["price"] = str(dec_price)
        if isinstance(tool_input.get("is_active"), bool):
            changes["is_active"] = tool_input["is_active"]
        if not changes:
            return {"error": "No valid fields to update."}, confirmations
        action_id, kb = _stage_action(
            db,
            shop_id=shop_id,
            seller_telegram_id=seller_telegram_id,
            action_type="update_product",
            payload={"product_id": product_id, "changes": changes},
        )
        lines = [f"Confirm product update for {product.get('name') or product_id}:"]
        for key, val in changes.items():
            lines.append(f"- {key}: {val}")
        confirmations.append(("\n".join(lines), kb))
        return {"staged": True, "action_id": action_id}, confirmations

    if name == "stage_add_product":
        prod_name = str(tool_input.get("name") or "").strip()
        dec_price = _parse_decimal_price(tool_input.get("price"))
        stock_qty = _coerce_int(tool_input.get("stock_qty"))
        if stock_qty is None:
            stock_qty = 0
        if not prod_name or dec_price is None or stock_qty < 0:
            return {"error": "Invalid product name, price, or stock_qty."}, confirmations
        product_id = f"prod_{uuid.uuid4().hex[:10]}"
        new_product = {
            "shop_id": shop_id,
            "product_id": product_id,
            "name": prod_name[:80],
            "description": str(tool_input.get("description") or "").strip()[:1000],
            "price": str(dec_price),
            "stock_qty": stock_qty,
            "unit": str(tool_input.get("unit") or "piece").strip()[:32],
            "is_active": True,
        }
        action_id, kb = _stage_action(
            db,
            shop_id=shop_id,
            seller_telegram_id=seller_telegram_id,
            action_type="add_products",
            payload={"product": new_product},
        )
        summary = (
            f"Confirm adding new product:\n"
            f"- Name: {new_product['name']}\n"
            f"- Price: {_format_etb(dec_price)} ETB\n"
            f"- Stock: {stock_qty} {new_product['unit']}"
        )
        confirmations.append((summary, kb))
        return {"staged": True, "action_id": action_id, "product_id": product_id}, confirmations

    return {"error": f"Unknown tool: {name}"}, confirmations


async def _safe_answer(
    telegram: TelegramClient,
    callback_id: str,
    *,
    text: str | None = None,
    show_alert: bool = False,
) -> None:
    if not callback_id:
        return
    try:
        await telegram.answer_callback_query(callback_id, text=text, show_alert=show_alert)
    except TelegramAPIError as exc:
        logger.debug("answer_callback_query failed for ops: %s", exc)


async def _edit_or_send(
    telegram: TelegramClient,
    chat_id: int,
    message_id: int | None,
    text: str,
) -> None:
    if message_id is not None:
        try:
            await telegram.edit_message_text(chat_id, message_id, text)
            return
        except TelegramAPIError as exc:
            if "message is not modified" in str(exc).lower():
                return
    await telegram.send_message(chat_id, text)


async def run_seller_agent(
    shop_id: str,
    seller_telegram_id: int,
    message: dict[str, Any],
    *,
    db: DynamoDBAdapter,
    telegram: TelegramClient,
    settings: Settings | None = None,
    bedrock: Any | None = None,
    max_tool_iterations: int = 4,
) -> dict[str, Any]:
    """Handle natural-language stock/product edits and shop insights via PendingActions."""
    text = str(message.get("text") or "").strip()
    if not text:
        await telegram.send_message(
            seller_telegram_id,
            "Send a stock/product update request, /stock for quick buttons, or /testbuyer to preview your shop.",
        )
        return {"status": "ignored", "reason": "empty_text"}

    if bedrock is None:
        if _INSIGHT_RE.search(text):
            insights = _compute_shop_insights(db, shop_id)
            await telegram.send_message(seller_telegram_id, _format_insights_text(insights))
            return {"status": "ok", "mode": "deterministic_insights"}
        await telegram.send_message(
            seller_telegram_id,
            "AI seller assistant is temporarily unavailable. Use /stock to adjust inventory, "
            "forward product posts to add items, or send 'insights' for a stock summary.",
        )
        return {"status": "unavailable", "reason": "bedrock_not_configured"}

    messages: list[dict[str, Any]] = [{"role": "user", "content": [{"text": text}]}]
    staged_cards: list[tuple[str, dict[str, Any]]] = []
    final_reply = ""

    try:
        for _ in range(max_tool_iterations):
            response = bedrock.converse(
                messages=messages,
                system_prompts=[{"text": _SELLER_SYSTEM_PROMPT}],
                tool_config=_SELLER_TOOLS,
                max_tokens=700,
                temperature=0.1,
            )
            output_msg = ((response.get("output") or {}).get("message")) or {}
            content = output_msg.get("content") or []
            messages.append(output_msg)

            tool_uses = [block["toolUse"] for block in content if isinstance(block, dict) and "toolUse" in block]
            if not tool_uses:
                text_parts = [block["text"] for block in content if isinstance(block, dict) and "text" in block]
                final_reply = "\n".join(text_parts).strip()
                break

            tool_results: list[dict[str, Any]] = []
            for tu in tool_uses:
                tu_id = str(tu.get("toolUseId") or "")
                tu_name = str(tu.get("name") or "")
                tu_input = tu.get("input") if isinstance(tu.get("input"), dict) else {}
                result_obj, new_cards = _execute_tool(
                    tu_name,
                    tu_input,
                    shop_id=shop_id,
                    seller_telegram_id=seller_telegram_id,
                    db=db,
                )
                staged_cards.extend(new_cards)
                tool_results.append(
                    {
                        "toolResult": {
                            "toolUseId": tu_id,
                            "content": [{"json": result_obj}],
                        }
                    }
                )
            messages.append({"role": "user", "content": tool_results})
    except Exception as exc:
        logger.warning("Seller agent LLM call failed for shop=%s: %s", shop_id, exc)
        await telegram.send_message(
            seller_telegram_id,
            "AI seller assistant is temporarily unavailable. Use /stock for quick edits or send 'insights' for a stock summary.",
        )
        return {"status": "error", "reason": "llm_failed"}

    if final_reply:
        await telegram.send_message(seller_telegram_id, final_reply)
    for card_text, kb in staged_cards:
        await telegram.send_message(seller_telegram_id, card_text, reply_markup=kb)
    if not final_reply and not staged_cards:
        await telegram.send_message(
            seller_telegram_id,
            "I could not determine an action. Try /stock or tell me the exact product name and new stock/price.",
        )
    return {"status": "ok", "staged_count": len(staged_cards)}


run_seller_ops_agent = run_seller_agent


async def handle_seller_ops_callback(
    callback_query: dict[str, Any],
    *,
    db: DynamoDBAdapter,
    telegram: TelegramClient,
    vector_store: S3VectorAdapter | None = None,
    embed_fn: Callable[[str], list[float]] | None = None,
) -> None:
    """Handle ops:ok:<action_id> and ops:no:<action_id> PendingActions confirmations."""
    callback_id = str(callback_query.get("id") or "")
    data = str(callback_query.get("data") or "")
    sender_id = _coerce_int((callback_query.get("from") or {}).get("id"))
    message = callback_query.get("message") or {}
    chat_id = _coerce_int((message.get("chat") or {}).get("id")) or sender_id
    raw_msg_id = message.get("message_id")
    message_id = raw_msg_id if isinstance(raw_msg_id, int) and not isinstance(raw_msg_id, bool) else None

    parts = data.split(":", 2)
    if len(parts) != 3 or parts[1] not in ("ok", "no") or not parts[2]:
        await _safe_answer(telegram, callback_id, text="Invalid action.", show_alert=True)
        return
    decision, action_id = parts[1], parts[2]

    if sender_id is None or sender_id <= 0:
        await _safe_answer(telegram, callback_id, text="Invalid user.", show_alert=True)
        return

    # Resolve the action's original shop, then verify both ownership and current selection.
    pending = db.get_pending_action(action_id)
    if not isinstance(pending, dict):
        await _safe_answer(telegram, callback_id, text="This confirmation expired or was already handled.", show_alert=True)
        return
    shop_id = str(pending.get("shop_id") or "")
    shop = db.get_shop(shop_id) if shop_id else None
    selected_shop = resolve_selected_shop(db, sender_id)
    if (
        not shop_is_owned_by(shop, sender_id)
        or not isinstance(selected_shop, dict)
        or str(selected_shop.get("shop_id") or "") != shop_id
        or _coerce_int(pending.get("actor_telegram_id")) != sender_id
    ):
        await _safe_answer(telegram, callback_id, text="You cannot confirm this action.", show_alert=True)
        return

    claimed = db.pop_pending_action(action_id)
    if not isinstance(claimed, dict) or str(claimed.get("shop_id") or "") != shop_id:
        await _safe_answer(telegram, callback_id, text="This action was already handled.", show_alert=True)
        return

    if decision == "no":
        await _safe_answer(telegram, callback_id, text="Cancelled.")
        if chat_id is not None:
            await _edit_or_send(telegram, chat_id, message_id, "Cancelled — no changes saved.")
        return

    action_type = str(claimed.get("action_type") or "")
    payload = claimed.get("payload") if isinstance(claimed.get("payload"), dict) else {}

    if action_type == "update_stock":
        product_id = str(payload.get("product_id") or "").strip()
        new_qty = _coerce_int(payload.get("new_stock_qty"))
        expected_qty = _coerce_int(payload.get("expected_stock_qty"))
        raw_revision = payload.get("expected_stock_revision")
        expected_revision = None if raw_revision is None else _coerce_int(raw_revision)
        if (
            not product_id
            or new_qty is None
            or new_qty < 0
            or expected_qty is None
            or expected_qty < 0
            or ("expected_stock_revision" not in payload)
            or (raw_revision is not None and (expected_revision is None or expected_revision < 0))
        ):
            await _safe_answer(telegram, callback_id, text="Invalid stock payload.", show_alert=True)
            return
        try:
            updated = db.set_stock_qty(
                shop_id,
                product_id,
                new_qty,
                expected_stock_revision=expected_revision,
                expected_stock_qty=expected_qty,
            )
        except ProductStockConflictError:
            await _safe_answer(
                telegram,
                callback_id,
                text="Stock changed since this was staged. Please stage the update again.",
                show_alert=True,
            )
            return
        label = str((updated or {}).get("name") or product_id)
        await _safe_answer(telegram, callback_id, text=f"Stock set to {new_qty}.")
        if chat_id is not None:
            await _edit_or_send(telegram, chat_id, message_id, f"Saved — {label} stock is now {new_qty}.")
        return

    if action_type == "update_product":
        product_id = str(payload.get("product_id") or "").strip()
        changes = payload.get("changes") if isinstance(payload.get("changes"), dict) else {}
        existing = db.get_product(shop_id, product_id)
        if not isinstance(existing, dict):
            await _safe_answer(telegram, callback_id, text="Product no longer exists.", show_alert=True)
            return
        updates: dict[str, Any] = {}
        for key, val in changes.items():
            if key == "price":
                dec = _parse_decimal_price(val)
                if dec is not None:
                    updates["price"] = dec
            elif key in {"name", "description", "unit", "is_active"}:
                updates[key] = val
        if not updates:
            await _safe_answer(telegram, callback_id, text="No valid product fields to update.", show_alert=True)
            return
        try:
            updated_prod = db.update_product_fields(shop_id, product_id, updates)
        except ProductUpdateConflictError:
            await _safe_answer(
                telegram,
                callback_id,
                text="Product changed or was removed. Reload it and retry.",
                show_alert=True,
            )
            return

        _, vec_port = build_ports(db, vector_store=vector_store, embed_fn=embed_fn)
        prod_name = str(updated_prod.get("name") or product_id)
        prod_desc = str(updated_prod.get("description") or "")
        await vec_port.save_chunks(
            shop_id,
            [{"id": f"prod-{product_id}", "type": "product", "product_id": product_id, "text": f"{prod_name}\n{prod_desc}".strip()}],
        )
        await _safe_answer(telegram, callback_id, text="Product updated.")
        if chat_id is not None:
            await _edit_or_send(telegram, chat_id, message_id, f"Saved — updated {prod_name}.")
        return

    if action_type == "add_products":
        raw_product = payload.get("product")
        if not isinstance(raw_product, dict) or not raw_product.get("product_id"):
            await _safe_answer(telegram, callback_id, text="Invalid product payload.", show_alert=True)
            return
        new_prod = dict(raw_product)
        new_prod["shop_id"] = shop_id
        new_prod["price"] = _parse_decimal_price(new_prod.get("price")) or Decimal("0")
        new_prod["stock_qty"] = max(0, _coerce_int(new_prod.get("stock_qty")) or 0)
        new_prod["updated_at"] = _utc_now_iso()
        db.put_product(new_prod)

        pid = str(new_prod["product_id"])
        prod_name = str(new_prod.get("name") or pid)
        prod_desc = str(new_prod.get("description") or "")
        _, vec_port = build_ports(db, vector_store=vector_store, embed_fn=embed_fn)
        await vec_port.save_chunks(
            shop_id,
            [{"id": f"prod-{pid}", "type": "product", "product_id": pid, "text": f"{prod_name}\n{prod_desc}".strip()}],
        )
        await _safe_answer(telegram, callback_id, text="Product added.")
        if chat_id is not None:
            await _edit_or_send(telegram, chat_id, message_id, f"Saved — added {prod_name}.")
        return

    await _safe_answer(telegram, callback_id, text="Unsupported action type.", show_alert=True)
