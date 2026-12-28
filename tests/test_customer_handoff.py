"""Mocked unit tests for modules/customer_agent/handoff.py.

All AWS (DynamoDB) and Telegram Bot API calls are mocked; no AWS credentials
or network calls are required.
"""

from __future__ import annotations

import asyncio
import inspect
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest

from adapters.dynamodb import DynamoDBAdapter
from app.callbacks import dispatch_callback
from app.config import Settings
from app.router import _save_session, route_update
from app.telegram_client import TelegramAPIError
from botocore.exceptions import ClientError
from modules.customer_agent.handoff import (
    _resume_keyboard,
    handle_customer_callback,
    handoff_to_human,
    relay_handoff_message,
)

OWNER_ID = 9001
BUYER_ID = 1001
OTHER_USER_ID = 7777


def _make_fakes():
    db = MagicMock()
    shop_data = {
        "shop_id": "shop_a",
        "shop_name": "Addis Tech",
        "owner_telegram_id": OWNER_ID,
        "status": "live",
    }
    shop_data_b = {
        "shop_id": "shop_b",
        "shop_name": "Another Shop",
        "owner_telegram_id": OWNER_ID,
        "status": "live",
    }
    shops = {"shop_a": shop_data, "shop_b": shop_data_b}
    db.get_shop.side_effect = lambda sid: shops.get(sid)

    state_store: dict[tuple[str, str], dict] = {
        ("shop_a", str(BUYER_ID)): {
            "shop_id": "shop_a",
            "buyer_telegram_id": str(BUYER_ID),
            "mode": "bot",
            "cart": [
                {
                    "product_id": "p1",
                    "name": "USB-C Hub",
                    "qty": 2,
                    "unit_price": Decimal("950"),
                }
            ],
            "history": [
                {"role": "user", "text": "Can I get a bulk discount on 20 units?"},
                {"role": "assistant", "text": "Let me connect you with the shop owner."},
            ],
        },
        ("SYS#SESSION", str(OWNER_ID)): {
            "shop_id": "SYS#SESSION",
            "buyer_telegram_id": str(OWNER_ID),
            "mode": "bot",
            "active_shop_id": "shop_a",
            "testbuyer_mode": False,
            "cart": [],
            "history": [],
        },
    }
    state_store[("shop_a", "1002")] = {
        "shop_id": "shop_a",
        "buyer_telegram_id": "1002",
        "mode": "bot",
        "cart": [],
        "history": [],
    }

    def _get_state(sid, bid):
        return state_store.get((sid, str(bid)))

    revision = 0

    def _put_state(st):
        nonlocal revision
        saved = dict(st)
        saved["buyer_telegram_id"] = str(saved["buyer_telegram_id"])
        revision += 1
        saved["state_revision"] = str(revision)
        state_store[(saved["shop_id"], saved["buyer_telegram_id"])] = saved

    def _conditional_put(st):
        key = (st["shop_id"], str(st["buyer_telegram_id"]))
        current = state_store.get(key)
        expected_revision = st.get("state_revision")
        if current is None:
            if expected_revision is not None:
                return False
        elif current.get("state_revision") != expected_revision:
            return False
        _put_state(st)
        return True

    def _start_handoff(owner_id, shop_id, buyer_id, handoff_session_id):
        session = _get_state("SYS#SESSION", owner_id) or {}
        active_buyer = session.get("handoff_buyer_id")
        if active_buyer is not None:
            return False
        updated = dict(session)
        updated.update(
            {
                "shop_id": "SYS#SESSION",
                "buyer_telegram_id": str(owner_id),
                "mode": "handoff",
                "handoff_buyer_id": buyer_id,
                "handoff_shop_id": shop_id,
                "handoff_session_id": handoff_session_id,
                "cart": updated.get("cart", []),
                "history": updated.get("history", []),
            }
        )
        _put_state(updated)
        buyer_state = dict(_get_state(shop_id, buyer_id) or {})
        buyer_state.update(
            {
                "shop_id": shop_id,
                "buyer_telegram_id": buyer_id,
                "mode": "handoff",
                "handoff_session_id": handoff_session_id,
                "cart": buyer_state.get("cart", []),
                "history": buyer_state.get("history", []),
            }
        )
        _put_state(buyer_state)
        return True

    def _release_handoff(owner_id, shop_id, buyer_id, handoff_session_id=None):
        session = _get_state("SYS#SESSION", owner_id)
        if (
            not isinstance(session, dict)
            or str(session.get("handoff_buyer_id")) != str(buyer_id)
            or session.get("handoff_shop_id") != shop_id
            or session.get("handoff_session_id") != handoff_session_id
        ):
            return False
        updated = dict(session)
        updated["mode"] = "bot"
        updated.pop("handoff_buyer_id", None)
        updated.pop("handoff_shop_id", None)
        updated.pop("handoff_session_id", None)
        _put_state(updated)
        return True

    def _finish_handoff(owner_id, shop_id, buyer_id, handoff_session_id=None):
        session = _get_state("SYS#SESSION", owner_id)
        buyer_state = _get_state(shop_id, buyer_id)
        if (
            not isinstance(session, dict)
            or str(session.get("handoff_buyer_id")) != str(buyer_id)
            or session.get("handoff_shop_id") != shop_id
            or session.get("handoff_session_id") != handoff_session_id
            or not isinstance(buyer_state, dict)
            or buyer_state.get("mode") != "handoff"
            or buyer_state.get("handoff_session_id") != handoff_session_id
        ):
            return False
        updated_session = dict(session)
        updated_session["mode"] = "bot"
        updated_session.pop("handoff_buyer_id", None)
        updated_session.pop("handoff_shop_id", None)
        updated_session.pop("handoff_session_id", None)
        updated_buyer = dict(buyer_state)
        updated_buyer["mode"] = "bot"
        updated_buyer.pop("handoff_session_id", None)
        _put_state(updated_session)
        _put_state(updated_buyer)
        return True

    db.get_conversation_state.side_effect = _get_state
    db.put_conversation_state.side_effect = _put_state
    db.put_conversation_state_if_unchanged.side_effect = _conditional_put
    db.start_handoff_session.side_effect = _start_handoff
    db.release_handoff_session.side_effect = _release_handoff
    db.finish_handoff_session.side_effect = _finish_handoff

    telegram = MagicMock()
    telegram.send_message = AsyncMock(return_value={"message_id": 50})
    telegram.answer_callback_query = AsyncMock(return_value=True)
    telegram.edit_message_reply_markup = AsyncMock(return_value=True)

    settings = Settings(app_env="local", telegram_bot_token="test-token")
    return db, telegram, settings, state_store


