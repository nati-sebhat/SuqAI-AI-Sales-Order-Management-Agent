"""Helpers for selecting and verifying a seller's shop context."""

from __future__ import annotations

from typing import Any

_SESSION_SHOP_ID = "SYS#SESSION"
_SELECTED_SHOP_FIELD = "selected_seller_shop_id"


def list_owned_shops(db: Any, owner_telegram_id: int) -> list[dict[str, Any]]:
    shops = db.list_shops_by_owner(owner_telegram_id)
    if not isinstance(shops, list):
        return []
    return [
        shop
        for shop in shops
        if (
            isinstance(shop, dict)
            and isinstance(shop.get("shop_id"), str)
            and shop["shop_id"]
            and shop_is_owned_by(shop, owner_telegram_id)
        )
    ]


def shop_is_owned_by(shop: Any, owner_telegram_id: int) -> bool:
    if not isinstance(shop, dict):
        return False
    raw_owner_id = shop.get("owner_telegram_id")
    if isinstance(raw_owner_id, bool):
        return False
    try:
        return int(raw_owner_id) == owner_telegram_id
    except (TypeError, ValueError):
        return False


def resolve_selected_shop(
    db: Any,
    owner_telegram_id: int,
    *,
    session: dict[str, Any] | None = None,
    owned_shops: list[dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """Resolve the persisted selection, or the sole owned shop, and recheck ownership."""
    current_session = session
    if current_session is None:
        current_session = db.get_conversation_state(_SESSION_SHOP_ID, owner_telegram_id)
    selected_shop_id = (
        current_session.get(_SELECTED_SHOP_FIELD)
        if isinstance(current_session, dict)
        else None
    )
    if isinstance(selected_shop_id, str) and selected_shop_id.strip():
        shop = db.get_shop(selected_shop_id.strip())
        if shop_is_owned_by(shop, owner_telegram_id):
            return shop

    shops = owned_shops if owned_shops is not None else list_owned_shops(db, owner_telegram_id)
    if len(shops) != 1:
        return None
    shop = db.get_shop(str(shops[0]["shop_id"]))
    return shop if shop_is_owned_by(shop, owner_telegram_id) else None
