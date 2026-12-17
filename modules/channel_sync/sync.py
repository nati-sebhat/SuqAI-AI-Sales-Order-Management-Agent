"""Live Telegram channel post ingestion and Ask/Order deep-link attachment.


"""

from __future__ import annotations

from typing import Any


async def handle_channel_post(post: dict[str, Any]) -> None:
    """Process a new or edited channel_post and stage product drafts for seller approval."""
    raise NotImplementedError("TODO: implement handle_channel_post in modules/channel_sync/sync.py")


async def attach_order_button(channel_id: int, message_id: int, shop_id: str, product_id: str) -> None:
    """Attach an inline [ Ask / Order ] deep-link button under an approved channel post."""
    raise NotImplementedError("TODO: implement attach_order_button in modules/channel_sync/sync.py")