def _resume_callback(state_store, owner_id=OWNER_ID):
    session = state_store[("SYS#SESSION", str(owner_id))]
    return f"cust:resume:{owner_id}:{session['handoff_session_id']}"


def test_router_and_callback_signatures() -> None:
    relay_params = inspect.signature(relay_handoff_message).parameters
    cb_params = inspect.signature(handle_customer_callback).parameters
    for required in ("db", "telegram", "settings"):
        assert required in relay_params
        assert required in cb_params


def test_handoff_to_human_summarizes_and_preserves_state() -> None:
    db, tg, settings, state_store = _make_fakes()

    async def _assert_state_precedes_notification(chat_id, text, reply_markup=None):
        assert state_store[("shop_a", str(BUYER_ID))]["mode"] == "handoff"
        assert state_store[("SYS#SESSION", str(OWNER_ID))]["handoff_buyer_id"] == BUYER_ID
        return {"message_id": 50}

    tg.send_message.side_effect = _assert_state_precedes_notification
    asyncio.run(
        handoff_to_human(
            "shop_a",
            BUYER_ID,
            "Bulk discount negotiation",
            db=db,
            telegram=tg,
            settings=settings,
        )
    )

    buyer_state = state_store[("shop_a", str(BUYER_ID))]
    seller_session = state_store[("SYS#SESSION", str(OWNER_ID))]

    assert buyer_state["mode"] == "handoff"
    assert len(buyer_state["cart"]) == 1
    assert len(buyer_state["history"]) == 2
    assert seller_session["mode"] == "handoff"
    assert seller_session["handoff_buyer_id"] == BUYER_ID
    assert seller_session["active_shop_id"] == "shop_a"

    assert tg.send_message.await_count == 2
    seller_call = tg.send_message.call_args_list[0]
    assert seller_call.args[0] == OWNER_ID
    assert "Bulk discount negotiation" in seller_call.args[1]
    assert "1900 ETB" in seller_call.args[1]
    assert "USB-C Hub x2" in seller_call.args[1]
    assert seller_call.kwargs["reply_markup"]["inline_keyboard"][0][0]["callback_data"] == _resume_callback(state_store)

    buyer_call = tg.send_message.call_args_list[1]
    assert buyer_call.args[0] == BUYER_ID
    assert "Addis Tech" in buyer_call.args[1]


def test_seller_session_updates_rebase_on_latest_handoff_state() -> None:
    db, tg, settings, state_store = _make_fakes()
    stale_session = dict(db.get_conversation_state("SYS#SESSION", OWNER_ID))

    asyncio.run(
        handoff_to_human(
            "shop_a",
            BUYER_ID,
            "Please help with my order.",
            db=db,
            telegram=tg,
            settings=settings,
        )
    )

    _save_session(
        db,
        OWNER_ID,
        existing=stale_session,
        testbuyer_mode=True,
        active_shop_id="shop_b",
    )

    saved = state_store[("SYS#SESSION", str(OWNER_ID))]
    assert saved["mode"] == "handoff"
    assert saved["handoff_buyer_id"] == BUYER_ID
    assert saved["handoff_shop_id"] == "shop_a"
    assert saved["handoff_session_id"]
    assert saved["testbuyer_mode"] is True
    assert saved["active_shop_id"] == "shop_b"


