"""Hybrid payment verification (duplicate blocking, optional auto-verify, seller fallback).


Callback prefix: pay:
"""

from __future__ import annotations

from typing import Any

from app.models import Order, ReceiptExtraction


async def verify_and_route_payment(order: Order, extraction: ReceiptExtraction) -> None:
    """Validate reference uniqueness, amount, and receiver; auto-verify or forward to seller."""
    raise NotImplementedError(
        "TODO: implement verify_and_route_payment in modules/payments/verifier.py"
    )


async def handle_payment_callback(callback_query: dict[str, Any]) -> None:
    """Handle pay: inline button taps ([ Approve Payment ] / [ Reject Payment ])."""
    raise NotImplementedError(
        "TODO: implement handle_payment_callback in modules/payments/verifier.py"
    )
