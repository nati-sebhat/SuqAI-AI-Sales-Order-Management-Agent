"""Customer RAG search, live stock/price verification, policy lookup, and cart tools."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

from adapters.bedrock import BedrockAdapter
from adapters.dynamodb import DynamoDBAdapter
from adapters.s3_vectors import S3VectorAdapter
from app.config import get_settings
from app.models import CartItem

logger = logging.getLogger(__name__)

_CART_UPDATE_RETRIES = 3


def _get_db(db: DynamoDBAdapter | None = None) -> DynamoDBAdapter:
    if db is not None:
        return db
    settings = get_settings()
    return DynamoDBAdapter(
        region_name=settings.aws_region,
        table_prefix=settings.dynamodb_table_prefix,
    )


def _get_bedrock(bedrock: BedrockAdapter | None = None) -> BedrockAdapter:
    if bedrock is not None:
        return bedrock
    settings = get_settings()
    return BedrockAdapter(
        region_name=settings.aws_region,
        chat_model_id=settings.bedrock_chat_model_id,
        embed_model_id=settings.bedrock_embed_model_id,
        embed_dimensions=settings.bedrock_embed_dimensions,
    )


def _get_vector_store(vector_store: S3VectorAdapter | None = None) -> S3VectorAdapter:
    if vector_store is not None:
        return vector_store
    settings = get_settings()
    return S3VectorAdapter(
        bucket_name=settings.s3_bucket_name,
        cache_dir=settings.vector_cache_dir,
        region_name=settings.aws_region,
    )


def _cart_ttl_epoch(days: int = 7) -> int:
    return int((datetime.now(timezone.utc) + timedelta(days=days)).timestamp())


def _is_valid_telegram_id(telegram_id: Any) -> bool:
    return isinstance(telegram_id, int) and not isinstance(telegram_id, bool) and telegram_id > 0


def _is_valid_qty(qty: Any) -> bool:
    return isinstance(qty, int) and not isinstance(qty, bool) and qty > 0


def _to_decimal_price(value: Any) -> Decimal | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        price = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return None
    if price < Decimal("0"):
        return None
    return price


def _compute_cart_summary(raw_cart: list[dict[str, Any]]) -> dict[str, Any]:
    """Build a deterministic cart summary using app.models.CartItem (Decimal only)."""
    total_items = 0
    subtotal = Decimal("0")
    normalized_items: list[dict[str, Any]] = []

    for raw_item in raw_cart:
        cart_item = CartItem(
            product_id=str(raw_item["product_id"]),
            name=str(raw_item["name"]),
            qty=int(raw_item["qty"]),
            unit_price=raw_item["unit_price"],
        )
        line_subtotal = cart_item.line_subtotal
        total_items += cart_item.qty
        subtotal += line_subtotal
        normalized_items.append(
            {
                "product_id": cart_item.product_id,
                "name": cart_item.name,
                "qty": cart_item.qty,
                "unit_price": str(cart_item.unit_price),
                "line_subtotal": str(line_subtotal),
            }
        )

    return {
        "items": normalized_items,
        "total_items": total_items,
        "subtotal_etb": str(subtotal),
    }


def search_products(
    shop_id: str,
    query: str,
    top_k: int = 5,
    in_stock_only: bool = False,
    *,
    db: DynamoDBAdapter | None = None,
    vector_store: S3VectorAdapter | None = None,
    bedrock: BedrockAdapter | None = None,
) -> list[dict[str, Any]]:
    """Combine S3VectorAdapter semantic search with live DynamoDB price/stock lookups."""
    if not isinstance(shop_id, str) or not shop_id.strip():
        return []
    if not isinstance(query, str) or not query.strip():
        return []
    if not isinstance(top_k, int) or isinstance(top_k, bool) or top_k <= 0:
        return []
    if not isinstance(in_stock_only, bool):
        in_stock_only = False

    clean_shop_id = shop_id.strip()
    clean_query = query.strip()

    try:
        db_adapter = _get_db(db)
        bedrock_adapter = _get_bedrock(bedrock)
        s3_adapter = _get_vector_store(vector_store)

        shop = db_adapter.get_shop(clean_shop_id)
        shop_updated_at = str(shop["updated_at"]) if shop and shop.get("updated_at") else None

        query_embedding = bedrock_adapter.embed_text(clean_query)
        chunks = s3_adapter.search(
            shop_id=clean_shop_id,
            query_embedding=query_embedding,
            top_k=top_k,
            shop_updated_at=shop_updated_at,
        )
    except Exception:
        logger.exception("search_products failed for shop_id=%s", clean_shop_id)
        return []

    results: list[dict[str, Any]] = []
    seen_product_ids: set[str] = set()

    for chunk in chunks:
        product_id = chunk.get("product_id")
        if product_id:
            if product_id in seen_product_ids:
                continue
            seen_product_ids.add(product_id)

            try:
                product = db_adapter.get_product(clean_shop_id, product_id)
            except Exception:
                logger.exception(
                    "get_product failed in search_products for shop_id=%s product_id=%s",
                    clean_shop_id,
                    product_id,
                )
                continue

            if not product or not product.get("is_active", True):
                continue

            price = _to_decimal_price(product.get("price"))
            if price is None:
                continue

            try:
                stock_qty = max(0, int(product.get("stock_qty", 0)))
            except (TypeError, ValueError):
                stock_qty = 0
            if in_stock_only and stock_qty <= 0:
                continue
            results.append(
                {
                    "type": "product",
                    "product_id": str(product["product_id"]),
                    "name": str(product["name"]),
                    "description": str(product.get("description", "")),
                    "price": str(price),
                    "stock_qty": stock_qty,
                    "in_stock": stock_qty > 0,
                    "unit": str(product.get("unit", "piece")),
                    "photo_file_id": product.get("photo_file_id"),
                    "score": chunk.get("score"),
                }
            )
        else:
            if in_stock_only:
                continue
            chunk_text = str(chunk.get("text", "")).strip()
            if chunk_text:
                results.append(
                    {
                        "type": "policy",
                        "text": chunk_text,
                        "section": str(chunk.get("section", "policy")),
                        "score": chunk.get("score"),
                    }
                )

    return results


def check_stock(
    shop_id: str,
    product_id: str,
    *,
    db: DynamoDBAdapter | None = None,
) -> dict[str, Any]:
    """Retrieve live product price and stock availability strictly scoped by shop_id."""
    if not isinstance(shop_id, str) or not shop_id.strip():
        return {"ok": False, "found": False, "in_stock": False, "stock_qty": 0, "error": "Invalid shop_id."}
    if not isinstance(product_id, str) or not product_id.strip():
        return {"ok": False, "found": False, "in_stock": False, "stock_qty": 0, "error": "Invalid product_id."}

    clean_shop_id = shop_id.strip()
    clean_product_id = product_id.strip()

    try:
        db_adapter = _get_db(db)
        product = db_adapter.get_product(clean_shop_id, clean_product_id)
    except Exception:
        logger.exception(
            "check_stock failed for shop_id=%s product_id=%s",
            clean_shop_id,
            clean_product_id,
        )
        return {
            "ok": False,
            "found": False,
            "product_id": clean_product_id,
            "in_stock": False,
            "stock_qty": 0,
            "error": "Unable to check stock right now.",
        }

    if not product or not product.get("is_active", True):
        return {
            "ok": True,
            "found": False,
            "product_id": clean_product_id,
            "in_stock": False,
            "stock_qty": 0,
        }

    price = _to_decimal_price(product.get("price"))
    if price is None:
        return {
            "ok": False,
            "found": True,
            "product_id": clean_product_id,
            "in_stock": False,
            "stock_qty": 0,
            "error": "Product price is unavailable.",
        }

    stock_qty = max(0, int(product.get("stock_qty", 0)))
    return {
        "ok": True,
        "found": True,
        "product_id": str(product["product_id"]),
        "name": str(product["name"]),
        "price": str(price),
        "stock_qty": stock_qty,
        "in_stock": stock_qty > 0,
        "unit": str(product.get("unit", "piece")),
    }


def add_to_cart(
    shop_id: str,
    buyer_telegram_id: int,
    product_id: str,
    qty: int,
    *,
    db: DynamoDBAdapter | None = None,
) -> dict[str, Any]:
    """Add an item to the buyer's ConversationState cart using live DynamoDB pricing."""
    if not isinstance(shop_id, str) or not shop_id.strip():
        return {"ok": False, "error": "Invalid shop_id."}
    if not _is_valid_telegram_id(buyer_telegram_id):
        return {"ok": False, "error": "Invalid buyer_telegram_id."}
    if not isinstance(product_id, str) or not product_id.strip():
        return {"ok": False, "error": "Invalid product_id."}
    if not _is_valid_qty(qty):
        return {"ok": False, "error": "Quantity must be a positive integer."}

    clean_shop_id = shop_id.strip()
    clean_product_id = product_id.strip()

    try:
        db_adapter = _get_db(db)
        product = db_adapter.get_product(clean_shop_id, clean_product_id)
    except Exception:
        logger.exception(
            "add_to_cart get_product failed for shop_id=%s product_id=%s",
            clean_shop_id,
            clean_product_id,
        )
        return {"ok": False, "error": "Unable to access product catalog right now."}

    if not product or not product.get("is_active", True):
        return {"ok": False, "error": "Product not found or unavailable."}

    unit_price = _to_decimal_price(product.get("price"))
    if unit_price is None:
        return {"ok": False, "error": "Product price is invalid or unavailable."}

    available = max(0, int(product.get("stock_qty", 0)))
    if available <= 0:
        return {"ok": False, "error": f"{product['name']} is currently out of stock."}

    for _ in range(_CART_UPDATE_RETRIES):
        try:
            state = db_adapter.get_conversation_state(clean_shop_id, buyer_telegram_id) or {
                "shop_id": clean_shop_id,
                "buyer_telegram_id": buyer_telegram_id,
                "mode": "bot",
                "cart": [],
                "history": [],
            }
        except Exception:
            logger.exception(
                "add_to_cart get_conversation_state failed for shop_id=%s buyer=%s",
                clean_shop_id,
                buyer_telegram_id,
            )
            return {"ok": False, "error": "Unable to load your cart right now."}

        cart: list[dict[str, Any]] = [dict(item) for item in state.get("cart", [])]
        existing = next((item for item in cart if item.get("product_id") == clean_product_id), None)
        new_qty = (int(existing["qty"]) if existing else 0) + qty

        if new_qty > available:
            return {
                "ok": False,
                "error": f"Only {available} unit(s) of {product['name']} available in stock.",
                "available_stock": available,
            }

        validated_item = CartItem(
            product_id=clean_product_id,
            name=str(product["name"]),
            qty=new_qty,
            unit_price=unit_price,
        ).model_dump(mode="python")

        if existing is not None:
            existing.update(validated_item)
        else:
            cart.append(validated_item)

        state["shop_id"] = clean_shop_id
        state["buyer_telegram_id"] = buyer_telegram_id
        state["cart"] = cart
        state["ttl"] = _cart_ttl_epoch()

        try:
            if db_adapter.put_conversation_state_if_unchanged(state):
                return {"ok": True, "cart": _compute_cart_summary(cart)}
        except Exception:
            logger.exception(
                "add_to_cart conditional state write failed for shop_id=%s buyer=%s",
                clean_shop_id,
                buyer_telegram_id,
            )
            return {"ok": False, "error": "Unable to save your cart right now."}

    return {
        "ok": False,
        "error": "Your cart changed while you were updating it. Please try again.",
    }