def test_normal_seller_session_updates_still_work() -> None:
    db, _, _, state_store = _make_fakes()

    saved = _save_session(
        db,
        OWNER_ID,
        existing={"mode": "stale", "testbuyer_mode": False},
        testbuyer_mode=True,
        active_shop_id="shop_b",
        pending_product_id=None,
    )

    assert saved["mode"] == "bot"
    assert saved["testbuyer_mode"] is True
    assert saved["active_shop_id"] == "shop_b"
    assert saved["pending_product_id"] is None
    persisted = state_store[("SYS#SESSION", str(OWNER_ID))]
    assert persisted["testbuyer_mode"] is True
    assert persisted["active_shop_id"] == "shop_b"
    assert persisted["pending_product_id"] is None


def test_repeated_handoff_call_reuses_active_session_without_duplicate_notifications() -> None:
    db, tg, settings, state_store = _make_fakes()
    first = asyncio.run(
        handoff_to_human(
            "shop_a",
            BUYER_ID,
            "Question",
            db=db,
            telegram=tg,
            settings=settings,
        )
    )
    tg.send_message.reset_mock()

    second = asyncio.run(
        handoff_to_human(
            "shop_a",
            BUYER_ID,
            "Question again",
            db=db,
            telegram=tg,
            settings=settings,
        )
    )

    assert first == {"ok": True, "status": "started"}
    assert second == {"ok": True, "status": "already_active"}
    assert tg.send_message.await_count == 0
    assert state_store[("SYS#SESSION", str(OWNER_ID))]["handoff_buyer_id"] == BUYER_ID


def test_handoff_rejects_invalid_trusted_context_before_database_access() -> None:
    db, tg, settings, _ = _make_fakes()

    result = asyncio.run(
        handoff_to_human(
            " ",
            True,
            "Request",
            db=db,
            telegram=tg,
            settings=settings,
        )
    )

    assert result["ok"] is False
    assert result["status"] == "invalid_context"
    db.get_shop.assert_not_called()
    db.start_handoff_session.assert_not_called()
    tg.send_message.assert_not_awaited()


def test_two_way_relay_between_buyer_and_seller() -> None:
    db, tg, settings, state_store = _make_fakes()
    asyncio.run(handoff_to_human("shop_a", BUYER_ID, "Question", db=db, telegram=tg, settings=settings))
    tg.send_message.reset_mock()

    # Buyer -> Seller
    asyncio.run(
        relay_handoff_message(
            "shop_a",
            BUYER_ID,
            {"text": "Can you do 850 ETB each for 20 hubs?"},
            db=db,
            telegram=tg,
            settings=settings,
        )
    )
    assert tg.send_message.await_count == 1
    to_seller = tg.send_message.call_args_list[0]
    assert to_seller.args[0] == OWNER_ID
    assert "Can you do 850 ETB each" in to_seller.args[1]
    assert to_seller.kwargs["reply_markup"]["inline_keyboard"][0][0]["callback_data"] == _resume_callback(state_store)

    tg.send_message.reset_mock()

    # Seller -> Buyer
    asyncio.run(
        relay_handoff_message(
            "shop_a",
            OWNER_ID,
            {"text": "Yes, for 20 units we can offer 850 ETB each."},
            db=db,
            telegram=tg,
            settings=settings,
        )
    )
    assert tg.send_message.await_count == 1
    to_buyer = tg.send_message.call_args_list[0]
    assert to_buyer.args[0] == BUYER_ID
    assert "850 ETB each" in to_buyer.args[1]


def test_second_buyer_cannot_replace_active_handoff() -> None:
    db, tg, settings, state_store = _make_fakes()
    asyncio.run(handoff_to_human("shop_a", BUYER_ID, "First request", db=db, telegram=tg, settings=settings))
    asyncio.run(handoff_to_human("shop_a", 1002, "Second request", db=db, telegram=tg, settings=settings))

    seller_session = state_store[("SYS#SESSION", str(OWNER_ID))]
    assert seller_session["handoff_buyer_id"] == BUYER_ID
    assert seller_session["handoff_shop_id"] == "shop_a"
    assert state_store[("shop_a", "1002")]["mode"] == "bot"
    assert "currently helping another customer" in tg.send_message.call_args.args[1]

    tg.send_message.reset_mock()
    asyncio.run(
        relay_handoff_message(
            "shop_a",
            1002,
            {"text": "Second buyer message"},
            db=db,
            telegram=tg,
            settings=settings,
        )
    )
    assert tg.send_message.await_count == 0


