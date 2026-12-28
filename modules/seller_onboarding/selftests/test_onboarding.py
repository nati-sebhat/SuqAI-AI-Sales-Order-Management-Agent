import json
import time
import unittest
from decimal import Decimal

from .. import SellerOnboarding
from ..fakes import FakeDB, FakeTelegram, FakeVectors
from ..json_import import parse_export
from ..parser import parse_product

SELLER, CHANNEL = 1, -100500


class Base(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tg, self.db, self.vec, self.n = FakeTelegram(), FakeDB(), FakeVectors(), 100
        self.m = SellerOnboarding(self.tg, self.db, self.vec)
        self.tg.chats["@myshop"] = {"id": CHANNEL, "type": "channel"}
        self.tg.members = {(CHANNEL, 999): {"status": "administrator"}, (CHANNEL, SELLER): {"status": "creator"}}

    async def say(self, text=None, user=SELLER, **extra):
        self.n += 1
        msg = {"message_id": self.n, "from": {"id": user}, "chat": {"id": user, "type": "private"}, **extra}
        if text:
            msg["text"] = text
        return await self.m.handle_message(msg)

    async def tap(self, data, user=SELLER):
        return await self.m.handle_callback({"id": "c", "data": data, "from": {"id": user},
                                             "message": {"chat": {"id": user}}})

    async def register(self, user=SELLER, channel="@myshop"):
        await self.say("/start", user)
        await self.tap("onb:register", user)
        await self.say("Abebe Electronics", user)
        await self.tap("onb:lang:both", user)
        await self.say("0911234567", user)
        await self.say("Bole 150 birr, pickup at Piassa", user)
        await self.say("150", user)
        await self.tap("onb:pay:telebirr", user)
        await self.say("Abebe Kebede", user)
        await self.say("0911234567", user)
        await self.tap("onb:more:no", user)
        await self.say(channel, user)
        return await self.db.get_shop_by_owner(user)

    async def forward(self, caption, msg_id):
        await self.say(caption=caption, forward_origin={"chat": {"id": CHANNEL}, "message_id": msg_id},
                       photo=[{"file_id": "small"}, {"file_id": f"big{msg_id}"}])


class SetupTests(Base):
    async def test_full_registration(self):
        shop = await self.register()
        self.assertEqual((shop["status"], shop["channel_id"], shop["contact_phone"]), ("live", CHANNEL, "+251911234567"))
        self.assertIn(f"start=shop_{shop['shop_id']}", self.tg.sent[-1]["text"])
        self.assertIn((shop["shop_id"], "policy-delivery"), self.vec.chunks)

    async def test_resume_and_bad_phone(self):
        await self.tap("onb:register")
        await self.say("My Shop")
        await self.tap("onb:lang:en")
        await self.say("12345")
        await self.say("/start")
        self.assertEqual((await self.db.get_shop_by_owner(SELLER))["setup_step"], "phone")

    async def test_cannot_claim_another_sellers_channel(self):
        shop = await self.register(user=2)
        self.assertEqual(shop["status"], "setup")

    async def test_buyer_link_is_left_for_customer_agent(self):
        self.assertFalse(await self.say("/start shop_abc", user=7))


class ImportTests(Base):
    async def test_forward_edit_save(self):
        shop = await self.register()
        await self.forward("Power bank\nPrice: 1,200 birr\nStock: 4", 11)
        await self.forward("HP charger 900 ETB", 12)
        aid = f"imp{shop['shop_id']}"
        await self.tap(f"ing:save:{aid}")
        self.assertEqual(self.db.products, {})  # stock still missing
        self.assertTrue(await self.say("2 stock 3"))
        await self.tap(f"ing:save:{aid}")
        await self.tap(f"ing:save:{aid}")
        saved = self.db.products[(shop["shop_id"], "p11")]
        self.assertEqual((saved["price"], saved["stock_qty"], saved["photo_file_id"]), (Decimal("1200"), 4, "big11"))
        self.assertEqual(len(self.db.products), 2)

    async def test_other_shop_cannot_save_my_draft(self):
        shop = await self.register()
        await self.forward("Mouse 300 birr 2 pcs", 13)
        self.tg.chats["@other"] = {"id": -2, "type": "channel"}
        self.tg.members.update({(-2, 999): {"status": "administrator"}, (-2, 5): {"status": "creator"}})
        await self.register(user=5, channel="@other")
        await self.tap(f"ing:save:imp{shop['shop_id']}", user=5)
        self.assertEqual(self.db.products, {})

    async def test_cancel_and_normal_chat_passthrough(self):
        shop = await self.register()
        await self.forward("Mouse 300 birr 2 pcs", 14)
        self.assertFalse(await self.say("we sold 3 power banks"))  # seller ops agent's job
        await self.tap(f"ing:cancel:imp{shop['shop_id']}")
        self.assertEqual((self.db.products, self.db.pending), ({}, {}))


class ParserTests(unittest.TestCase):
    def test_amharic_and_sold_out(self):
        self.assertEqual(parse_product("ጫማ\nዋጋ፡ 1500 ብር\nብዛት 3")["price"], "1500")
        self.assertEqual(parse_product("Watch 500 birr SOLD OUT")["stock_qty"], 0)
        self.assertIsNone(parse_product("Happy holiday to all customers"))

    def test_json_export(self):
        now = time.time()
        def post(i, text, days):
            return {"id": i, "type": "message", "text": text, "date_unixtime": str(int(now - days * 86400))}
        raw = json.dumps({"messages": [post(1, "Lamp 100 birr", 10), post(2, ["Lamp ", {"type": "bold", "text": "120 birr"}], 1),
                                       post(3, "Old fan 900 birr", 90)]}).encode()
        items = parse_export(raw, parse_product, now)
        self.assertEqual([(i["name"], i["price"]) for i in items], [("Lamp", "120")])
        for bad in (b"<html></html>", b"[]", b"x" * (3 * 1024 * 1024)):
            with self.assertRaises(ValueError):
                parse_export(bad, parse_product)


if __name__ == "__main__":
    unittest.main()
