"""Zero-token /stock quick-editor menu and inline callback handlers.


Callback prefix: stk:
"""

from __future__ import annotations

from typing import Any


async def show_stock_menu(shop_id: str, seller_telegram_id: int) -> None:
    """Display shop products with +1, +5, Set Number, and Sold Out (0) inline buttons."""
    raise NotImplementedError("TODO: implement show_stock_menu in modules/seller_ops/stock_menu.py")


async def handle_stock_callback(callback_query: dict[str, Any]) -> None:
    """Handle stk: inline stock adjustments deterministically without invoking an LLM."""
    raise NotImplementedError(
        "TODO: implement handle_stock_callback in modules/seller_ops/stock_menu.py"
    )