def test_rapid_consecutive_buyer_messages_and_seller_reply_stay_in_session() -> None:
    db, tg, settings, _ = _make_fakes()
    asyncio.run(handoff_to_human("shop_a", BUYER_ID, "Question", db=db, telegram=tg, settings=settings))
    tg.send_message.reset_mock()

    for text in ("First rapid message", "Second rapid message"):
        asyncio.run(
            relay_handoff_message(
                "shop_a",
                BUYER_ID,
                {"text": text},
                db=db,
                telegram=tg,
                settings=settings,
            )
        )

    assert tg.send_message.await_count == 2
    assert all(call.args[0] == OWNER_ID for call in tg.send_message.call_args_list)
    assert "First rapid message" in tg.send_message.call_args_list[0].args[1]
    assert "Second rapid message" in tg.send_message.call_args_list[1].args[1]

    tg.send_message.reset_mock()
    asyncio.run(
        relay_handoff_message(
            "shop_a",
            OWNER_ID,
            {"text": "Reply to the same buyer"},
            db=db,
            telegram=tg,
            settings=settings,
        )
    )
    assert tg.send_message.call_args.args[0] == BUYER_ID


def test_stale_buyer_session_is_not_relayed_to_another_active_buyer() -> None:
    db, tg, settings, state_store = _make_fakes()
    session = state_store[("SYS#SESSION", str(OWNER_ID))]
    session.update(
        {
            "mode": "handoff",
            "handoff_buyer_id": 1002,
            "handoff_shop_id": "shop_a",
        }
    )
    state_store[("shop_a", str(BUYER_ID))]["mode"] = "handoff"

    asyncio.run(
        relay_handoff_message(
            "shop_a",
            BUYER_ID,
            {"text": "Stale buyer message"},
            db=db,
            telegram=tg,
            settings=settings,
        )
    )

    assert state_store[("shop_a", str(BUYER_ID))]["mode"] == "bot"
    assert state_store[("SYS#SESSION", str(OWNER_ID))]["handoff_buyer_id"] == 1002
    assert "Stale buyer message" not in str(tg.send_message.call_args_list)
    assert "no longer active" in tg.send_message.call_args.args[1]


def test_seller_reply_from_wrong_shop_does_not_cross_shop_session() -> None:
    db, tg, settings, state_store = _make_fakes()
    asyncio.run(handoff_to_human("shop_a", BUYER_ID, "Question", db=db, telegram=tg, settings=settings))
    tg.send_message.reset_mock()

    asyncio.run(
        relay_handoff_message(
            "shop_b",
            OWNER_ID,
            {"text": "Wrong shop reply"},
            db=db,
            telegram=tg,
            settings=settings,
        )
    )

    assert tg.send_message.call_args.args[0] == OWNER_ID
    assert "No active buyer handoff" in tg.send_message.call_args.args[1]
    assert state_store[("SYS#SESSION", str(OWNER_ID))]["handoff_shop_id"] == "shop_a"
    assert state_store[("shop_a", str(BUYER_ID))]["mode"] == "handoff"


def test_router_uses_active_handoff_shop_for_multi_shop_seller() -> None:
    db, tg, settings, _ = _make_fakes()
    db.mark_update_processed.return_value = True
    db.get_shop_by_owner.return_value = {
        "shop_id": "shop_a",
        "owner_telegram_id": OWNER_ID,
        "status": "live",
    }
    db.get_shop.side_effect = lambda shop_id: {
        "shop_id": shop_id,
        "owner_telegram_id": OWNER_ID,
        "status": "live",
    } if shop_id in ("shop_a", "shop_b") else None
    db.get_conversation_state.side_effect = lambda shop_id, user_id: (
        {
            "shop_id": "SYS#SESSION",
            "buyer_telegram_id": str(OWNER_ID),
            "mode": "handoff",
            "handoff_shop_id": "shop_b",
            "handoff_buyer_id": BUYER_ID,
            "testbuyer_mode": False,
        }
        if shop_id == "SYS#SESSION"
        else None
    )
    routed: list[tuple[str, int]] = []

    async def _handoff_handler(shop_id, sender_id, message, **kwargs):
        routed.append((shop_id, sender_id))

    result = asyncio.run(
        route_update(
            {
                "update_id": 88,
                "message": {
                    "from": {"id": OWNER_ID},
                    "chat": {"id": OWNER_ID, "type": "private"},
                    "text": "Reply to this customer",
                },
            },
            settings,
            db,
            tg,
            handlers={"handoff_relay": _handoff_handler},
        )
    )

    assert result == {"status": "ok", "route": "handoff_relay"}
    assert routed == [("shop_b", OWNER_ID)]


