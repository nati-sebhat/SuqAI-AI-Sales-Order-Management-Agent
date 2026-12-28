"""Unit tests for the bilingual Telegram Desktop export guide button."""

import asyncio

from app.callbacks import dispatch_callback
from modules.seller_onboarding.export_guide import (
    EXPORT_GUIDE_BUTTON,
    GUIDE_AM,
    GUIDE_EN,
    LANG_AM_DATA,
    LANG_EN_DATA,
    OPEN_DATA,
)
from modules.seller_ops.commands import MENU, handle_seller_command


class FakeTG:
    def __init__(self):
        self.sent = []
        self.edited = []
        self.answers = []

    async def send_message(self, chat_id, text, reply_markup=None):
        self.sent.append((chat_id, text, reply_markup))

    async def edit_message_text(self, chat_id, message_id, text, reply_markup=None):
        self.edited.append((chat_id, message_id, text, reply_markup))

    async def answer_callback_query(self, callback_id, text=None, show_alert=False):
        self.answers.append((callback_id, text, show_alert))


def _cb(data, *, message_id=42, chat_id=101):
    return {
        "id": "cb1",
        "data": data,
        "from": {"id": chat_id},
        "message": {"chat": {"id": chat_id}, "message_id": message_id},
    }


def test_callback_data_under_telegram_limit():
    for code in (OPEN_DATA, LANG_EN_DATA, LANG_AM_DATA):
        assert len(code.encode("utf-8")) <= 64


def test_open_sends_english_guide_with_amharic_toggle():
    tg = FakeTG()
    res = asyncio.run(dispatch_callback(_cb(OPEN_DATA), tg))
    assert res["prefix"] == "ing:exhelp:"
    assert len(tg.sent) == 1 and not tg.edited
    chat_id, text, markup = tg.sent[0]
    assert chat_id == 101
    assert text == GUIDE_EN
    assert "20 MB" in text and "8 MB" in text and "2 MB" in text and "60 days" in text and "40 products" in text
    assert "**" not in text and "`" not in text
    assert markup["inline_keyboard"][0][0]["callback_data"] == LANG_AM_DATA


def test_toggle_edits_in_place_between_amharic_and_english():
    tg = FakeTG()
    asyncio.run(dispatch_callback(_cb(LANG_AM_DATA), tg))
    asyncio.run(dispatch_callback(_cb(LANG_EN_DATA), tg))
    assert not tg.sent
    assert tg.edited[0] == (101, 42, GUIDE_AM, {"inline_keyboard": [[{"text": "English", "callback_data": LANG_EN_DATA}]]})
    assert tg.edited[1] == (101, 42, GUIDE_EN, {"inline_keyboard": [[{"text": "አማርኛ", "callback_data": LANG_AM_DATA}]]})
    assert "**" not in GUIDE_AM and "`" not in GUIDE_AM


def test_unknown_action_does_not_send_or_edit():
    tg = FakeTG()
    asyncio.run(dispatch_callback(_cb("ing:exhelp:nope"), tg))
    assert not tg.sent and not tg.edited
    assert tg.answers[-1][1] == "Unsupported action."


def test_upload_command_attaches_guide_button_and_menu_keeps_keyboard():
    tg = FakeTG()
    shop = {"shop_id": "s1"}
    handled_upload = asyncio.run(handle_seller_command(shop, 101, "/upload", "", db=None, telegram=tg))
    handled_menu = asyncio.run(handle_seller_command(shop, 101, "/menu", "", db=None, telegram=tg))
    assert handled_upload is True and handled_menu is True
    assert tg.sent[0][2] == EXPORT_GUIDE_BUTTON
    assert ".zip" in tg.sent[0][1]
    assert tg.sent[1][2] == MENU
