from __future__ import annotations

import asyncio
from decimal import Decimal
from typing import Any

from modules.seller_ops.agent import handle_seller_ops_callback, run_seller_agent


class FakeDB:
    def __init__(self) -> None:
        self.shops: dict[str, dict[str, Any]] = {}
        self.products: dict[tuple[str, str], dict[str, Any]] = {}
        self.pending: dict[str, dict[str, Any]] = {}

    def get_shop(self, shop_id: str) -> dict[str, Any] | None:
        row = self.shops.get(shop_id)
        return dict(row) if row else None

    def get_shop_by_owner(self, owner_telegram_id: int) -> dict[str, Any] | None:
        for row in self.shops.values():
            if row.get("owner_telegram_id") == owner_telegram_id:
                return dict(row)
        return None

    def list_products(self, shop_id: str, active_only: bool = True) -> list[dict[str, Any]]:
        return [
            dict(p) for (sid, _), p in self.products.items()
            if sid == shop_id and (not active_only or p.get("is_active", True))
        ]

    def get_product(self, shop_id: str, product_id: str) -> dict[str, Any] | None:
        row = self.products.get((shop_id, product_id))
        return dict(row) if row else None

    def put_product(self, product_data: dict[str, Any]) -> None:
        self.products[(product_data["shop_id"], product_data["product_id"])] = dict(product_data)

    def set_stock_qty(self, shop_id: str, product_id: str, qty: int) -> dict[str, Any]:
        row = dict(self.products[(shop_id, product_id)])
        row["stock_qty"] = qty
        self.products[(shop_id, product_id)] = row
        return dict(row)

    def put_pending_action(self, action_data: dict[str, Any]) -> None:
        self.pending[action_data["action_id"]] = dict(action_data)

    def get_pending_action(self, action_id: str) -> dict[str, Any] | None:
        row = self.pending.get(action_id)
        return dict(row) if row else None

    def pop_pending_action(self, action_id: str) -> dict[str, Any] | None:
        row = self.pending.pop(action_id, None)
        return dict(row) if row else None


class FakeTelegram:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.edited: list[dict[str, Any]] = []
        self.answered: list[dict[str, Any]] = []

    async def send_message(self, chat_id: int, text: str, reply_markup: dict[str, Any] | None = None) -> dict[str, Any]:
        self.sent.append({"chat_id": chat_id, "text": text, "reply_markup": reply_markup})
        return {"message_id": len(self.sent)}

    async def edit_message_text(self, chat_id: int, message_id: int, text: str) -> None:
        self.edited.append({"chat_id": chat_id, "message_id": message_id, "text": text})

    async def answer_callback_query(
        self, callback_query_id: str, text: str | None = None, show_alert: bool = False
    ) -> None:
        self.answered.append({"id": callback_query_id, "text": text, "show_alert": show_alert})


class FakeBedrock:
    def __init__(self) -> None:
        self.calls = 0

    def converse(self, **kwargs: Any) -> dict[str, Any]:
        self.calls += 1
        if self.calls == 1:
            return {
                "output": {
                    "message": {
                        "role": "assistant",
                        "content": [
                            {
                                "toolUse": {
                                    "toolUseId": "tu1",
                                    "name": "stage_update_stock",
                                    "input": {"product_id": "p1", "new_stock_qty": 15},
                                }
                            }
                        ],
                    }
                }
            }
        return {
            "output": {
                "message": {
                    "role": "assistant",
                    "content": [{"text": "Please tap Confirm below to update stock to 15."}],
                }
            }
        }


def test_seller_agent_stages_and_confirms_without_direct_mutation() -> None:
    db = FakeDB()
    tg = FakeTelegram()
    db.shops["shopA"] = {"shop_id": "shopA", "owner_telegram_id": 100}
    db.shops["shopB"] = {"shop_id": "shopB", "owner_telegram_id": 200}
    db.put_product({"shop_id": "shopA", "product_id": "p1", "name": "Sneaker", "price": Decimal("2500"), "stock_qty": 2})

    res = asyncio.run(
        run_seller_agent(
            "shopA",
            100,
            {"text": "Set sneaker stock to 15"},
            db=db,
            telegram=tg,
            bedrock=FakeBedrock(),
        )
    )
    assert res["staged_count"] == 1
    # Must NOT mutate DB before confirmation button tap
    assert db.get_product("shopA", "p1")["stock_qty"] == 2

    ok_btn = tg.sent[-1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    # Cross-shop owner blocked
    asyncio.run(
        handle_seller_ops_callback(
            {"id": "cb_bad", "from": {"id": 200}, "data": ok_btn, "message": {"chat": {"id": 200}, "message_id": 5}},
            db=db,
            telegram=tg,
        )
    )
    assert db.get_product("shopA", "p1")["stock_qty"] == 2

    # Real owner confirms
    asyncio.run(
        handle_seller_ops_callback(
            {"id": "cb_ok", "from": {"id": 100}, "data": ok_btn, "message": {"chat": {"id": 100}, "message_id": 6}},
            db=db,
            telegram=tg,
        )
    )
    assert db.get_product("shopA", "p1")["stock_qty"] == 15


def test_deterministic_insights_without_bedrock() -> None:
    db = FakeDB()
    tg = FakeTelegram()
    db.shops["shopA"] = {"shop_id": "shopA", "owner_telegram_id": 100}
    db.put_product({"shop_id": "shopA", "product_id": "p1", "name": "Hat", "price": Decimal("400"), "stock_qty": 0})
    db.put_product({"shop_id": "shopA", "product_id": "p2", "name": "Belt", "price": Decimal("700"), "stock_qty": 2})

    res = asyncio.run(run_seller_agent("shopA", 100, {"text": "Show shop insights"}, db=db, telegram=tg))
    assert res["mode"] == "deterministic_insights"
    assert "Sold out: 1" in tg.sent[0]["text"]
    assert "Belt (2)" in tg.sent[0]["text"]