@pytest.mark.parametrize(
    ("text", "intercepting_route"),
    [("/checkout", "checkout"), ("/orders", "buyer_orders")],
)
def test_buyer_handoff_precedes_customer_commands(text, intercepting_route) -> None:
    db, tg, settings, state_store = _make_fakes()
    state_store[("SYS#SESSION", str(BUYER_ID))] = {
        "shop_id": "SYS#SESSION",
        "buyer_telegram_id": str(BUYER_ID),
        "active_shop_id": "shop_a",
        "mode": "bot",
    }
    buyer_state = state_store[("shop_a", str(BUYER_ID))]
    buyer_state.update(mode="handoff", handoff_session_id="a" * 32)
    relay = AsyncMock()
    intercepted = AsyncMock()

    result = asyncio.run(
        route_update(
            {
                "update_id": 90,
                "message": {
                    "from": {"id": BUYER_ID},
                    "chat": {"id": BUYER_ID, "type": "private"},
                    "text": text,
                },
            },
            settings,
            db,
            tg,
            handlers={"handoff_relay": relay, intercepting_route: intercepted},
        )
    )

    assert result == {"status": "ok", "route": "handoff_relay"}
    relay.assert_awaited_once()
    assert relay.await_args.args[:2] == ("shop_a", BUYER_ID)
    intercepted.assert_not_awaited()


@pytest.mark.parametrize(("text", "pending_stock"), [("/stock", False), ("12", True)])
def test_seller_handoff_precedes_stock_handlers(text, pending_stock) -> None:
    db, tg, settings, state_store = _make_fakes()
    db.get_shop_by_owner.return_value = {
        "shop_id": "shop_a",
        "owner_telegram_id": OWNER_ID,
        "status": "live",
    }
    seller_session = state_store[("SYS#SESSION", str(OWNER_ID))]
    seller_session.update(
        mode="handoff",
        handoff_shop_id="shop_b",
        handoff_buyer_id=BUYER_ID,
        handoff_session_id="b" * 32,
    )
    if pending_stock:
        seller_session["pending_stock_product_id"] = "p1"
    relay = AsyncMock()
    stock = AsyncMock()

    result = asyncio.run(
        route_update(
            {
                "update_id": 91,
                "message": {
                    "from": {"id": OWNER_ID},
                    "chat": {"id": OWNER_ID, "type": "private"},
                    "text": text,
                },
            },
            settings,
            db,
            tg,
            handlers={"handoff_relay": relay, "stock_menu": stock},
        )
    )

    assert result == {"status": "ok", "route": "handoff_relay"}
    relay.assert_awaited_once()
    assert relay.await_args.args[:2] == ("shop_b", OWNER_ID)
    stock.assert_not_awaited()
    db.get_shop_by_owner.assert_not_called()


def test_checkout_and_stock_routes_remain_available_without_handoff() -> None:
    db, tg, settings, state_store = _make_fakes()
    state_store[("SYS#SESSION", str(BUYER_ID))] = {
        "shop_id": "SYS#SESSION",
        "buyer_telegram_id": str(BUYER_ID),
        "active_shop_id": "shop_a",
        "mode": "bot",
    }
    checkout = AsyncMock()
    result = asyncio.run(
        route_update(
            {
                "update_id": 92,
                "message": {
                    "from": {"id": BUYER_ID},
                    "chat": {"id": BUYER_ID, "type": "private"},
                    "text": "/checkout",
                },
            },
            settings,
            db,
            tg,
            handlers={"checkout": checkout},
        )
    )
    assert result == {"status": "ok", "route": "checkout"}
    checkout.assert_awaited_once()

    db, tg, settings, _ = _make_fakes()
    shop = {
        "shop_id": "shop_a",
        "owner_telegram_id": OWNER_ID,
        "status": "live",
    }
    db.list_shops_by_owner.return_value = [shop]
    db.get_shop.return_value = shop
    stock = AsyncMock()
    result = asyncio.run(
        route_update(
            {
                "update_id": 93,
                "message": {
                    "from": {"id": OWNER_ID},
                    "chat": {"id": OWNER_ID, "type": "private"},
                    "text": "/stock",
                },
            },
            settings,
            db,
            tg,
            handlers={"stock_menu": stock},
        )
    )
    assert result == {"status": "ok", "route": "stock_menu"}
    stock.assert_awaited_once()


