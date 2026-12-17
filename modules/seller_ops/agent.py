"""Conversational Seller Operations Agent with staged PendingActions confirmations.


"""

from __future__ import annotations

from typing import Any


async def run_seller_ops_agent(
    shop_id: str,
    seller_telegram_id: int,
    message: dict[str, Any],
) -> None:
    """Handle natural-language stock/product edits and shop insights via PendingActions."""
    raise NotImplementedError("TODO: implement run_seller_ops_agent in modules/seller_ops/agent.py")
