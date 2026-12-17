"""Customer RAG search, live stock/price verification, and cart management tools.


"""

from __future__ import annotations

from typing import Any


def search_products(shop_id: str, query: str, top_k: int = 5) -> list[dict[str, Any]]:
    """Combine S3VectorAdapter semantic search with live DynamoDB price/stock lookups."""
    raise NotImplementedError("TODO: implement search_products in modules/customer_agent/tools.py")


def check_stock(shop_id: str, product_id: str) -> dict[str, Any]:
    """Retrieve live product price and stock availability strictly scoped by shop_id."""
    raise NotImplementedError("TODO: implement check_stock in modules/customer_agent/tools.py")


def add_to_cart(shop_id: str, buyer_telegram_id: int, product_id: str, qty: int) -> dict[str, Any]:
    """Add an item to the buyer's ConversationState cart."""
    raise NotImplementedError("TODO: implement add_to_cart in modules/customer_agent/tools.py")


def remove_from_cart(shop_id: str, buyer_telegram_id: int, product_id: str) -> dict[str, Any]:
    """Remove an item from the buyer's ConversationState cart."""
    raise NotImplementedError("TODO: implement remove_from_cart in modules/customer_agent/tools.py")


def view_cart(shop_id: str, buyer_telegram_id: int) -> dict[str, Any]:
    """Return the buyer's current cart items scoped by shop_id."""
    raise NotImplementedError("TODO: implement view_cart in modules/customer_agent/tools.py")