def test_router_rejects_unowned_shop_in_active_handoff_session() -> None:
    db, tg, settings, _ = _make_fakes()
    db.mark_update_processed.return_value = True
    db.get_shop_by_owner.return_value = {
        "shop_id": "shop_a",
        "owner_telegram_id": OWNER_ID,
        "status": "live",
    }
    db.get_shop.side_effect = lambda shop_id: {
        "shop_id": shop_id,
        "owner_telegram_id": OTHER_USER_ID,
        "status": "live",
    } if shop_id == "shop_b" else None
    db.get_conversation_state.side_effect = lambda shop_id, user_id: (
        {
            "shop_id": "SYS#SESSION",
            "buyer_telegram_id": str(OWNER_ID),
            "mode": "handoff",
            "handoff_shop_id": "shop_b",
            "handoff_buyer_id": BUYER_ID,
            "testbuyer_mode": False,
        }
        if shop_id == "SYS#SESSION"
        else None
    )

    result = asyncio.run(
        route_update(
            {
                "update_id": 89,
                "message": {
                    "from": {"id": OWNER_ID},
                    "chat": {"id": OWNER_ID, "type": "private"},
                    "text": "Reply",
                },
            },
            settings,
            db,
            tg,
            handlers={"handoff_relay": AsyncMock()},
        )
    )

    assert result == {"status": "ignored", "reason": "invalid_handoff_session"}
    assert tg.send_message.await_args.args[0] == OWNER_ID
def test_telegram_send_failure_keeps_handoff_state_and_surfaces_error() -> None:
    db, tg, settings, state_store = _make_fakes()
    tg.send_message.side_effect = TelegramAPIError("send failed")

    try:
        asyncio.run(
            handoff_to_human(
                "shop_a",
                BUYER_ID,
                "Question",
                db=db,
                telegram=tg,
                settings=settings,
            )
        )
    except TelegramAPIError:
        pass
    else:
        raise AssertionError("Telegram send failure should be surfaced")

    assert state_store[("shop_a", str(BUYER_ID))]["mode"] == "handoff"
    assert state_store[("SYS#SESSION", str(OWNER_ID))]["handoff_buyer_id"] == BUYER_ID


def test_dynamodb_handoff_creation_uses_atomic_transaction() -> None:
    adapter = DynamoDBAdapter()
    resource = MagicMock()
    adapter._resource = resource
    table = MagicMock()
    table.name = "test_ConversationState"
    adapter._table = MagicMock(return_value=table)

    handoff_session_id = "a" * 32
    assert adapter.start_handoff_session(
        OWNER_ID,
        "shop_a",
        BUYER_ID,
        handoff_session_id,
    ) is True
    transaction = resource.meta.client.transact_write_items.call_args.kwargs["TransactItems"]
    assert len(transaction) == 2
    owner_condition = transaction[0]["Update"]["ConditionExpression"]
    assert owner_condition == "attribute_not_exists(handoff_buyer_id) OR #ttl < :now"
    assert "handoff_buyer_id = :buyer_id" not in owner_condition
    assert transaction[0]["Update"]["Key"]["shop_id"] == {"S": "SYS#SESSION"}
    assert transaction[1]["Update"]["Key"]["shop_id"] == {"S": "shop_a"}
    assert transaction[0]["Update"]["ExpressionAttributeValues"][":handoff_session_id"] == {
        "S": handoff_session_id
    }
    assert transaction[1]["Update"]["ExpressionAttributeValues"][":handoff_session_id"] == {
        "S": handoff_session_id
    }

    resource.meta.client.transact_write_items.side_effect = ClientError(
        {
            "Error": {"Code": "TransactionCanceledException"},
            "CancellationReasons": [
                {"Code": "ConditionalCheckFailed"},
                {"Code": "None"},
            ],
        },
        "TransactWriteItems",
    )
    assert adapter.start_handoff_session(OWNER_ID, "shop_a", 1002, "b" * 32) is False


def test_dynamodb_handoff_finish_is_conditional_on_buyer_and_shop() -> None:
    adapter = DynamoDBAdapter()
    resource = MagicMock()
    adapter._resource = resource
    table = MagicMock()
    table.name = "test_ConversationState"
    adapter._table = MagicMock(return_value=table)

    handoff_session_id = "c" * 32
    assert adapter.finish_handoff_session(
        OWNER_ID,
        "shop_a",
        BUYER_ID,
        handoff_session_id,
    ) is True
    transaction = resource.meta.client.transact_write_items.call_args.kwargs["TransactItems"]
    assert "handoff_buyer_id = :buyer_id" in transaction[0]["Update"]["ConditionExpression"]
    assert "handoff_shop_id = :shop_id" in transaction[0]["Update"]["ConditionExpression"]
    assert "handoff_session_id = :handoff_session_id" in transaction[0]["Update"]["ConditionExpression"]
    assert transaction[1]["Update"]["ConditionExpression"] == (
        "#mode = :handoff AND handoff_session_id = :handoff_session_id"
    )


