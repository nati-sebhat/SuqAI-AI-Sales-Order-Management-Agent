from __future__ import annotations

import asyncio
import time
from decimal import Decimal
from typing import Any

from adapters.dynamodb import ProductStockConflictError
from app.config import Settings
from app.models import PaymentAccount
from app.router import route_update
from modules.channel_sync.sync import get_shop_by_channel
from modules.seller_onboarding.batch_importer import handle_import_callback
from modules.seller_onboarding.bridge import build_ports, handle_import_text_edit
from modules.seller_onboarding.setup_flow import SetupFlow, handle_onboarding_callback


class FakeDB:
    def __init__(self) -> None:
        self.shops: dict[str, dict[str, Any]] = {}
        self.products: dict[tuple[str, str], dict[str, Any]] = {}
        self.states: dict[tuple[str, int], dict[str, Any]] = {}
        self.pending: dict[str, dict[str, Any]] = {}
        self.seen_updates: set[int] = set()
        self.state_revision = 0

    def mark_update_processed(self, update_id: int | str, ttl_seconds: int = 86400) -> bool:
        uid = int(update_id)
        if uid in self.seen_updates:
            return False
        self.seen_updates.add(uid)
        return True

    def get_shop(self, shop_id: str) -> dict[str, Any] | None:
        row = self.shops.get(shop_id)
        return dict(row) if row else None

    def get_shop_by_owner(self, owner_telegram_id: int) -> dict[str, Any] | None:
        for row in self.shops.values():
            if row.get("owner_telegram_id") == owner_telegram_id:
                return dict(row)
        return None

    def list_shops_by_owner(self, owner_telegram_id: int) -> list[dict[str, Any]]:
        return sorted(
            (
                dict(row)
                for row in self.shops.values()
                if row.get("owner_telegram_id") == owner_telegram_id
            ),
            key=lambda row: row["shop_id"],
        )

    def put_shop(self, shop_data: dict[str, Any]) -> None:
        self.shops[str(shop_data["shop_id"])] = dict(shop_data)

    def get_product(self, shop_id: str, product_id: str) -> dict[str, Any] | None:
        row = self.products.get((shop_id, product_id))
        return dict(row) if row else None

    def put_product(self, product_data: dict[str, Any]) -> None:
        item = dict(product_data)
        item.setdefault("stock_revision", 0)
        self.products[(str(item["shop_id"]), str(item["product_id"]))] = item

    def restore_stock(self, shop_id: str, product_id: str, qty: int) -> None:
        row = dict(self.products[(shop_id, product_id)])
        row["stock_qty"] = int(row["stock_qty"]) + qty
        row["stock_revision"] = int(row.get("stock_revision", 0)) + 1
        self.products[(shop_id, product_id)] = row

    def set_stock_qty(
        self,
        shop_id: str,
        product_id: str,
        qty: int,
        *,
        expected_stock_revision: int | None,
        expected_stock_qty: int,
    ) -> dict[str, Any]:
        key = (shop_id, product_id)
        row = self.products[key]
        if (
            row.get("stock_revision") != expected_stock_revision
            or row.get("stock_qty") != expected_stock_qty
        ):
            raise ProductStockConflictError("stock changed")
        updated = dict(row)
        updated["stock_qty"] = qty
        updated["stock_revision"] = int(updated.get("stock_revision", 0)) + 1
        self.products[key] = updated
        return dict(updated)

    def get_conversation_state(self, shop_id: str, buyer_telegram_id: int) -> dict[str, Any] | None:
        row = self.states.get((shop_id, buyer_telegram_id))
        return dict(row) if row else None

    def put_conversation_state(self, state_data: dict[str, Any]) -> None:
        saved = dict(state_data)
        self.state_revision += 1
        saved["state_revision"] = str(self.state_revision)
        self.states[(saved["shop_id"], saved["buyer_telegram_id"])] = saved

    def put_conversation_state_if_unchanged(self, state_data: dict[str, Any]) -> bool:
        key = (state_data["shop_id"], state_data["buyer_telegram_id"])
        current = self.states.get(key)
        expected_revision = state_data.get("state_revision")
        if current is None:
            if expected_revision is not None:
                return False
        elif current.get("state_revision") != expected_revision:
            return False
        self.put_conversation_state(state_data)
        return True

    def put_pending_action(self, action_data: dict[str, Any]) -> None:
        self.pending[str(action_data["action_id"])] = dict(action_data)

    def get_pending_action(self, action_id: str) -> dict[str, Any] | None:
        row = self.pending.get(action_id)
        if not row:
            return None
        if int(row.get("ttl", 0)) <= int(time.time()):
            return None
        return dict(row)

    def create_pending_action_if_absent(self, action_data: dict[str, Any]) -> bool:
        aid = str(action_data["action_id"])
        if aid in self.pending:
            return False
        self.pending[aid] = dict(action_data)
        return True

    def append_pending_item(self, action_id: str, item: dict[str, Any]) -> dict[str, Any]:
        row = dict(self.pending[action_id])
        items = list(row.get("items") or [])
        items.append(dict(item))
        row["items"] = items
        self.pending[action_id] = row
        return dict(row)

    def update_pending_action(self, action_id: str, fields: dict[str, Any]) -> None:
        if action_id in self.pending:
            self.pending[action_id] = {**self.pending[action_id], **fields}

    def pop_pending_action(self, action_id: str) -> dict[str, Any] | None:
        row = self.pending.pop(action_id, None)
        if not row or int(row.get("ttl", 0)) <= int(time.time()):
            return None
        return dict(row)


