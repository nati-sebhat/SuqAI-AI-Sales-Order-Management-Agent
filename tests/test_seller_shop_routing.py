from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import MagicMock

import pytest

from adapters.dynamodb import DynamoDBAdapter, MultipleShopsOwnedError
from app.config import Settings
from app.router import route_update


class FakeDB:
    def __init__(self) -> None:
        self.shops: dict[str, dict[str, Any]] = {}
        self.states: dict[tuple[str, str], dict[str, Any]] = {}
        self.seen_updates: set[int] = set()
        self.revision = 0

    def mark_update_processed(self, update_id: int) -> bool:
        if update_id in self.seen_updates:
            return False
        self.seen_updates.add(update_id)
        return True

    def get_shop(self, shop_id: str) -> dict[str, Any] | None:
        shop = self.shops.get(shop_id)
        return dict(shop) if shop else None

    def list_shops_by_owner(self, owner_telegram_id: int) -> list[dict[str, Any]]:
        return sorted(
            (
                dict(shop)
                for shop in self.shops.values()
                if shop.get("owner_telegram_id") == owner_telegram_id
            ),
            key=lambda shop: shop["shop_id"],
        )

    def get_conversation_state(self, shop_id: str, buyer_telegram_id: int) -> dict[str, Any] | None:
        state = self.states.get((shop_id, str(buyer_telegram_id)))
        return dict(state) if state else None

    def put_conversation_state_if_unchanged(self, state_data: dict[str, Any]) -> bool:
        key = (str(state_data["shop_id"]), str(state_data["buyer_telegram_id"]))
        current = self.states.get(key)
        expected = state_data.get("state_revision")
        if (current is None and expected is not None) or (
            current is not None and current.get("state_revision") != expected
        ):
            return False
        self.revision += 1
        saved = dict(state_data)
        saved["state_revision"] = str(self.revision)
        self.states[key] = saved
        return True

    def get_pending_action(self, action_id: str) -> None:
        return None


class FakeTelegram:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.answered: list[dict[str, Any]] = []

    async def send_message(self, chat_id: int, text: str, reply_markup=None) -> dict[str, int]:
        self.sent.append(
            {"chat_id": chat_id, "text": text, "reply_markup": reply_markup}
        )
        return {"message_id": len(self.sent)}

    async def answer_callback_query(
        self,
        callback_query_id: str,
        text: str | None = None,
        show_alert: bool = False,
    ) -> None:
        self.answered.append(
            {"id": callback_query_id, "text": text, "show_alert": show_alert}
        )


def _settings() -> Settings:
    return Settings(telegram_bot_token="123:test", telegram_webhook_secret="secret")


def _message(update_id: int, owner_id: int, text: str) -> dict[str, Any]:
    return {
        "update_id": update_id,
        "message": {
            "chat": {"type": "private", "id": owner_id},
            "from": {"id": owner_id},
            "text": text,
        },
    }


def _callback(update_id: int, owner_id: int, data: str) -> dict[str, Any]:
    return {
        "update_id": update_id,
        "callback_query": {
            "id": f"callback-{update_id}",
            "from": {"id": owner_id},
            "data": data,
            "message": {"chat": {"id": owner_id}, "message_id": update_id},
        },
    }


def _add_shop(db: FakeDB, shop_id: str, owner_id: int) -> None:
    db.shops[shop_id] = {
        "shop_id": shop_id,
        "owner_telegram_id": owner_id,
        "shop_name": f"Shop {shop_id}",
        "status": "live",
    }


def test_single_shop_seller_routes_without_selection_prompt() -> None:
    db, telegram = FakeDB(), FakeTelegram()
    _add_shop(db, "only-shop", 100)
    routed: list[str] = []

    async def stock_menu(shop_id: str, *_args, **_kwargs) -> None:
        routed.append(shop_id)

    result = asyncio.run(
        route_update(
            _message(1, 100, "/stock"),
            _settings(),
            db,
            telegram,
            handlers={"stock_menu": stock_menu},
        )
    )

    assert result["route"] == "stock_menu"
    assert routed == ["only-shop"]
    assert telegram.sent == []