def test_dynamodb_conversation_state_cas_rejects_stale_revision() -> None:
    adapter = DynamoDBAdapter()
    table = MagicMock()
    adapter._table = MagicMock(return_value=table)

    state = {
        "shop_id": "shop_a",
        "buyer_telegram_id": BUYER_ID,
        "state_revision": "old-revision",
        "cart": [],
        "history": [],
    }
    assert adapter.put_conversation_state_if_unchanged(state) is True
    request = table.put_item.call_args.kwargs
    assert request["ConditionExpression"] == "#revision = :expected_revision"
    assert request["ExpressionAttributeValues"][":expected_revision"] == "old-revision"

    table.put_item.side_effect = ClientError(
        {"Error": {"Code": "ConditionalCheckFailedException"}},
        "PutItem",
    )
    assert adapter.put_conversation_state_if_unchanged(state) is False


def test_dynamodb_legacy_conversation_state_cas_allows_only_one_writer() -> None:
    adapter = DynamoDBAdapter()
    table = MagicMock()
    stored = {
        "shop_id": "shop_a",
        "buyer_telegram_id": str(BUYER_ID),
        "ttl": 0,
    }

    def conditional_put(**request):
        condition = request["ConditionExpression"]
        if condition == "attribute_not_exists(#revision)":
            allowed = "state_revision" not in stored
        elif condition == "attribute_not_exists(#revision) OR #ttl <= :now":
            allowed = (
                "state_revision" not in stored
                or stored.get("ttl", 0) <= request["ExpressionAttributeValues"][":now"]
            )
        else:
            raise AssertionError(f"Unexpected CAS condition: {condition}")

        if not allowed:
            raise ClientError(
                {"Error": {"Code": "ConditionalCheckFailedException"}},
                "PutItem",
            )
        stored.clear()
        stored.update(request["Item"])

    table.put_item.side_effect = conditional_put
    adapter._table = MagicMock(return_value=table)
    stale_legacy_state = {
        "shop_id": "shop_a",
        "buyer_telegram_id": BUYER_ID,
        "ttl": 0,
        "cart": [],
        "history": [],
    }

    assert adapter.put_conversation_state_if_unchanged(stale_legacy_state) is True
    assert stored["ttl"] > 0
    assert adapter.put_conversation_state_if_unchanged(stale_legacy_state) is False
    assert table.put_item.call_count == 2
    assert all(
        call.kwargs["ConditionExpression"] == "attribute_not_exists(#revision)"
        for call in table.put_item.call_args_list
    )
    assert all(
        "ExpressionAttributeValues" not in call.kwargs
        for call in table.put_item.call_args_list
    )


def test_handoff_transaction_failure_does_not_partially_claim_session() -> None:
    db, tg, settings, state_store = _make_fakes()
    before_session = dict(state_store[("SYS#SESSION", str(OWNER_ID))])
    before_buyer = dict(state_store[("shop_a", str(BUYER_ID))])
    db.start_handoff_session.side_effect = ClientError(
        {"Error": {"Code": "InternalServerError"}},
        "TransactWriteItems",
    )

    try:
        asyncio.run(
            handoff_to_human(
                "shop_a",
                BUYER_ID,
                "Question",
                db=db,
                telegram=tg,
                settings=settings,
            )
        )
    except ClientError:
        pass
    else:
        raise AssertionError("Transaction failure should be surfaced")

    assert state_store[("SYS#SESSION", str(OWNER_ID))] == before_session
    assert state_store[("shop_a", str(BUYER_ID))] == before_buyer

def test_resume_bot_rejects_unauthorized_user() -> None:
    db, tg, settings, state_store = _make_fakes()
    asyncio.run(handoff_to_human("shop_a", BUYER_ID, "Complaint", db=db, telegram=tg, settings=settings))
    tg.send_message.reset_mock()

    asyncio.run(
        handle_customer_callback(
            {
                "id": "cb_unauth",
                "from": {"id": OTHER_USER_ID},
                "data": _resume_callback(state_store),
            },
            db=db,
            telegram=tg,
            settings=settings,
        )
    )

    assert state_store[("shop_a", str(BUYER_ID))]["mode"] == "handoff"
    assert state_store[("SYS#SESSION", str(OWNER_ID))]["mode"] == "handoff"
    tg.answer_callback_query.assert_awaited_once_with(
        "cb_unauth",
        text="Only the shop owner can resume the bot.",
        show_alert=True,
    )
    tg.send_message.assert_not_awaited()