def set_cart_quantity(
    shop_id: str,
    buyer_telegram_id: int,
    product_id: str,
    qty: int,
    *,
    db: DynamoDBAdapter | None = None,
) -> dict[str, Any]:
    """Set an existing cart item's exact quantity using live product data."""
    if not isinstance(shop_id, str) or not shop_id.strip():
        return {"ok": False, "error": "Invalid shop_id."}
    if not _is_valid_telegram_id(buyer_telegram_id):
        return {"ok": False, "error": "Invalid buyer_telegram_id."}
    if not isinstance(product_id, str) or not product_id.strip():
        return {"ok": False, "error": "Invalid product_id."}
    if not _is_valid_qty(qty):
        return {"ok": False, "error": "Quantity must be a positive integer."}

    clean_shop_id = shop_id.strip()
    clean_product_id = product_id.strip()

    try:
        db_adapter = _get_db(db)
        product = db_adapter.get_product(clean_shop_id, clean_product_id)
    except Exception:
        logger.exception(
            "set_cart_quantity get_product failed for shop_id=%s product_id=%s",
            clean_shop_id,
            clean_product_id,
        )
        return {"ok": False, "error": "Unable to access product catalog right now."}

    if not product or not product.get("is_active", True):
        return {"ok": False, "error": "Product not found or unavailable."}

    unit_price = _to_decimal_price(product.get("price"))
    if unit_price is None:
        return {"ok": False, "error": "Product price is invalid or unavailable."}

    try:
        available = max(0, int(product.get("stock_qty", 0)))
    except (TypeError, ValueError):
        available = 0
    if qty > available:
        return {
            "ok": False,
            "error": f"Only {available} unit(s) of {product['name']} available in stock.",
            "available_stock": available,
        }

    for _ in range(_CART_UPDATE_RETRIES):
        try:
            state = db_adapter.get_conversation_state(clean_shop_id, buyer_telegram_id)
        except Exception:
            logger.exception(
                "set_cart_quantity get_conversation_state failed for shop_id=%s buyer=%s",
                clean_shop_id,
                buyer_telegram_id,
            )
            return {"ok": False, "error": "Unable to load your cart right now."}

        if not isinstance(state, dict):
            return {"ok": False, "error": "Product is not in your cart."}

        cart: list[dict[str, Any]] = [dict(item) for item in state.get("cart", [])]
        existing = next((item for item in cart if item.get("product_id") == clean_product_id), None)
        if existing is None:
            return {"ok": False, "error": "Product is not in your cart."}

        existing.update(
            CartItem(
                product_id=clean_product_id,
                name=str(product["name"]),
                qty=qty,
                unit_price=unit_price,
            ).model_dump(mode="python")
        )
        state["shop_id"] = clean_shop_id
        state["buyer_telegram_id"] = buyer_telegram_id
        state["cart"] = cart
        state["ttl"] = _cart_ttl_epoch()

        try:
            if db_adapter.put_conversation_state_if_unchanged(state):
                return {"ok": True, "cart": _compute_cart_summary(cart)}
        except Exception:
            logger.exception(
                "set_cart_quantity conditional state write failed for shop_id=%s buyer=%s",
                clean_shop_id,
                buyer_telegram_id,
            )
            return {"ok": False, "error": "Unable to update your cart right now."}

    return {
        "ok": False,
        "error": "Your cart changed while you were updating it. Please try again.",
    }