class FakeVectorStore:
    def __init__(self) -> None:
        self.store: dict[str, dict[str, Any]] = {}

    def _load_payload(self, shop_id: str, shop_updated_at: str | None) -> dict[str, Any] | None:
        return self.store.get(shop_id)

    def save_chunks(self, shop_id: str, chunks: list[dict[str, Any]], updated_at: str) -> None:
        self.store[shop_id] = {"shop_id": shop_id, "updated_at": updated_at, "chunks": list(chunks)}


class FakeTelegram:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.edited: list[dict[str, Any]] = []
        self.markups: list[dict[str, Any]] = []
        self.answered: list[dict[str, Any]] = []

    async def get_me(self) -> dict[str, Any]:
        return {"id": 999, "username": "SuqAIBot"}

    async def get_bot_username(self) -> str:
        return "SuqAIBot"

    async def get_chat(self, chat_id: int | str) -> dict[str, Any]:
        return {"id": -100777, "type": "channel"}

    async def get_chat_member(self, chat_id: int | str, user_id: int) -> dict[str, Any]:
        return {"status": "administrator"}

    async def send_message(self, chat_id: int, text: str, reply_markup: dict[str, Any] | None = None) -> dict[str, Any]:
        self.sent.append({"chat_id": chat_id, "text": text, "reply_markup": reply_markup})
        return {"message_id": len(self.sent)}

    async def edit_message_text(
        self, chat_id: int, message_id: int, text: str, reply_markup: dict[str, Any] | None = None
    ) -> None:
        self.edited.append({"chat_id": chat_id, "message_id": message_id, "text": text})

    async def edit_message_reply_markup(
        self, chat_id: int, message_id: int, reply_markup: dict[str, Any] | None = None
    ) -> None:
        self.markups.append({"chat_id": chat_id, "message_id": message_id, "reply_markup": reply_markup})

    async def answer_callback_query(
        self, callback_query_id: str, text: str | None = None, show_alert: bool = False
    ) -> None:
        self.answered.append({"id": callback_query_id, "text": text, "show_alert": show_alert})


