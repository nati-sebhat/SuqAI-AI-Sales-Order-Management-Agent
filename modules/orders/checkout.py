"""Deterministic buyer quotation calculator, checkout collection, and atomic stock locking.


"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from app.models import CartItem


def calculate_quotation(items: list[CartItem], delivery_fee: Decimal = Decimal("0")) -> Decimal:
    """Compute exact ETB grand total using Decimal arithmetic only (never float)."""
    raise NotImplementedError("TODO: implement calculate_quotation in modules/orders/checkout.py")


async def confirm_order_and_reserve_stock(
    shop_id: str,
    buyer_telegram_id: int,
    checkout_payload: dict[str, Any],
) -> None:
    """Atomically reserve stock via DynamoDB conditional writes and create Order."""
    raise NotImplementedError(
        "TODO: implement confirm_order_and_reserve_stock in modules/orders/checkout.py"
    )