def test_multiple_shops_require_selection_and_route_to_persisted_choice() -> None:
    db, telegram = FakeDB(), FakeTelegram()
    _add_shop(db, "shop-a", 100)
    _add_shop(db, "shop-b", 100)
    routed: list[str] = []

    async def stock_menu(shop_id: str, *_args, **_kwargs) -> None:
        routed.append(shop_id)

    first = asyncio.run(
        route_update(_message(1, 100, "/stock"), _settings(), db, telegram)
    )
    markup = telegram.sent[-1]["reply_markup"]["inline_keyboard"]
    assert first["route"] == "seller_shop_selection"
    assert len(markup) == 2
    assert all(len(row[0]["callback_data"].encode("utf-8")) <= 64 for row in markup)
    assert routed == []

    asyncio.run(
        route_update(
            _callback(2, 100, markup[1][0]["callback_data"]),
            _settings(),
            db,
            telegram,
        )
    )
    session = db.get_conversation_state("SYS#SESSION", 100)
    assert session["selected_seller_shop_id"] == "shop-b"
    assert session["seller_shop_selection_token"] is None

    result = asyncio.run(
        route_update(
            _message(3, 100, "/stock"),
            _settings(),
            db,
            telegram,
            handlers={"stock_menu": stock_menu},
        )
    )
    assert result["route"] == "stock_menu"
    assert routed == ["shop-b"]