def test_resume_bot_by_owner_restores_bot_mode_via_callback_dispatcher() -> None:
    db, tg, settings, state_store = _make_fakes()
    asyncio.run(handoff_to_human("shop_a", BUYER_ID, "Support", db=db, telegram=tg, settings=settings))
    tg.send_message.reset_mock()

    result = asyncio.run(
        dispatch_callback(
            {
                "id": "cb_ok",
                "from": {"id": OWNER_ID},
                "data": _resume_callback(state_store),
                "message": {"message_id": 50, "chat": {"id": OWNER_ID}},
            },
            tg,
            db=db,
            settings=settings,
        )
    )

    assert result == {"status": "handled", "prefix": "cust:"}
    buyer_state = state_store[("shop_a", str(BUYER_ID))]
    seller_session = state_store[("SYS#SESSION", str(OWNER_ID))]

    assert buyer_state["mode"] == "bot"
    assert len(buyer_state["cart"]) == 1
    assert len(buyer_state["history"]) == 2
    assert seller_session["mode"] == "bot"
    assert "handoff_buyer_id" not in seller_session
    assert "handoff_session_id" not in seller_session
    assert "handoff_session_id" not in buyer_state
    assert seller_session["active_shop_id"] == "shop_a"

    tg.answer_callback_query.assert_awaited_once_with("cb_ok", text="AI assistant resumed.")
    tg.edit_message_reply_markup.assert_awaited_once_with(OWNER_ID, 50, reply_markup=None)
    assert tg.send_message.await_count == 2


def test_stale_resume_button_cannot_end_new_handoff() -> None:
    db, tg, settings, state_store = _make_fakes()
    asyncio.run(handoff_to_human("shop_a", BUYER_ID, "First request", db=db, telegram=tg, settings=settings))
    stale_callback = _resume_callback(state_store)
    first_session_id = state_store[("SYS#SESSION", str(OWNER_ID))]["handoff_session_id"]

    asyncio.run(
        handle_customer_callback(
            {
                "id": "cb_first",
                "from": {"id": OWNER_ID},
                "data": stale_callback,
            },
            db=db,
            telegram=tg,
            settings=settings,
        )
    )
    asyncio.run(handoff_to_human("shop_a", BUYER_ID, "Second request", db=db, telegram=tg, settings=settings))
    current_callback = _resume_callback(state_store)
    current_session_id = state_store[("SYS#SESSION", str(OWNER_ID))]["handoff_session_id"]
    assert current_session_id != first_session_id
    assert len(current_callback.encode("utf-8")) <= 64

    db.finish_handoff_session.reset_mock()
    asyncio.run(
        handle_customer_callback(
            {
                "id": "cb_stale",
                "from": {"id": OWNER_ID},
                "data": stale_callback,
            },
            db=db,
            telegram=tg,
            settings=settings,
        )
    )

    assert state_store[("SYS#SESSION", str(OWNER_ID))]["handoff_session_id"] == current_session_id
    assert state_store[("shop_a", str(BUYER_ID))]["handoff_session_id"] == current_session_id
    assert state_store[("shop_a", str(BUYER_ID))]["mode"] == "handoff"
    db.finish_handoff_session.assert_not_called()
    assert tg.answer_callback_query.await_args.kwargs["text"] == "This handoff session is no longer active."

    asyncio.run(
        handle_customer_callback(
            {
                "id": "cb_current",
                "from": {"id": OWNER_ID},
                "data": current_callback,
            },
            db=db,
            telegram=tg,
            settings=settings,
        )
    )
    assert state_store[("shop_a", str(BUYER_ID))]["mode"] == "bot"


def test_resume_callback_stays_within_telegram_size_limit() -> None:
    data = _resume_keyboard(9_223_372_036_854_775_807, "f" * 32)
    callback_data = data["inline_keyboard"][0][0]["callback_data"]
    assert len(callback_data.encode("utf-8")) == 64


def test_invalid_callback_and_seller_without_active_handoff() -> None:
    db, tg, settings, _ = _make_fakes()

    asyncio.run(
        handle_customer_callback(
            {"id": "cb_bad", "from": {"id": OWNER_ID}, "data": "cust:unknown:foo"},
            db=db,
            telegram=tg,
            settings=settings,
        )
    )
    tg.answer_callback_query.assert_awaited_once_with("cb_bad", text="Unsupported action.")

    asyncio.run(
        relay_handoff_message(
            "shop_a",
            OWNER_ID,
            {"text": "Hello?"},
            db=db,
            telegram=tg,
            settings=settings,
        )
    )
    assert "No active buyer handoff" in tg.send_message.call_args.args[1]


def test_amharic_handoff_text_is_relayed_without_translation() -> None:
    db, tg, settings, _ = _make_fakes()
    amharic_reason = "የብዙ አውድ ክፍያ ስምምነት እፈልጋለሁ"
    amharic_message = "እባክዎ ለ20 ክፍሎች ቅናሽ ይስጡኝ"

    asyncio.run(
        handoff_to_human(
            "shop_a",
            BUYER_ID,
            amharic_reason,
            db=db,
            telegram=tg,
            settings=settings,
        )
    )
    tg.send_message.reset_mock()

    asyncio.run(
        relay_handoff_message(
            "shop_a",
            BUYER_ID,
            {"text": amharic_message},
            db=db,
            telegram=tg,
            settings=settings,
        )
    )

    relayed = tg.send_message.call_args.args[1]
    assert amharic_message in relayed
    assert any("\u1200" <= char <= "\u137F" for char in relayed)
