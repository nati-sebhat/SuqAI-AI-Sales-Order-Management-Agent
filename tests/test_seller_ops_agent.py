from __future__ import annotations

import asyncio
from decimal import Decimal
from typing import Any

from adapters.dynamodb import ProductStockConflictError
from modules.seller_ops.agent import handle_seller_ops_callback, run_seller_agent


class FakeDB:
    def __init__(self) -> None:
        self.shops: dict[str, dict[str, Any]] = {}
        self.products: dict[tuple[str, str], dict[str, Any]] = {}
        self.pending: dict[str, dict[str, Any]] = {}
        self.states: dict[tuple[str, str], dict[str, Any]] = {}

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

    def get_conversation_state(self, shop_id: str, buyer_telegram_id: int) -> dict[str, Any] | None:
        row = self.states.get((shop_id, str(buyer_telegram_id)))
        return dict(row) if row else None

    def list_products(self, shop_id: str, active_only: bool = True) -> list[dict[str, Any]]:
        return [
            dict(p) for (sid, _), p in self.products.items()
            if sid == shop_id and (not active_only or p.get("is_active", True))
        ]

    def get_product(self, shop_id: str, product_id: str) -> dict[str, Any] | None:
        row = self.products.get((shop_id, product_id))
        return dict(row) if row else None

    def put_product(self, product_data: dict[str, Any]) -> None:
        item = dict(product_data)
        item.setdefault("stock_revision", 0)
        self.products[(item["shop_id"], item["product_id"])] = item

    def set_stock_qty(
        self,
        shop_id: str,
        product_id: str,
        qty: int,
        *,
        expected_stock_revision: int | None,
        expected_stock_qty: int,
    ) -> dict[str, Any]:
        row = self.products[(shop_id, product_id)]
        if (
            row.get("stock_revision") != expected_stock_revision
            or row.get("stock_qty") != expected_stock_qty
        ):
            raise ProductStockConflictError("stock changed")
        row = dict(row)
        row["stock_qty"] = qty
        row["stock_revision"] = int(row.get("stock_revision", 0)) + 1
        self.products[(shop_id, product_id)] = row
        return dict(row)

    def reserve_stock(self, shop_id: str, product_id: str, qty: int) -> None:
        row = dict(self.products[(shop_id, product_id)])
        assert row["stock_qty"] >= qty
        row["stock_qty"] -= qty
        row["stock_revision"] = int(row.get("stock_revision", 0)) + 1
        self.products[(shop_id, product_id)] = row

    def update_product_fields(
        self, shop_id: str, product_id: str, fields: dict[str, Any]
    ) -> dict[str, Any]:
        row = dict(self.products[(shop_id, product_id)])
        row.update(fields)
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
    def __init__(
        self,
        tool_name: str = "stage_update_stock",
        tool_input: dict[str, Any] | None = None,
    ) -> None:
        self.tool_name = tool_name
        self.tool_input = tool_input or {"product_id": "p1", "new_stock_qty": 15}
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
                                    "name": self.tool_name,
                                    "input": self.tool_input,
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


class FakeVectorStore:
    async def save_chunks(self, shop_id: str, chunks: list[dict[str, Any]]) -> None:
        return None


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


def test_staged_stock_update_rejects_checkout_reservation_after_read() -> None:
    db = FakeDB()
    tg = FakeTelegram()
    db.shops["shopA"] = {"shop_id": "shopA", "owner_telegram_id": 100}
    db.put_product(
        {
            "shop_id": "shopA",
            "product_id": "p1",
            "name": "Sneaker",
            "price": Decimal("2500"),
            "stock_qty": 2,
        }
    )

    asyncio.run(
        run_seller_agent(
            "shopA",
            100,
            {"text": "Set sneaker stock to 15"},
            db=db,
            telegram=tg,
            bedrock=FakeBedrock(),
        )
    )
    ok_btn = tg.sent[-1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    db.reserve_stock("shopA", "p1", 1)

    asyncio.run(
        handle_seller_ops_callback(
            {"id": "cb_stale", "from": {"id": 100}, "data": ok_btn, "message": {"chat": {"id": 100}}},
            db=db,
            telegram=tg,
        )
    )

    assert db.get_product("shopA", "p1")["stock_qty"] == 1
    assert "Stock changed since this was staged" in tg.answered[-1]["text"]


def test_non_stock_product_update_preserves_checkout_reservation() -> None:
    db = FakeDB()
    tg = FakeTelegram()
    db.shops["shopA"] = {"shop_id": "shopA", "owner_telegram_id": 100}
    db.put_product(
        {
            "shop_id": "shopA",
            "product_id": "p1",
            "name": "Sneaker",
            "price": Decimal("2500"),
            "stock_qty": 2,
        }
    )

    asyncio.run(
        run_seller_agent(
            "shopA",
            100,
            {"text": "Rename sneaker"},
            db=db,
            telegram=tg,
            bedrock=FakeBedrock(
                "stage_update_product",
                {"product_id": "p1", "name": "Updated Sneaker"},
            ),
        )
    )
    ok_btn = tg.sent[-1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    db.reserve_stock("shopA", "p1", 1)

    asyncio.run(
        handle_seller_ops_callback(
            {"id": "cb_field", "from": {"id": 100}, "data": ok_btn, "message": {"chat": {"id": 100}}},
            db=db,
            telegram=tg,
            vector_store=FakeVectorStore(),
        )
    )

    product = db.get_product("shopA", "p1")
    assert product["name"] == "Updated Sneaker"
    assert product["stock_qty"] == 1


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