@pytest.mark.parametrize("selection", ["stale-token", "out-of-range"])
def test_invalid_shop_selection_does_not_change_session(selection: str) -> None:
    db, telegram = FakeDB(), FakeTelegram()
    _add_shop(db, "shop-a", 100)
    _add_shop(db, "shop-b", 100)
    asyncio.run(route_update(_message(1, 100, "/shops"), _settings(), db, telegram))
    data = (
        "sls:badbadbadbad:0"
        if selection == "stale-token"
        else telegram.sent[-1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"].rsplit(":", 1)[0] + ":99"
    )

    asyncio.run(route_update(_callback(2, 100, data), _settings(), db, telegram))

    session = db.get_conversation_state("SYS#SESSION", 100)
    assert "selected_seller_shop_id" not in session
    assert telegram.answered[-1]["show_alert"] is True


def test_unauthorized_user_cannot_use_another_sellers_selection() -> None:
    db, telegram = FakeDB(), FakeTelegram()
    _add_shop(db, "shop-a", 100)
    _add_shop(db, "shop-b", 100)
    asyncio.run(route_update(_message(1, 100, "/shops"), _settings(), db, telegram))
    data = telegram.sent[-1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]

    owner_session = db.get_conversation_state("SYS#SESSION", 100)
    db.put_conversation_state_if_unchanged(
        {
            "shop_id": "SYS#SESSION",
            "buyer_telegram_id": 999,
            "mode": "bot",
            "seller_shop_selection_token": owner_session["seller_shop_selection_token"],
            "seller_shop_choices": ["shop-a"],
        }
    )
    asyncio.run(route_update(_callback(2, 999, data), _settings(), db, telegram))

    attacker_session = db.get_conversation_state("SYS#SESSION", 999)
    assert attacker_session.get("selected_seller_shop_id") is None
    assert attacker_session.get("seller_shop_selection_token") is not None
    assert telegram.answered[-1]["show_alert"] is True


def test_stock_import_pending_input_and_agent_routes_use_selected_shop(monkeypatch) -> None:
    db, telegram = FakeDB(), FakeTelegram()
    _add_shop(db, "shop-a", 100)
    _add_shop(db, "shop-b", 100)
    asyncio.run(route_update(_message(1, 100, "/shops"), _settings(), db, telegram))
    callback_data = telegram.sent[-1]["reply_markup"]["inline_keyboard"][1][0]["callback_data"]
    asyncio.run(route_update(_callback(2, 100, callback_data), _settings(), db, telegram))

    routes: list[tuple[str, str]] = []

    def capture(route: str):
        async def handler(shop_id: str, *_args, **_kwargs) -> None:
            routes.append((route, shop_id))

        return handler

    handlers = {
        "stock_menu": capture("stock"),
        "batch_json": capture("json"),
        "batch_forwarded": capture("forward"),
        "seller_agent": capture("agent"),
    }
    asyncio.run(
        route_update(
            _message(3, 100, "/stock"),
            _settings(),
            db,
            telegram,
            handlers=handlers,
        )
    )

    import modules.seller_ops.stock_menu as stock_menu_module

    async def pending_input(shop_id, *_args, **_kwargs):
        routes.append(("pending", shop_id))
        return True

    monkeypatch.setattr(stock_menu_module, "handle_stock_text_input", pending_input)
    pending_session = db.get_conversation_state("SYS#SESSION", 100)
    pending_session["pending_stock_product_id"] = "p1"
    db.put_conversation_state_if_unchanged(pending_session)
    asyncio.run(
        route_update(_message(4, 100, "7"), _settings(), db, telegram)
    )
    pending_session = db.get_conversation_state("SYS#SESSION", 100)
    pending_session.pop("pending_stock_product_id", None)
    db.put_conversation_state_if_unchanged(pending_session)
    asyncio.run(
        route_update(
            {
                "update_id": 5,
                "message": {
                    "chat": {"type": "private", "id": 100},
                    "from": {"id": 100},
                    "document": {"file_name": "catalog.json", "mime_type": "application/json"},
                },
            },
            _settings(),
            db,
            telegram,
            handlers=handlers,
        )
    )
    asyncio.run(
        route_update(
            {
                "update_id": 6,
                "message": {
                    "chat": {"type": "private", "id": 100},
                    "from": {"id": 100},
                    "forward_origin": {"chat": {"id": -100}},
                },
            },
            _settings(),
            db,
            telegram,
            handlers=handlers,
        )
    )
    async def no_pending_import(*_args, **_kwargs):
        return False

    monkeypatch.setattr(
        "modules.seller_onboarding.bridge.handle_import_text_edit",
        no_pending_import,
    )
    asyncio.run(
        route_update(
            _message(7, 100, "show inventory"),
            _settings(),
            db,
            telegram,
            handlers=handlers,
        )
    )

    assert routes == [
        ("stock", "shop-b"),
        ("pending", "shop-b"),
        ("json", "shop-b"),
        ("forward", "shop-b"),
        ("agent", "shop-b"),
    ]


def test_list_shops_by_owner_follows_query_pagination() -> None:
    adapter = DynamoDBAdapter()
    table = MagicMock()
    table.query.side_effect = [
        {
            "Items": [{"shop_id": "shop-b", "sk": "METADATA"}],
            "LastEvaluatedKey": {"shop_id": "shop-b", "sk": "METADATA"},
        },
        {"Items": [{"shop_id": "shop-a", "sk": "METADATA"}]},
    ]
    adapter._table = MagicMock(return_value=table)

    shops = adapter.list_shops_by_owner(100)

    assert [shop["shop_id"] for shop in shops] == ["shop-a", "shop-b"]
    assert all("sk" not in shop for shop in shops)
    assert "ExclusiveStartKey" not in table.query.call_args_list[0].kwargs
    assert table.query.call_args_list[1].kwargs["ExclusiveStartKey"]["shop_id"] == "shop-b"


def test_legacy_single_shop_lookup_rejects_multiple_owned_shops() -> None:
    adapter = DynamoDBAdapter()
    table = MagicMock()
    table.query.return_value = {
        "Items": [
            {"shop_id": "shop-a", "sk": "METADATA"},
            {"shop_id": "shop-b", "sk": "METADATA"},
        ]
    }
    adapter._table = MagicMock(return_value=table)

    with pytest.raises(MultipleShopsOwnedError):
        adapter.get_shop_by_owner(100)

    assert "Limit" not in table.query.call_args.kwargs
