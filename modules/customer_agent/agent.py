"""Bilingual (English/Amharic) Customer Sales Agent Bedrock tool-calling loop.


"""

from __future__ import annotations

from typing import Any


async def run_customer_agent(
    shop_id: str,
    buyer_telegram_id: int,
    message: dict[str, Any],
    max_tool_iterations: int = 4,
) -> None:
    """Run Nova Lite customer sales conversation loop with bounded tool iterations."""
    raise NotImplementedError("TODO: implement run_customer_agent in modules/customer_agent/agent.py")
