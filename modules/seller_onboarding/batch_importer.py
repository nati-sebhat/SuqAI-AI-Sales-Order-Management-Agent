"""Batch catalog importer for forwarded channel posts and Telegram Desktop result.json.


Callback prefix: ing:
"""

from __future__ import annotations

from typing import Any


async def handle_forwarded_batch(
    shop_id: str,
    seller_telegram_id: int,
    messages: list[dict[str, Any]],
) -> None:
    """Extract candidate products from forwarded posts and stage Save All / Edit / Cancel preview."""
    raise NotImplementedError(
        "TODO: implement handle_forwarded_batch in modules/seller_onboarding/batch_importer.py"
    )


async def handle_result_json_upload(
    shop_id: str,
    seller_telegram_id: int,
    document: dict[str, Any],
) -> None:
    """Parse Telegram Desktop result.json (reject HTML or >2MB, deduplicate, stage drafts)."""
    raise NotImplementedError(
        "TODO: implement handle_result_json_upload in modules/seller_onboarding/batch_importer.py"
    )


async def handle_import_callback(callback_query: dict[str, Any]) -> None:
    """Handle ing: batch draft confirmation callbacks ([ Save All ], [ Edit ], [ Cancel ])."""
    raise NotImplementedError(
        "TODO: implement handle_import_callback in modules/seller_onboarding/batch_importer.py"
    )
