"""Seller mobile /start registration wizard, channel admin check, and deep-link builder.


Callback prefix: onb:
"""

from __future__ import annotations

from typing import Any


async def handle_onboarding_message(seller_telegram_id: int, message: dict[str, Any]) -> None:
    """Advance resumable seller registration state machine."""
    raise NotImplementedError(
        "TODO: implement handle_onboarding_message in modules/seller_onboarding/setup_flow.py"
    )


async def handle_onboarding_callback(callback_query: dict[str, Any]) -> None:
    """Handle onb: inline wizard actions."""
    raise NotImplementedError(
        "TODO: implement handle_onboarding_callback in modules/seller_onboarding/setup_flow.py"
    )
