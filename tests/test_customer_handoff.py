"""Mocked unit tests for modules/customer_agent/handoff.py.

All AWS (DynamoDB) and Telegram Bot API calls are mocked; no AWS credentials
or network calls are required.
"""

from __future__ import annotations

import asyncio
import inspect
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

from app.callbacks import dispatch_callback
from app.config import Settings
from modules.customer_agent.handoff import (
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
    db.get_shop.side_effect = lambda sid: shop_data if sid == "shop_a" else None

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

    def _get_state(sid, bid):
        return state_store.get((sid, str(bid)))

    def _put_state(st):
        saved = dict(st)
        saved["buyer_telegram_id"] = str(saved["buyer_telegram_id"])
        state_store[(saved["shop_id"], saved["buyer_telegram_id"])] = saved

    db.get_conversation_state.side_effect = _get_state
    db.put_conversation_state.side_effect = _put_state

    telegram = MagicMock()
    telegram.send_message = AsyncMock(return_value={"message_id": 50})
    telegram.answer_callback_query = AsyncMock(return_value=True)
    telegram.edit_message_reply_markup = AsyncMock(return_value=True)

    settings = Settings(app_env="local", telegram_bot_token="test-token")
    return db, telegram, settings, state_store


def test_router_and_callback_signatures() -> None:
    relay_params = inspect.signature(relay_handoff_message).parameters
    cb_params = inspect.signature(handle_customer_callback).parameters
    for required in ("db", "telegram", "settings"):
        assert required in relay_params
        assert required in cb_params


def test_handoff_to_human_summarizes_and_preserves_state() -> None:
    db, tg, settings, state_store = _make_fakes()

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
    assert seller_call.kwargs["reply_markup"]["inline_keyboard"][0][0]["callback_data"] == f"cust:resume:shop_a:{BUYER_ID}"

    buyer_call = tg.send_message.call_args_list[1]
    assert buyer_call.args[0] == BUYER_ID
    assert "Addis Tech" in buyer_call.args[1]


def test_two_way_relay_between_buyer_and_seller() -> None:
    db, tg, settings, _ = _make_fakes()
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
    assert to_seller.kwargs["reply_markup"]["inline_keyboard"][0][0]["callback_data"] == f"cust:resume:shop_a:{BUYER_ID}"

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


def test_resume_bot_rejects_unauthorized_user() -> None:
    db, tg, settings, state_store = _make_fakes()
    asyncio.run(handoff_to_human("shop_a", BUYER_ID, "Complaint", db=db, telegram=tg, settings=settings))
    tg.send_message.reset_mock()

    asyncio.run(
        handle_customer_callback(
            {
                "id": "cb_unauth",
                "from": {"id": OTHER_USER_ID},
                "data": f"cust:resume:shop_a:{BUYER_ID}",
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
                "data": f"cust:resume:shop_a:{BUYER_ID}",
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
    assert seller_session["active_shop_id"] == "shop_a"

    tg.answer_callback_query.assert_awaited_once_with("cb_ok", text="AI assistant resumed.")
    tg.edit_message_reply_markup.assert_awaited_once_with(OWNER_ID, 50, reply_markup=None)
    assert tg.send_message.await_count == 2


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