def remove_from_cart(
    shop_id: str,
    buyer_telegram_id: int,
    product_id: str,
    *,
    db: DynamoDBAdapter | None = None,
) -> dict[str, Any]:
    """Remove an item from the buyer's ConversationState cart."""
    if not isinstance(shop_id, str) or not shop_id.strip():
        return {"ok": False, "error": "Invalid shop_id."}
    if not _is_valid_telegram_id(buyer_telegram_id):
        return {"ok": False, "error": "Invalid buyer_telegram_id."}
    if not isinstance(product_id, str) or not product_id.strip():
        return {"ok": False, "error": "Invalid product_id."}

    clean_shop_id = shop_id.strip()
    clean_product_id = product_id.strip()

    try:
        db_adapter = _get_db(db)
    except Exception:
        logger.exception("remove_from_cart failed to initialize database adapter")
        return {"ok": False, "error": "Unable to load your cart right now."}

    for _ in range(_CART_UPDATE_RETRIES):
        try:
            state = db_adapter.get_conversation_state(clean_shop_id, buyer_telegram_id)
        except Exception:
            logger.exception(
                "remove_from_cart get_conversation_state failed for shop_id=%s buyer=%s",
                clean_shop_id,
                buyer_telegram_id,
            )
            return {"ok": False, "error": "Unable to load your cart right now."}

        if not state:
            return {"ok": True, "removed": False, "cart": _compute_cart_summary([])}

        cart = [dict(item) for item in state.get("cart", [])]
        new_cart = [item for item in cart if item.get("product_id") != clean_product_id]
        if len(new_cart) == len(cart):
            return {"ok": True, "removed": False, "cart": _compute_cart_summary(new_cart)}

        state["cart"] = new_cart
        state["ttl"] = _cart_ttl_epoch()
        try:
            if db_adapter.put_conversation_state_if_unchanged(state):
                return {"ok": True, "removed": True, "cart": _compute_cart_summary(new_cart)}
        except Exception:
            logger.exception(
                "remove_from_cart conditional state write failed for shop_id=%s buyer=%s",
                clean_shop_id,
                buyer_telegram_id,
            )
            return {"ok": False, "error": "Unable to update your cart right now."}

    return {
        "ok": False,
        "error": "Your cart changed while you were updating it. Please try again.",
    }


