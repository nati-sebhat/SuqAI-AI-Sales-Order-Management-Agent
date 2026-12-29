"""Automated tests for strict multi-tenant shop_id isolation across Shop A and Shop B."""

from __future__ import annotations

import asyncio
from decimal import Decimal
from typing import Any

from modules.customer_agent.tools import (
    add_to_cart,
    check_stock,
    remove_from_cart,
    view_cart,
)
from modules.seller_ops.stock_menu import handle_stock_callback


class FakeDB:
    def __init__(self) -> None:
        self.shops: dict[str, dict[str, Any]] = {}
        self.products: dict[tuple[str, str], dict[str, Any]] = {}
        self.states: dict[tuple[str, int], dict[str, Any]] = {}
        self.orders: dict[tuple[str, str], dict[str, Any]] = {}
        self._state_revision = 0

    def get_shop(self, shop_id: str) -> dict[str, Any] | None:
        row = self.shops.get(shop_id)
        return dict(row) if row else None

    def get_shop_by_owner(self, owner_telegram_id: int) -> dict[str, Any] | None:
        for row in self.shops.values():
            if row.get("owner_telegram_id") == owner_telegram_id:
                return dict(row)
        return None

    def list_shops_by_owner(self, owner_telegram_id: int) -> list[dict[str, Any]]:
        return [
            dict(row)
            for row in self.shops.values()
            if row.get("owner_telegram_id") == owner_telegram_id
        ]

    def get_product(self, shop_id: str, product_id: str) -> dict[str, Any] | None:
        row = self.products.get((shop_id, product_id))
        return dict(row) if row else None

    def list_products(self, shop_id: str, active_only: bool = True) -> list[dict[str, Any]]:
        return [
            dict(p)
            for (sid, _), p in self.products.items()
            if sid == shop_id and (not active_only or p.get("is_active", True))
        ]

    def put_product(self, product_data: dict[str, Any]) -> None:
        self.products[(product_data["shop_id"], product_data["product_id"])] = dict(product_data)

    def get_conversation_state(self, shop_id: str, buyer_telegram_id: int) -> dict[str, Any] | None:
        row = self.states.get((shop_id, int(buyer_telegram_id)))
        return dict(row) if row else None

    def put_conversation_state(self, state_data: dict[str, Any]) -> None:
        key = (state_data["shop_id"], int(state_data["buyer_telegram_id"]))
        self._state_revision += 1
        saved = dict(state_data)
        saved["state_revision"] = str(self._state_revision)
        self.states[key] = saved

    def put_conversation_state_if_unchanged(self, state_data: dict[str, Any]) -> bool:
        key = (state_data["shop_id"], int(state_data["buyer_telegram_id"]))
        current = self.states.get(key)
        if current is None:
            if state_data.get("state_revision") is not None:
                return False
        elif current.get("state_revision") != state_data.get("state_revision"):
            return False
        self.put_conversation_state(state_data)
        return True

    def get_order(self, shop_id: str, order_id: str) -> dict[str, Any] | None:
        row = self.orders.get((shop_id, order_id))
        return dict(row) if row else None


class FakeTelegram:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.edited: list[dict[str, Any]] = []
        self.answered: list[dict[str, Any]] = []

    async def send_message(self, chat_id: int, text: str, reply_markup: dict[str, Any] | None = None) -> dict[str, Any]:
        self.sent.append({"chat_id": chat_id, "text": text, "reply_markup": reply_markup})
        return {"message_id": len(self.sent)}

    async def edit_message_text(
        self, chat_id: int, message_id: int, text: str, reply_markup: dict[str, Any] | None = None
    ) -> None:
        self.edited.append({"chat_id": chat_id, "message_id": message_id, "text": text})

    async def answer_callback_query(
        self, callback_query_id: str, text: str | None = None, show_alert: bool = False
    ) -> None:
        self.answered.append({"id": callback_query_id, "text": text, "show_alert": show_alert})


def test_shop_isolation_products_and_carts() -> None:
    db = FakeDB()
    tg = FakeTelegram()
    buyer_id = 777

    db.shops["shopA"] = {"shop_id": "shopA", "owner_telegram_id": 100, "currency": "ETB"}
    db.shops["shopB"] = {"shop_id": "shopB", "owner_telegram_id": 200, "currency": "ETB"}
    db.put_product(
        {
            "shop_id": "shopA",
            "product_id": "p_a",
            "name": "Alpha Shoe",
            "price": Decimal("2100"),
            "stock_qty": 4,
            "is_active": True,
        }
    )
    db.put_product(
        {
            "shop_id": "shopB",
            "product_id": "p_b",
            "name": "Secret Bag",
            "price": Decimal("1800"),
            "stock_qty": 5,
            "is_active": True,
        }
    )
    db.orders[("shopB", "ord_b1")] = {"shop_id": "shopB", "order_id": "ord_b1", "buyer_telegram_id": buyer_id}

    # 1. Shop A cannot read Shop B's product stock or add it to Shop A's cart
    stock_res = check_stock("shopA", "p_b", db=db)
    assert "Secret Bag" not in str(stock_res)
    assert not (isinstance(stock_res, dict) and (stock_res.get("found") is True or stock_res.get("stock_qty") == 5))

    add_to_cart("shopA", buyer_id, "p_b", 1, db=db)
    assert not (db.get_conversation_state("shopA", buyer_id) or {}).get("cart")
    assert db.get_product("shopB", "p_b")["stock_qty"] == 5

    # 2. Carts for the same buyer_telegram_id are strictly partitioned by shop_id
    add_to_cart("shopA", buyer_id, "p_a", 2, db=db)
    assert len((db.get_conversation_state("shopA", buyer_id) or {}).get("cart") or []) == 1
    assert not (db.get_conversation_state("shopB", buyer_id) or {}).get("cart")

    cart_b = view_cart("shopB", buyer_id, db=db)
    assert "Alpha Shoe" not in str(cart_b)

    remove_from_cart("shopB", buyer_id, "p_a", db=db)
    assert len((db.get_conversation_state("shopA", buyer_id) or {}).get("cart") or []) == 1

    # 3. Orders and seller callbacks stay isolated per shop_id
    assert db.get_order("shopA", "ord_b1") is None

    asyncio.run(
        handle_stock_callback(
            {
                "id": "cb_cross",
                "from": {"id": 100},
                "data": "stk:zero:p_b",
                "message": {"chat": {"id": 100}, "message_id": 1},
            },
            db=db,
            telegram=tg,
        )
    )
    assert db.get_product("shopB", "p_b")["stock_qty"] == 5
    assert tg.answered[-1]["show_alert"] is True
