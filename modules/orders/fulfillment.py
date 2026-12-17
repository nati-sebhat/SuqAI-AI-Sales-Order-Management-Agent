"""Seller order fulfillment controls, buyer status notifications, and /orders tracking.


Callback prefix: ord:
"""

from __future__ import annotations

from typing import Any


async def handle_order_callback(callback_query: dict[str, Any]) -> None:
    """Handle ord: fulfillment buttons (Accept, Out for Delivery, Completed, Cancel)."""
    raise NotImplementedError(
        "TODO: implement handle_order_callback in modules/orders/fulfillment.py"
    )


async def handle_buyer_orders_command(shop_id: str, buyer_telegram_id: int) -> None:
    """Show active and completed orders for a buyer in the current shop."""
    raise NotImplementedError(
        "TODO: implement handle_buyer_orders_command in modules/orders/fulfillment.py"
    )