def view_cart(
    shop_id: str,
    buyer_telegram_id: int,
    *,
    db: DynamoDBAdapter | None = None,
) -> dict[str, Any]:
    """Return the buyer's current cart items scoped by shop_id."""
    if not isinstance(shop_id, str) or not shop_id.strip():
        return {"ok": False, "error": "Invalid shop_id."}
    if not _is_valid_telegram_id(buyer_telegram_id):
        return {"ok": False, "error": "Invalid buyer_telegram_id."}

    clean_shop_id = shop_id.strip()

    try:
        db_adapter = _get_db(db)
        state = db_adapter.get_conversation_state(clean_shop_id, buyer_telegram_id)
    except Exception:
        logger.exception(
            "view_cart failed for shop_id=%s buyer=%s",
            clean_shop_id,
            buyer_telegram_id,
        )
        return {"ok": False, "error": "Unable to load your cart right now."}

    cart = list(state.get("cart", [])) if state else []
    return {"ok": True, "shop_id": clean_shop_id, "cart": _compute_cart_summary(cart)}


def get_shop_policies(
    shop_id: str,
    query: str = "",
    top_k: int = 3,
    *,
    db: DynamoDBAdapter | None = None,
    vector_store: S3VectorAdapter | None = None,
    bedrock: BedrockAdapter | None = None,
) -> dict[str, Any]:
    """Retrieve delivery, return, and warranty policies from Shop metadata and S3 policy chunks."""
    if not isinstance(shop_id, str) or not shop_id.strip():
        return {"ok": False, "found": False, "error": "Invalid shop_id."}

    clean_shop_id = shop_id.strip()

    try:
        db_adapter = _get_db(db)
        shop = db_adapter.get_shop(clean_shop_id)
    except Exception:
        logger.exception("get_shop_policies failed for shop_id=%s", clean_shop_id)
        return {"ok": False, "found": False, "error": "Unable to load shop policies right now."}

    if not shop:
        return {"ok": False, "found": False, "error": "Shop not found."}

    matched_chunks: list[dict[str, Any]] = []
    if isinstance(query, str) and query.strip() and isinstance(top_k, int) and top_k > 0:
        try:
            bedrock_adapter = _get_bedrock(bedrock)
            s3_adapter = _get_vector_store(vector_store)
            shop_updated_at = str(shop["updated_at"]) if shop.get("updated_at") else None
            query_embedding = bedrock_adapter.embed_text(query.strip())
            chunks = s3_adapter.search(
                shop_id=clean_shop_id,
                query_embedding=query_embedding,
                top_k=top_k,
                shop_updated_at=shop_updated_at,
            )
            matched_chunks = [
                {
                    "section": str(chunk.get("section", "policy")),
                    "text": str(chunk.get("text", "")).strip(),
                    "score": chunk.get("score"),
                }
                for chunk in chunks
                if not chunk.get("product_id") and str(chunk.get("text", "")).strip()
            ]
        except Exception:
            logger.exception("Policy vector search failed for shop_id=%s", clean_shop_id)

    return {
        "ok": True,
        "found": True,
        "shop_id": clean_shop_id,
        "shop_name": str(shop.get("shop_name", "")),
        "delivery_rules": str(shop.get("delivery_rules", "")),
        "return_policy": str(shop.get("return_policy", "")),
        "warranty_policy": str(shop.get("warranty_policy", "")),
        "matched_policy_chunks": matched_chunks,
    }