def test_link_channel_normalizes_payment_writes_pointer_and_syncs_vectors() -> None:
    db = FakeDB()
    tg = FakeTelegram()
    vec = FakeVectorStore()
    vec.save_chunks(
        "s1",
        [{"id": "prod-p1", "type": "product", "product_id": "p1", "text": "old", "embedding": [1.0, 0.0]}],
        "2026-01-01T00:00:00+00:00",
    )
    db_port, vec_port = build_ports(db, vector_store=vec, embed_fn=lambda _: [0.0, 1.0])
    flow = SetupFlow(tg, db_port, vec_port)
    shop = {
        "shop_id": "s1",
        "owner_telegram_id": 100,
        "status": "setup",
        "setup_step": "channel",
        "shop_name": "Bole Kicks",
        "delivery_rules": "Same day in Addis",
        "payment_accounts": [{"provider": "Telebirr", "holder": "Abebe", "number": "0911223344"}],
    }

    asyncio.run(flow.link_channel(shop, 100, "@bolekicks"))

    saved = db.get_shop("s1")
    assert saved["status"] == "live"
    parsed_acct = PaymentAccount.model_validate(saved["payment_accounts"][0])
    assert parsed_acct.account_holder_name == "Abebe"
    assert parsed_acct.account_number == "0911223344"

    pointer = db.get_shop("CHANNEL#-100777")
    assert pointer["target_shop_id"] == "s1"
    assert "owner_telegram_id" not in pointer
    assert get_shop_by_channel(db, -100777)["shop_id"] == "s1"

    chunk_ids = {c["id"] for c in vec.store["s1"]["chunks"]}
    assert chunk_ids == {"prod-p1", "policy-delivery"}
    assert saved["updated_at"] == vec.store["s1"]["updated_at"]


def test_bedrock_failure_does_not_block_onboarding() -> None:
    db = FakeDB()
    tg = FakeTelegram()
    vec = FakeVectorStore()

    def broken_embed(_: str) -> list[float]:
        raise RuntimeError("ValidationException: Operation not allowed")

    db_port, vec_port = build_ports(db, vector_store=vec, embed_fn=broken_embed)
    flow = SetupFlow(tg, db_port, vec_port)
    shop = {
        "shop_id": "s2",
        "owner_telegram_id": 200,
        "status": "setup",
        "setup_step": "channel",
        "shop_name": "Merkato Tech",
        "delivery_rules": "Pickup at Bole",
        "payment_accounts": [],
    }
    asyncio.run(flow.link_channel(shop, 200, "@merkatotech"))
    assert db.get_shop("s2")["status"] == "live"
    assert "s2" not in vec.store


def _setup_shop(shop_id: str, owner_id: int, step: str = "languages") -> dict[str, Any]:
    return {
        "shop_id": shop_id,
        "owner_telegram_id": owner_id,
        "status": "setup",
        "setup_step": step,
        "payment_accounts": [],
    }


