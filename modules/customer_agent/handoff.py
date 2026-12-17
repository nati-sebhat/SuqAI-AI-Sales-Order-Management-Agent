"""Two-way human handoff relay between buyer and seller.


Callback prefix: cust:
"""

from __future__ import annotations

from typing import Any


async def handoff_to_human(shop_id: str, buyer_telegram_id: int, reason: str) -> None:
    """Summarize chat for seller, set ConversationState.mode='handoff', and notify both sides."""
    raise NotImplementedError("TODO: implement handoff_to_human in modules/customer_agent/handoff.py")


async def relay_handoff_message(
    shop_id: str,
    sender_telegram_id: int,
    message: dict[str, Any],
) -> None:
    """Relay messages two-way between buyer and seller while mode == 'handoff'."""
    raise NotImplementedError(
        "TODO: implement relay_handoff_message in modules/customer_agent/handoff.py"
    )


async def handle_customer_callback(callback_query: dict[str, Any]) -> None:
    """Handle cust: inline callbacks (including [ Resume Bot ])."""
    raise NotImplementedError(
        "TODO: implement handle_customer_callback in modules/customer_agent/handoff.py"
    )