def _language_button(db: FakeDB, tg: FakeTelegram, shop: dict[str, Any], owner_id: int) -> str:
    db_port, vec_port = build_ports(db)
    asyncio.run(SetupFlow(tg, db_port, vec_port).ask(shop, owner_id))
    data = tg.sent[-1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    assert len(data.encode("utf-8")) <= 64
    return data


def _onboarding_callback(owner_id: int, data: str) -> dict[str, Any]:
    return {
        "id": "setup-callback",
        "from": {"id": owner_id},
        "data": data,
        "message": {"chat": {"id": owner_id}, "message_id": 1},
    }


def _select_seller_shop(db: FakeDB, owner_id: int, shop_id: str) -> None:
    assert db.put_conversation_state_if_unchanged(
        {
            "shop_id": "SYS#SESSION",
            "buyer_telegram_id": owner_id,
            "mode": "bot",
            "cart": [],
            "history": [],
            "selected_seller_shop_id": shop_id,
        }
    )


def test_bound_onboarding_callback_updates_the_selected_shop() -> None:
    db, tg = FakeDB(), FakeTelegram()
    shop_a = _setup_shop("shop-a", 100)
    shop_b = _setup_shop("shop-b", 100)
    db.put_shop(shop_a)
    db.put_shop(shop_b)
    _select_seller_shop(db, 100, "shop-a")
    data = _language_button(db, tg, shop_a, 100)

    asyncio.run(handle_onboarding_callback(_onboarding_callback(100, data), db=db, telegram=tg))

    assert db.get_shop("shop-a")["languages"] == ["en"]
    assert db.get_shop("shop-a")["setup_step"] == "phone"
    assert "languages" not in db.get_shop("shop-b")


def test_old_onboarding_button_cannot_update_another_selected_shop() -> None:
    db, tg = FakeDB(), FakeTelegram()
    shop_a = _setup_shop("shop-a", 100)
    shop_b = _setup_shop("shop-b", 100)
    db.put_shop(shop_a)
    db.put_shop(shop_b)
    _select_seller_shop(db, 100, "shop-b")
    data = _language_button(db, tg, shop_a, 100)

    asyncio.run(handle_onboarding_callback(_onboarding_callback(100, data), db=db, telegram=tg))

    assert db.get_shop("shop-a")["setup_step"] == "languages"
    assert "languages" not in db.get_shop("shop-a")
    assert db.get_shop("shop-b")["setup_step"] == "languages"
    assert "languages" not in db.get_shop("shop-b")


def test_stale_onboarding_step_button_is_rejected_without_writes() -> None:
    db, tg = FakeDB(), FakeTelegram()
    shop = _setup_shop("shop-a", 100)
    db.put_shop(shop)
    data = _language_button(db, tg, shop, 100)
    db.put_shop({**shop, "setup_step": "phone"})

    asyncio.run(handle_onboarding_callback(_onboarding_callback(100, data), db=db, telegram=tg))

    saved = db.get_shop("shop-a")
    assert saved["setup_step"] == "phone"
    assert "languages" not in saved


def test_unauthorized_seller_cannot_use_another_shops_onboarding_button() -> None:
    db, tg = FakeDB(), FakeTelegram()
    shop = _setup_shop("shop-a", 100)
    db.put_shop(shop)
    data = _language_button(db, tg, shop, 100)

    asyncio.run(handle_onboarding_callback(_onboarding_callback(200, data), db=db, telegram=tg))

    saved = db.get_shop("shop-a")
    assert saved["setup_step"] == "languages"
    assert "languages" not in saved


def test_legacy_onboarding_callback_remains_usable_for_single_shop() -> None:
    db, tg = FakeDB(), FakeTelegram()
    db.put_shop(_setup_shop("shop-a", 100))

    asyncio.run(
        handle_onboarding_callback(
            _onboarding_callback(100, "onb:lang:both"),
            db=db,
            telegram=tg,
        )
    )

    assert db.get_shop("shop-a")["languages"] == ["en", "am"]
    assert db.get_shop("shop-a")["setup_step"] == "phone"


def test_channel_sync_ing_ok_no_and_isolation() -> None:
    db = FakeDB()
    tg = FakeTelegram()
    db.put_shop({"shop_id": "s1", "owner_telegram_id": 100, "status": "live", "currency": "ETB"})
    db.put_shop({"shop_id": "s2", "owner_telegram_id": 200, "status": "live", "currency": "ETB"})
    db.put_pending_action(
        {
            "action_id": "ch_abc123",
            "shop_id": "s1",
            "actor_telegram_id": 100,
            "actor_role": "seller",
            "action_type": "add_products",
            "ttl": int(time.time()) + 600,
            "payload": {
                "source": "channel_sync",
                "is_edit": False,
                "channel_id": -100777,
                "message_id": 42,
                "product": {
                    "shop_id": "s1",
                    "product_id": "prod_1",
                    "name": "Air Force 1",
                    "price": Decimal("3200"),
                    "stock_qty": 4,
                },
            },
        }
    )

    forged = {
        "id": "cb_forged",
        "from": {"id": 200},
        "data": "ing:ok:ch_abc123",
        "message": {"chat": {"id": 200}, "message_id": 5},
    }
    asyncio.run(handle_import_callback(forged, db=db, telegram=tg))
    assert db.get_product("s1", "prod_1") is None
    assert db.get_pending_action("ch_abc123") is not None

    approve = {
        "id": "cb_ok",
        "from": {"id": 100},
        "data": "ing:ok:ch_abc123",
        "message": {"chat": {"id": 100}, "message_id": 7},
    }
    asyncio.run(handle_import_callback(approve, db=db, telegram=tg))
    assert db.get_product("s1", "prod_1")["stock_qty"] == 4
    url = tg.markups[0]["reply_markup"]["inline_keyboard"][0][0]["url"]
    assert url == "https://t.me/SuqAIBot?start=shop_s1_prod_prod_1"

    # Double tap is ignored cleanly
    asyncio.run(handle_import_callback(approve, db=db, telegram=tg))
    assert len(tg.markups) == 1

    # ing:no discards draft without creating product
    db.put_pending_action(
        {
            "action_id": "ch_rej",
            "shop_id": "s1",
            "actor_telegram_id": 100,
            "actor_role": "seller",
            "action_type": "add_products",
            "ttl": int(time.time()) + 600,
            "payload": {"source": "channel_sync", "product": {"product_id": "prod_2"}},
        }
    )
    reject = {
        "id": "cb_no",
        "from": {"id": 100},
        "data": "ing:no:ch_rej",
        "message": {"chat": {"id": 100}, "message_id": 8},
    }
    asyncio.run(handle_import_callback(reject, db=db, telegram=tg))
    assert db.get_product("s1", "prod_2") is None
    assert db.get_pending_action("ch_rej") is None


def test_import_text_edit_decimal_ttl_and_router_fixes() -> None:
    db = FakeDB()
    tg = FakeTelegram()
    db.put_shop({"shop_id": "s1", "owner_telegram_id": 100, "status": "live", "currency": "ETB"})
    db.put_product({"shop_id": "s1", "product_id": "p1", "name": "Shoe", "price": Decimal("2500.5"), "stock_qty": 2})
    db.put_pending_action(
        {
            "action_id": "imps1",
            "shop_id": "s1",
            "actor_telegram_id": 100,
            "actor_role": "seller",
            "action_type": "add_products",
            "items": [{"name": "Cable", "price": None, "stock_qty": 5, "source_id": "d1", "channel_msg_id": None, "photo_file_id": None, "description": ""}],
            "editing": False,
            "message_id": None,
            "chat_id": 100,
            "ttl": Decimal(str(int(time.time()) + 600)),
        }
    )

    assert asyncio.run(handle_import_text_edit("s1", 100, "hello how are sales?", db=db, telegram=tg)) is False
    assert asyncio.run(handle_import_text_edit("s1", 100, "1 price 950", db=db, telegram=tg)) is True
    assert db.get_pending_action("imps1")["items"][0]["price"] == "950"

    settings = Settings(telegram_bot_token="123:test", telegram_webhook_secret="sec")
    # Buyer deep link formats 2500.5 as 2,500.50
    res_dl = asyncio.run(
        route_update(
            {"update_id": 1, "message": {"chat": {"type": "private"}, "from": {"id": 500}, "text": "/start shop_s1_prod_p1"}},
            settings,
            db,
            tg,
        )
    )
    assert res_dl["route"] == "buyer_deep_link"
    assert "2,500.50 ETB" in tg.sent[-1]["text"]

    # Seller in setup mode routes forwarded channel post to onboarding, not batch_forwarded
    db.put_shop({"shop_id": "s_new", "owner_telegram_id": 300, "status": "setup", "setup_step": "channel"})
    seen_routes: list[str] = []

    async def fake_onb(user_id: int, msg: dict[str, Any], **_: Any) -> None:
        seen_routes.append("onboarding")

    async def fake_batch(*_: Any, **__: Any) -> None:
        seen_routes.append("batch_forwarded")

    res_setup = asyncio.run(
        route_update(
            {
                "update_id": 2,
                "message": {
                    "chat": {"type": "private"},
                    "from": {"id": 300},
                    "forward_origin": {"chat": {"id": -100777}},
                },
            },
            settings,
            db,
            tg,
            handlers={"onboarding": fake_onb, "batch_forwarded": fake_batch},
        )
    )
    assert res_setup["route"] == "onboarding"
    assert seen_routes == ["onboarding"]

    # Pending /stock Set Number reply routes to handle_stock_text_input
    db.put_conversation_state(
        {
            "shop_id": "SYS#SESSION",
            "buyer_telegram_id": 100,
            "mode": "bot",
            "cart": [],
            "history": [],
            "pending_stock_product_id": "p1",
            "pending_stock_shop_id": "s1",
            "pending_stock_expires_at": int(time.time()) + 300,
            "ttl": int(time.time()) + 3600,
        }
    )
    res_stk = asyncio.run(
        route_update(
            {"update_id": 3, "message": {"chat": {"type": "private"}, "from": {"id": 100}, "text": "9"}},
            settings,
            db,
            tg,
        )
    )
    assert res_stk["route"] == "stock_set_input"
    assert db.get_product("s1", "p1")["stock_qty"] == 9
